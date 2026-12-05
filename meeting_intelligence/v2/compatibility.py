"""V1 compatibility adapter for Meeting-Intelligence V2 results.

Projects ResultV2 to legacy AnalysisResult without mutating V2 provenance,
never overwriting semantic_state, and never presenting historical cancelled
owners as active assignees.
"""
from __future__ import annotations

from ..models import AnalysisResult, Event, ResultRecord, Utterance
from .contracts import RecordV2, ResultV2


def record_v2_to_v1(record: RecordV2) -> ResultRecord:
    """Project a RecordV2 into a legacy ResultRecord preserving provenance notes."""
    evidence_ids: list[str] = []
    counter_ids: list[str] = []
    field_ev: dict[str, list[str]] = {}

    for fname, bundle in record.field_evidence.items():
        supp_ids = list(dict.fromkeys(sp.utterance_id for sp in bundle.current_support))
        cnt_ids = list(dict.fromkeys(sp.utterance_id for sp in bundle.counter))
        mapped_name = "meeting_status" if fname == "semantic_state" else ("due_raw" if fname == "due" else fname)
        if supp_ids:
            field_ev[mapped_name] = supp_ids
        for sid in supp_ids:
            if sid not in evidence_ids:
                evidence_ids.append(sid)
        for sid in cnt_ids:
            if sid not in counter_ids:
                counter_ids.append(sid)
                if sid not in evidence_ids:
                    evidence_ids.append(sid)

    for step in record.timeline:
        sid = step.trigger_span.utterance_id
        if sid not in evidence_ids:
            evidence_ids.append(sid)

    # Map execution_state safely into legacy ExecutionStatus literal
    exec_map = {
        "unknown": "unknown",
        "pending_condition": "pending_condition",
        "blocked": "blocked",
        "reported_met": "unknown",
        "not_applicable": "not_applicable",
    }
    review_map = {
        "draft": "unreviewed",
        "review_required": "needs_review",
        "machine_supported": "unreviewed",
        "human_accepted": "reviewed",
        "human_rejected": "reviewed",
    }

    warnings = list(record.warnings)
    # Never present historical owner of a cancelled task as currently assigned!
    if record.semantic_state == "cancelled" and record.owner_current is None and record.owner_history:
        hist_owners = [h.value for h in record.owner_history if h.value]
        if hist_owners:
            warnings.append(
                f"V2 compatibility: người phụ trách lịch sử ({hist_owners[-1]}) chỉ lưu trong history, không còn hiệu lực sau hủy."
            )

    due_raw = record.due_current.raw if record.due_current else None
    due_iso = (
        record.due_current.normalized_start
        if (record.due_current and record.due_current.resolution_status == "resolved")
        else None
    )

    legacy_history: list[Event] = []
    for step in record.timeline:
        if step.event_type in {"condition_reported_met", "condition_reported_unmet"}:
            continue
        legacy_history.append(
            Event(
                issue_key=record.entity_id,
                topic=record.topic,
                kind=record.kind,
                event_type=step.event_type,  # type: ignore[arg-type]
                source_ids=[step.trigger_span.utterance_id],
                value=record.content if step.applied else None,
            )
        )

    return ResultRecord(
        issue_key=record.entity_id,
        topic=record.topic,
        kind=record.kind,
        content=record.content,
        meeting_status=record.semantic_state,
        execution_status=exec_map.get(record.execution_state, "unknown"),  # type: ignore[arg-type]
        authority_status=record.authority_state,
        owner=record.owner_current,
        supporter=record.supporter_current,
        due_raw=due_raw,
        due_iso=due_iso,
        condition=record.condition_current or record.block_reason_current,
        evidence_ids=evidence_ids,
        counter_evidence_ids=counter_ids,
        field_evidence_ids=field_ev,
        review_status=review_map.get(record.publication_status, "needs_review"),  # type: ignore[arg-type]
        warnings=list(dict.fromkeys(warnings)),
        history=legacy_history,
    )


def result_v2_to_v1(result: ResultV2) -> AnalysisResult:
    """Adapt a ResultV2 into a legacy AnalysisResult for backward-compatible UI/tools."""
    engine_map = {
        "offline_rules": "offline_rules",
        "mock": "mock_for_tests",
        "replay": "mock_for_tests",
        "llm_api": "llm_api",
        "local_model": "llm_api",
    }
    utts = [
        Utterance(
            id=u.id,
            order=u.order,
            text=u.text,
            speaker=u.speaker_raw,
            timestamp=u.timestamp_raw,
        )
        for u in result.document.utterances
    ]
    recs = [record_v2_to_v1(r) for r in result.records]
    warnings = list(result.warnings)
    if result.run_status != "complete":
        warnings.append(f"V2 run_status={result.run_status}; kết quả có thể chưa đầy đủ.")
    if result.coverage_incomplete:
        warnings.append("V2 coverage_incomplete=true; một số phần transcript chưa được quét phủ.")
    return AnalysisResult(
        engine=engine_map.get(result.engine, "offline_rules"),  # type: ignore[arg-type]
        utterances=utts,
        records=recs,
        warnings=list(dict.fromkeys(warnings)),
        audit_findings=[f.model_dump(mode="json") for f in result.findings],
    )
