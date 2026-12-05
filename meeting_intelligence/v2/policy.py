"""Publication and safe export policy layer.

Strictly separates semantic_state (from temporal reducer) from publication_status
and ready_for_export. Never mutates semantic fields and never authorizes automatic
external actions (email/calendar/task creation).
"""
from __future__ import annotations

from typing import Sequence

from .contracts import (
    CoverageManifest,
    FindingV2,
    RecordV2,
    ResolvedEvent,
)

_NONFINAL_OR_REVIEW_STATES = {
    "proposed",
    "conditional",
    "reopened",
    "withdrawn",
    "open",
    "paused",
    "unverified",
    "reported_resolved",
}

_NON_EXPORTABLE_ACTIVE_STATES = {
    "cancelled",
    "reopened",
    "withdrawn",
    "paused",
    "unverified",
}


def apply_publication_policy(
    records: Sequence[RecordV2],
    findings: Sequence[FindingV2],
    coverage: CoverageManifest | None,
    *,
    extraction_complete: bool,
    verification_complete: bool,
    unresolved_events: Sequence[ResolvedEvent] = (),
) -> list[RecordV2]:
    """Compute publication_status and ready_for_export without mutating semantic_state."""
    findings_by_rec: dict[str, list[FindingV2]] = {}
    global_high_findings: list[FindingV2] = []
    for f in findings:
        if f.disposition == "rejected":
            continue
        if f.target_record_id is not None:
            findings_by_rec.setdefault(f.target_record_id, []).append(f)
        elif f.severity == "high":
            global_high_findings.append(f)

    cov_incomplete = coverage is None or not coverage.coverage_complete
    has_unresolved = len(unresolved_events) > 0

    output: list[RecordV2] = []
    for orig in records:
        rec = orig.model_copy(deep=True)
        rec_findings = findings_by_rec.get(rec.record_id, [])
        rec.review_finding_ids = [f.finding_id for f in rec_findings]

        needs_review = False
        reasons: list[str] = []

        if rec_findings:
            needs_review = True
            reasons.append(f"{len(rec_findings)} open verification/audit finding(s)")
        if rec.resolution_status != "resolved":
            needs_review = True
            reasons.append(f"resolution_status={rec.resolution_status}")
        if rec.scope != "current_meeting":
            needs_review = True
            reasons.append(f"non_current_scope={rec.scope}")
        if rec.semantic_state in _NONFINAL_OR_REVIEW_STATES:
            needs_review = True
            reasons.append(f"semantic_state={rec.semantic_state}")
        if rec.kind == "action" and rec.semantic_state == "assigned":
            if not rec.owner_current:
                needs_review = True
                reasons.append("assigned_action_missing_owner")
            if rec.due_current and rec.due_current.resolution_status in {
                "unresolved_anchor",
                "ambiguous",
                "invalid_date",
            }:
                needs_review = True
                reasons.append(f"due_status={rec.due_current.resolution_status}")
        if (not verification_complete or not extraction_complete) and rec.kind in {"decision", "action"}:
            needs_review = True
            reasons.append("incomplete_pipeline_or_verification")

        # Check all non-null fields passed structural/rule support
        all_fields_supported = True
        for fname, val in (
            ("content", rec.content),
            ("owner", rec.owner_current),
            ("due", rec.due_current.raw if rec.due_current else None),
            ("condition", rec.condition_current),
        ):
            if val is None:
                continue
            b = rec.field_evidence.get(fname)
            if b is None or b.verification_status not in {"structurally_valid", "rule_supported"}:
                all_fields_supported = False
                needs_review = True
                reasons.append(f"field_{fname}_not_supported")

        if needs_review:
            rec.publication_status = "review_required"
            rec.ready_for_export = False
        elif extraction_complete and verification_complete and all_fields_supported:
            rec.publication_status = "machine_supported"
            # Actionable export requires complete coverage, zero unresolved links, zero global high risk,
            # and an active exportable semantic state.
            rec.ready_for_export = (
                not cov_incomplete
                and not has_unresolved
                and len(global_high_findings) == 0
                and rec.semantic_state not in _NON_EXPORTABLE_ACTIVE_STATES
            )
        else:
            rec.publication_status = "draft"
            rec.ready_for_export = False

        # Draft export with visible warning is always allowed; automatic external actions are never allowed.
        rec.draft_export_allowed = True
        if reasons:
            note = "Review hold: " + "; ".join(reasons)
            if note not in rec.warnings:
                rec.warnings.append(note)
        output.append(rec)

    return output
