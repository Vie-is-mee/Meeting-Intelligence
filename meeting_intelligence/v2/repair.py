"""Bounded, dry-run validated event-ledger repair protocol (Spec Section 8.4).

No LLM or automated repair may directly patch final RecordV2 fields. Repairs
propose typed event-ledger operations, replay linking + deterministic reducer
on an isolated copy, verify structural/rule evidence and zero regressions, and
roll back automatically if new errors are introduced.
"""
from __future__ import annotations

from typing import Sequence

from .contracts import (
    RecordV2,
    RepairProposal,
    ResolvedEvent,
    TranscriptDocument,
    sha256_canonical,
)
from .evidence import verify_records_v2
from .extraction import ExtractedEventEnvelope
from .linking import link_events
from .reducer import reduce_linked_events

MAX_REPAIR_ROUNDS = 1
MAX_REPAIR_ATTEMPTS = 2


class RepairOutcome:
    def __init__(
        self,
        envelopes: list[ExtractedEventEnvelope],
        linked_events: list[ResolvedEvent],
        unresolved_events: list[ResolvedEvent],
        records: list[RecordV2],
        repair_log: list[RepairProposal],
        before_hash: str,
        after_hash: str,
    ) -> None:
        self.envelopes = envelopes
        self.linked_events = linked_events
        self.unresolved_events = unresolved_events
        self.records = records
        self.repair_log = repair_log
        self.before_hash = before_hash
        self.after_hash = after_hash


def apply_bounded_repairs(
    doc: TranscriptDocument,
    base_envelopes: Sequence[ExtractedEventEnvelope],
    proposals: Sequence[RepairProposal],
    *,
    max_attempts: int = MAX_REPAIR_ATTEMPTS,
) -> RepairOutcome:
    """Validate and apply bounded event-ledger repair proposals via dry-run replay."""
    cap = min(max_attempts, MAX_REPAIR_ATTEMPTS)
    current_envelopes = [e.model_copy(deep=True) for e in base_envelopes]
    base_link = link_events(doc, current_envelopes)
    base_records = reduce_linked_events(doc, base_link.linked_events, relations=base_link.relations)
    base_verified, base_findings = verify_records_v2(doc, base_records)
    before_hash = sha256_canonical(base_verified)

    log: list[RepairProposal] = []
    attempts_done = 0

    for raw_prop in proposals:
        prop = raw_prop.model_copy(deep=True)
        if attempts_done >= cap:
            prop.validation_status = "rejected"
            prop.validation_detail = f"Repair attempt cap reached (max_attempts={cap})."
            log.append(prop)
            continue
        attempts_done += 1

        # 1. Verify parent_artifact_hash matches current ledger state (or original state)
        cur_hash = sha256_canonical(base_verified)
        if prop.parent_artifact_hash not in {before_hash, cur_hash}:
            prop.validation_status = "rejected"
            prop.validation_detail = "parent_artifact_hash mismatch; stale repair proposal rejected."
            log.append(prop)
            continue

        # 2. Strictly validate EVERY evidence span in proposal against immutable document
        span_errors: list[str] = []
        for sp in prop.evidence:
            span_errors.extend(doc.validate_span(sp))
        if prop.proposed_event is not None:
            span_errors.extend(doc.validate_span(prop.proposed_event.trigger))
            for sp in prop.proposed_event.support_spans:
                span_errors.extend(doc.validate_span(sp))
            for p in prop.proposed_event.patches:
                for sp in p.evidence:
                    span_errors.extend(doc.validate_span(sp))
        if span_errors:
            prop.validation_status = "rejected"
            prop.validation_detail = "Ungrounded repair evidence: " + "; ".join(span_errors[:3])
            log.append(prop)
            continue

        # 3. High-risk operation without concrete proposed event -> hold for human
        if prop.operation in {"add_event", "replace_event"} and prop.proposed_event is None:
            prop.validation_status = "held_human"
            prop.validation_detail = f"Operation '{prop.operation}' requires a typed proposed_event."
            log.append(prop)
            continue

        if prop.operation == "mark_ambiguous":
            prop.validation_status = "held_human"
            prop.validation_detail = "Marked ambiguous for human adjudication; semantic state untouched."
            log.append(prop)
            continue

        # 4. Dry-run in isolated copy
        trial_envelopes = [e.model_copy(deep=True) for e in current_envelopes]
        if prop.operation == "add_event":
            assert prop.proposed_event is not None
            # Reject high-risk active state change if scope != current_meeting
            if prop.proposed_event.scope != "current_meeting":
                prop.validation_status = "held_human"
                prop.validation_detail = "Non-current scope repair event held for human review."
                log.append(prop)
                continue
            trial_envelopes.append(
                ExtractedEventEnvelope(
                    chunk_id="repair_v2",
                    raw_response_hash=sha256_canonical(prop),
                    event=prop.proposed_event,
                )
            )
        elif prop.operation == "replace_event":
            assert prop.proposed_event is not None
            if not prop.target_event_id:
                prop.validation_status = "rejected"
                prop.validation_detail = "replace_event requires target_event_id."
                log.append(prop)
                continue
            # Match target by global_event_id or event_local_id
            base_gids = {e.global_event_id: e for e in base_link.linked_events}
            target_ev = base_gids.get(prop.target_event_id)
            if target_ev is None:
                prop.validation_status = "rejected"
                prop.validation_detail = f"target_event_id '{prop.target_event_id}' not found."
                log.append(prop)
                continue
            local_targets = set(target_ev.local_event_ids)
            trial_envelopes = [e for e in trial_envelopes if e.event.event_local_id not in local_targets]
            trial_envelopes.append(
                ExtractedEventEnvelope(
                    chunk_id="repair_v2",
                    raw_response_hash=sha256_canonical(prop),
                    event=prop.proposed_event,
                )
            )
        elif prop.operation == "relink_event":
            prop.validation_status = "held_human"
            prop.validation_detail = "Entity relink requires human adjudication in P0."
            log.append(prop)
            continue

        # Replay linking + reducer + V0/V1 verification on isolated trial
        trial_link = link_events(doc, trial_envelopes)
        trial_records = reduce_linked_events(doc, trial_link.linked_events, relations=trial_link.relations)
        trial_verified, trial_findings = verify_records_v2(doc, trial_records)

        # Rollback guard 1: Did any unrelated valid entity disappear?
        old_entity_keys = {(r.kind, r.topic) for r in base_verified}
        new_entity_keys = {(r.kind, r.topic) for r in trial_verified}
        if prop.operation == "add_event" and not old_entity_keys.issubset(new_entity_keys):
            prop.validation_status = "rolled_back"
            prop.validation_detail = "Dry-run caused disappearance of existing entity; rolled back."
            log.append(prop)
            continue

        # Rollback guard 2: Did repair introduce NEW high-severity V0/V1 errors?
        old_high = sum(1 for f in base_findings if f.severity == "high")
        new_high = sum(1 for f in trial_findings if f.severity == "high")
        if new_high > old_high:
            prop.validation_status = "rolled_back"
            prop.validation_detail = (
                f"Dry-run introduced new high-severity verification errors ({old_high} -> {new_high}); rolled back."
            )
            log.append(prop)
            continue

        # Commit validated repair
        current_envelopes = trial_envelopes
        base_link = trial_link
        base_verified = trial_verified
        base_findings = trial_findings
        prop.validation_status = "applied"
        prop.validation_detail = "Dry-run passed V0/V1 verification without regressions."
        log.append(prop)

    after_hash = sha256_canonical(base_verified)
    return RepairOutcome(
        envelopes=current_envelopes,
        linked_events=base_link.linked_events,
        unresolved_events=base_link.unresolved_events,
        records=base_verified,
        repair_log=log,
        before_hash=before_hash,
        after_hash=after_hash,
    )
