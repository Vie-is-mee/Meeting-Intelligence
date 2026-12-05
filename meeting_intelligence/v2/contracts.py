"""Strict versioned typed contracts for Meeting-Intelligence V2.

All models enforce extra='forbid', deterministic canonical JSON serialization,
and exact Unicode code-point span invariants.
"""
from __future__ import annotations

import hashlib
import json
import math
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

SCHEMA_VERSION = "2.0"
PARSER_VERSION = "v2.0"

Kind = Literal["decision", "action", "issue", "request", "feedback", "knowledge"]

EventType = Literal[
    "proposal",
    "counterproposal",
    "agreement",
    "conditional_agreement",
    "reopen",
    "unresolved",
    "withdrawal",
    "execution_blocked",
    "condition_reported_met",
    "condition_reported_unmet",
    "assignment",
    "reassignment",
    "deadline_change",
    "action_paused",
    "action_cancelled",
    "issue_reported",
    "issue_reported_resolved",
    "request_made",
    "request_changed",
    "request_withdrawn",
    "feedback_given",
    "knowledge_shared",
]

ALLOWED_EVENT_TYPES: dict[str, set[str]] = {
    "decision": {
        "proposal",
        "counterproposal",
        "agreement",
        "conditional_agreement",
        "reopen",
        "unresolved",
        "withdrawal",
        "execution_blocked",
        "condition_reported_met",
        "condition_reported_unmet",
    },
    "action": {
        "assignment",
        "reassignment",
        "deadline_change",
        "action_paused",
        "action_cancelled",
    },
    "issue": {"issue_reported", "issue_reported_resolved"},
    "request": {"request_made", "request_changed", "request_withdrawn"},
    "feedback": {"feedback_given"},
    "knowledge": {"knowledge_shared"},
}

SemanticState = Literal[
    "proposed",
    "agreed",
    "conditional",
    "reopened",
    "withdrawn",
    "open",
    "assigned",
    "paused",
    "cancelled",
    "reported_resolved",
    "recorded",
    "unverified",
]

ExecutionState = Literal[
    "unknown",
    "pending_condition",
    "blocked",
    "reported_met",
    "not_applicable",
]

AuthorityState = Literal["unknown", "verified"]

PublicationStatus = Literal[
    "draft",
    "review_required",
    "machine_supported",
    "human_accepted",
    "human_rejected",
]

RunStatus = Literal["complete", "partial", "failed", "cancelled"]
EngineMode = Literal["offline_rules", "mock", "replay", "llm_api", "local_model"]
SpanRole = Literal["trigger", "support", "counter", "context"]
EventScope = Literal[
    "current_meeting", "historical", "hypothetical", "quoted", "meta", "unknown"
]
Polarity = Literal["affirmed", "negated", "uncertain"]
Modality = Literal["asserted", "conditional", "proposed", "question", "quoted"]
PatchField = Literal["content", "owner", "supporter", "due", "condition", "scope"]
PatchOp = Literal["set", "clear", "keep", "unknown"]

StageStatus = Literal[
    "ok",
    "invalid_schema",
    "invalid_evidence",
    "context_overflow",
    "output_truncated",
    "timeout",
    "rate_limited",
    "provider_error",
    "budget_exhausted",
    "cancelled",
    "not_run",
    "partial",
]

TemporalPrecision = Literal[
    "date", "time", "datetime", "range", "relative", "event_bound", "unknown"
]
TemporalRelation = Literal["on", "before", "by", "after", "between", "unknown"]
TemporalResolutionStatus = Literal[
    "resolved",
    "unresolved_anchor",
    "ambiguous",
    "invalid_date",
    "event_bound",
    "cleared",
    "not_applicable",
]

FindingCategory = Literal[
    "invalid_span",
    "unsupported_field",
    "contradiction",
    "wrong_role",
    "wrong_scope",
    "wrong_state",
    "missing_event",
    "missing_entity",
    "overmerge",
    "undermerge",
    "ambiguity",
    "privacy",
    "prompt_injection",
]

VerificationMode = Literal[
    "structural_v0",
    "rule_v1",
    "semantic_nli_v1",
    "llm_audit",
    "lexical_coverage_v2",
    "semantic_coverage_v2",
    "human",
]

CoverageMode = Literal["lexical_only", "semantic", "hybrid", "not_run"]


def _to_jsonable(obj: Any) -> Any:
    if isinstance(obj, BaseModel):
        obj = obj.model_dump(mode="json")
    if isinstance(obj, float):
        if not math.isfinite(obj):
            raise ValueError("Non-finite float (NaN/Inf) is forbidden in canonical JSON.")
        return obj
    if isinstance(obj, dict):
        out: dict[str, Any] = {}
        for k, v in obj.items():
            if not isinstance(k, str):
                raise ValueError("Canonical JSON keys must be strings.")
            out[k] = _to_jsonable(v)
        return out
    if isinstance(obj, (list, tuple)):
        return [_to_jsonable(item) for item in obj]
    return obj


def canonical_json(obj: Any) -> str:
    """Serialize data or Pydantic model(s) into deterministic UTF-8 JSON without NaN."""
    payload = _to_jsonable(obj)
    return json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_text(text: str) -> str:
    return sha256_bytes(text.encode("utf-8"))


def sha256_canonical(obj: Any) -> str:
    return sha256_text(canonical_json(obj))


def stable_id(namespace: str, *parts: str, length: int = 16) -> str:
    """Deterministic namespace-prefixed hash ID (never uses Python hash() or random UUID)."""
    if not namespace or any(not isinstance(p, str) for p in parts):
        raise ValueError("stable_id requires a non-empty namespace and string parts.")
    material = "\x1f".join([namespace, *parts])
    digest = sha256_text(material)[:length]
    return f"{namespace}_{digest}"


def codepoint_to_utf16_offsets(text: str, start_cp: int, end_cp: int) -> tuple[int, int]:
    """Convert half-open Unicode code-point offsets into JS UTF-16 code-unit offsets."""
    if start_cp < 0 or end_cp < start_cp or end_cp > len(text):
        raise ValueError(f"Code-point slice [{start_cp}:{end_cp}] out of bounds for length {len(text)}.")
    start_u16 = len(text[:start_cp].encode("utf-16-le")) // 2
    end_u16 = start_u16 + len(text[start_cp:end_cp].encode("utf-16-le")) // 2
    return start_u16, end_u16


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class EvidenceSpan(StrictModel):
    utterance_id: str = Field(min_length=1)
    start_char: int = Field(ge=0)
    end_char: int = Field(gt=0)
    quote: str = Field(min_length=1)
    role: SpanRole = "trigger"
    source_sha256: str = Field(min_length=64, max_length=64)

    @field_validator("start_char", "end_char", mode="before")
    @classmethod
    def _reject_bool_int(cls, v: Any) -> Any:
        if isinstance(v, bool):
            raise ValueError("Offset must be an integer, not bool.")
        return v

    @model_validator(mode="after")
    def _check_span_geometry(self) -> "EvidenceSpan":
        if self.end_char <= self.start_char:
            raise ValueError("EvidenceSpan end_char must be strictly greater than start_char.")
        if len(self.quote) != (self.end_char - self.start_char):
            raise ValueError(
                f"EvidenceSpan quote length ({len(self.quote)}) must equal "
                f"end_char - start_char ({self.end_char - self.start_char})."
            )
        return self

    def span_key(self) -> str:
        return f"{self.utterance_id}:{self.start_char}:{self.end_char}:{self.role}:{self.source_sha256[:12]}"


class UtteranceV2(StrictModel):
    id: str = Field(min_length=1)
    order: int = Field(ge=1)
    speaker_raw: str | None = None
    speaker_id: str | None = None
    timestamp_raw: str | None = None
    start_ms: int | None = Field(default=None, ge=0)
    end_ms: int | None = Field(default=None, ge=0)
    text: str = Field(min_length=1)
    raw_line: int = Field(ge=1)
    raw_start: int = Field(ge=0)
    raw_end: int = Field(gt=0)
    text_raw_start: int = Field(ge=0)
    text_raw_end: int = Field(gt=0)
    raw_byte_start: int = Field(ge=0)
    raw_byte_end: int = Field(gt=0)
    shadow_nfc: str = Field(min_length=1)

    @model_validator(mode="after")
    def _check_bounds(self) -> "UtteranceV2":
        if self.raw_end <= self.raw_start:
            raise ValueError("raw_end must be > raw_start.")
        if self.text_raw_end <= self.text_raw_start:
            raise ValueError("text_raw_end must be > text_raw_start.")
        if self.raw_byte_end <= self.raw_byte_start:
            raise ValueError("raw_byte_end must be > raw_byte_start.")
        if self.start_ms is not None and self.end_ms is not None and self.end_ms < self.start_ms:
            raise ValueError("end_ms must be >= start_ms.")
        return self


class TranscriptDocument(StrictModel):
    schema_version: Literal["2.0"] = SCHEMA_VERSION
    meeting_id: str = Field(min_length=1)
    source_kind: Literal["synthetic", "public_external", "consented_vi", "legacy_fixture"] = "synthetic"
    language: str = "vi"
    locale: str | None = "vi-VN"
    meeting_started_at: str | None = None
    timezone: str | None = None
    raw_text: str = Field(min_length=1)
    raw_sha256: str = Field(min_length=64, max_length=64)
    parser_version: str = PARSER_VERSION
    speaker_aliases: dict[str, str] = Field(default_factory=dict)
    agenda_hints: list[str] = Field(default_factory=list)
    utterances: list[UtteranceV2] = Field(min_length=1)

    @model_validator(mode="after")
    def _verify_integrity(self) -> "TranscriptDocument":
        expected_hash = sha256_text(self.raw_text)
        if self.raw_sha256 != expected_hash:
            raise ValueError("TranscriptDocument raw_sha256 does not match raw_text UTF-8 SHA256.")
        seen_ids: set[str] = set()
        seen_orders: set[int] = set()
        for idx, u in enumerate(self.utterances, start=1):
            if u.id in seen_ids:
                raise ValueError(f"Duplicate utterance id: {u.id}")
            if u.order in seen_orders:
                raise ValueError(f"Duplicate utterance order: {u.order}")
            if u.order != idx:
                raise ValueError(f"Utterance orders must be sequential 1..N, got {u.order} at index {idx}.")
            seen_ids.add(u.id)
            seen_orders.add(u.order)
            if u.text_raw_end > len(self.raw_text):
                raise ValueError(f"Utterance {u.id} text_raw_end exceeds raw_text length.")
            if u.raw_end > len(self.raw_text):
                raise ValueError(f"Utterance {u.id} raw_end exceeds raw_text length.")
            if self.raw_text[u.text_raw_start : u.text_raw_end] != u.text:
                raise ValueError(f"Utterance {u.id} text does not match raw_text slice verbatim.")
        return self

    def utterance_map(self) -> dict[str, UtteranceV2]:
        return {u.id: u for u in self.utterances}

    def validate_span(self, span: EvidenceSpan) -> list[str]:
        """Strictly verify an EvidenceSpan against the immutable source document."""
        errors: list[str] = []
        if span.source_sha256 != self.raw_sha256:
            errors.append(
                f"source_sha256 mismatch: span={span.source_sha256[:12]} != doc={self.raw_sha256[:12]}"
            )
        u = self.utterance_map().get(span.utterance_id)
        if u is None:
            errors.append(f"unknown utterance_id: {span.utterance_id}")
            return errors
        if span.end_char > len(u.text):
            errors.append(
                f"span [{span.start_char}:{span.end_char}] exceeds utterance {u.id} length {len(u.text)}"
            )
            return errors
        actual = u.text[span.start_char : span.end_char]
        if actual != span.quote:
            errors.append(
                f"exact quote mismatch on {u.id}[{span.start_char}:{span.end_char}]"
            )
        return errors


class UtteranceSegment(StrictModel):
    """Exact half-open code-point slice of a single utterance for token-aware chunking."""

    segment_id: str = Field(min_length=1)
    utterance_id: str = Field(min_length=1)
    utterance_order: int = Field(ge=1)
    segment_index: int = Field(ge=0)
    start_char: int = Field(ge=0)
    end_char: int = Field(gt=0)
    text: str = Field(min_length=1)
    speaker_raw: str | None = None
    speaker_id: str | None = None
    timestamp_raw: str | None = None
    forced_hard_split: bool = False

    @model_validator(mode="after")
    def _check_segment(self) -> "UtteranceSegment":
        if self.end_char <= self.start_char:
            raise ValueError("Segment end_char must be > start_char.")
        if len(self.text) != self.end_char - self.start_char:
            raise ValueError("Segment text length must match end_char - start_char.")
        return self


class ChunkWindow(StrictModel):
    chunk_id: str = Field(min_length=1)
    chunk_index: int = Field(ge=0)
    split_depth: int = Field(default=0, ge=0)
    parent_chunk_id: str | None = None
    left_context: list[UtteranceSegment] = Field(default_factory=list)
    core_segments: list[UtteranceSegment] = Field(min_length=1)
    right_context: list[UtteranceSegment] = Field(default_factory=list)
    estimated_core_tokens: int = Field(ge=1)
    estimated_context_tokens: int = Field(ge=0)
    estimated_total_request_tokens: int = Field(ge=1)
    token_estimator_mode: str = Field(min_length=1)
    token_count_is_exact: bool = False

    def core_utterance_ids(self) -> set[str]:
        return {seg.utterance_id for seg in self.core_segments}

    def all_segments(self) -> list[UtteranceSegment]:
        return [*self.left_context, *self.core_segments, *self.right_context]

    def owns_span(self, span: EvidenceSpan) -> bool:
        """True iff the trigger span's start_char falls inside this chunk's core range."""
        for seg in self.core_segments:
            if seg.utterance_id == span.utterance_id and seg.start_char <= span.start_char < seg.end_char:
                return True
        return False

    def contains_span_in_context(self, span: EvidenceSpan) -> bool:
        for seg in [*self.left_context, *self.right_context]:
            if seg.utterance_id == span.utterance_id and seg.start_char <= span.start_char < seg.end_char:
                return True
        return False


class FieldPatch(StrictModel):
    field: PatchField
    op: PatchOp
    value: str | None = None
    evidence: list[EvidenceSpan] = Field(default_factory=list)
    reason: str | None = None

    @model_validator(mode="after")
    def _validate_patch_semantics(self) -> "FieldPatch":
        if self.op == "set":
            if self.value is None or not self.value.strip():
                raise ValueError("Patch op='set' requires non-empty value.")
            if not self.evidence:
                raise ValueError("Patch op='set' requires at least one EvidenceSpan.")
        elif self.op == "clear":
            if self.value is not None:
                raise ValueError("Patch op='clear' requires value=None.")
            if not self.evidence:
                raise ValueError("Patch op='clear' requires explicit withdrawal EvidenceSpan.")
        elif self.op == "keep":
            if self.value is not None:
                raise ValueError("Patch op='keep' requires value=None.")
        elif self.op == "unknown":
            if self.value is not None:
                raise ValueError("Patch op='unknown' requires value=None.")
            if not self.reason or not self.reason.strip():
                raise ValueError("Patch op='unknown' requires a non-empty reason.")
        return self


class ExtractedEvent(StrictModel):
    schema_version: Literal["2.0"] = SCHEMA_VERSION
    event_local_id: str = Field(min_length=1)
    kind: Kind
    event_type: EventType
    topic_hint: str = Field(min_length=1)
    issue_key_hint: str | None = None
    speaker_id: str | None = None
    scope: EventScope = "current_meeting"
    speech_act: str = Field(min_length=1)
    polarity: Polarity = "affirmed"
    modality: Modality = "asserted"
    trigger: EvidenceSpan
    support_spans: list[EvidenceSpan] = Field(default_factory=list)
    candidate_references: list[str] = Field(default_factory=list)
    patches: list[FieldPatch] = Field(default_factory=list)
    content: str | None = None
    within_turn_ordinal: int = Field(default=0, ge=0)
    warnings: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _validate_event_rules(self) -> "ExtractedEvent":
        if self.event_type not in ALLOWED_EVENT_TYPES[self.kind]:
            raise ValueError(f"event_type '{self.event_type}' is incompatible with kind '{self.kind}'.")
        if self.trigger.role != "trigger":
            raise ValueError("ExtractedEvent.trigger must have role='trigger'.")
        seen_fields: set[str] = set()
        for patch in self.patches:
            if patch.field in seen_fields:
                raise ValueError(f"Duplicate patch for field '{patch.field}' in single ExtractedEvent.")
            seen_fields.add(patch.field)
            if self.event_type == "deadline_change" and patch.field != "due":
                raise ValueError(
                    f"deadline_change may only patch 'due', got patch for '{patch.field}'."
                )
        return self


class QuarantinedItem(StrictModel):
    quarantine_id: str = Field(min_length=1)
    stage: str = Field(min_length=1)
    scope_id: str = Field(min_length=1)
    reason_code: str = Field(min_length=1)
    detail: str = Field(min_length=1)
    raw_hash: str = Field(min_length=64, max_length=64)
    event_index: int | None = None
    non_owner_overlap: bool = False


class LinkCandidate(StrictModel):
    source_event_id: str = Field(min_length=1)
    target_entity_id: str | None = None
    score: float = Field(ge=0.0, le=1.0)
    features: dict[str, float] = Field(default_factory=dict)
    candidate_rank: int = Field(ge=1)
    hard_blockers: list[str] = Field(default_factory=list)
    evidence_spans: list[EvidenceSpan] = Field(default_factory=list)
    status: Literal["linked", "new", "ambiguous", "rejected"]
    reason: str = Field(min_length=1)
    algorithm_version: str = "deterministic_coref_v2.0"

    @field_validator("score")
    @classmethod
    def _finite_score(cls, v: float) -> float:
        if not math.isfinite(v):
            raise ValueError("LinkCandidate score must be finite.")
        return v


class ResolvedEvent(StrictModel):
    global_event_id: str = Field(min_length=1)
    source_chunk_ids: list[str] = Field(min_length=1)
    local_event_ids: list[str] = Field(min_length=1)
    linked_entity_id: str | None = None
    link_status: Literal["linked", "new", "ambiguous", "orphan_unresolved"] = "new"
    trigger_order: int = Field(ge=1)
    within_turn_ordinal: int = Field(default=0, ge=0)
    kind: Kind
    event_type: EventType
    topic_hint: str = Field(min_length=1)
    issue_key_hint: str | None = None
    speaker_id: str | None = None
    scope: EventScope = "current_meeting"
    speech_act: str = Field(min_length=1)
    polarity: Polarity = "affirmed"
    modality: Modality = "asserted"
    trigger: EvidenceSpan
    support_spans: list[EvidenceSpan] = Field(default_factory=list)
    candidate_references: list[str] = Field(default_factory=list)
    patches: list[FieldPatch] = Field(default_factory=list)
    content: str | None = None
    raw_response_hashes: list[str] = Field(default_factory=list)
    extraction_status: Literal["validated", "repaired", "superseded"] = "validated"
    superseded_by_event_id: str | None = None
    superseded_reason: str | None = None
    conflict_candidate_hashes: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)


class TemporalValue(StrictModel):
    raw: str | None = None
    span: EvidenceSpan | None = None
    anchor: str | None = None
    timezone: str | None = None
    precision: TemporalPrecision = "unknown"
    normalized_start: str | None = None
    normalized_end: str | None = None
    relation: TemporalRelation = "unknown"
    resolution_status: TemporalResolutionStatus = "not_applicable"
    alternatives: list[str] = Field(default_factory=list)
    reason: str | None = None


class FieldHistoryEntry(StrictModel):
    event_id: str = Field(min_length=1)
    trigger_order: int = Field(ge=1)
    op: PatchOp
    value: str | None = None
    temporal: TemporalValue | None = None
    evidence: list[EvidenceSpan] = Field(default_factory=list)
    note: str | None = None


class FieldEvidenceBundle(StrictModel):
    current_support: list[EvidenceSpan] = Field(default_factory=list)
    counter: list[EvidenceSpan] = Field(default_factory=list)
    history: list[EvidenceSpan] = Field(default_factory=list)
    verification_status: Literal[
        "unverified", "structurally_valid", "rule_supported", "contradicted", "insufficient", "ambiguous"
    ] = "unverified"


class TimelineStep(StrictModel):
    event_id: str = Field(min_length=1)
    trigger_order: int = Field(ge=1)
    event_type: EventType
    state_before: SemanticState
    state_after: SemanticState
    execution_before: ExecutionState
    execution_after: ExecutionState
    applied: bool = True
    rejected_reason: str | None = None
    changed_fields: list[str] = Field(default_factory=list)
    trigger_span: EvidenceSpan


class EntityRelation(StrictModel):
    source_entity_id: str = Field(min_length=1)
    target_entity_id: str = Field(min_length=1)
    relation_type: Literal["fulfills", "depends_on", "related_to"]
    evidence_spans: list[EvidenceSpan] = Field(default_factory=list)
    reason: str = Field(min_length=1)


class RecordV2(StrictModel):
    schema_version: Literal["2.0"] = SCHEMA_VERSION
    record_id: str = Field(min_length=1)
    entity_id: str = Field(min_length=1)
    kind: Kind
    topic: str = Field(min_length=1)
    content: str | None = None
    content_history: list[FieldHistoryEntry] = Field(default_factory=list)
    semantic_state: SemanticState
    execution_state: ExecutionState = "not_applicable"
    condition_status: Literal["unknown", "reported_met", "reported_unmet", "not_applicable"] = "not_applicable"
    authority_state: AuthorityState = "unknown"
    owner_current: str | None = None
    owner_history: list[FieldHistoryEntry] = Field(default_factory=list)
    supporter_current: str | None = None
    supporter_history: list[FieldHistoryEntry] = Field(default_factory=list)
    due_current: TemporalValue | None = None
    due_history: list[FieldHistoryEntry] = Field(default_factory=list)
    condition_current: str | None = None
    condition_history: list[FieldHistoryEntry] = Field(default_factory=list)
    block_reason_current: str | None = None
    scope: EventScope = "current_meeting"
    field_evidence: dict[str, FieldEvidenceBundle] = Field(default_factory=dict)
    timeline: list[TimelineStep] = Field(default_factory=list)
    linked_event_ids: list[str] = Field(default_factory=list)
    relations: list[EntityRelation] = Field(default_factory=list)
    resolution_status: Literal["resolved", "ambiguous", "incomplete"] = "resolved"
    review_finding_ids: list[str] = Field(default_factory=list)
    publication_status: PublicationStatus = "draft"
    ready_for_export: bool = False
    draft_export_allowed: bool = True
    warnings: list[str] = Field(default_factory=list)
    unresolved_references: list[str] = Field(default_factory=list)


class CoverageCandidate(StrictModel):
    candidate_id: str = Field(min_length=1)
    chunk_id: str = Field(min_length=1)
    trigger_span: EvidenceSpan
    kind_hint: Kind | None = None
    act_hint: str | None = None
    entities_hint: list[str] = Field(default_factory=list)
    polarity: Polarity = "affirmed"
    scope: EventScope = "current_meeting"
    priority: Literal["high", "medium", "low"] = "medium"
    source_method: Literal["lexical_rule", "semantic_classifier", "hybrid"] = "lexical_rule"
    status: Literal[
        "covered", "uncovered", "needs_review", "legitimate_no_record", "deferred"
    ] = "uncovered"
    matched_event_ids: list[str] = Field(default_factory=list)
    reason: str | None = None


class GapPacket(StrictModel):
    packet_id: str = Field(min_length=1)
    candidate_id: str = Field(min_length=1)
    trigger_span: EvidenceSpan
    neighbor_utterance_ids: list[str] = Field(default_factory=list)
    candidate_entity_ids: list[str] = Field(default_factory=list)
    priority: Literal["high", "medium", "low"] = "medium"
    status: Literal["queued", "attempted", "recovered", "unresolved", "deferred_budget"] = "queued"


class CoverageManifest(StrictModel):
    coverage_mode: CoverageMode = "not_run"
    coverage_complete: bool = False
    total_core_chunks: int = Field(ge=0)
    scanned_core_chunks: int = Field(ge=0)
    unscanned_chunk_ids: list[str] = Field(default_factory=list)
    total_utterances: int = Field(ge=0)
    scanned_utterances: int = Field(ge=0)
    candidates: list[CoverageCandidate] = Field(default_factory=list)
    gap_packets: list[GapPacket] = Field(default_factory=list)
    deferred_candidate_ids: list[str] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)


class FindingV2(StrictModel):
    finding_id: str = Field(min_length=1)
    category: FindingCategory
    target_record_id: str | None = None
    target_kind: Kind | None = None
    field: str | None = None
    target_event_id: str | None = None
    evidence_spans: list[EvidenceSpan] = Field(min_length=1)
    counter_spans: list[EvidenceSpan] = Field(default_factory=list)
    proposed_status: PublicationStatus = "review_required"
    severity: Literal["high", "medium", "low"] = "high"
    verification_mode: VerificationMode = "rule_v1"
    reason: str = Field(min_length=1)
    source_stage: str = Field(min_length=1)
    disposition: Literal["accepted", "rejected", "needs_human"] = "needs_human"
    parent_hash: str = Field(min_length=64, max_length=64)


class RepairProposal(StrictModel):
    patch_id: str = Field(min_length=1)
    parent_artifact_hash: str = Field(min_length=64, max_length=64)
    operation: Literal["add_event", "replace_event", "relink_event", "mark_ambiguous"]
    target_event_id: str | None = None
    proposed_event: ExtractedEvent | None = None
    target_entity_id: str | None = None
    evidence: list[EvidenceSpan] = Field(min_length=1)
    reason: str = Field(min_length=1)
    preconditions: list[str] = Field(default_factory=list)
    validation_status: Literal["pending", "applied", "rejected", "held_human", "rolled_back"] = "pending"
    validation_detail: str | None = None


class StageReceipt(StrictModel):
    stage: str = Field(min_length=1)
    scope_id: str = Field(min_length=1)
    attempt: int = Field(ge=1)
    status: StageStatus
    started_at: str = Field(min_length=1)
    wall_ms: float = Field(ge=0.0)
    model_ms: float | None = Field(default=None, ge=0.0)
    token_usage: dict[str, int] | None = None
    input_hash: str = Field(min_length=64, max_length=64)
    output_hash: str | None = None
    error_code: str | None = None
    redacted_detail: str | None = None


class ResultV2(StrictModel):
    schema_version: Literal["2.0"] = SCHEMA_VERSION
    run_id: str = Field(min_length=1)
    config_hash: str = Field(min_length=64, max_length=64)
    code_version: str = "v2.0"
    engine: EngineMode
    model_id: str | None = None
    document: TranscriptDocument
    run_status: RunStatus
    coverage_incomplete: bool = True
    verification_incomplete: bool = True
    chunks: list[ChunkWindow] = Field(default_factory=list)
    stage_receipts: list[StageReceipt] = Field(default_factory=list)
    quarantined: list[QuarantinedItem] = Field(default_factory=list)
    events: list[ResolvedEvent] = Field(default_factory=list)
    unresolved_events: list[ResolvedEvent] = Field(default_factory=list)
    link_candidates: list[LinkCandidate] = Field(default_factory=list)
    records: list[RecordV2] = Field(default_factory=list)
    coverage: CoverageManifest | None = None
    findings: list[FindingV2] = Field(default_factory=list)
    invalid_findings: list[QuarantinedItem] = Field(default_factory=list)
    repair_log: list[RepairProposal] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    errors: list[str] = Field(default_factory=list)
    counts: dict[str, int] = Field(default_factory=dict)
    timing_ms: dict[str, float] = Field(default_factory=dict)
    token_usage: dict[str, int] = Field(default_factory=dict)
    review_revision: int = Field(default=0, ge=0)
