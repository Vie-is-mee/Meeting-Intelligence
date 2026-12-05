"""T02 unit, property, and adversarial tests: contracts, immutable transcript, chunking."""
from __future__ import annotations

import random
import socket
import unicodedata

import pytest
from pydantic import ValidationError

from meeting_intelligence.parser import parse_transcript as legacy_parse
from meeting_intelligence.v2.budget import (
    BudgetConfig,
    BudgetExhaustedError,
    CancellationToken,
    ConservativeTokenCounter,
    WorkBudget,
)
from meeting_intelligence.v2.chunking import (
    ChunkingConfig,
    chunk_transcript,
    split_chunk,
    verify_core_partition,
)
from meeting_intelligence.v2.contracts import (
    EvidenceSpan,
    ExtractedEvent,
    FieldPatch,
    canonical_json,
    codepoint_to_utf16_offsets,
    sha256_text,
    stable_id,
)
from meeting_intelligence.v2.transcript import (
    SpanResolutionError,
    from_legacy_utterances,
    parse_transcript_v2,
    resolve_exact_quote_span,
)


def test_no_network_on_import_and_parse(monkeypatch):
    def _block_socket(*args, **kwargs):
        raise RuntimeError("Network socket forbidden in offline V2 lane")

    monkeypatch.setattr(socket, "socket", _block_socket)
    doc = parse_transcript_v2("09:00 | Lan | Chốt phương án A cho bản thử nghiệm.")
    chunks = chunk_transcript(doc)
    assert len(chunks) == 1
    assert verify_core_partition(doc, chunks).valid


def test_contracts_strictness_and_canonical_json():
    assert canonical_json({"b": 1, "a": 2}) == '{"a":2,"b":1}'
    with pytest.raises(ValueError):
        canonical_json({"x": float("nan")})
    with pytest.raises(ValueError):
        canonical_json({"x": float("inf")})

    assert stable_id("evt", "a", "b") == stable_id("evt", "a", "b")
    assert stable_id("evt", "a", "b") != stable_id("evt", "a", "c")

    raw_hash = sha256_text("hello")
    with pytest.raises(ValidationError):
        EvidenceSpan(
            utterance_id="L001",
            start_char=True,  # type: ignore[arg-type]
            end_char=5,
            quote="hello",
            role="trigger",
            source_sha256=raw_hash,
        )
    with pytest.raises(ValidationError):
        EvidenceSpan(
            utterance_id="L001",
            start_char=0,
            end_char=4,
            quote="hello",  # len 5 != 4
            role="trigger",
            source_sha256=raw_hash,
        )
    with pytest.raises(ValidationError):
        EvidenceSpan(
            utterance_id="L001",
            start_char=0,
            end_char=5,
            quote="hello",
            role="trigger",
            source_sha256=raw_hash,
            extra_field="nope",  # type: ignore[call-arg]
        )

    span = EvidenceSpan(
        utterance_id="L001",
        start_char=0,
        end_char=5,
        quote="hello",
        role="trigger",
        source_sha256=raw_hash,
    )
    # FieldPatch semantics: set requires value+evidence, clear requires None+evidence, unknown requires reason
    with pytest.raises(ValidationError):
        FieldPatch(field="owner", op="set", value=None, evidence=[span])
    with pytest.raises(ValidationError):
        FieldPatch(field="owner", op="set", value="Lan", evidence=[])
    with pytest.raises(ValidationError):
        FieldPatch(field="due", op="clear", value="thứ Sáu", evidence=[span])
    with pytest.raises(ValidationError):
        FieldPatch(field="due", op="clear", value=None, evidence=[])
    with pytest.raises(ValidationError):
        FieldPatch(field="owner", op="unknown", value=None, reason="")

    # deadline_change cannot patch owner
    with pytest.raises(ValidationError):
        ExtractedEvent(
            event_local_id="c0:e1",
            kind="action",
            event_type="deadline_change",
            topic_hint="tài liệu",
            speech_act="deadline_update",
            trigger=span,
            patches=[FieldPatch(field="owner", op="set", value="Lan", evidence=[span])],
        )
    # kind/event_type mismatch rejected
    with pytest.raises(ValidationError):
        ExtractedEvent(
            event_local_id="c0:e2",
            kind="decision",
            event_type="assignment",
            topic_hint="tài liệu",
            speech_act="assign",
            trigger=span,
        )


def test_immutable_unicode_nfd_emoji_crlf_and_byte_mapping():
    # NFD Vietnamese combining chars ('e' + combining circumflex + combining acute) + emoji surrogate pairs
    nfd_word = unicodedata.normalize("NFD", "tiếng Việt")
    emoji_line = f"🚀 {nfd_word} 👨‍👩‍👧‍👦 chốt bản demo!"
    raw = f"L999 | 09:00 | Lan | {emoji_line}\r\n09:05 - Minh: Tôi nhận làm việc này.\r\n09:30 kiểm thử lại\r\n"
    doc = parse_transcript_v2(raw)
    assert len(doc.utterances) == 3
    # Untrusted L999 stripped; sequential L001..L003 assigned
    assert [u.id for u in doc.utterances] == ["L001", "L002", "L003"]
    assert doc.utterances[0].speaker_raw == "Lan"
    assert doc.utterances[0].timestamp_raw == "09:00"
    assert doc.utterances[0].text == emoji_line
    # Immutable NFD preserved in .text, NFC only in shadow_nfc
    assert doc.utterances[0].text != doc.utterances[0].shadow_nfc
    assert doc.utterances[0].shadow_nfc == unicodedata.normalize("NFC", emoji_line)
    # Numeric '09:30 kiểm thử lại' NOT misparsed as speaker '09'
    assert doc.utterances[2].speaker_raw is None
    assert doc.utterances[2].text == "09:30 kiểm thử lại"

    raw_bytes = raw.encode("utf-8")
    for u in doc.utterances:
        assert doc.raw_text[u.text_raw_start : u.text_raw_end] == u.text
        assert raw_bytes[u.raw_byte_start : u.raw_byte_end].decode("utf-8") == u.text

    # Exact UTF-16 offset conversion for JS UI highlight
    target = "chốt bản demo!"
    start_cp = emoji_line.index(target)
    end_cp = start_cp + len(target)
    u16_s, u16_e = codepoint_to_utf16_offsets(emoji_line, start_cp, end_cp)
    decoded_u16 = emoji_line.encode("utf-16-le")[u16_s * 2 : u16_e * 2].decode("utf-16-le")
    assert decoded_u16 == target
    # Emoji takes 2 UTF-16 code units vs 1 Python code point
    assert u16_s > start_cp


def test_quote_resolution_ambiguity_and_validation():
    raw = "Lan: Chốt A, rồi lại nói Chốt A lần nữa.\nMinh: Đồng ý."
    doc = parse_transcript_v2(raw)
    # Repeated substring without explicit offsets MUST fail as ambiguous
    with pytest.raises(SpanResolutionError) as exc_info:
        resolve_exact_quote_span(doc, "L001", "Chốt A", role="trigger")
    assert exc_info.value.code == "ambiguous_repeated_quote"

    # Explicit offsets succeed and pass doc.validate_span
    span = resolve_exact_quote_span(doc, "L001", "Chốt A", role="trigger", start_char=0, end_char=6)
    assert doc.validate_span(span) == []

    # Wrong quote rejected
    with pytest.raises(SpanResolutionError) as exc_nf:
        resolve_exact_quote_span(doc, "L001", "Chốt B", role="trigger")
    assert exc_nf.value.code == "quote_not_found"

    # Wrong hash detected by doc.validate_span
    bad_hash_span = span.model_copy(update={"source_sha256": "0" * 64})
    assert any("source_sha256 mismatch" in e for e in doc.validate_span(bad_hash_span))


def test_json_turns_and_invalid_input_guards():
    turns = [
        {"order": 2, "timestamp": "09:00", "speaker": "Minh", "text": "Tôi xác nhận."},
        {"order": 1, "timestamp": "09:00", "speaker": "Lan", "text": "Giao Minh làm báo cáo."},
    ]
    doc = parse_transcript_v2(turns)
    assert [u.speaker_raw for u in doc.utterances] == ["Lan", "Minh"]
    assert [u.order for u in doc.utterances] == [1, 2]

    # Duplicate orders rejected
    with pytest.raises(ValueError, match="Duplicate turn order"):
        parse_transcript_v2([{"order": 1, "text": "A"}, {"order": 1, "text": "B"}])

    # Invalid UTF-8 bytes rejected
    with pytest.raises(ValueError, match="UTF-8"):
        parse_transcript_v2(b"\xff\xfe\x00")

    # NUL byte rejected
    with pytest.raises(ValueError, match="NUL"):
        parse_transcript_v2("Lan: Xin chào\x00")

    # Empty / whitespace rejected
    with pytest.raises(ValueError):
        parse_transcript_v2("   \n\t  ")

    # >2500 turns rejected by default
    huge = "\n".join(f"Lan: Câu số {i}" for i in range(2501))
    with pytest.raises(ValueError, match="max_utterances"):
        parse_transcript_v2(huge)

    # Legacy utterance adapter
    leg = legacy_parse("09:00 | Lan | Chốt kế hoạch.\n09:01 | Minh | Đồng ý.")
    adapted = from_legacy_utterances(leg)
    assert len(adapted.utterances) == 2
    assert adapted.utterances[0].text == "Chốt kế hoạch."


def test_long_single_turn_split_and_chunk_split_invariants():
    # Single huge utterance containing sentences, clauses, and an indivisible no-space block + emoji
    long_sentences = " ".join(
        f"Câu số {i}: chúng ta kiểm thử hệ thống với điều kiện đạt {i * 10} lượt và không lỗi."
        for i in range(40)
    )
    indivisible = "🚀" + ("X" * 1800) + "🎯"
    raw = f"Lan: {long_sentences} {indivisible}\nMinh: Tôi nhận kiểm tra phần cuối."
    doc = parse_transcript_v2(raw)

    cfg = ChunkingConfig(
        model_context_limit=2048,
        configured_input_limit=2048,
        system_prompt_tokens=200,
        schema_overhead_tokens=100,
        output_reserve_tokens=512,
        safety_margin_tokens=100,
        core_target_tokens=300,
        left_overlap_tokens=80,
        right_overlap_tokens=80,
        max_chunk_input_tokens=800,
        max_split_depth=2,
    )
    chunks = chunk_transcript(doc, cfg)
    assert len(chunks) >= 4
    ver = verify_core_partition(doc, chunks)
    assert ver.valid, ver.errors
    assert ver.owned_chars == ver.total_chars
    assert any(seg.forced_hard_split for c in chunks for seg in c.core_segments)

    # Determinism: identical chunk IDs across repeated calls
    chunks_2 = chunk_transcript(doc, cfg)
    assert [c.chunk_id for c in chunks] == [c.chunk_id for c in chunks_2]

    # Splitting one chunk preserves exact document core partition
    target_idx = 0
    children = split_chunk(chunks[target_idx], doc, cfg)
    assert len(children) == 2
    assert all(ch.split_depth == 1 and ch.parent_chunk_id == chunks[target_idx].chunk_id for ch in children)
    replaced = [*chunks[:target_idx], *children, *chunks[target_idx + 1 :]]
    ver_after_split = verify_core_partition(doc, replaced)
    assert ver_after_split.valid, ver_after_split.errors

    # Max split depth enforced
    grand_children = split_chunk(children[0], doc, cfg)
    with pytest.raises(ValueError, match="max_split_depth"):
        split_chunk(grand_children[0], doc, cfg)


def test_chunking_seeded_randomized_property_suite():
    rng = random.Random(20261205)
    vocab = [
        "Chốt", "phương án", "hệ thống", "Huy", "Lan", "Minh", "thứ Sáu",
        "hủy việc", "bỏ hạn", "kiểm thử", "điều kiện", "100 lượt", "🚀",
        unicodedata.normalize("NFD", "tiếng Việt"), "không lỗi,", "tạm dừng;",
    ]
    for trial in range(40):
        n_turns = rng.randint(1, 35)
        lines = []
        for t in range(n_turns):
            spk = rng.choice(["Lan", "Huy", "Minh", "Bình", None])
            n_words = rng.randint(1, 55)
            body = " ".join(rng.choices(vocab, k=n_words))
            if rng.random() < 0.12:
                body += " " + ("A" * rng.randint(80, 450))
            if spk:
                lines.append(f"{spk}: {body}")
            else:
                lines.append(body)
        doc = parse_transcript_v2("\n".join(lines))
        core_target = rng.choice([120, 200, 350, 600])
        overlap = rng.choice([0, 40, 100])
        cfg = ChunkingConfig(
            model_context_limit=2048,
            configured_input_limit=2048,
            system_prompt_tokens=150,
            schema_overhead_tokens=100,
            output_reserve_tokens=400,
            safety_margin_tokens=100,
            core_target_tokens=core_target,
            left_overlap_tokens=overlap,
            right_overlap_tokens=overlap,
            max_chunk_input_tokens=900,
        )
        chunks = chunk_transcript(doc, cfg)
        ver = verify_core_partition(doc, chunks)
        assert ver.valid, f"trial={trial} failed: {ver.errors}"
        # Every trigger character belongs to strictly 1 chunk's owns_span
        u_sample = rng.choice(doc.utterances)
        pos = rng.randint(0, len(u_sample.text) - 1)
        span = EvidenceSpan(
            utterance_id=u_sample.id,
            start_char=pos,
            end_char=pos + 1,
            quote=u_sample.text[pos : pos + 1],
            role="trigger",
            source_sha256=doc.raw_sha256,
        )
        owners = [c.chunk_id for c in chunks if c.owns_span(span)]
        assert len(owners) == 1, f"trial={trial} span owned by {len(owners)} chunks"


def test_max_2500_turns_chunking_performance_and_coverage():
    lines = [f"09:{i % 60:02d} | Lan | Trao đổi lượt {i} về phương án triển khai." for i in range(2500)]
    doc = parse_transcript_v2("\n".join(lines))
    assert len(doc.utterances) == 2500
    chunks = chunk_transcript(doc)
    assert len(chunks) > 5
    ver = verify_core_partition(doc, chunks)
    assert ver.valid, ver.errors


def test_work_budget_reservation_reconciliation_deadline_and_cancel():
    now_ns = [0]
    cancel = CancellationToken()
    budget = WorkBudget(
        BudgetConfig(
            max_provider_attempts=3,
            max_input_tokens_total=1000,
            max_output_tokens_total=500,
            max_repair_calls=1,
            deadline_s=10.0,
        ),
        clock_ns=lambda: now_ns[0],
        cancellation=cancel,
    )
    ri, ro = budget.reserve(est_input_tokens=400, est_output_tokens=200, stage="extraction")
    budget.reconcile(ri, ro, actual_input=350, actual_output=150)
    assert budget.input_tokens_used == 350
    assert budget.output_tokens_used == 150

    # Repair call quota enforced
    ri2, ro2 = budget.reserve(est_input_tokens=200, est_output_tokens=100, stage="repair")
    budget.reconcile(ri2, ro2)
    with pytest.raises(BudgetExhaustedError) as exc_rep:
        budget.reserve(est_input_tokens=100, est_output_tokens=50, stage="repair")
    assert exc_rep.value.reason_code == "max_repair_calls_exhausted"

    # Input token cap enforced
    with pytest.raises(BudgetExhaustedError) as exc_tok:
        budget.reserve(est_input_tokens=600, est_output_tokens=50, stage="extraction")
    assert exc_tok.value.reason_code == "max_input_tokens_exhausted"

    # Deadline enforced via monotonic clock
    now_ns[0] = 11_000_000_000
    with pytest.raises(BudgetExhaustedError) as exc_dl:
        budget.reserve(est_input_tokens=50, est_output_tokens=50, stage="extraction")
    assert exc_dl.value.reason_code == "timeout"

    # Cancellation enforced
    now_ns[0] = 1_000_000_000
    cancel.cancel("user_interrupt")
    with pytest.raises(BudgetExhaustedError) as exc_can:
        budget.reserve(est_input_tokens=50, est_output_tokens=50, stage="extraction")
    assert exc_can.value.reason_code == "cancelled"


def test_t02_cold_eyed_adversarial_regressions():
    # 1) Speaker colon followed by ' | ' inside utterance text must not misparse speaker
    doc = parse_transcript_v2("Lan: so sánh gói A | gói B trước thứ Sáu")
    assert doc.utterances[0].speaker_raw == "Lan"
    assert doc.utterances[0].text == "so sánh gói A | gói B trước thứ Sáu"
    assert doc.raw_text[doc.utterances[0].text_raw_start : doc.utterances[0].text_raw_end] == doc.utterances[0].text

    # 2) Whitespace-only speaker/timestamp in JSON turns normalized to None; bool start_ms rejected
    jdoc = parse_transcript_v2([{"order": 1, "speaker": "   ", "timestamp": "\t", "text": "Chốt phương án A."}])
    assert jdoc.utterances[0].speaker_raw is None
    assert jdoc.utterances[0].speaker_id is None
    assert jdoc.utterances[0].timestamp_raw is None
    with pytest.raises(ValueError, match="start_ms"):
        parse_transcript_v2([{"order": 1, "start_ms": True, "text": "Test"}])

    # 3) Forged TranscriptDocument where utterance text != raw_text slice is rejected
    bad_u = doc.utterances[0].model_copy(update={"text": "forged text"})
    with pytest.raises(ValidationError, match="does not match raw_text slice"):
        doc.model_copy(update={"utterances": [bad_u]})
        # Re-validate via model_validate
        type(doc).model_validate({**doc.model_dump(), "utterances": [bad_u.model_dump()]})

    # 4) 50-char accented speaker name under tight chunk budget terminates losslessly
    long_spk = "Nguyễn Thị Hồng Nhung — Phòng Pháp Chế Doanh Nghiệp"[:50]
    tdoc = parse_transcript_v2(f"{long_spk}: " + ("Chốt điều kiện kiểm thử. " * 20))
    tight_cfg = ChunkingConfig(
        model_context_limit=1024,
        configured_input_limit=1024,
        system_prompt_tokens=100,
        schema_overhead_tokens=50,
        output_reserve_tokens=200,
        safety_margin_tokens=50,
        core_target_tokens=120,
        left_overlap_tokens=60,
        right_overlap_tokens=60,
        max_chunk_input_tokens=200,
    )
    chunks = chunk_transcript(tdoc, tight_cfg)
    assert verify_core_partition(tdoc, chunks).valid
    children = split_chunk(chunks[0], tdoc, tight_cfg)
    assert verify_core_partition(tdoc, [*children, *chunks[1:]]).valid

