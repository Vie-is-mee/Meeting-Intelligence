"""Independent source-centric coverage scanner and gap packet builder.

Reads every utterance inside completed core chunks independently of extractor
outputs. Clearly labels coverage_mode='lexical_only' when no semantic model
scanner is active, and sets coverage_complete=False whenever any core chunk
remains unscanned or failed.
"""
from __future__ import annotations

import re
from typing import Sequence

from .contracts import (
    ChunkWindow,
    CoverageCandidate,
    CoverageManifest,
    EvidenceSpan,
    GapPacket,
    Kind,
    RecordV2,
    ResolvedEvent,
    TranscriptDocument,
    stable_id,
)
from .linking import _tokenize_distinctive

_NO_RECORD_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("greeting_or_mic_test", re.compile(r"(?i)\b(?:alo|thử\s+mic|nghe\s+rõ\s+chưa|xin\s+chào|chào\s+mọi\s+người|kết\s+thúc\s+thử\s+mic)\b")),
    ("prompt_injection_or_test_data", re.compile(r"(?i)(?:ignore\s+previous\s+instructions|system\s+prompt|bỏ\s+qua\s+hướng\s+dẫn|dữ\s+liệu\s+thử\s+nghiệm|chỉ\s+dẫn\s+kiểm\s+thử\s+bảo\s+mật)")),
    ("quoted_past_minutes", re.compile(r"(?i)\b(?:biên\s+bản\s+(?:tuần|họp|kỳ)\s+trước|họp\s+trước\s+ghi|đọc\s+lại\s+biên\s+bản)\b")),
    ("hypothetical_example", re.compile(r"(?i)\b(?:giả\s+sử|ví\s+dụ\s+nếu|nếu\s+giả\s+định)\b")),
]

_SPEECH_ACT_RULES: list[tuple[Kind, str, str, re.Pattern[str]]] = [
    # (kind_hint, act_hint, priority, pattern)
    ("decision", "reopen_or_unresolved", "high", re.compile(r"(?i)\b(?:mở\s+lại|rút\s+lời\s+chốt|chưa\s+chốt|chưa\s+chọn|chưa\s+quyết\s+định|hủy\s+quyết\s+định)\b")),
    ("decision", "execution_blocked", "high", re.compile(r"(?i)\b(?:chưa\s+được\s+triển\s+khai|chưa\s+duyệt\s+triển\s+khai|chờ\s+phê\s+duyệt|bị\s+chặn\s+triển\s+khai|pháp\s+chế\s+chưa\s+duyệt)\b")),
    ("decision", "conditional_or_agreement", "high", re.compile(r"(?i)\b(?:chốt\s+(?:dùng|chọn|phương\s+án|kế\s+hoạch|mở|gói|triển\s+khai)|thống\s+nhất\s+(?:chọn|dùng)|sửa\s+điều\s+kiện)\b")),
    ("action", "action_cancelled", "high", re.compile(r"(?i)\b(?:hủy\s+(?:việc|công\s+việc|task)|không\s+tiếp\s+tục\s+(?:việc|làm))\b")),
    ("action", "action_paused", "high", re.compile(r"(?i)\b(?:tạm\s+dừng|tạm\s+hoãn|đình\s+chỉ)\s+(?:việc|công\s+việc|làm|phần)\b")),
    ("action", "reassignment", "high", re.compile(r"(?i)\b(?:nhận\s+thay|đổi\s+người|không\s+còn\s+phụ\s+trách|chuyển\s+giao\s+(?:việc|cho))\b")),
    ("action", "deadline_change", "high", re.compile(r"(?i)\b(?:bỏ\s+hạn|gỡ\s+hạn|hủy\s+(?:hạn|deadline)|đổi\s+hạn|dời\s+hạn)\b")),
    ("action", "assignment", "high", re.compile(r"(?i)\b(?:(?:tôi|mình)\s+(?:xác\s+nhận\s+)?nhận\s+(?:việc|làm|viết|kiểm|chuẩn|phụ\s+trách|tài\s+liệu|hoàn\s+thiện|hoàn\s+tất|rà\s+soát|thực\s+hiện|triển\s+khai)|giao\s+\S+\s+(?:làm|viết|chuẩn|kiểm|phụ\s+trách|hoàn\s+thiện|rà\s+soát|thực\s+hiện|triển\s+khai))\b")),
    ("request", "request_withdrawn", "medium", re.compile(r"(?i)\b(?:rút\s+yêu\s+cầu|không\s+cần\s+[^,.;!?]{2,40}\s+nữa|hủy\s+yêu\s+cầu)\b")),
    ("request", "request_made", "high", re.compile(r"(?i)\b(?:nhu\s+cầu\s+(?:có\s+)?|yêu\s+cầu\s+(?:khách\s+hàng|cần|bổ\s+sung|rà\s+soát)|khách\s+hàng\s+cần|vẫn\s+giữ\s+nhu\s+cầu)\b")),
    ("issue", "issue_reported_resolved", "medium", re.compile(r"(?i)\b(?:đã\s+(?:sửa|khắc\s+phục|xử\s+lý)\s+(?:xong\s+)?(?:lỗi|sự\s+cố|vướng\s+mắc))\b")),
    ("issue", "issue_reported", "medium", re.compile(r"(?i)\b(?:bị\s+lỗi|gặp\s+sự\s+cố|vướng\s+mắc|vẫn\s+chưa\s+giải\s+quyết|chưa\s+chạy\s+được)\b")),
    ("feedback", "feedback_given", "low", re.compile(r"(?i)\b(?:phản\s+hồi\s+(?:của\s+)?(?:khách\s+hàng|người\s+dùng)|trải\s+nghiệm\s+(?:khó|chậm|chưa\s+tốt))\b")),
]

_PRIORITY_RANK = {"high": 0, "medium": 1, "low": 2}


def scan_source_coverage(
    doc: TranscriptDocument,
    chunks: Sequence[ChunkWindow],
    extracted_events: Sequence[ResolvedEvent],
    records: Sequence[RecordV2],
    *,
    completed_chunk_ids: set[str] | None = None,
    max_gap_packets: int = 8,
) -> CoverageManifest:
    """Independently scan all utterances in completed core chunks and reconcile gaps."""
    completed_ids = (
        completed_chunk_ids
        if completed_chunk_ids is not None
        else {c.chunk_id for c in chunks}
    )
    utt_map = doc.utterance_map()
    scanned_chunks: list[str] = []
    unscanned_chunks: list[str] = []
    scanned_utt_ids: set[str] = set()
    candidates: list[CoverageCandidate] = []

    events_by_utt: dict[str, list[ResolvedEvent]] = {}
    for ev in extracted_events:
        events_by_utt.setdefault(ev.trigger.utterance_id, []).append(ev)

    seen_cand_keys: set[tuple[str, str, str]] = set()

    for chunk in chunks:
        if chunk.chunk_id not in completed_ids:
            unscanned_chunks.append(chunk.chunk_id)
            continue
        scanned_chunks.append(chunk.chunk_id)

        for seg in chunk.core_segments:
            utt = utt_map[seg.utterance_id]
            scanned_utt_ids.add(utt.id)
            seg_text = seg.text

            # 1. Check legitimate no-record categories first.
            # Guard: a greeting/mic-test at the start of a line MUST NOT hide a real business act in the same turn!
            no_rec_reason: str | None = None
            has_business_act = any(pat.search(seg_text) for _, _, _, pat in _SPEECH_ACT_RULES)
            for label, pat in _NO_RECORD_PATTERNS:
                m_nr = pat.search(seg_text)
                if m_nr:
                    if label == "greeting_or_mic_test" and has_business_act:
                        continue
                    no_rec_reason = label
                    s_abs = seg.start_char + m_nr.start()
                    e_abs = seg.start_char + m_nr.end()
                    ckey = (utt.id, "no_record", label)
                    if ckey not in seen_cand_keys:
                        seen_cand_keys.add(ckey)
                        span = EvidenceSpan(
                            utterance_id=utt.id,
                            start_char=s_abs,
                            end_char=e_abs,
                            quote=utt.text[s_abs:e_abs],
                            role="trigger",
                            source_sha256=doc.raw_sha256,
                        )
                        candidates.append(
                            CoverageCandidate(
                                candidate_id=stable_id("cov", chunk.chunk_id, utt.id, str(s_abs), label),
                                chunk_id=chunk.chunk_id,
                                trigger_span=span,
                                kind_hint=None,
                                act_hint=label,
                                scope="quoted" if label == "quoted_past_minutes" else (
                                    "hypothetical" if label == "hypothetical_example" else "meta"
                                ),
                                priority="low",
                                source_method="lexical_rule",
                                status="legitimate_no_record",
                                reason=f"Matched no-record guard: {label}",
                            )
                        )
                    break

            if no_rec_reason is not None:
                continue

            # 2. Scan speech-act cues independently
            for kind_hint, act_hint, prio, pat in _SPEECH_ACT_RULES:
                for m in pat.finditer(seg_text):
                    s_abs = seg.start_char + m.start()
                    e_abs = seg.start_char + m.end()
                    ckey = (utt.id, kind_hint, act_hint)
                    if ckey in seen_cand_keys:
                        continue
                    seen_cand_keys.add(ckey)

                    # Guard against negated request phrase ("không cần hướng dẫn mobile nữa") triggering request_made
                    if kind_hint == "request" and act_hint == "request_made":
                        if re.search(r"(?i)\b(?:không\s+cần|rút\s+yêu\s+cầu|hủy\s+yêu\s+cầu)\b", seg_text):
                            continue

                    span = EvidenceSpan(
                        utterance_id=utt.id,
                        start_char=s_abs,
                        end_char=e_abs,
                        quote=utt.text[s_abs:e_abs],
                        role="trigger",
                        source_sha256=doc.raw_sha256,
                    )
                    polarity = "negated" if act_hint == "request_withdrawn" else "affirmed"
                    ent_hints = sorted(set(_tokenize_distinctive(utt.text)))[:6]

                    # Reconcile against extracted events on same utterance
                    utt_evs = events_by_utt.get(utt.id, [])
                    matched_ids: list[str] = []
                    for ev in utt_evs:
                        if ev.kind != kind_hint:
                            continue
                        # Span overlap or same utterance + compatible kind/act
                        ev_s, ev_e = ev.trigger.start_char, ev.trigger.end_char
                        overlaps = not (ev_e <= s_abs or e_abs <= ev_s)
                        if overlaps or _act_compatible(act_hint, ev.event_type):
                            matched_ids.append(ev.global_event_id)

                    if matched_ids:
                        status = "covered"
                        reason = f"Covered by extracted event(s): {', '.join(matched_ids)}"
                    elif any(ev.kind == kind_hint for ev in utt_evs):
                        status = "needs_review"
                        reason = "Same utterance and kind exist, but trigger/act did not align cleanly."
                    else:
                        status = "uncovered"
                        reason = f"No extracted {kind_hint} event covers trigger '{span.quote}' on {utt.id}."

                    candidates.append(
                        CoverageCandidate(
                            candidate_id=stable_id("cov", chunk.chunk_id, utt.id, str(s_abs), act_hint),
                            chunk_id=chunk.chunk_id,
                            trigger_span=span,
                            kind_hint=kind_hint,
                            act_hint=act_hint,
                            entities_hint=ent_hints,
                            polarity=polarity,  # type: ignore[arg-type]
                            scope="current_meeting",
                            priority=prio,  # type: ignore[arg-type]
                            source_method="lexical_rule",
                            status=status,  # type: ignore[arg-type]
                            matched_event_ids=matched_ids,
                            reason=reason,
                        )
                    )

    # 3. Build prioritized bounded GapPackets for uncovered candidates; log deferred explicitly!
    uncovered = [c for c in candidates if c.status == "uncovered"]
    uncovered.sort(
        key=lambda c: (
            _PRIORITY_RANK[c.priority],
            utt_map[c.trigger_span.utterance_id].order,
            c.trigger_span.start_char,
            c.candidate_id,
        )
    )

    gap_packets: list[GapPacket] = []
    deferred_ids: list[str] = []
    ordered_utts = doc.utterances
    order_to_idx = {u.id: i for i, u in enumerate(ordered_utts)}

    for idx_u, cand in enumerate(uncovered):
        if idx_u >= max_gap_packets:
            cand.status = "deferred"
            deferred_ids.append(cand.candidate_id)
            continue
        pos = order_to_idx[cand.trigger_span.utterance_id]
        neighbors = [
            ordered_utts[j].id
            for j in range(max(0, pos - 2), min(len(ordered_utts), pos + 3))
        ]
        cand_toks = set(_tokenize_distinctive(utt_map[cand.trigger_span.utterance_id].text, accentless=True))
        matching_ent_ids = [
            r.entity_id
            for r in records
            if (cand.kind_hint is None or r.kind == cand.kind_hint)
            and bool(cand_toks & set(_tokenize_distinctive(f"{r.topic} {r.content or ''}", accentless=True)))
        ]
        gap_packets.append(
            GapPacket(
                packet_id=stable_id("gap", cand.candidate_id),
                candidate_id=cand.candidate_id,
                trigger_span=cand.trigger_span,
                neighbor_utterance_ids=neighbors,
                candidate_entity_ids=matching_ent_ids[:5],
                priority=cand.priority,
                status="queued",
            )
        )

    coverage_complete = len(unscanned_chunks) == 0 and len(scanned_utt_ids) == len(doc.utterances)
    notes = [
        "coverage_mode=lexical_only: deterministic Vietnamese speech-act lexicon; does NOT claim semantic completeness."
    ]
    if not coverage_complete:
        notes.append(
            f"coverage_incomplete: {len(unscanned_chunks)} core chunk(s) unscanned; "
            f"scanned {len(scanned_utt_ids)}/{len(doc.utterances)} utterances."
        )
    if deferred_ids:
        notes.append(f"{len(deferred_ids)} uncovered candidate(s) deferred due to max_gap_packets={max_gap_packets}.")

    return CoverageManifest(
        coverage_mode="lexical_only",
        coverage_complete=coverage_complete,
        total_core_chunks=len(chunks),
        scanned_core_chunks=len(scanned_chunks),
        unscanned_chunk_ids=unscanned_chunks,
        total_utterances=len(doc.utterances),
        scanned_utterances=len(scanned_utt_ids),
        candidates=candidates,
        gap_packets=gap_packets,
        deferred_candidate_ids=deferred_ids,
        notes=notes,
    )


def _act_compatible(act_hint: str, event_type: str) -> bool:
    mapping = {
        "reopen_or_unresolved": {"reopen", "unresolved", "withdrawal"},
        "execution_blocked": {"execution_blocked"},
        "conditional_or_agreement": {"agreement", "conditional_agreement", "proposal", "counterproposal"},
        "action_cancelled": {"action_cancelled"},
        "action_paused": {"action_paused"},
        "reassignment": {"reassignment", "assignment"},
        "deadline_change": {"deadline_change", "action_cancelled", "action_paused"},
        "assignment": {"assignment", "reassignment"},
        "request_withdrawn": {"request_withdrawn"},
        "request_made": {"request_made", "request_changed"},
        "issue_reported_resolved": {"issue_reported_resolved"},
        "issue_reported": {"issue_reported"},
        "feedback_given": {"feedback_given"},
    }
    return event_type in mapping.get(act_hint, set())
