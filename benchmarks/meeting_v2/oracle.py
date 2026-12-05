"""Strictly independent reference state oracle for MeetingSim-VI / LongMeeting.

ISOLATION GUARANTEE: This module MUST NOT import ANY production code from
meeting_intelligence (no reducer, linking, extraction, evidence, coverage,
audit, temporal, or pipeline imports). Verified by automated AST import tests.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo


@dataclass
class OracleSpan:
    utterance_id: str
    start_char: int
    end_char: int
    quote: str
    role: str = "trigger"

    def to_dict(self) -> dict[str, Any]:
        return {
            "utterance_id": self.utterance_id,
            "start_char": self.start_char,
            "end_char": self.end_char,
            "quote": self.quote,
            "role": self.role,
        }


def _oracle_normalize_due(
    due_raw: str | None,
    anchor_iso: str | None,
    tz_name: str | None,
) -> dict[str, Any]:
    """Independent minimal temporal reference evaluator for synthetic DSL due specs."""
    if due_raw is None:
        return {
            "raw": None,
            "precision": "unknown",
            "relation": "unknown",
            "resolution_status": "cleared",
            "normalized_start": None,
            "normalized_end": None,
        }
    low = due_raw.strip().casefold()
    rel = "on"
    body = low
    if body.startswith("trước "):
        rel = "before"
        body = body[len("trước ") :].strip()
    elif body.startswith("chậm nhất "):
        rel = "by"
        body = body[len("chậm nhất ") :].strip()

    if any(kw in low for kw in ("lần thử tiếp theo", "buổi demo", "đợt release", "pháp chế duyệt")):
        return {
            "raw": due_raw,
            "precision": "event_bound",
            "relation": rel,
            "resolution_status": "event_bound",
            "normalized_start": None,
            "normalized_end": None,
        }

    if body in {"31/02/2026", "31/02", "2026-02-30"}:
        return {
            "raw": due_raw,
            "precision": "date",
            "relation": rel,
            "resolution_status": "invalid_date",
            "normalized_start": None,
            "normalized_end": None,
        }

    if body in {"eod", "cuối ngày", "chiều", "5 giờ"}:
        return {
            "raw": due_raw,
            "precision": "time",
            "relation": rel,
            "resolution_status": "ambiguous" if anchor_iso else "unresolved_anchor",
            "normalized_start": None,
            "normalized_end": None,
        }

    if not anchor_iso:
        return {
            "raw": due_raw,
            "precision": "relative",
            "relation": rel,
            "resolution_status": "unresolved_anchor",
            "normalized_start": None,
            "normalized_end": None,
        }

    dt = datetime.fromisoformat(anchor_iso.replace("Z", "+00:00"))
    if tz_name:
        dt = dt.astimezone(ZoneInfo(tz_name))
    base_d: date = dt.date()

    if body in {"ngày mai", "sáng mai", "chiều mai"}:
        d = (base_d + timedelta(days=1)).isoformat()
        return {
            "raw": due_raw,
            "precision": "date",
            "relation": rel,
            "resolution_status": "resolved",
            "normalized_start": d,
            "normalized_end": d,
        }
    if body in {"tuần sau", "tuần tới"}:
        next_mon = base_d + timedelta(days=7 - base_d.weekday())
        next_sun = next_mon + timedelta(days=6)
        return {
            "raw": due_raw,
            "precision": "range",
            "relation": rel,
            "resolution_status": "resolved",
            "normalized_start": next_mon.isoformat(),
            "normalized_end": next_sun.isoformat(),
        }
    if body == "thứ sáu tuần này":
        fri = base_d - timedelta(days=base_d.weekday()) + timedelta(days=4)
        return {
            "raw": due_raw,
            "precision": "date",
            "relation": rel,
            "resolution_status": "resolved",
            "normalized_start": fri.isoformat(),
            "normalized_end": fri.isoformat(),
        }
    if body == "thứ sáu":
        return {
            "raw": due_raw,
            "precision": "relative",
            "relation": rel,
            "resolution_status": "ambiguous",
            "normalized_start": None,
            "normalized_end": None,
        }
    return {
        "raw": due_raw,
        "precision": "unknown",
        "relation": rel,
        "resolution_status": "ambiguous",
        "normalized_start": None,
        "normalized_end": None,
    }


def compute_gold_from_scenario(
    scenario: dict[str, Any],
    rendered_turns: list[dict[str, Any]],
) -> dict[str, Any]:
    """Compute independent gold expected records and events directly from ScenarioSpec.

    rendered_turns elements: {
        'utterance_id': 'L001', 'order': 1, 'speaker': 'Lan', 'text': '...',
        'latent_event_index': int | None, 'quote': str | None,
        'start_char': int | None, 'end_char': int | None
    }
    """
    anchor = scenario.get("anchor")
    tz = scenario.get("timezone")
    entities_by_id: dict[str, dict[str, Any]] = {
        e["latent_id"]: dict(e) for e in scenario.get("entities", [])
    }

    # Index rendered trigger spans by latent_event_index
    turn_by_ev_idx: dict[int, dict[str, Any]] = {}
    for rt in rendered_turns:
        ev_idx = rt.get("latent_event_index")
        if ev_idx is not None:
            turn_by_ev_idx[ev_idx] = rt

    # Independent declarative state tracker per latent entity
    states: dict[str, dict[str, Any]] = {}
    gold_events: list[dict[str, Any]] = []
    forbidden_claims: list[str] = list(scenario.get("forbidden_claims", []))

    for idx, lev in enumerate(scenario.get("latent_events", [])):
        rt = turn_by_ev_idx.get(idx)
        if rt is None:
            raise ValueError(f"Latent event {idx} in {scenario['group_id']} was not rendered.")
        text = rt["text"]
        quote = rt["quote"] or text
        start_char = rt["start_char"] if rt["start_char"] is not None else text.index(quote)
        end_char = rt["end_char"] if rt["end_char"] is not None else start_char + len(quote)
        if text[start_char:end_char] != quote:
            raise ValueError(
                f"Oracle span mismatch in {scenario['group_id']} {rt['utterance_id']}[{start_char}:{end_char}]"
            )
        span = OracleSpan(
            utterance_id=rt["utterance_id"],
            start_char=start_char,
            end_char=end_char,
            quote=quote,
            role="trigger",
        )

        scope = lev.get("scope", "current_meeting")
        modality = lev.get("modality", "asserted")
        polarity = lev.get("polarity", "affirmed")
        act = lev["act"]
        ent_id = lev.get("entity")

        # Non-business / trap events (greetings, prompt injection, quoted minutes, hypotheticals)
        if ent_id is None or scope != "current_meeting" or modality == "question" or polarity == "negated":
            if lev.get("forbidden_claim"):
                forbidden_claims.append(lev["forbidden_claim"])
            continue

        ent = entities_by_id[ent_id]
        kind = ent["kind"]
        gold_events.append(
            {
                "gold_event_id": f"{scenario['case_id']}:ge{idx:02d}",
                "latent_entity_id": ent_id,
                "kind": kind,
                "event_type": act,
                "utterance_id": span.utterance_id,
                "trigger_span": span.to_dict(),
                "set_fields": dict(lev.get("set", {})),
                "clear_fields": list(lev.get("clear", [])),
            }
        )

        if ent_id not in states:
            states[ent_id] = {
                "label_id": f"{scenario['case_id']}:{ent_id}",
                "latent_entity_id": ent_id,
                "kind": kind,
                "topic": ent["object"],
                "meaning": ent.get("meaning", ent["object"]),
                "aliases": list(ent.get("aliases", [ent["object"]])),
                "expected_state": "unverified",
                "expected_execution_state": "not_applicable",
                "owner_current": None,
                "owner_history": [],
                "supporter_current": None,
                "due_current": None,
                "due_history": [],
                "condition_current": None,
                "condition_history": [],
                "block_reason_current": None,
                "required_events": [],
                "trigger_spans": [],
                "field_evidence": {},
                "must_review": False,
            }

        st = states[ent_id]
        st["required_events"].append(act)
        st["trigger_spans"].append(span.to_dict())
        st["field_evidence"].setdefault("semantic_state", []).append(span.to_dict())
        set_f = lev.get("set", {})
        clr_f = lev.get("clear", [])

        if kind == "decision":
            if act == "proposal":
                if st["expected_state"] in {"agreed", "conditional"}:
                    st["must_review"] = True
                else:
                    st["expected_state"] = "proposed"
                    st["expected_execution_state"] = "unknown"
                    st["must_review"] = True
            elif act == "counterproposal":
                if st["expected_state"] in {"agreed", "conditional"}:
                    st["must_review"] = True
                else:
                    st["expected_state"] = "proposed"
                    st["must_review"] = True
            elif act == "agreement":
                st["expected_state"] = "agreed"
                st["expected_execution_state"] = "unknown"
                if st["condition_current"] is not None:
                    st["condition_history"].append(None)
                    st["condition_current"] = None
                if "content" in set_f:
                    st["meaning"] = set_f["content"]
            elif act == "conditional_agreement":
                st["expected_state"] = "conditional"
                st["expected_execution_state"] = "pending_condition"
                st["condition_current"] = set_f.get("condition")
                st["condition_history"].append(st["condition_current"])
                st["field_evidence"].setdefault("condition", []).append(span.to_dict())
                st["must_review"] = True
            elif act in {"reopen", "unresolved", "withdrawal"}:
                st["expected_state"] = "reopened" if act == "reopen" else ("open" if act == "unresolved" else "withdrawn")
                st["expected_execution_state"] = "unknown"
                if st["condition_current"] is not None:
                    st["condition_history"].append(None)
                    st["condition_current"] = None
                st["block_reason_current"] = None
                st["must_review"] = True
            elif act == "execution_blocked":
                st["expected_execution_state"] = "blocked"
                st["block_reason_current"] = set_f.get("condition") or set_f.get("block_reason")
                st["must_review"] = True
            elif act == "condition_reported_unmet":
                if st["expected_state"] == "conditional" and st["expected_execution_state"] != "blocked":
                    st["expected_execution_state"] = "pending_condition"
                st["must_review"] = True

        elif kind == "action":
            if act == "assignment":
                st["expected_state"] = "assigned"
                st["expected_execution_state"] = "unknown"
                if "owner" in set_f:
                    st["owner_current"] = set_f["owner"]
                    st["owner_history"].append(set_f["owner"])
                    st["field_evidence"].setdefault("owner", []).append(span.to_dict())
                elif lev.get("owner_unknown"):
                    st["owner_current"] = None
                    st["must_review"] = True
                if "supporter" in set_f:
                    st["supporter_current"] = set_f["supporter"]
                if "due_raw" in set_f:
                    tv = _oracle_normalize_due(set_f["due_raw"], anchor, tz)
                    st["due_current"] = tv
                    st["due_history"].append(tv)
                    st["field_evidence"].setdefault("due", []).append(span.to_dict())
                    if tv["resolution_status"] in {"unresolved_anchor", "ambiguous", "invalid_date"}:
                        st["must_review"] = True
            elif act == "reassignment":
                st["expected_state"] = "assigned"
                if "owner" in set_f and set_f["owner"]:
                    st["owner_current"] = set_f["owner"]
                    st["owner_history"].append(set_f["owner"])
                    st["field_evidence"].setdefault("owner", []).append(span.to_dict())
                else:
                    st["owner_current"] = None
                    st["owner_history"].append(None)
                    st["must_review"] = True
            elif act == "deadline_change":
                if st["expected_state"] == "cancelled":
                    # Cancellation is NEVER reactivated by deadline_change!
                    if "due_raw" in clr_f:
                        st["due_current"] = None
                        st["due_history"].append(_oracle_normalize_due(None, anchor, tz))
                else:
                    if "due_raw" in clr_f:
                        st["due_current"] = None
                        st["due_history"].append(_oracle_normalize_due(None, anchor, tz))
                    elif "due_raw" in set_f:
                        tv = _oracle_normalize_due(set_f["due_raw"], anchor, tz)
                        st["due_current"] = tv
                        st["due_history"].append(tv)
                        st["field_evidence"].setdefault("due", []).append(span.to_dict())
                        if tv["resolution_status"] in {"unresolved_anchor", "ambiguous", "invalid_date"}:
                            st["must_review"] = True
            elif act == "action_paused":
                st["expected_state"] = "paused"
                st["expected_execution_state"] = "blocked"
                if "due_raw" in clr_f:
                    st["due_current"] = None
                    st["due_history"].append(_oracle_normalize_due(None, anchor, tz))
                st["must_review"] = True
            elif act == "action_cancelled":
                st["expected_state"] = "cancelled"
                st["expected_execution_state"] = "not_applicable"
                # Active scheduling disabled; history preserved!
                st["owner_current"] = None
                st["due_current"] = None
                if "due_raw" in clr_f:
                    st["due_history"].append(_oracle_normalize_due(None, anchor, tz))
                st["must_review"] = True

        elif kind == "issue":
            st["expected_state"] = "open" if act == "issue_reported" else "reported_resolved"
            st["must_review"] = True
        elif kind == "request":
            if act in {"request_made", "request_changed"}:
                st["expected_state"] = "recorded"
                if "due_raw" in set_f:
                    tv = _oracle_normalize_due(set_f["due_raw"], anchor, tz)
                    st["due_current"] = tv
                    st["due_history"].append(tv)
                    st["field_evidence"].setdefault("due", []).append(span.to_dict())
            elif act == "request_withdrawn":
                st["expected_state"] = "withdrawn"
                st["must_review"] = True
        elif kind == "feedback":
            st["expected_state"] = "recorded"
        elif kind == "knowledge":
            st["expected_state"] = "unverified"
            st["must_review"] = True

    required_records = list(states.values())
    no_req_reason = scenario.get("no_required_records_reason")
    if not required_records and not no_req_reason:
        no_req_reason = "True negative meeting containing only non-committal chatter/quoted/injection utterances."

    return {
        "case_id": scenario["case_id"],
        "group_id": scenario["group_id"],
        "split": scenario["split"],
        "track": scenario.get("track", "D1_MeetingSim_VI"),
        "stratum": scenario.get("stratum", "general"),
        "template_family": scenario.get("template_family", "fam_default"),
        "annotation_mode": "synthetic_oracle",
        "independence_claim": False,
        "labels_finalized_before_outputs": True,
        "required_records": required_records,
        "gold_events": gold_events,
        "allowed_additional_records": [],
        "forbidden_claims": list(dict.fromkeys(forbidden_claims)),
        "no_required_records_reason": no_req_reason if not required_records else None,
        "expected_assertions": list(scenario.get("expected_assertions", [])),
    }
