"""Pure deterministic temporal state machine & field provenance reducer.

Rules enforced:
- Sole writer of RecordV2 semantic_state, *_current, *_history, and timeline.
- Never mutates semantic_state based on audit/review status.
- Separates current vs historical owner/due/condition cleanly.
- Cancellation is NEVER reactivated by deadline_change.
- Non-current scopes (historical/hypothetical/quoted/meta) and tentative
  question/offer modalities never assert active commitments.
- Null never clears a field; only explicit FieldPatch(op='clear') clears.
- authority_state is ALWAYS 'unknown' (model cannot grant org approval).
"""
from __future__ import annotations

from collections import defaultdict
from typing import Sequence

from .contracts import (
    EntityRelation,
    EvidenceSpan,
    ExecutionState,
    FieldEvidenceBundle,
    FieldHistoryEntry,
    FieldPatch,
    Kind,
    RecordV2,
    ResolvedEvent,
    SemanticState,
    TimelineStep,
    TranscriptDocument,
    stable_id,
)
from .temporal import cleared_temporal_value, normalize_temporal_value


def _append_unique_spans(target: list[EvidenceSpan], spans: Sequence[EvidenceSpan]) -> None:
    seen = {s.span_key() for s in target}
    for sp in spans:
        k = sp.span_key()
        if k not in seen:
            target.append(sp)
            seen.add(k)


def _get_bundle(field_evidence: dict[str, FieldEvidenceBundle], field_name: str) -> FieldEvidenceBundle:
    if field_name not in field_evidence:
        field_evidence[field_name] = FieldEvidenceBundle()
    return field_evidence[field_name]


def _set_current_evidence(
    field_evidence: dict[str, FieldEvidenceBundle],
    field_name: str,
    new_spans: Sequence[EvidenceSpan],
) -> None:
    bundle = _get_bundle(field_evidence, field_name)
    if bundle.current_support:
        _append_unique_spans(bundle.history, bundle.current_support)
    bundle.current_support = []
    _append_unique_spans(bundle.current_support, new_spans)
    _append_unique_spans(bundle.history, new_spans)


def _add_counter_evidence(
    field_evidence: dict[str, FieldEvidenceBundle],
    field_name: str,
    spans: Sequence[EvidenceSpan],
) -> None:
    bundle = _get_bundle(field_evidence, field_name)
    _append_unique_spans(bundle.counter, spans)


def _patch_map(event: ResolvedEvent) -> dict[str, FieldPatch]:
    return {p.field: p for p in event.patches}


def _patch_spans(event: ResolvedEvent, patch: FieldPatch | None) -> list[EvidenceSpan]:
    if patch is not None and patch.evidence:
        return list(patch.evidence)
    return [event.trigger, *event.support_spans]


def _initial_state_for_kind(kind: Kind) -> tuple[SemanticState, ExecutionState]:
    if kind == "decision":
        return "unverified", "unknown"
    if kind == "action":
        return "unverified", "unknown"
    if kind == "issue":
        return "open", "not_applicable"
    if kind == "request":
        return "recorded", "not_applicable"
    if kind == "feedback":
        return "recorded", "not_applicable"
    return "unverified", "not_applicable"


def reduce_entity(
    entity_id: str,
    kind: Kind,
    events: Sequence[ResolvedEvent],
    doc: TranscriptDocument,
    *,
    relations: Sequence[EntityRelation] = (),
) -> RecordV2:
    """Deterministically reduce sorted linked events for one entity into RecordV2."""
    if not events:
        raise ValueError(f"Cannot reduce empty event stream for entity {entity_id}.")

    ordered = sorted(
        events,
        key=lambda e: (
            e.trigger_order,
            e.trigger.start_char,
            e.within_turn_ordinal,
            e.global_event_id,
        ),
    )

    state, exec_state = _initial_state_for_kind(kind)
    condition_status: str = "not_applicable"
    topic = ordered[0].topic_hint
    content: str | None = None
    content_history: list[FieldHistoryEntry] = []
    owner_current: str | None = None
    owner_history: list[FieldHistoryEntry] = []
    supporter_current: str | None = None
    supporter_history: list[FieldHistoryEntry] = []
    due_current = None
    due_history: list[FieldHistoryEntry] = []
    condition_current: str | None = None
    condition_history: list[FieldHistoryEntry] = []
    block_reason_current: str | None = None
    record_scope = ordered[0].scope
    field_evidence: dict[str, FieldEvidenceBundle] = {}
    timeline: list[TimelineStep] = []
    warnings: list[str] = []
    resolution_status: str = "resolved"

    for ev in ordered:
        state_before = state
        exec_before = exec_state
        changed: list[str] = []
        pmap = _patch_map(ev)
        ev_spans = [ev.trigger, *ev.support_spans]

        # Guard 1: Non-current scopes (historical/hypothetical/quoted/meta) cannot mutate active state.
        if ev.scope in {"historical", "hypothetical", "quoted", "meta"}:
            # Record scope/content context if this is the ONLY event (e.g. preserved historical fact),
            # never upgrading to active agreed/assigned state.
            if not timeline:
                record_scope = ev.scope
                if ev.content:
                    content = ev.content
                    _set_current_evidence(field_evidence, "content", ev_spans)
                if kind in {"decision", "action"}:
                    state = "unverified"
                    exec_state = "not_applicable"
            warnings.append(
                f"Event {ev.global_event_id} has non-current scope '{ev.scope}'; active state unchanged."
            )
            timeline.append(
                TimelineStep(
                    event_id=ev.global_event_id,
                    trigger_order=ev.trigger_order,
                    event_type=ev.event_type,
                    state_before=state_before,
                    state_after=state,
                    execution_before=exec_before,
                    execution_after=exec_state,
                    applied=False,
                    rejected_reason=f"non_current_scope:{ev.scope}",
                    changed_fields=[],
                    trigger_span=ev.trigger,
                )
            )
            continue

        # Guard 2: Question / hypothetical / negated polarity cannot assert active commitment!
        if (
            ev.event_type in {"agreement", "conditional_agreement", "assignment", "reassignment"}
            and (ev.modality == "question" or ev.polarity == "negated")
        ):
            warnings.append(
                f"Event {ev.global_event_id} ({ev.event_type}) has modality={ev.modality}/polarity={ev.polarity}; "
                "cannot establish active commitment."
            )
            _add_counter_evidence(field_evidence, "semantic_state", ev_spans)
            resolution_status = "ambiguous"
            timeline.append(
                TimelineStep(
                    event_id=ev.global_event_id,
                    trigger_order=ev.trigger_order,
                    event_type=ev.event_type,
                    state_before=state_before,
                    state_after=state,
                    execution_before=exec_before,
                    execution_after=exec_state,
                    applied=False,
                    rejected_reason=f"non_assertive_commitment:{ev.modality}:{ev.polarity}",
                    changed_fields=[],
                    trigger_span=ev.trigger,
                )
            )
            continue

        # Update record scope to current_meeting on valid current event
        record_scope = ev.scope

        # Helper to apply content update cleanly
        def _apply_content_if_present() -> None:
            nonlocal content
            p_content = pmap.get("content")
            new_val = p_content.value if (p_content and p_content.op == "set") else ev.content
            if new_val and new_val.strip():
                content = new_val.strip()
                c_spans = _patch_spans(ev, p_content)
                _set_current_evidence(field_evidence, "content", c_spans)
                content_history.append(
                    FieldHistoryEntry(
                        event_id=ev.global_event_id,
                        trigger_order=ev.trigger_order,
                        op="set",
                        value=content,
                        evidence=c_spans,
                    )
                )
                changed.append("content")

        typ = ev.event_type

        if kind == "decision":
            if typ in {"proposal", "counterproposal"}:
                if state in {"agreed", "conditional"}:
                    # Competing proposal after agreement: conflict/review, preserve old agreed choice!
                    resolution_status = "ambiguous"
                    _add_counter_evidence(field_evidence, "semantic_state", ev_spans)
                    warnings.append(
                        "Competing proposal after confirmed agreement; preserved last confirmed choice for review."
                    )
                    if ev.content:
                        content_history.append(
                            FieldHistoryEntry(
                                event_id=ev.global_event_id,
                                trigger_order=ev.trigger_order,
                                op="set",
                                value=ev.content,
                                evidence=ev_spans,
                                note="competing_proposal_after_agreement",
                            )
                        )
                else:
                    state = "proposed"
                    exec_state = "unknown"
                    _set_current_evidence(field_evidence, "semantic_state", ev_spans)
                    _apply_content_if_present()
                    changed.append("semantic_state")

            elif typ == "agreement":
                state = "agreed"
                exec_state = "unknown"
                _set_current_evidence(field_evidence, "semantic_state", ev_spans)
                _set_current_evidence(field_evidence, "execution_state", ev_spans)
                changed.extend(["semantic_state", "execution_state"])
                _apply_content_if_present()
                # Clear prior condition only on explicit clear or full unconditional replacement
                p_cond = pmap.get("condition")
                if condition_current is not None and (p_cond is None or p_cond.op == "clear"):
                    condition_history.append(
                        FieldHistoryEntry(
                            event_id=ev.global_event_id,
                            trigger_order=ev.trigger_order,
                            op="clear",
                            value=None,
                            evidence=_patch_spans(ev, p_cond),
                            note="replaced_by_unconditional_agreement",
                        )
                    )
                    condition_current = None
                    condition_status = "not_applicable"
                    _set_current_evidence(field_evidence, "condition", _patch_spans(ev, p_cond))
                    changed.append("condition")
                block_reason_current = None

            elif typ == "conditional_agreement":
                p_cond = pmap.get("condition")
                if p_cond is None or p_cond.op != "set" or not p_cond.value:
                    # Cannot assert conditional without literal condition support
                    resolution_status = "ambiguous"
                    warnings.append("conditional_agreement missing supported condition patch; held ambiguous.")
                    state = "conditional"
                    exec_state = "pending_condition"
                    condition_status = "unknown"
                else:
                    state = "conditional"
                    exec_state = "pending_condition"
                    condition_status = "unknown"
                    c_spans = _patch_spans(ev, p_cond)
                    condition_current = p_cond.value.strip()
                    condition_history.append(
                        FieldHistoryEntry(
                            event_id=ev.global_event_id,
                            trigger_order=ev.trigger_order,
                            op="set",
                            value=condition_current,
                            evidence=c_spans,
                            note="condition_set_or_replaced",
                        )
                    )
                    _set_current_evidence(field_evidence, "condition", c_spans)
                    changed.append("condition")
                _set_current_evidence(field_evidence, "semantic_state", ev_spans)
                _set_current_evidence(field_evidence, "execution_state", ev_spans)
                changed.extend(["semantic_state", "execution_state"])
                _apply_content_if_present()

            elif typ in {"reopen", "unresolved", "withdrawal"}:
                state = "reopened" if typ == "reopen" else ("open" if typ == "unresolved" else "withdrawn")
                exec_state = "unknown"
                _set_current_evidence(field_evidence, "semantic_state", ev_spans)
                _set_current_evidence(field_evidence, "execution_state", ev_spans)
                if typ in {"reopen", "withdrawal"}:
                    _add_counter_evidence(field_evidence, "semantic_state", ev_spans)
                if typ == "unresolved":
                    _apply_content_if_present()
                if condition_current is not None:
                    condition_history.append(
                        FieldHistoryEntry(
                            event_id=ev.global_event_id,
                            trigger_order=ev.trigger_order,
                            op="clear",
                            value=None,
                            evidence=ev_spans,
                            note=f"cleared_by_{typ}",
                        )
                    )
                    condition_current = None
                    condition_status = "not_applicable"
                    _set_current_evidence(field_evidence, "condition", ev_spans)
                    changed.append("condition")
                block_reason_current = None
                changed.extend(["semantic_state", "execution_state"])

            elif typ == "execution_blocked":
                # Block preserves agreed/conditional semantic_state (block != reopen!)
                if state not in {"agreed", "conditional"}:
                    warnings.append("execution_blocked occurred without prior agreed/conditional state.")
                exec_state = "blocked"
                _set_current_evidence(field_evidence, "execution_state", ev_spans)
                p_cond = pmap.get("condition")
                reason_val = (
                    p_cond.value.strip()
                    if (p_cond and p_cond.op == "set" and p_cond.value)
                    else (ev.content.strip() if ev.content else ev.trigger.quote)
                )
                block_reason_current = reason_val
                _set_current_evidence(field_evidence, "block_reason", _patch_spans(ev, p_cond))
                changed.extend(["execution_state", "block_reason"])

            elif typ == "condition_reported_met":
                condition_status = "reported_met"
                if exec_state != "blocked":
                    exec_state = "reported_met"
                _set_current_evidence(field_evidence, "execution_state", ev_spans)
                warnings.append("Condition reported met in meeting; not independently verified.")
                changed.append("execution_state")

            elif typ == "condition_reported_unmet":
                # Unmet condition does NOT reopen the decision!
                condition_status = "reported_unmet"
                if state == "conditional" and exec_state != "blocked":
                    exec_state = "pending_condition"
                _set_current_evidence(field_evidence, "execution_state", ev_spans)
                changed.append("execution_state")

        elif kind == "action":
            if typ == "assignment":
                state = "assigned"
                exec_state = "unknown"
                _set_current_evidence(field_evidence, "semantic_state", ev_spans)
                changed.append("semantic_state")
                _apply_content_if_present()

                p_owner = pmap.get("owner")
                if p_owner is not None:
                    o_spans = _patch_spans(ev, p_owner)
                    if p_owner.op == "set" and p_owner.value:
                        owner_current = p_owner.value.strip()
                        owner_history.append(
                            FieldHistoryEntry(
                                event_id=ev.global_event_id,
                                trigger_order=ev.trigger_order,
                                op="set",
                                value=owner_current,
                                evidence=o_spans,
                            )
                        )
                        _set_current_evidence(field_evidence, "owner", o_spans)
                        changed.append("owner")
                    elif p_owner.op == "unknown":
                        owner_current = None
                        resolution_status = "ambiguous"
                        warnings.append(f"Owner unresolved on assignment: {p_owner.reason}")
                        owner_history.append(
                            FieldHistoryEntry(
                                event_id=ev.global_event_id,
                                trigger_order=ev.trigger_order,
                                op="unknown",
                                value=None,
                                evidence=o_spans,
                                note=p_owner.reason,
                            )
                        )
                        changed.append("owner")

                p_sup = pmap.get("supporter")
                if p_sup is not None:
                    s_spans = _patch_spans(ev, p_sup)
                    if p_sup.op == "set" and p_sup.value:
                        supporter_current = p_sup.value.strip()
                        supporter_history.append(
                            FieldHistoryEntry(
                                event_id=ev.global_event_id,
                                trigger_order=ev.trigger_order,
                                op="set",
                                value=supporter_current,
                                evidence=s_spans,
                            )
                        )
                        _set_current_evidence(field_evidence, "supporter", s_spans)
                        changed.append("supporter")
                    elif p_sup.op == "clear":
                        supporter_current = None
                        supporter_history.append(
                            FieldHistoryEntry(
                                event_id=ev.global_event_id,
                                trigger_order=ev.trigger_order,
                                op="clear",
                                value=None,
                                evidence=s_spans,
                            )
                        )
                        _set_current_evidence(field_evidence, "supporter", s_spans)
                        changed.append("supporter")

                p_due = pmap.get("due")
                if p_due is not None:
                    d_spans = _patch_spans(ev, p_due)
                    if p_due.op == "set" and p_due.value:
                        tv = normalize_temporal_value(
                            p_due.value,
                            span=d_spans[0] if d_spans else ev.trigger,
                            anchor_iso=doc.meeting_started_at,
                            timezone_name=doc.timezone,
                            locale=doc.locale,
                        )
                        due_current = tv
                        due_history.append(
                            FieldHistoryEntry(
                                event_id=ev.global_event_id,
                                trigger_order=ev.trigger_order,
                                op="set",
                                value=tv.raw,
                                temporal=tv,
                                evidence=d_spans,
                            )
                        )
                        _set_current_evidence(field_evidence, "due", d_spans)
                        changed.append("due")
                    elif p_due.op == "clear":
                        tv_c = cleared_temporal_value(d_spans[0] if d_spans else ev.trigger)
                        due_current = None
                        due_history.append(
                            FieldHistoryEntry(
                                event_id=ev.global_event_id,
                                trigger_order=ev.trigger_order,
                                op="clear",
                                value=None,
                                temporal=tv_c,
                                evidence=d_spans,
                            )
                        )
                        _set_current_evidence(field_evidence, "due", d_spans)
                        changed.append("due")

                p_cond = pmap.get("condition")
                if p_cond is not None and p_cond.op == "set" and p_cond.value:
                    c_spans = _patch_spans(ev, p_cond)
                    condition_current = p_cond.value.strip()
                    exec_state = "pending_condition"
                    condition_status = "unknown"
                    condition_history.append(
                        FieldHistoryEntry(
                            event_id=ev.global_event_id,
                            trigger_order=ev.trigger_order,
                            op="set",
                            value=condition_current,
                            evidence=c_spans,
                        )
                    )
                    _set_current_evidence(field_evidence, "condition", c_spans)
                    changed.extend(["condition", "execution_state"])

                if owner_current and supporter_current and owner_current.casefold() == supporter_current.casefold():
                    supporter_current = None
                    changed.append("supporter")

            elif typ == "reassignment":
                state = "assigned"
                exec_state = "unknown" if exec_state == "blocked" else exec_state
                _set_current_evidence(field_evidence, "semantic_state", ev_spans)
                changed.append("semantic_state")
                p_owner = pmap.get("owner")
                o_spans = _patch_spans(ev, p_owner)
                if p_owner is not None and p_owner.op == "set" and p_owner.value:
                    owner_current = p_owner.value.strip()
                    owner_history.append(
                        FieldHistoryEntry(
                            event_id=ev.global_event_id,
                            trigger_order=ev.trigger_order,
                            op="set",
                            value=owner_current,
                            evidence=o_spans,
                            note="reassigned_owner",
                        )
                    )
                    _set_current_evidence(field_evidence, "owner", o_spans)
                    changed.append("owner")
                else:
                    # Reassigned to unknown new owner: NEVER retain old owner as current!
                    owner_current = None
                    resolution_status = "ambiguous"
                    reason = (
                        p_owner.reason
                        if (p_owner and p_owner.reason)
                        else "reassignment_without_known_new_owner"
                    )
                    owner_history.append(
                        FieldHistoryEntry(
                            event_id=ev.global_event_id,
                            trigger_order=ev.trigger_order,
                            op="unknown",
                            value=None,
                            evidence=o_spans,
                            note=reason,
                        )
                    )
                    _set_current_evidence(field_evidence, "owner", o_spans)
                    warnings.append("Reassignment occurred without confirmed new owner; prior owner moved to history.")
                    changed.append("owner")

                # Preserve unrelated due/supporter unless explicitly patched
                p_sup = pmap.get("supporter")
                if p_sup is not None:
                    s_spans = _patch_spans(ev, p_sup)
                    if p_sup.op == "set" and p_sup.value:
                        supporter_current = p_sup.value.strip()
                        supporter_history.append(
                            FieldHistoryEntry(
                                event_id=ev.global_event_id,
                                trigger_order=ev.trigger_order,
                                op="set",
                                value=supporter_current,
                                evidence=s_spans,
                            )
                        )
                        _set_current_evidence(field_evidence, "supporter", s_spans)
                        changed.append("supporter")
                    elif p_sup.op == "clear":
                        supporter_current = None
                        supporter_history.append(
                            FieldHistoryEntry(
                                event_id=ev.global_event_id,
                                trigger_order=ev.trigger_order,
                                op="clear",
                                value=None,
                                evidence=s_spans,
                            )
                        )
                        _set_current_evidence(field_evidence, "supporter", s_spans)
                        changed.append("supporter")

                p_due = pmap.get("due")
                if p_due is not None:
                    d_spans = _patch_spans(ev, p_due)
                    if p_due.op == "set" and p_due.value:
                        tv = normalize_temporal_value(
                            p_due.value,
                            span=d_spans[0] if d_spans else ev.trigger,
                            anchor_iso=doc.meeting_started_at,
                            timezone_name=doc.timezone,
                            locale=doc.locale,
                        )
                        due_current = tv
                        due_history.append(
                            FieldHistoryEntry(
                                event_id=ev.global_event_id,
                                trigger_order=ev.trigger_order,
                                op="set",
                                value=tv.raw,
                                temporal=tv,
                                evidence=d_spans,
                            )
                        )
                        _set_current_evidence(field_evidence, "due", d_spans)
                        changed.append("due")
                    elif p_due.op == "clear":
                        tv_c = cleared_temporal_value(d_spans[0] if d_spans else ev.trigger)
                        due_current = None
                        due_history.append(
                            FieldHistoryEntry(
                                event_id=ev.global_event_id,
                                trigger_order=ev.trigger_order,
                                op="clear",
                                value=None,
                                temporal=tv_c,
                                evidence=d_spans,
                            )
                        )
                        _set_current_evidence(field_evidence, "due", d_spans)
                        changed.append("due")

                if owner_current and supporter_current and owner_current.casefold() == supporter_current.casefold():
                    supporter_current = None
                    changed.append("supporter")

            elif typ == "deadline_change":
                p_due = pmap.get("due")
                # CRITICAL INVARIANT: Cancellation is NEVER reactivated by deadline_change!
                if state == "cancelled":
                    if p_due is not None and p_due.op == "clear":
                        d_spans = _patch_spans(ev, p_due)
                        due_current = None
                        due_history.append(
                            FieldHistoryEntry(
                                event_id=ev.global_event_id,
                                trigger_order=ev.trigger_order,
                                op="clear",
                                value=None,
                                temporal=cleared_temporal_value(d_spans[0] if d_spans else ev.trigger),
                                evidence=d_spans,
                                note="explicit_due_clear_while_cancelled",
                            )
                        )
                        _set_current_evidence(field_evidence, "due", d_spans)
                        changed.append("due")
                    else:
                        warnings.append(
                            "deadline_change on cancelled action rejected; cancelled task cannot be reactivated."
                        )
                        timeline.append(
                            TimelineStep(
                                event_id=ev.global_event_id,
                                trigger_order=ev.trigger_order,
                                event_type=ev.event_type,
                                state_before=state_before,
                                state_after=state,
                                execution_before=exec_before,
                                execution_after=exec_state,
                                applied=False,
                                rejected_reason="cannot_reactivate_cancelled_via_deadline_change",
                                changed_fields=[],
                                trigger_span=ev.trigger,
                            )
                        )
                        continue
                elif p_due is not None:
                    d_spans = _patch_spans(ev, p_due)
                    if p_due.op == "set" and p_due.value:
                        tv = normalize_temporal_value(
                            p_due.value,
                            span=d_spans[0] if d_spans else ev.trigger,
                            anchor_iso=doc.meeting_started_at,
                            timezone_name=doc.timezone,
                            locale=doc.locale,
                        )
                        due_current = tv
                        due_history.append(
                            FieldHistoryEntry(
                                event_id=ev.global_event_id,
                                trigger_order=ev.trigger_order,
                                op="set",
                                value=tv.raw,
                                temporal=tv,
                                evidence=d_spans,
                            )
                        )
                        _set_current_evidence(field_evidence, "due", d_spans)
                        changed.append("due")
                    elif p_due.op == "clear":
                        tv_c = cleared_temporal_value(d_spans[0] if d_spans else ev.trigger)
                        due_current = None
                        due_history.append(
                            FieldHistoryEntry(
                                event_id=ev.global_event_id,
                                trigger_order=ev.trigger_order,
                                op="clear",
                                value=None,
                                temporal=tv_c,
                                evidence=d_spans,
                            )
                        )
                        _set_current_evidence(field_evidence, "due", d_spans)
                        changed.append("due")
                    elif p_due.op == "unknown":
                        due_current = None
                        resolution_status = "ambiguous"
                        due_history.append(
                            FieldHistoryEntry(
                                event_id=ev.global_event_id,
                                trigger_order=ev.trigger_order,
                                op="unknown",
                                value=None,
                                evidence=d_spans,
                                note=p_due.reason,
                            )
                        )
                        changed.append("due")

            elif typ == "action_paused":
                state = "paused"
                exec_state = "blocked"
                _set_current_evidence(field_evidence, "semantic_state", ev_spans)
                _set_current_evidence(field_evidence, "execution_state", ev_spans)
                _add_counter_evidence(field_evidence, "semantic_state", ev_spans)
                changed.extend(["semantic_state", "execution_state"])
                # Apply only explicit clear patches (e.g. 'tạm dừng và bỏ hạn'); keep historical owner
                p_due = pmap.get("due")
                if p_due is not None and p_due.op == "clear":
                    d_spans = _patch_spans(ev, p_due)
                    due_current = None
                    due_history.append(
                        FieldHistoryEntry(
                            event_id=ev.global_event_id,
                            trigger_order=ev.trigger_order,
                            op="clear",
                            value=None,
                            temporal=cleared_temporal_value(d_spans[0] if d_spans else ev.trigger),
                            evidence=d_spans,
                            note="due_cleared_on_pause",
                        )
                    )
                    _set_current_evidence(field_evidence, "due", d_spans)
                    changed.append("due")
                p_cond = pmap.get("condition")
                if p_cond is not None and p_cond.op == "set" and p_cond.value:
                    block_reason_current = p_cond.value.strip()
                    _set_current_evidence(field_evidence, "block_reason", _patch_spans(ev, p_cond))
                    changed.append("block_reason")

            elif typ == "action_cancelled":
                state = "cancelled"
                exec_state = "not_applicable"
                _set_current_evidence(field_evidence, "semantic_state", ev_spans)
                _set_current_evidence(field_evidence, "execution_state", ev_spans)
                _add_counter_evidence(field_evidence, "semantic_state", ev_spans)
                # Disable current active scheduling while preserving full historical snapshot in *_history!
                if owner_current is not None:
                    p_owner = pmap.get("owner")
                    owner_history.append(
                        FieldHistoryEntry(
                            event_id=ev.global_event_id,
                            trigger_order=ev.trigger_order,
                            op="clear" if (p_owner and p_owner.op == "clear") else "keep",
                            value=None if (p_owner and p_owner.op == "clear") else owner_current,
                            evidence=_patch_spans(ev, p_owner),
                            note=(
                                "owner_explicitly_cleared_on_cancel"
                                if (p_owner and p_owner.op == "clear")
                                else "historical_assignee_preserved_on_cancel"
                            ),
                        )
                    )
                    owner_current = None
                    changed.append("owner")
                if due_current is not None:
                    p_due = pmap.get("due")
                    due_history.append(
                        FieldHistoryEntry(
                            event_id=ev.global_event_id,
                            trigger_order=ev.trigger_order,
                            op="clear" if (p_due and p_due.op == "clear") else "keep",
                            value=None if (p_due and p_due.op == "clear") else due_current.raw,
                            temporal=(
                                cleared_temporal_value(_patch_spans(ev, p_due)[0])
                                if (p_due and p_due.op == "clear")
                                else due_current
                            ),
                            evidence=_patch_spans(ev, p_due),
                            note=(
                                "due_explicitly_cleared_on_cancel"
                                if (p_due and p_due.op == "clear")
                                else "historical_due_preserved_on_cancel"
                            ),
                        )
                    )
                    due_current = None
                    changed.append("due")
                changed.extend(["semantic_state", "execution_state"])

        elif kind == "issue":
            if typ == "issue_reported":
                state = "open"
                _set_current_evidence(field_evidence, "semantic_state", ev_spans)
                _apply_content_if_present()
                changed.append("semantic_state")
            elif typ == "issue_reported_resolved":
                state = "reported_resolved"
                _set_current_evidence(field_evidence, "semantic_state", ev_spans)
                _apply_content_if_present()
                warnings.append("Chỉ được báo đã xử lý trong cuộc họp, chưa kiểm chứng độc lập.")
                changed.append("semantic_state")

        elif kind == "request":
            if typ in {"request_made", "request_changed"}:
                state = "recorded"
                _set_current_evidence(field_evidence, "semantic_state", ev_spans)
                _apply_content_if_present()
                changed.append("semantic_state")
                p_due = pmap.get("due")
                if p_due is not None:
                    d_spans = _patch_spans(ev, p_due)
                    if p_due.op == "set" and p_due.value:
                        tv = normalize_temporal_value(
                            p_due.value,
                            span=d_spans[0] if d_spans else ev.trigger,
                            anchor_iso=doc.meeting_started_at,
                            timezone_name=doc.timezone,
                            locale=doc.locale,
                        )
                        due_current = tv
                        due_history.append(
                            FieldHistoryEntry(
                                event_id=ev.global_event_id,
                                trigger_order=ev.trigger_order,
                                op="set",
                                value=tv.raw,
                                temporal=tv,
                                evidence=d_spans,
                            )
                        )
                        _set_current_evidence(field_evidence, "due", d_spans)
                        changed.append("due")
                    elif p_due.op == "clear":
                        due_current = None
                        due_history.append(
                            FieldHistoryEntry(
                                event_id=ev.global_event_id,
                                trigger_order=ev.trigger_order,
                                op="clear",
                                value=None,
                                temporal=cleared_temporal_value(d_spans[0] if d_spans else ev.trigger),
                                evidence=d_spans,
                            )
                        )
                        _set_current_evidence(field_evidence, "due", d_spans)
                        changed.append("due")
            elif typ == "request_withdrawn":
                state = "withdrawn"
                _set_current_evidence(field_evidence, "semantic_state", ev_spans)
                _add_counter_evidence(field_evidence, "semantic_state", ev_spans)
                changed.append("semantic_state")

        elif kind == "feedback":
            state = "recorded"
            _set_current_evidence(field_evidence, "semantic_state", ev_spans)
            _apply_content_if_present()
            changed.append("semantic_state")

        elif kind == "knowledge":
            state = "unverified"
            _set_current_evidence(field_evidence, "semantic_state", ev_spans)
            _apply_content_if_present()
            warnings.append("Attributed claim shared in meeting; not independently verified fact.")
            changed.append("semantic_state")

        timeline.append(
            TimelineStep(
                event_id=ev.global_event_id,
                trigger_order=ev.trigger_order,
                event_type=ev.event_type,
                state_before=state_before,
                state_after=state,
                execution_before=exec_before,
                execution_after=exec_state,
                applied=True,
                changed_fields=list(dict.fromkeys(changed)),
                trigger_span=ev.trigger,
            )
        )

    ent_relations = [
        r for r in relations if r.source_entity_id == entity_id or r.target_entity_id == entity_id
    ]
    rec_id = stable_id("rec", doc.meeting_id, kind, entity_id)
    return RecordV2(
        record_id=rec_id,
        entity_id=entity_id,
        kind=kind,
        topic=topic,
        content=content,
        content_history=content_history,
        semantic_state=state,
        execution_state=exec_state,
        condition_status=condition_status,  # type: ignore[arg-type]
        authority_state="unknown",
        owner_current=owner_current,
        owner_history=owner_history,
        supporter_current=supporter_current,
        supporter_history=supporter_history,
        due_current=due_current,
        due_history=due_history,
        condition_current=condition_current,
        condition_history=condition_history,
        block_reason_current=block_reason_current,
        scope=record_scope,
        field_evidence=field_evidence,
        timeline=timeline,
        linked_event_ids=[e.global_event_id for e in ordered],
        relations=ent_relations,
        resolution_status=resolution_status,  # type: ignore[arg-type]
        publication_status="draft",
        ready_for_export=False,
        draft_export_allowed=True,
        warnings=list(dict.fromkeys(warnings)),
    )


def reduce_linked_events(
    doc: TranscriptDocument,
    linked_events: Sequence[ResolvedEvent],
    *,
    relations: Sequence[EntityRelation] = (),
) -> list[RecordV2]:
    """Group linked events by (kind, entity_id) and reduce each deterministically."""
    grouped: dict[tuple[Kind, str], list[ResolvedEvent]] = defaultdict(list)
    for ev in linked_events:
        if ev.linked_entity_id is None:
            continue
        grouped[(ev.kind, ev.linked_entity_id)].append(ev)

    records: list[RecordV2] = []
    for (kind, entity_id) in sorted(
        grouped.keys(),
        key=lambda k: (min(e.trigger_order for e in grouped[k]), k[0], k[1]),
    ):
        records.append(
            reduce_entity(
                entity_id,
                kind,
                grouped[(kind, entity_id)],
                doc,
                relations=relations,
            )
        )
    return records
