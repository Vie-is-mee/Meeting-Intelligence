"""Provider adapter layer for Meeting-Intelligence V2.

Explicitly separates mock (FakeProvider), replay (ReplayProvider), and live
OpenAI-compatible API (LLMClientProvider). Never silently falls back to mock
or offline_rules when real mode fails.
"""
from __future__ import annotations

import json
import re
import time
from typing import Any, Callable, Protocol, runtime_checkable

from pydantic import Field

from ..llm_client import LLMClient, LLMError
from .contracts import (
    EngineMode,
    StageStatus,
    StrictModel,
    canonical_json,
    sha256_canonical,
    sha256_text,
)

_SECRET_PATTERNS = [
    re.compile(r"Bearer\s+[A-Za-z0-9._\-]+", re.IGNORECASE),
    re.compile(r"\b(?:sk|gsk|pk|rk)_[A-Za-z0-9_\-]{8,}\b"),
    re.compile(r"\bsk-[A-Za-z0-9_\-]{12,}\b"),
    re.compile(r"(?i)(api[_-]?key|token|secret|password)\s*[=:]\s*[^\s,;\"']+"),
    re.compile(r"[A-Za-z]:\\(?:Users|home)\\[^\s,;\"']+", re.IGNORECASE),
    re.compile(r"/(?:Users|home)/[^\s,;\"']+"),
]


def redact_detail(text: str, *, max_len: int = 240) -> str:
    """Scrub credentials, local user paths, and truncate error details safely."""
    clean = str(text or "")
    for pat in _SECRET_PATTERNS:
        clean = pat.sub("[REDACTED]", clean)
    clean = " ".join(clean.split())
    if len(clean) > max_len:
        clean = clean[: max_len - 3] + "..."
    return clean


class ProviderRequest(StrictModel):
    stage: str = Field(min_length=1)
    scope_id: str = Field(min_length=1)
    system_prompt: str = Field(min_length=1)
    user_prompt: str = Field(min_length=1)
    response_schema_name: str = Field(min_length=1)
    response_json_schema: dict[str, Any]
    max_output_tokens: int = Field(ge=1)
    est_input_tokens: int = Field(ge=1)
    metadata: dict[str, Any] = Field(default_factory=dict)

    def input_hash(self) -> str:
        return sha256_canonical(
            {
                "stage": self.stage,
                "scope_id": self.scope_id,
                "system_prompt": self.system_prompt,
                "user_prompt": self.user_prompt,
                "response_schema_name": self.response_schema_name,
                "max_output_tokens": self.max_output_tokens,
            }
        )


class ProviderResponse(StrictModel):
    payload: dict[str, Any]
    raw_hash: str = Field(min_length=64, max_length=64)
    model_id: str = Field(min_length=1)
    engine_mode: EngineMode
    model_ms: float = Field(ge=0.0)
    prompt_tokens: int | None = Field(default=None, ge=0)
    completion_tokens: int | None = Field(default=None, ge=0)
    total_tokens: int | None = Field(default=None, ge=0)
    finish_reason: str = "stop"


class ProviderError(RuntimeError):
    def __init__(
        self,
        error_code: StageStatus,
        detail: str,
        *,
        status_code: int | None = None,
        retry_after_s: float | None = None,
        retryable: bool = False,
    ) -> None:
        safe = redact_detail(detail)
        super().__init__(safe)
        self.error_code: StageStatus = error_code
        self.status_code = status_code
        self.retry_after_s = retry_after_s
        self.retryable = retryable
        self.redacted_detail = safe


@runtime_checkable
class Provider(Protocol):
    @property
    def engine_mode(self) -> EngineMode: ...

    @property
    def model_id(self) -> str: ...

    def call(self, request: ProviderRequest, *, timeout_s: float | None = None) -> ProviderResponse: ...

    def close(self) -> None: ...


class FakeProvider:
    """Deterministic offline provider explicitly labeled engine_mode='mock'.

    Supports scripted responses/exceptions per scope_id or a handler callback
    for reproducible unit, integration, and fault-injection tests.
    """

    def __init__(
        self,
        handler: Callable[[ProviderRequest, int], dict[str, Any] | ProviderError | Exception] | None = None,
        *,
        scripted: dict[str, list[dict[str, Any] | Exception]] | None = None,
        model_id: str = "fake_provider_v2",
        simulated_model_ms: float = 1.0,
    ) -> None:
        self._handler = handler
        self._scripted: dict[str, list[dict[str, Any] | Exception]] = {
            k: list(v) for k, v in (scripted or {}).items()
        }
        self._model_id = model_id
        self._simulated_model_ms = simulated_model_ms
        self._closed = False
        self.calls: list[dict[str, Any]] = []
        self._attempt_counts: dict[tuple[str, str], int] = {}

    @property
    def engine_mode(self) -> EngineMode:
        return "mock"

    @property
    def model_id(self) -> str:
        return self._model_id

    def close(self) -> None:
        self._closed = True

    def call(self, request: ProviderRequest, *, timeout_s: float | None = None) -> ProviderResponse:
        if self._closed:
            raise ProviderError("cancelled", "Provider closed before outbound call.", retryable=False)
        key = (request.stage, request.scope_id)
        attempt_no = self._attempt_counts.get(key, 0) + 1
        self._attempt_counts[key] = attempt_no
        self.calls.append(
            {
                "stage": request.stage,
                "scope_id": request.scope_id,
                "attempt": attempt_no,
                "input_hash": request.input_hash(),
                "est_input_tokens": request.est_input_tokens,
                "max_output_tokens": request.max_output_tokens,
            }
        )

        outcome: Any = None
        if request.scope_id in self._scripted and self._scripted[request.scope_id]:
            outcome = self._scripted[request.scope_id].pop(0)
        elif "*" in self._scripted and self._scripted["*"]:
            outcome = self._scripted["*"].pop(0)
        elif self._handler is not None:
            outcome = self._handler(request, attempt_no)
        else:
            outcome = {"events": []}

        if isinstance(outcome, ProviderError):
            raise outcome
        if isinstance(outcome, Exception):
            raise ProviderError("provider_error", str(outcome), retryable=False) from outcome
        if not isinstance(outcome, dict):
            raise ProviderError("invalid_schema", "FakeProvider returned non-dict payload.", retryable=False)

        raw_str = canonical_json(outcome)
        out_tokens = max(1, len(raw_str) // 3)
        return ProviderResponse(
            payload=outcome,
            raw_hash=sha256_text(raw_str),
            model_id=self._model_id,
            engine_mode="mock",
            model_ms=self._simulated_model_ms,
            prompt_tokens=request.est_input_tokens,
            completion_tokens=out_tokens,
            total_tokens=request.est_input_tokens + out_tokens,
            finish_reason="stop",
        )


class ReplayProvider:
    """Strict hash-checked replay provider labeled engine_mode='replay'."""

    def __init__(
        self,
        records_by_key: dict[tuple[str, str, str], dict[str, Any]],
        *,
        origin_model_id: str = "replay_recorded",
    ) -> None:
        self._records = dict(records_by_key)
        self._model_id = origin_model_id
        self._closed = False
        self.calls: list[dict[str, Any]] = []

    @property
    def engine_mode(self) -> EngineMode:
        return "replay"

    @property
    def model_id(self) -> str:
        return self._model_id

    def close(self) -> None:
        self._closed = True

    def call(self, request: ProviderRequest, *, timeout_s: float | None = None) -> ProviderResponse:
        if self._closed:
            raise ProviderError("cancelled", "ReplayProvider closed.", retryable=False)
        req_hash = request.input_hash()
        key = (request.stage, request.scope_id, req_hash)
        self.calls.append({"stage": request.stage, "scope_id": request.scope_id, "input_hash": req_hash})
        if key not in self._records:
            raise ProviderError(
                "provider_error",
                f"Replay cache miss for stage={request.stage} scope={request.scope_id} hash={req_hash[:12]}.",
                retryable=False,
            )
        payload = self._records[key]
        raw_str = canonical_json(payload)
        return ProviderResponse(
            payload=payload,
            raw_hash=sha256_text(raw_str),
            model_id=self._model_id,
            engine_mode="replay",
            model_ms=0.0,
            prompt_tokens=None,
            completion_tokens=None,
            total_tokens=None,
            finish_reason="stop",
        )


class LLMClientProvider:
    """Adapter around legacy meeting_intelligence.llm_client.LLMClient.

    Requires explicit allow_network=True opt-in. Fails closed; never falls back
    to mock or offline_rules.
    """

    def __init__(
        self,
        client: LLMClient | None = None,
        *,
        allow_network: bool = False,
        engine_mode: EngineMode = "llm_api",
    ) -> None:
        if engine_mode not in {"llm_api", "local_model"}:
            raise ValueError("LLMClientProvider engine_mode must be 'llm_api' or 'local_model'.")
        self._allow_network = allow_network
        self._engine_mode: EngineMode = engine_mode
        self._client = client
        self._closed = False

    @property
    def engine_mode(self) -> EngineMode:
        return self._engine_mode

    @property
    def model_id(self) -> str:
        if self._client is not None:
            return self._client.model
        return "uninitialized_llm_client"

    def close(self) -> None:
        self._closed = True

    def call(self, request: ProviderRequest, *, timeout_s: float | None = None) -> ProviderResponse:
        if self._closed:
            raise ProviderError("cancelled", "Provider closed before outbound request.", retryable=False)
        if not self._allow_network:
            raise ProviderError(
                "provider_error",
                "Network provider calls are disabled; explicit allow_network=True and budget authorization required.",
                retryable=False,
            )
        if self._client is None:
            try:
                self._client = LLMClient()
            except LLMError as exc:
                raise ProviderError("provider_error", str(exc), retryable=False) from exc

        before_usage = dict(self._client.token_usage)
        started_ns = time.monotonic_ns()
        try:
            response_schema = {
                "name": request.response_schema_name,
                "strict": True,
                "schema": request.response_json_schema,
            }
            payload = self._client.completion_json(
                request.system_prompt,
                request.user_prompt,
                response_schema=response_schema if self._client.structured_mode != "off" else None,
                max_completion_tokens=request.max_output_tokens,
            )
        except LLMError as exc:
            raise _classify_llm_error(exc) from exc

        elapsed_ms = (time.monotonic_ns() - started_ns) / 1_000_000.0
        after_usage = self._client.token_usage
        prompt_tok = after_usage.get("prompt_tokens", 0) - before_usage.get("prompt_tokens", 0)
        comp_tok = after_usage.get("completion_tokens", 0) - before_usage.get("completion_tokens", 0)
        tot_tok = after_usage.get("total_tokens", 0) - before_usage.get("total_tokens", 0)
        raw_str = canonical_json(payload)
        return ProviderResponse(
            payload=payload,
            raw_hash=sha256_text(raw_str),
            model_id=self._client.model,
            engine_mode=self._engine_mode,
            model_ms=round(elapsed_ms, 3),
            prompt_tokens=prompt_tok if prompt_tok > 0 else None,
            completion_tokens=comp_tok if comp_tok > 0 else None,
            total_tokens=tot_tok if tot_tok > 0 else None,
            finish_reason="stop",
        )


def _classify_llm_error(exc: LLMError) -> ProviderError:
    code = exc.provider_code
    status = exc.status_code
    diag = exc.diagnostics or {}
    if diag.get("finish_reason") == "length":
        return ProviderError("output_truncated", str(exc), status_code=status, retryable=False)
    if code == "context_length_exceeded" or (status == 400 and code != "json_validate_failed"):
        return ProviderError("context_overflow", str(exc), status_code=status, retryable=False)
    if code == "json_validate_failed":
        return ProviderError("invalid_schema", str(exc), status_code=status, retryable=True)
    if status == 429 or code == "rate_limit_exceeded":
        return ProviderError("rate_limited", str(exc), status_code=status, retryable=True)
    if status in {500, 502, 503, 504}:
        return ProviderError("provider_error", str(exc), status_code=status, retryable=True)
    if status in {401, 403} or code in {"invalid_api_key", "model_not_found", "insufficient_quota"}:
        return ProviderError("provider_error", str(exc), status_code=status, retryable=False)
    msg_lower = str(exc).lower()
    if "thời gian chờ" in msg_lower or "timeout" in msg_lower:
        return ProviderError("timeout", str(exc), status_code=status, retryable=True)
    return ProviderError("provider_error", str(exc), status_code=status, retryable=False)
