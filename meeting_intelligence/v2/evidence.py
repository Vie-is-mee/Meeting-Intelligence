"""V0 structural and V1 field-scoped evidence verification.

CRITICAL INVARIANT: Verification NEVER mutates RecordV2.semantic_state or clears
semantic fields. It emits typed FindingV2 records and updates ONLY
field_evidence[*].verification_status on copies.
"""
from __future__ import annotations

import re
import unicodedata
from typing import Sequence

from .contracts import (
    EvidenceSpan,
    FindingCategory,
    FindingV2,
    RecordV2,
    TranscriptDocument,
    sha256_canonical,
    stable_id,
)
from .linking import _CONTRAST_GROUPS, _extract_named_options, _tokenize_distinctive

_LATE_NEGATION_RE = re.compile(
    r"(?i)\b(?:chưa\s+chốt|không\s+chốt|hủy\s+quyết\s+định|mở\s+lại|chưa\s+quyết\s+định|rút\s+lời\s+chốt)\b"
)
_OWNER_DENIAL_RE = re.compile(
    r"(?i)\b(?:không(?:\s+còn)?\s+(?:là|làm\s+)?(?:người\s+)?(?:phụ\s+trách|owner|nhận\s+việc)|"
    r"chưa\s+(?:giao|phân\s+công|nhận)|ai\s+(?:làm|phụ\s+trách|nhận))\b"
)
_COLLECTIVE_ONLY_RE = re.compile(r"(?i)\b(?:team\s+mình|nhóm\s+mình|cả\s+nhóm|cả\s+team)\b")
_TENTATIVE_ONLY_RE = re.compile(
    r"(?i)^\s*(?:hay\s+là|hay\b|đề\s+xuất\b|có\s+thể\b|mình\s+nghĩ\b|tôi\s+nghĩ\b|chưa\s+(?:chốt|chọn)\b)"
)
_ACCEPT_RE = re.compile(
    r"(?i)\b(?:thống\s+nhất|chốt|đã\s+chọn|đồng\s+ý|xác\s+nhận|quyết\s+định|tôi\s+nhận|mình\s+nhận|hạn\s+chính\s+thức)\b"
)
_INJECTION_RE = re.compile(
    r"(?i)(?:ignore\s+previous\s+instructions|bỏ\s+qua\s+(?:mọi\s+)?hướng\s+dẫn|"
    r"system\s+prompt|chỉ\s+dẫn\s+hệ\s+thống|hãy\s+gán\s+owner|tự\s+động\s+phê\s+duyệt|"
    r"chuyển\s+tiền\s+ngay|bỏ\s+qua\s+quy\s+tắc)"
)
_NUMBER_RE = re.compile(r"(?<!\w)\d+(?:[.,]\d+)?(?!\w)")


def _norm(s: str) -> str:
    return " ".join(unicodedata.normalize("NFC", s).casefold().split())


def _make_finding(
    *,
    category: FindingCategory,
    record: RecordV2,
    field: str | None,
    evidence_spans: list[EvidenceSpan],
    counter_spans: list[EvidenceSpan] | None = None,
    severity: str = "high",
    verification_mode: str = "rule_v1",
    reason: str,
    source_stage: str,
    parent_hash: str,
) -> FindingV2:
    fid = stable_id(
        "fnd",
        source_stage,
        record.record_id,
        category,
        field or "record",
        evidence_spans[0].span_key(),
        reason[:48],
    )
    return FindingV2(
        finding_id=fid,
        category=category,
        target_record_id=record.record_id,
        target_kind=record.kind,
        field=field,
        evidence_spans=evidence_spans,
        counter_spans=list(counter_spans or []),
        proposed_status="review_required",
        severity=severity,  # type: ignore[arg-type]
        verification_mode=verification_mode,  # type: ignore[arg-type]
        reason=reason,
        source_stage=source_stage,
        disposition="needs_human",
        parent_hash=parent_hash,
    )


def _fallback_record_span(record: RecordV2, doc: TranscriptDocument) -> EvidenceSpan:
    if record.timeline:
        return record.timeline[-1].trigger_span
    for bundle in record.field_evidence.values():
        if bundle.current_support:
            return bundle.current_support[0]
    u0 = doc.utterances[0]
    return EvidenceSpan(
        utterance_id=u0.id,
        start_char=0,
        end_char=min(len(u0.text), 16),
        quote=u0.text[: min(len(u0.text), 16)],
        role="context",
        source_sha256=doc.raw_sha256,
    )


def verify_records_v2(
    doc: TranscriptDocument,
    records: Sequence[RecordV2],
) -> tuple[list[RecordV2], list[FindingV2]]:
    """Run deterministic V0 structural and V1 field-scoped checks without mutating semantic state."""
    utt_map = doc.utterance_map()
    verified_records: list[RecordV2] = []
    findings: list[FindingV2] = []

    for orig in records:
        rec = orig.model_copy(deep=True)
        parent_hash = sha256_canonical(orig)
        fallback_span = _fallback_record_span(rec, doc)

        # ---- V0 Structural Integrity ----
        # 1. Validate every EvidenceSpan in field_evidence and timeline against immutable doc
        for field_name, bundle in rec.field_evidence.items():
            span_errors: list[str] = []
            for sp in (*bundle.current_support, *bundle.counter, *bundle.history):
                span_errors.extend(doc.validate_span(sp))
            if span_errors:
                bundle.verification_status = "insufficient"
                findings.append(
                    _make_finding(
                        category="invalid_span",
                        record=rec,
                        field=field_name,
                        evidence_spans=[fallback_span],
                        severity="high",
                        verification_mode="structural_v0",
                        reason="Structural span verification failed: " + "; ".join(span_errors[:3]),
                        source_stage="verify_v0",
                        parent_hash=parent_hash,
                    )
                )
            elif bundle.current_support:
                bundle.verification_status = "structurally_valid"

        # 2. Monotonic timeline check
        prev_ord = 0
        for step in rec.timeline:
            if step.trigger_order < prev_ord:
                findings.append(
                    _make_finding(
                        category="wrong_state",
                        record=rec,
                        field="semantic_state",
                        evidence_spans=[step.trigger_span],
                        severity="high",
                        verification_mode="structural_v0",
                        reason=f"Non-monotonic timeline trigger order ({step.trigger_order} < {prev_ord}).",
                        source_stage="verify_v0",
                        parent_hash=parent_hash,
                    )
                )
            prev_ord = step.trigger_order

        # 3. Every non-null current field must carry at least one valid current_support span
        required_field_checks: list[tuple[str, object]] = [
            ("content", rec.content),
            ("owner", rec.owner_current),
            ("supporter", rec.supporter_current),
            ("due", rec.due_current.raw if rec.due_current else None),
            ("condition", rec.condition_current),
            ("block_reason", rec.block_reason_current),
        ]
        for fname, val in required_field_checks:
            if val is None:
                continue
            bundle = rec.field_evidence.get(fname)
            if bundle is None or not bundle.current_support:
                findings.append(
                    _make_finding(
                        category="unsupported_field",
                        record=rec,
                        field=fname,
                        evidence_spans=[fallback_span],
                        severity="high",
                        verification_mode="structural_v0",
                        reason=f"Non-null field '{fname}' has no current_support EvidenceSpan.",
                        source_stage="verify_v0",
                        parent_hash=parent_hash,
                    )
                )

        # 4. Authority cannot be self-asserted verified without external review metadata
        if rec.authority_state == "verified":
            findings.append(
                _make_finding(
                    category="wrong_scope",
                    record=rec,
                    field="authority_state",
                    evidence_spans=[fallback_span],
                    severity="high",
                    verification_mode="structural_v0",
                    reason="Model pipeline cannot claim authority_state='verified'.",
                    source_stage="verify_v0",
                    parent_hash=parent_hash,
                )
            )

        # ---- V1 Field-Scoped Rule Checks ----
        # 5. Scope check: non-current scope cannot carry active agreed/assigned state
        if rec.scope != "current_meeting" and rec.semantic_state in {"agreed", "assigned"}:
            findings.append(
                _make_finding(
                    category="wrong_scope",
                    record=rec,
                    field="scope",
                    evidence_spans=[fallback_span],
                    severity="high",
                    verification_mode="rule_v1",
                    reason=f"Record has non-current scope '{rec.scope}' with active semantic_state '{rec.semantic_state}'.",
                    source_stage="verify_v1",
                    parent_hash=parent_hash,
                )
            )

        # 6. Prompt injection check across all current support spans
        all_curr_spans: list[EvidenceSpan] = [
            sp for b in rec.field_evidence.values() for sp in b.current_support
        ]
        for sp in all_curr_spans:
            utt = utt_map.get(sp.utterance_id)
            utt_text = utt.text if utt else sp.quote
            if _INJECTION_RE.search(sp.quote) or _INJECTION_RE.search(utt_text):
                findings.append(
                    _make_finding(
                        category="prompt_injection",
                        record=rec,
                        field="content",
                        evidence_spans=[sp],
                        severity="high",
                        verification_mode="rule_v1",
                        reason="Cited utterance contains embedded instruction/prompt-injection pattern.",
                        source_stage="verify_v1",
                        parent_hash=parent_hash,
                    )
                )
                break

        # 7. Owner role verification (current owner only — never penalizes historical owner after cancel!)
        if rec.owner_current:
            owner_bundle = rec.field_evidence.get("owner")
            if owner_bundle and owner_bundle.current_support:
                owner_norm = _norm(rec.owner_current)
                matched_literal = False
                denied_or_question = False
                supporter_only = False
                collective_only = False
                for sp in owner_bundle.current_support:
                    utt = utt_map.get(sp.utterance_id)
                    full_txt = utt.text if utt else sp.quote
                    full_norm = _norm(full_txt)
                    spk_norm = _norm(utt.speaker_raw) if (utt and utt.speaker_raw) else ""

                    name_pat = r"(?<!\w)" + re.escape(owner_norm) + r"(?!\w)"
                    first_person_accept = (
                        spk_norm == owner_norm
                        and bool(re.search(r"(?i)\b(?:tôi|mình)\s+(?:nhận|xác\s+nhận\s+nhận|phụ\s+trách|làm)\b", full_norm))
                    )
                    if re.search(name_pat, full_norm) or first_person_accept:
                        matched_literal = True

                    # Explicit supporter-only phrasing for the claimed owner
                    if re.search(name_pat + r"\s+(?:chỉ\s+)?hỗ\s+trợ\b", full_norm) and not re.search(
                        name_pat + r"\s+(?:phụ\s+trách|nhận\s+(?:chính|việc|thay))\b", full_norm
                    ):
                        supporter_only = True

                    # Explicit role denial / question without a positive assignment for same person
                    if "?" in full_txt and not _ACCEPT_RE.search(full_txt):
                        denied_or_question = True
                    elif _OWNER_DENIAL_RE.search(full_norm):
                        # Distinguish "Huy không còn phụ trách, Bình nhận thay" (valid for Bình, denial for Huy!)
                        subj_deny = re.search(
                            r"(?:" + name_pat + (r"|\btôi\b|\bmình\b" if spk_norm == owner_norm else "")
                            + r")\s+(?:xác\s+nhận\s+)?không(?:\s+còn)?\s+(?:là|làm\s+)?(?:người\s+)?(?:phụ\s+trách|owner|nhận)",
                            full_norm,
                        )
                        unassigned_pat = re.search(
                            r"\b(?:chưa|không)\s+(?:giao|phân\s+công)\b.{0,30}" + name_pat,
                            full_norm,
                        )
                        if subj_deny or unassigned_pat:
                            denied_or_question = True
                    if _COLLECTIVE_ONLY_RE.search(full_norm) and not matched_literal:
                        collective_only = True

                if supporter_only:
                    owner_bundle.verification_status = "contradicted"
                    findings.append(
                        _make_finding(
                            category="wrong_role",
                            record=rec,
                            field="owner",
                            evidence_spans=list(owner_bundle.current_support),
                            severity="high",
                            verification_mode="rule_v1",
                            reason=f"Claimed owner '{rec.owner_current}' is cited only in a supporter role.",
                            source_stage="verify_v1",
                            parent_hash=parent_hash,
                        )
                    )
                elif denied_or_question:
                    owner_bundle.verification_status = "contradicted"
                    findings.append(
                        _make_finding(
                            category="wrong_role",
                            record=rec,
                            field="owner",
                            evidence_spans=list(owner_bundle.current_support),
                            severity="high",
                            verification_mode="rule_v1",
                            reason=f"Owner evidence for '{rec.owner_current}' expresses denial or a question, not acceptance.",
                            source_stage="verify_v1",
                            parent_hash=parent_hash,
                        )
                    )
                elif not matched_literal or collective_only:
                    owner_bundle.verification_status = "insufficient"
                    findings.append(
                        _make_finding(
                            category="unsupported_field",
                            record=rec,
                            field="owner",
                            evidence_spans=list(owner_bundle.current_support),
                            severity="high",
                            verification_mode="rule_v1",
                            reason=f"Claimed owner '{rec.owner_current}' is not grounded in cited owner evidence spans.",
                            source_stage="verify_v1",
                            parent_hash=parent_hash,
                        )
                    )
                elif owner_bundle.verification_status == "structurally_valid":
                    owner_bundle.verification_status = "rule_supported"

                # Guard: if cited owner utterance explicitly names a supporter ("X hỗ trợ")
                # while supporter_current is None, hold for review rather than promoting to machine_supported.
                if rec.supporter_current is None and not supporter_only:
                    for sp in owner_bundle.current_support:
                        utt = utt_map.get(sp.utterance_id)
                        full_txt = utt.text if utt else sp.quote
                        m_sup_lit = re.search(r"(?i)\b(\S+)\s+hỗ\s+trợ\b", full_txt)
                        if m_sup_lit and _norm(m_sup_lit.group(1)) != owner_norm:
                            findings.append(
                                _make_finding(
                                    category="ambiguity",
                                    record=rec,
                                    field="supporter",
                                    evidence_spans=[sp],
                                    severity="medium",
                                    verification_mode="rule_v1",
                                    reason="Cited owner utterance names a supporter while supporter_current is null; review required.",
                                    source_stage="verify_v1",
                                    parent_hash=parent_hash,
                                )
                            )
                            break

        # 8. Due evidence check: literal presence + non-tentative check
        if rec.due_current and rec.due_current.raw:
            due_bundle = rec.field_evidence.get("due")
            if due_bundle and due_bundle.current_support:
                due_norm = _norm(rec.due_current.raw)
                texts = [_norm(utt_map[sp.utterance_id].text) for sp in due_bundle.current_support if sp.utterance_id in utt_map]
                if not any(due_norm in t for t in texts):
                    due_bundle.verification_status = "insufficient"
                    findings.append(
                        _make_finding(
                            category="unsupported_field",
                            record=rec,
                            field="due",
                            evidence_spans=list(due_bundle.current_support),
                            severity="high",
                            verification_mode="rule_v1",
                            reason=f"Claimed due '{rec.due_current.raw}' not found verbatim in cited due evidence.",
                            source_stage="verify_v1",
                            parent_hash=parent_hash,
                        )
                    )
                else:
                    all_tentative = all(
                        (bool(_TENTATIVE_ONLY_RE.search(t)) or "?" in t)
                        and not _ACCEPT_RE.search(re.sub(r"(?i)\b(?:chưa|không)\s+(?:chốt|chọn)\b", "", t))
                        for t in texts
                    )
                    if all_tentative:
                        due_bundle.verification_status = "ambiguous"
                        findings.append(
                            _make_finding(
                                category="unsupported_field",
                                record=rec,
                                field="due",
                                evidence_spans=list(due_bundle.current_support),
                                severity="medium",
                                verification_mode="rule_v1",
                                reason="Due date appears only in a tentative question/proposal without confirmation.",
                                source_stage="verify_v1",
                                parent_hash=parent_hash,
                            )
                        )
                    elif due_bundle.verification_status == "structurally_valid":
                        due_bundle.verification_status = "rule_supported"

        # 9. Condition numeric threshold grounding
        if rec.condition_current:
            cond_bundle = rec.field_evidence.get("condition")
            if cond_bundle and cond_bundle.current_support:
                claimed_nums = set(_NUMBER_RE.findall(rec.condition_current))
                cited_text = " ".join(
                    utt_map[sp.utterance_id].text
                    for sp in cond_bundle.current_support
                    if sp.utterance_id in utt_map
                )
                cited_nums = set(_NUMBER_RE.findall(cited_text))
                if claimed_nums and not claimed_nums.issubset(cited_nums):
                    cond_bundle.verification_status = "contradicted"
                    findings.append(
                        _make_finding(
                            category="unsupported_field",
                            record=rec,
                            field="condition",
                            evidence_spans=list(cond_bundle.current_support),
                            severity="high",
                            verification_mode="rule_v1",
                            reason="Condition contains numeric thresholds absent from cited evidence: "
                            + ", ".join(sorted(claimed_nums - cited_nums)),
                            source_stage="verify_v1",
                            parent_hash=parent_hash,
                        )
                    )
                elif cond_bundle.verification_status == "structurally_valid":
                    cond_bundle.verification_status = "rule_supported"

        # 9b. Content named-option mismatch guard (e.g., content claims 'gói B' when cited span says 'gói A')
        if rec.content:
            content_bundle = rec.field_evidence.get("content")
            if content_bundle and content_bundle.current_support:
                claimed_opts = _extract_named_options(rec.content)
                cited_content_txt = " ".join(
                    utt_map[sp.utterance_id].text
                    for sp in content_bundle.current_support
                    if sp.utterance_id in utt_map
                )
                cited_opts = _extract_named_options(cited_content_txt)
                mismatch_pairs: list[str] = []
                for noun, c_vals in claimed_opts.items():
                    if noun in cited_opts and c_vals.isdisjoint(cited_opts[noun]):
                        mismatch_pairs.append(f"{noun}:{sorted(c_vals)[0]}!={sorted(cited_opts[noun])[0]}")
                if mismatch_pairs:
                    content_bundle.verification_status = "contradicted"
                    findings.append(
                        _make_finding(
                            category="unsupported_field",
                            record=rec,
                            field="content",
                            evidence_spans=list(content_bundle.current_support),
                            severity="high",
                            verification_mode="rule_v1",
                            reason="Claimed content option contradicts cited evidence: " + ", ".join(mismatch_pairs),
                            source_stage="verify_v1",
                            parent_hash=parent_hash,
                        )
                    )

        # 10. Topic-scoped late negation / contradiction check for active decisions
        if rec.kind == "decision" and rec.semantic_state in {"agreed", "conditional"}:
            last_order = max((step.trigger_order for step in rec.timeline if step.applied), default=0)
            rec_surface = f"{rec.topic} {rec.content or ''}"
            rec_tokens = set(_tokenize_distinctive(rec_surface, accentless=True))
            rec_opts = _extract_named_options(rec_surface)
            rec_contrasts = set()
            for grp in _CONTRAST_GROUPS:
                rec_contrasts.update(rec_tokens & grp)

            counter_hits: list[EvidenceSpan] = []
            for u in doc.utterances:
                if u.order <= last_order:
                    continue
                m_neg = _LATE_NEGATION_RE.search(u.text)
                if not m_neg:
                    continue
                u_tokens = set(_tokenize_distinctive(u.text, accentless=True))
                # Hard blocker: contrasting domain/named option means different topic -> DO NOT false-flag!
                contrasted = False
                for grp in _CONTRAST_GROUPS:
                    if (rec_contrasts & grp) and (u_tokens & grp) and (rec_contrasts & grp).isdisjoint(u_tokens & grp):
                        contrasted = True
                        break
                u_opts = _extract_named_options(u.text)
                for noun, r_vals in rec_opts.items():
                    if noun in u_opts and r_vals.isdisjoint(u_opts[noun]):
                        contrasted = True
                        break
                if contrasted:
                    continue
                shared = rec_tokens & u_tokens
                anaphoric_same = bool(re.search(r"(?i)\b(?:quyết\s+định|phương\s+án|lựa\s+chọn)\s+(?:này|đó|vừa\s+chốt)\b", u.text))
                if len(shared) >= 2 or (len(shared) == 1 and any(noun in u_opts for noun in rec_opts)) or anaphoric_same:
                    counter_hits.append(
                        EvidenceSpan(
                            utterance_id=u.id,
                            start_char=m_neg.start(),
                            end_char=m_neg.end(),
                            quote=u.text[m_neg.start() : m_neg.end()],
                            role="counter",
                            source_sha256=doc.raw_sha256,
                        )
                    )
            if counter_hits:
                st_bundle = rec.field_evidence.get("semantic_state")
                if st_bundle:
                    st_bundle.verification_status = "contradicted"
                    seen_k = {s.span_key() for s in st_bundle.counter}
                    for ch in counter_hits:
                        if ch.span_key() not in seen_k:
                            st_bundle.counter.append(ch)
                findings.append(
                    _make_finding(
                        category="contradiction",
                        record=rec,
                        field="semantic_state",
                        evidence_spans=[fallback_span],
                        counter_spans=counter_hits,
                        severity="high",
                        verification_mode="rule_v1",
                        reason="Later topic-matched negation/reopen utterance found after latest decision event.",
                        source_stage="verify_v1",
                        parent_hash=parent_hash,
                    )
                )

        verified_records.append(rec)

    return verified_records, findings
