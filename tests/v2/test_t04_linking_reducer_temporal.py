"""T04 tests: entity coreference, dedup/shuffle invariance, temporal reducer, date normalization."""
from __future__ import annotations

import random

import pytest

from meeting_intelligence.v2.contracts import ExtractedEvent, FieldPatch, sha256_text
from meeting_intelligence.v2.extraction import ExtractedEventEnvelope
from meeting_intelligence.v2.linking import link_events
from meeting_intelligence.v2.reducer import reduce_linked_events
from meeting_intelligence.v2.temporal import normalize_temporal_value
from meeting_intelligence.v2.transcript import parse_transcript_v2, resolve_exact_quote_span


def _env(doc, chunk_id: str, idx: int, *, kind, event_type, topic_hint, utt_id, quote,
         speech_act=None, content=None, issue_key_hint=None, scope="current_meeting",
         polarity="affirmed", modality="asserted", patches=None, candidate_references=None,
         within_turn_ordinal=0):
    trig = resolve_exact_quote_span(doc, utt_id, quote, role="trigger")
    ev = ExtractedEvent(
        event_local_id=f"{chunk_id}:e{idx:03d}",
        kind=kind,
        event_type=event_type,
        topic_hint=topic_hint,
        issue_key_hint=issue_key_hint,
        scope=scope,
        speech_act=speech_act or event_type,
        polarity=polarity,
        modality=modality,
        trigger=trig,
        candidate_references=list(candidate_references or []),
        patches=list(patches or []),
        content=content,
        within_turn_ordinal=within_turn_ordinal,
    )
    return ExtractedEventEnvelope(chunk_id=chunk_id, raw_response_hash=sha256_text(f"{chunk_id}:{idx}"), event=ev)


def test_worked_example_spec_7_3_end_to_end_linking_and_reduction():
    """Verify Spec Section 7.3 worked example: system S lifecycle, web reassignment+clear, mobile cancel+request."""
    raw = "\n".join(
        [
            "L001 | Lan | Chốt dùng hệ thống S nếu kiểm thử đạt 100 lượt.",
            "L002 | Huy | Tôi nhận viết tài liệu web, hạn thứ Sáu.",
            "L003 | Mai | Tôi nhận viết tài liệu mobile, hạn thứ Sáu.",
            "L004 | Lan | Sửa điều kiện hệ thống S: 80 lượt và không lỗi nghiêm trọng.",
            "L005 | Huy | Tôi không còn phụ trách tài liệu web, Bình nhận thay.",
            "L006 | Bình | Tôi xác nhận nhận tài liệu web. Bỏ hạn thứ Sáu của việc web.",
            "L007 | Lan | Chưa xác nhận đạt điều kiện S; pháp chế chưa duyệt triển khai.",
            "L008 | Mai | Hủy việc tài liệu mobile, nhu cầu có hướng dẫn mobile vẫn giữ.",
            "L009 | Lan | Mở lại lựa chọn hệ thống S, hôm nay chưa quyết định.",
        ]
    )
    doc = parse_transcript_v2(raw)  # Note: no meeting_started_at anchor!

    sp = lambda uid, q, role="support": resolve_exact_quote_span(doc, uid, q, role=role)
    envelopes = [
        _env(
            doc, "c0", 0,
            kind="decision", event_type="conditional_agreement", topic_hint="hệ thống S",
            issue_key_hint="sys_s_v1", utt_id="L001", quote="Chốt dùng hệ thống S",
            content="Dùng hệ thống S",
            patches=[FieldPatch(field="condition", op="set", value="kiểm thử đạt 100 lượt", evidence=[sp("L001", "nếu kiểm thử đạt 100 lượt")])],
        ),
        _env(
            doc, "c0", 1,
            kind="action", event_type="assignment", topic_hint="tài liệu web",
            issue_key_hint="task_web_1", utt_id="L002", quote="Tôi nhận viết tài liệu web",
            content="Viết tài liệu web",
            patches=[
                FieldPatch(field="owner", op="set", value="Huy", evidence=[sp("L002", "Tôi nhận viết tài liệu web")]),
                FieldPatch(field="due", op="set", value="thứ Sáu", evidence=[sp("L002", "hạn thứ Sáu")]),
            ],
        ),
        # Deliberately give mobile the SAME generic model issue_key_hint to prove hard blocker prevents false merge!
        _env(
            doc, "c0", 2,
            kind="action", event_type="assignment", topic_hint="tài liệu mobile",
            issue_key_hint="task_web_1", utt_id="L003", quote="Tôi nhận viết tài liệu mobile",
            content="Viết tài liệu mobile",
            patches=[
                FieldPatch(field="owner", op="set", value="Mai", evidence=[sp("L003", "Tôi nhận viết tài liệu mobile")]),
                FieldPatch(field="due", op="set", value="thứ Sáu", evidence=[sp("L003", "hạn thứ Sáu")]),
            ],
        ),
        # Different LLM issue_key_hint for system S revision -> must still link to system S!
        _env(
            doc, "c1", 3,
            kind="decision", event_type="conditional_agreement", topic_hint="hệ thống S",
            issue_key_hint="system_s_new_cond", utt_id="L004", quote="Sửa điều kiện hệ thống S",
            patches=[FieldPatch(field="condition", op="set", value="80 lượt và không lỗi nghiêm trọng", evidence=[sp("L004", "80 lượt và không lỗi nghiêm trọng")])],
        ),
        _env(
            doc, "c1", 4,
            kind="action", event_type="reassignment", topic_hint="tài liệu web",
            issue_key_hint="web_doc_other_key", utt_id="L005", quote="Bình nhận thay",
            candidate_references=["tài liệu web"],
            patches=[FieldPatch(field="owner", op="set", value="Bình", evidence=[sp("L005", "Bình nhận thay")])],
        ),
        _env(
            doc, "c1", 5,
            kind="action", event_type="deadline_change", topic_hint="tài liệu web",
            utt_id="L006", quote="Bỏ hạn thứ Sáu của việc web",
            candidate_references=["tài liệu web"],
            patches=[FieldPatch(field="due", op="clear", value=None, evidence=[sp("L006", "Bỏ hạn thứ Sáu của việc web")])],
        ),
        _env(
            doc, "c2", 6,
            kind="decision", event_type="condition_reported_unmet", topic_hint="hệ thống S",
            utt_id="L007", quote="Chưa xác nhận đạt điều kiện S",
            within_turn_ordinal=0,
        ),
        _env(
            doc, "c2", 7,
            kind="decision", event_type="execution_blocked", topic_hint="hệ thống S",
            utt_id="L007", quote="pháp chế chưa duyệt triển khai",
            patches=[FieldPatch(field="condition", op="set", value="pháp chế chưa duyệt triển khai", evidence=[sp("L007", "pháp chế chưa duyệt triển khai")])],
            within_turn_ordinal=1,
        ),
        _env(
            doc, "c2", 8,
            kind="action", event_type="action_cancelled", topic_hint="tài liệu mobile",
            utt_id="L008", quote="Hủy việc tài liệu mobile",
            within_turn_ordinal=0,
        ),
        _env(
            doc, "c2", 9,
            kind="request", event_type="request_made", topic_hint="hướng dẫn mobile",
            utt_id="L008", quote="nhu cầu có hướng dẫn mobile vẫn giữ",
            content="Có hướng dẫn mobile",
            within_turn_ordinal=1,
        ),
        _env(
            doc, "c2", 10,
            kind="decision", event_type="reopen", topic_hint="hệ thống S",
            utt_id="L009", quote="Mở lại lựa chọn hệ thống S",
        ),
    ]

    link_res = link_events(doc, envelopes)
    assert len(link_res.unresolved_events) == 0
    records = reduce_linked_events(doc, link_res.linked_events, relations=link_res.relations)
    assert len(records) == 4  # system S decision, web action, mobile action, mobile request

    by_topic = {(r.kind, r.topic): r for r in records}
    dec_s = by_topic[("decision", "hệ thống S")]
    act_web = by_topic[("action", "tài liệu web")]
    act_mob = by_topic[("action", "tài liệu mobile")]
    req_mob = by_topic[("request", "hướng dẫn mobile")]

    # System S: reopened, active condition cleared, historical conditions & block preserved in timeline/history, authority unknown
    assert dec_s.semantic_state == "reopened"
    assert dec_s.condition_current is None
    assert len(dec_s.condition_history) == 3  # 100 -> 80 -> cleared by reopen
    assert dec_s.authority_state == "unknown"

    # Web action: reassigned to Bình, Huy in history, due cleared (Friday unresolved in history)
    assert act_web.semantic_state == "assigned"
    assert act_web.owner_current == "Bình"
    assert [h.value for h in act_web.owner_history] == ["Huy", "Bình"]
    assert act_web.due_current is None
    assert len(act_web.due_history) == 2
    assert act_web.due_history[0].temporal.resolution_status == "unresolved_anchor"
    assert act_web.due_history[1].op == "clear"

    # Mobile action: cancelled, NOT merged with web, owner_current None (non-actionable), Mai preserved in history!
    assert act_mob.entity_id != act_web.entity_id
    assert act_mob.semantic_state == "cancelled"
    assert act_mob.owner_current is None
    assert any(h.value == "Mai" for h in act_mob.owner_history)

    # Independent mobile request: kept recorded despite mobile action cancellation!
    assert req_mob.semantic_state == "recorded"
    assert any(r.relation_type == "fulfills" for r in req_mob.relations)


def test_cancellation_never_reactivated_by_deadline_change_and_pause_semantics():
    raw = "\n".join(
        [
            "L001 | Lan | Giao Minh viết báo cáo bảo mật, hạn thứ Sáu.",
            "L002 | Lan | Hủy việc viết báo cáo bảo mật.",
            "L003 | Lan | Đổi hạn báo cáo bảo mật sang thứ Hai.",
            "L004 | Lan | Giao Huy làm bảng giá sản phẩm, hạn thứ Năm.",
            "L005 | Lan | Tạm dừng làm bảng giá sản phẩm và bỏ hạn thứ Năm.",
        ]
    )
    doc = parse_transcript_v2(raw)
    sp = lambda uid, q: resolve_exact_quote_span(doc, uid, q, role="support")
    envelopes = [
        _env(
            doc, "c0", 0, kind="action", event_type="assignment", topic_hint="báo cáo bảo mật",
            utt_id="L001", quote="Giao Minh viết báo cáo bảo mật", content="Viết báo cáo bảo mật",
            patches=[
                FieldPatch(field="owner", op="set", value="Minh", evidence=[sp("L001", "Giao Minh")]),
                FieldPatch(field="due", op="set", value="thứ Sáu", evidence=[sp("L001", "hạn thứ Sáu")]),
            ],
        ),
        _env(
            doc, "c0", 1, kind="action", event_type="action_cancelled", topic_hint="báo cáo bảo mật",
            utt_id="L002", quote="Hủy việc viết báo cáo bảo mật",
        ),
        _env(
            doc, "c0", 2, kind="action", event_type="deadline_change", topic_hint="báo cáo bảo mật",
            utt_id="L003", quote="Đổi hạn báo cáo bảo mật sang thứ Hai",
            patches=[FieldPatch(field="due", op="set", value="thứ Hai", evidence=[sp("L003", "thứ Hai")])],
        ),
        _env(
            doc, "c0", 3, kind="action", event_type="assignment", topic_hint="bảng giá sản phẩm",
            utt_id="L004", quote="Giao Huy làm bảng giá sản phẩm", content="Làm bảng giá sản phẩm",
            patches=[
                FieldPatch(field="owner", op="set", value="Huy", evidence=[sp("L004", "Giao Huy")]),
                FieldPatch(field="due", op="set", value="thứ Năm", evidence=[sp("L004", "hạn thứ Năm")]),
            ],
        ),
        _env(
            doc, "c0", 4, kind="action", event_type="action_paused", topic_hint="bảng giá sản phẩm",
            utt_id="L005", quote="Tạm dừng làm bảng giá sản phẩm",
            patches=[FieldPatch(field="due", op="clear", value=None, evidence=[sp("L005", "bỏ hạn thứ Năm")])],
        ),
    ]
    res = link_events(doc, envelopes)
    records = reduce_linked_events(doc, res.linked_events)
    by_topic = {r.topic: r for r in records}

    sec = by_topic["báo cáo bảo mật"]
    assert sec.semantic_state == "cancelled"
    assert sec.due_current is None
    assert any(not step.applied and step.rejected_reason == "cannot_reactivate_cancelled_via_deadline_change" for step in sec.timeline)

    price = by_topic["bảng giá sản phẩm"]
    assert price.semantic_state == "paused"
    assert price.execution_state == "blocked"
    assert price.owner_current == "Huy"
    assert price.due_current is None


def test_shuffle_and_duplicate_invariance_and_orphan_ambiguity_holds():
    raw = "\n".join(
        [
            "L001 | Lan | Giao Huy viết báo cáo ngân sách.",
            "L002 | Lan | Đổi người viết báo cáo ngân sách sang Mai.",
            "L003 | Lan | Hủy việc kiểm toán chưa từng giao.",
            "L004 | Lan | Đề xuất phương án A cho thanh toán.",
            "L005 | Lan | Chốt phương án A cho thanh toán.",
            "L006 | Minh | Đề xuất phương án B cho thanh toán.",
        ]
    )
    doc = parse_transcript_v2(raw)
    sp = lambda uid, q: resolve_exact_quote_span(doc, uid, q, role="support")
    base_envs = [
        _env(
            doc, "c0", 0, kind="action", event_type="assignment", topic_hint="báo cáo ngân sách",
            utt_id="L001", quote="Giao Huy viết báo cáo ngân sách", content="Viết báo cáo ngân sách",
            patches=[FieldPatch(field="owner", op="set", value="Huy", evidence=[sp("L001", "Giao Huy")])],
        ),
        _env(
            doc, "c1", 1, kind="action", event_type="reassignment", topic_hint="báo cáo ngân sách",
            utt_id="L002", quote="Đổi người viết báo cáo ngân sách sang Mai",
            patches=[FieldPatch(field="owner", op="set", value="Mai", evidence=[sp("L002", "sang Mai")])],
        ),
        # Orphan cancellation with no prior assignment -> MUST stay unresolved!
        _env(
            doc, "c1", 2, kind="action", event_type="action_cancelled", topic_hint="kiểm toán quý",
            utt_id="L003", quote="Hủy việc kiểm toán chưa từng giao",
        ),
        _env(
            doc, "c2", 3, kind="decision", event_type="proposal", topic_hint="thanh toán",
            utt_id="L004", quote="Đề xuất phương án A cho thanh toán", content="Phương án A cho thanh toán",
        ),
        _env(
            doc, "c2", 4, kind="decision", event_type="agreement", topic_hint="thanh toán",
            utt_id="L005", quote="Chốt phương án A cho thanh toán", content="Phương án A cho thanh toán",
        ),
        # Competing counterproposal AFTER agreement -> preserve agreed choice, flag ambiguous!
        _env(
            doc, "c2", 5, kind="decision", event_type="counterproposal", topic_hint="thanh toán",
            utt_id="L006", quote="Đề xuất phương án B cho thanh toán", content="Phương án B cho thanh toán",
        ),
    ]

    ref_link = link_events(doc, base_envs)
    ref_recs = reduce_linked_events(doc, ref_link.linked_events)
    assert len(ref_link.unresolved_events) == 1
    assert ref_link.unresolved_events[0].link_status == "orphan_unresolved"

    # Competing proposal after agreement keeps agreed choice and sets resolution_status='ambiguous'
    dec_pay = next(r for r in ref_recs if r.kind == "decision")
    assert dec_pay.semantic_state == "agreed"
    assert dec_pay.resolution_status == "ambiguous"

    # Duplicate injection + random shuffling MUST produce identical final semantic state & IDs
    rng = random.Random(42)
    for _ in range(10):
        dup_shuffled = list(base_envs) + list(base_envs[:3])
        rng.shuffle(dup_shuffled)
        l_run = link_events(doc, dup_shuffled)
        r_run = reduce_linked_events(doc, l_run.linked_events)
        assert [(r.entity_id, r.semantic_state, r.owner_current, r.content) for r in r_run] == [
            (r.entity_id, r.semantic_state, r.owner_current, r.content) for r in ref_recs
        ]
        assert len(l_run.unresolved_events) == len(ref_link.unresolved_events)


def test_temporal_normalization_anchors_ambiguity_dst_and_invalid_dates():
    anchor_vn = "2026-11-30T09:00:00+07:00"  # Monday

    # 1. Relative without anchor -> unresolved_anchor
    tv_no_anchor = normalize_temporal_value("ngày mai")
    assert tv_no_anchor.resolution_status == "unresolved_anchor"
    assert tv_no_anchor.normalized_start is None

    # 2. Relative WITH explicit anchor -> exact date
    tv_tom = normalize_temporal_value("trước ngày mai", anchor_iso=anchor_vn, timezone_name="Asia/Ho_Chi_Minh")
    assert tv_tom.resolution_status == "resolved"
    assert tv_tom.relation == "before"
    assert tv_tom.precision == "date"
    assert tv_tom.normalized_start == "2026-12-01"

    # 3. Bare weekday -> ambiguous candidates (not silently guessed!)
    tv_fri = normalize_temporal_value("thứ Sáu", anchor_iso=anchor_vn, timezone_name="Asia/Ho_Chi_Minh")
    assert tv_fri.resolution_status == "ambiguous"
    assert tv_fri.alternatives == ["2026-12-04", "2026-12-11"]

    # 4. Explicit week qualifier -> resolved
    tv_fri_this = normalize_temporal_value("thứ Sáu tuần này", anchor_iso=anchor_vn, timezone_name="Asia/Ho_Chi_Minh")
    assert tv_fri_this.resolution_status == "resolved"
    assert tv_fri_this.normalized_start == "2026-12-04"

    # 5. "tuần sau" -> interval Mon..Sun, NOT single day
    tv_next_wk = normalize_temporal_value("tuần sau", anchor_iso=anchor_vn, timezone_name="Asia/Ho_Chi_Minh")
    assert tv_next_wk.resolution_status == "resolved"
    assert tv_next_wk.precision == "range"
    assert tv_next_wk.normalized_start == "2026-12-07"
    assert tv_next_wk.normalized_end == "2026-12-13"

    # 6. Event-bound -> never fake ISO
    tv_eb = normalize_temporal_value("trước lần thử tiếp theo", anchor_iso=anchor_vn, timezone_name="Asia/Ho_Chi_Minh")
    assert tv_eb.resolution_status == "event_bound"
    assert tv_eb.normalized_start is None

    # 7. Invalid calendar date 31/02/2026 -> invalid_date (never autocorrect!)
    tv_inv = normalize_temporal_value("31/02/2026", locale="vi-VN")
    assert tv_inv.resolution_status == "invalid_date"
    assert tv_inv.normalized_start is None

    # 8. Slash date with unknown locale -> ambiguous
    tv_unk_loc = normalize_temporal_value("05/06/2026", locale=None)
    assert tv_unk_loc.resolution_status == "ambiguous"
    assert set(tv_unk_loc.alternatives) == {"2026-06-05", "2026-05-06"}

    # 9. EOD / chiều -> never fake 17:00
    tv_eod = normalize_temporal_value("EOD", anchor_iso=anchor_vn, timezone_name="Asia/Ho_Chi_Minh")
    assert tv_eod.resolution_status == "ambiguous"
    assert tv_eod.normalized_start is None

    # 10. Non-VN DST boundary test (America/New_York spring forward 2026-03-08)
    tv_dst = normalize_temporal_value(
        "ngày mai",
        anchor_iso="2026-03-07T23:30:00-05:00",
        timezone_name="America/New_York",
    )
    assert tv_dst.resolution_status == "resolved"
    assert tv_dst.normalized_start == "2026-03-08"
    assert tv_dst.timezone == "America/New_York"


def test_t04_cold_eyed_unknown_reassign_quoted_scope_ambiguity_and_trigger_conflict():
    raw = "\n".join(
        [
            "L001 | Lan | Biên bản tuần trước ghi chốt gói A.",
            "L002 | Huy | Tôi nhận kiểm thử thanh toán web.",
            "L003 | Mai | Tôi nhận kiểm thử thanh toán mobile.",
            "L004 | Lan | Bỏ hạn kiểm thử thanh toán.",
            "L005 | Huy | Tôi không còn phụ trách kiểm thử thanh toán web, chưa rõ ai thay.",
            "L006 | Lan | Bình hay Minh làm phần báo cáo rủi ro?",
        ]
    )
    doc = parse_transcript_v2(raw)
    sp = lambda uid, q: resolve_exact_quote_span(doc, uid, q, role="support")

    envelopes = [
        # 1) Historical/quoted event must NOT become active agreed decision
        _env(
            doc, "c0", 0, kind="decision", event_type="agreement", topic_hint="gói A",
            utt_id="L001", quote="chốt gói A", content="Chốt gói A", scope="quoted",
        ),
        # 2) Two parallel tasks differing ONLY by web vs mobile
        _env(
            doc, "c0", 1, kind="action", event_type="assignment", topic_hint="kiểm thử thanh toán web",
            utt_id="L002", quote="Tôi nhận kiểm thử thanh toán web", content="Kiểm thử thanh toán web",
            patches=[FieldPatch(field="owner", op="set", value="Huy", evidence=[sp("L002", "Tôi nhận")])],
        ),
        _env(
            doc, "c0", 2, kind="action", event_type="assignment", topic_hint="kiểm thử thanh toán mobile",
            utt_id="L003", quote="Tôi nhận kiểm thử thanh toán mobile", content="Kiểm thử thanh toán mobile",
            patches=[FieldPatch(field="owner", op="set", value="Mai", evidence=[sp("L003", "Tôi nhận")])],
        ),
        # 3) Ambiguous update matching both web & mobile equally -> MUST hold ambiguous!
        _env(
            doc, "c1", 3, kind="action", event_type="deadline_change", topic_hint="kiểm thử thanh toán",
            utt_id="L004", quote="Bỏ hạn kiểm thử thanh toán",
            patches=[FieldPatch(field="due", op="clear", value=None, evidence=[sp("L004", "Bỏ hạn kiểm thử thanh toán")])],
        ),
        # 4) Reassignment to unknown new owner -> prior owner Huy moved to history, current None!
        _env(
            doc, "c1", 4, kind="action", event_type="reassignment", topic_hint="kiểm thử thanh toán web",
            utt_id="L005", quote="không còn phụ trách kiểm thử thanh toán web",
            patches=[FieldPatch(field="owner", op="unknown", value=None, reason="new_owner_unspecified", evidence=[sp("L005", "chưa rõ ai thay")])],
        ),
        # 5) Question modality assignment -> MUST NOT become active assigned!
        _env(
            doc, "c1", 5, kind="action", event_type="assignment", topic_hint="báo cáo rủi ro",
            utt_id="L006", quote="Bình hay Minh làm phần báo cáo rủi ro?", content="Làm báo cáo rủi ro",
            modality="question",
            patches=[FieldPatch(field="owner", op="set", value="Bình", evidence=[sp("L006", "Bình")])],
        ),
        # 6) Conflicting duplicate extraction on identical trigger span L003 -> held ambiguous!
        _env(
            doc, "c2", 6, kind="action", event_type="assignment", topic_hint="kiểm thử thanh toán mobile",
            utt_id="L003", quote="Tôi nhận kiểm thử thanh toán mobile", content="Kiểm thử thanh toán mobile",
            patches=[FieldPatch(field="owner", op="set", value="Huy", evidence=[sp("L003", "Tôi nhận")])],
        ),
    ]

    lres = link_events(doc, envelopes)
    recs = reduce_linked_events(doc, lres.linked_events)

    # Trigger-slot conflict on L003 holds BOTH competing candidates in unresolved_events
    conflict_l003 = [e for e in lres.unresolved_events if e.trigger.utterance_id == "L003"]
    assert len(conflict_l003) == 2
    assert all(len(e.conflict_candidate_hashes) == 2 for e in conflict_l003)

    # Quoted L001 never becomes active 'agreed'
    quoted_rec = next(r for r in recs if r.topic == "gói A")
    assert quoted_rec.semantic_state == "unverified"
    assert quoted_rec.scope == "quoted"

    # Web action reassigned to unknown -> owner_current is None (NOT Huy!), Huy preserved in history!
    web_rec = next(r for r in recs if r.topic == "kiểm thử thanh toán web")
    assert web_rec.owner_current is None
    assert [h.value for h in web_rec.owner_history] == ["Huy", None]
    assert web_rec.resolution_status == "ambiguous"

    # Question modality L006 never becomes assigned
    q_rec = next(r for r in recs if r.topic == "báo cáo rủi ro")
    assert q_rec.semantic_state == "unverified"
    assert q_rec.owner_current is None

    # Check ambiguity hold on two active tasks without L003 conflict
    no_conflict = [e for e in envelopes if not (e.chunk_id == "c2" and e.event.trigger.utterance_id == "L003")]
    lres2 = link_events(doc, no_conflict)
    ambig_l004 = [e for e in lres2.unresolved_events if e.trigger.utterance_id == "L004"]
    assert len(ambig_l004) == 1
    assert ambig_l004[0].link_status == "ambiguous"

