"""Atomic artifact storage, canonical manifest locking, and hash-gated resume."""
from __future__ import annotations

import json
import os
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .contracts import (
    ExtractedEvent,
    QuarantinedItem,
    StageReceipt,
    StrictModel,
    canonical_json,
    sha256_bytes,
    sha256_text,
)
from .provider import redact_detail


class ResumeMismatchError(RuntimeError):
    """Raised when attempting to resume a run whose immutable lock manifest disagrees."""


class RunManifestLock(StrictModel):
    schema_version: str = "2.0"
    run_id: str
    created_utc: str
    engine: str
    model_id: str | None
    config_hash: str
    code_version: str
    input_hash: str
    requested_case_ids: list[str]
    privacy_class: str = "synthetic_local"


class ChunkCheckpoint(StrictModel):
    case_id: str
    chunk_id: str
    input_hash: str
    config_hash: str
    raw_response_hash: str
    receipt: StageReceipt
    validated_events: list[ExtractedEvent]
    non_owner_events: list[ExtractedEvent]
    quarantined: list[QuarantinedItem]


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def atomic_write_bytes(path: Path, data: bytes) -> str:
    """Atomically write bytes via same-directory temp file + fsync + os.replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
    except BaseException:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return sha256_bytes(data)


def atomic_write_text(path: Path, text: str) -> str:
    return atomic_write_bytes(path, text.encode("utf-8"))


def atomic_write_json(path: Path, obj: Any, *, indent: int | None = 2) -> str:
    if indent is None:
        raw = canonical_json(obj) + "\n"
    else:
        payload = obj.model_dump(mode="json") if hasattr(obj, "model_dump") else obj
        raw = json.dumps(payload, ensure_ascii=False, indent=indent, sort_keys=True, allow_nan=False) + "\n"
    return atomic_write_text(path, raw)


def append_jsonl_line(path: Path, obj: Any) -> str:
    """Append one canonical JSON line with flush+fsync."""
    path.parent.mkdir(parents=True, exist_ok=True)
    line = canonical_json(obj) + "\n"
    encoded = line.encode("utf-8")
    with open(path, "ab") as handle:
        handle.write(encoded)
        handle.flush()
        os.fsync(handle.fileno())
    return sha256_bytes(encoded)


class RunStore:
    """Local append-only artifact store with immutable manifest lock & hash-gated resume."""

    def __init__(self, run_dir: Path) -> None:
        self.run_dir = Path(run_dir)
        self.run_dir.mkdir(parents=True, exist_ok=True)
        self.lock_path = self.run_dir / "manifest.lock.json"
        self.status_path = self.run_dir / "status.json"
        self.receipts_path = self.run_dir / "stage_receipts.jsonl"
        self.errors_path = self.run_dir / "errors.jsonl"

    def init_or_verify_lock(self, expected: RunManifestLock, *, allow_resume: bool = False) -> RunManifestLock:
        if not self.lock_path.exists():
            atomic_write_json(self.lock_path, expected)
            return expected
        if not allow_resume:
            raise ResumeMismatchError(
                f"Run directory {self.run_dir} already has manifest.lock.json; pass resume=True or use a new run directory."
            )
        existing = RunManifestLock.model_validate_json(self.lock_path.read_text(encoding="utf-8"))
        mismatches: list[str] = []
        for field in ("engine", "model_id", "config_hash", "code_version", "input_hash", "requested_case_ids"):
            if getattr(existing, field) != getattr(expected, field):
                mismatches.append(f"{field}: existing={getattr(existing, field)!r} != expected={getattr(expected, field)!r}")
        if mismatches:
            raise ResumeMismatchError("Cannot resume run due to manifest mismatch: " + "; ".join(mismatches))
        return existing

    def record_receipt(self, receipt: StageReceipt) -> None:
        append_jsonl_line(self.receipts_path, receipt)

    def record_error(self, *, case_id: str, stage: str, code: str, detail: str) -> None:
        append_jsonl_line(
            self.errors_path,
            {
                "utc": utc_now_iso(),
                "case_id": case_id,
                "stage": stage,
                "code": code,
                "detail": redact_detail(detail),
            },
        )

    def _chunk_path(self, case_id: str, chunk_id: str) -> Path:
        safe_case = "".join(ch if ch.isalnum() or ch in {"_", "-"} else "_" for ch in case_id) or "case"
        safe_chunk = "".join(ch if ch.isalnum() or ch in {"_", "-"} else "_" for ch in chunk_id) or "chunk"
        target = (self.run_dir / "checkpoints" / safe_case / f"{safe_chunk}.json").resolve()
        if not target.is_relative_to(self.run_dir.resolve()):
            raise ValueError("Checkpoint path escapes run directory.")
        return target

    def save_chunk_checkpoint(self, checkpoint: ChunkCheckpoint) -> str:
        if checkpoint.receipt.status != "ok":
            raise ValueError("Only completed ('ok') chunk checkpoints may be persisted for resume.")
        return atomic_write_json(self._chunk_path(checkpoint.case_id, checkpoint.chunk_id), checkpoint)

    def load_chunk_checkpoint(
        self,
        case_id: str,
        chunk_id: str,
        *,
        expected_input_hash: str,
        expected_config_hash: str,
    ) -> ChunkCheckpoint | None:
        path = self._chunk_path(case_id, chunk_id)
        if not path.is_file():
            return None
        cp = ChunkCheckpoint.model_validate_json(path.read_text(encoding="utf-8"))
        if cp.receipt.status != "ok":
            return None
        if cp.input_hash != expected_input_hash or cp.config_hash != expected_config_hash:
            return None
        return cp

    def write_status(self, status_payload: dict[str, Any]) -> str:
        return atomic_write_json(self.status_path, status_payload)

    def write_artifact_json(self, rel_name: str, obj: Any) -> str:
        target = (self.run_dir / rel_name).resolve()
        if not target.is_relative_to(self.run_dir.resolve()):
            raise ValueError(f"Artifact path escapes run directory: {rel_name}")
        return atomic_write_json(target, obj)

    def write_artifact_jsonl(self, rel_name: str, rows: list[Any]) -> str:
        target = (self.run_dir / rel_name).resolve()
        if not target.is_relative_to(self.run_dir.resolve()):
            raise ValueError(f"Artifact path escapes run directory: {rel_name}")
        content = "".join(canonical_json(r) + "\n" for r in rows)
        return atomic_write_text(target, content)
