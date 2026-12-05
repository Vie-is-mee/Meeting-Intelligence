"""Token estimation and bounded per-document work budget ledger.

Zero network calls on import or default operation.
"""
from __future__ import annotations

import math
import re
import threading
import time
from typing import Protocol, runtime_checkable

from pydantic import Field

from .contracts import StrictModel


@runtime_checkable
class TokenCounter(Protocol):
    @property
    def mode(self) -> str: ...

    @property
    def is_exact(self) -> bool: ...

    def count_text(self, text: str) -> int: ...


_TOKEN_SPLIT_RE = re.compile(r"\w+|[^\w\s]", re.UNICODE)


class ConservativeTokenCounter:
    """Zero-network conservative token estimator calibrated for Vietnamese + JSON.

    Vietnamese diacritics and JSON structural characters frequently split into
    1.3–2.2 BPE subword tokens per word/UTF-8 sequence. This estimator takes
    the max of word/punctuation token count and UTF-8 byte-based estimate with a
    1.25x safety multiplier so chunk planning errs on the safe (smaller) side.
    """

    def __init__(self, *, safety_multiplier: float = 1.25):
        if not math.isfinite(safety_multiplier) or safety_multiplier < 1.0:
            raise ValueError("safety_multiplier must be finite and >= 1.0.")
        self._multiplier = safety_multiplier

    @property
    def mode(self) -> str:
        return "conservative_unicode_v2"

    @property
    def is_exact(self) -> bool:
        return False

    def count_text(self, text: str) -> int:
        if not text:
            return 0
        pieces = _TOKEN_SPLIT_RE.findall(text)
        # Non-ASCII Vietnamese/emoji characters often consume more BPE tokens.
        utf8_bytes = len(text.encode("utf-8"))
        byte_estimate = math.ceil(utf8_bytes / 2.6)
        piece_estimate = 0
        for piece in pieces:
            if piece.isascii():
                piece_estimate += max(1, math.ceil(len(piece) / 4.0))
            else:
                piece_estimate += max(1, math.ceil(len(piece.encode("utf-8")) / 2.4))
        base = max(byte_estimate, piece_estimate, 1)
        return int(math.ceil(base * self._multiplier))


class BudgetExhaustedError(RuntimeError):
    def __init__(self, reason_code: str, message: str):
        super().__init__(message)
        self.reason_code = reason_code


class BudgetConfig(StrictModel):
    max_provider_attempts: int = Field(default=12, ge=0)
    max_input_tokens_total: int = Field(default=24_000, ge=0)
    max_output_tokens_total: int = Field(default=8_000, ge=0)
    max_repair_rounds: int = Field(default=1, ge=0)
    max_repair_calls: int = Field(default=2, ge=0)
    max_link_llm_calls: int = Field(default=2, ge=0)
    max_concurrency: int = Field(default=1, ge=1)
    deadline_s: float = Field(default=180.0, gt=0.0)


class CancellationToken:
    """Thread-safe cooperative cancellation flag."""

    def __init__(self) -> None:
        self._event = threading.Event()
        self.reason: str | None = None

    def cancel(self, reason: str = "cancelled_by_caller") -> None:
        self.reason = reason
        self._event.set()

    @property
    def cancelled(self) -> bool:
        return self._event.is_set()


class WorkBudget:
    """Tracks attempts, reserved/actual tokens, stage quotas, deadline, and cancellation."""

    def __init__(
        self,
        config: BudgetConfig | None = None,
        *,
        clock_ns=time.monotonic_ns,
        cancellation: CancellationToken | None = None,
    ) -> None:
        self.config = config or BudgetConfig()
        self._clock_ns = clock_ns
        self._started_ns = int(clock_ns())
        self.cancellation = cancellation or CancellationToken()

        self.attempts_used = 0
        self.input_tokens_used = 0
        self.output_tokens_used = 0
        self.repair_calls_used = 0
        self.repair_rounds_used = 0
        self.link_llm_calls_used = 0

        self._reserved_input = 0
        self._reserved_output = 0

    def elapsed_s(self) -> float:
        return max(0.0, (int(self._clock_ns()) - self._started_ns) / 1_000_000_000.0)

    def remaining_deadline_s(self) -> float:
        return max(0.0, self.config.deadline_s - self.elapsed_s())

    def check_active(self) -> None:
        if self.cancellation.cancelled:
            raise BudgetExhaustedError("cancelled", f"Run cancelled: {self.cancellation.reason}")
        if self.elapsed_s() >= self.config.deadline_s:
            raise BudgetExhaustedError(
                "timeout",
                f"Document deadline exceeded ({self.elapsed_s():.2f}s >= {self.config.deadline_s}s).",
            )

    def can_reserve(
        self,
        *,
        est_input_tokens: int,
        est_output_tokens: int,
        stage: str = "extraction",
    ) -> tuple[bool, str | None]:
        if self.cancellation.cancelled:
            return False, "cancelled"
        if self.elapsed_s() >= self.config.deadline_s:
            return False, "timeout"
        if self.attempts_used + 1 > self.config.max_provider_attempts:
            return False, "max_provider_attempts_exhausted"
        if self.input_tokens_used + self._reserved_input + est_input_tokens > self.config.max_input_tokens_total:
            return False, "max_input_tokens_exhausted"
        if self.output_tokens_used + self._reserved_output + est_output_tokens > self.config.max_output_tokens_total:
            return False, "max_output_tokens_exhausted"
        if stage == "repair" and self.repair_calls_used + 1 > self.config.max_repair_calls:
            return False, "max_repair_calls_exhausted"
        if stage == "linking" and self.link_llm_calls_used + 1 > self.config.max_link_llm_calls:
            return False, "max_link_llm_calls_exhausted"
        return True, None

    def reserve(
        self,
        *,
        est_input_tokens: int,
        est_output_tokens: int,
        stage: str = "extraction",
    ) -> tuple[int, int]:
        """Reserve budget BEFORE an outbound call; raises BudgetExhaustedError if insufficient."""
        if est_input_tokens < 0 or est_output_tokens < 0:
            raise ValueError("Token estimates must be non-negative.")
        ok, reason = self.can_reserve(
            est_input_tokens=est_input_tokens,
            est_output_tokens=est_output_tokens,
            stage=stage,
        )
        if not ok:
            raise BudgetExhaustedError(reason or "budget_exhausted", f"Budget exhausted: {reason}")
        self.attempts_used += 1
        self._reserved_input += est_input_tokens
        self._reserved_output += est_output_tokens
        if stage == "repair":
            self.repair_calls_used += 1
        elif stage == "linking":
            self.link_llm_calls_used += 1
        return est_input_tokens, est_output_tokens

    def reconcile(
        self,
        reserved_input: int,
        reserved_output: int,
        *,
        actual_input: int | None = None,
        actual_output: int | None = None,
    ) -> None:
        """Release reservation and record actual provider usage (or fallback estimate)."""
        self._reserved_input = max(0, self._reserved_input - reserved_input)
        self._reserved_output = max(0, self._reserved_output - reserved_output)
        self.input_tokens_used += actual_input if actual_input is not None else reserved_input
        self.output_tokens_used += actual_output if actual_output is not None else reserved_output

    def snapshot(self) -> dict[str, int | float]:
        return {
            "attempts_used": self.attempts_used,
            "max_provider_attempts": self.config.max_provider_attempts,
            "input_tokens_used": self.input_tokens_used,
            "output_tokens_used": self.output_tokens_used,
            "total_tokens_used": self.input_tokens_used + self.output_tokens_used,
            "repair_calls_used": self.repair_calls_used,
            "link_llm_calls_used": self.link_llm_calls_used,
            "elapsed_s": round(self.elapsed_s(), 4),
        }
