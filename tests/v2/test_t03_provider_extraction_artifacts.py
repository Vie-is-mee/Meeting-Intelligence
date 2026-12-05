"""T03 tests: provider adapter, quarantine, trigger ownership, split/retry/cancel/resume."""
from __future__ import annotations

import pytest

from meeting_intelligence.v2.artifacts import ResumeMismatchError, RunManifestLock, RunStore, utc_now_iso
from meeting_intelligence.v2.budget import BudgetConfig, CancellationToken, WorkBudget
from meeting_intelligence.v2.chunking import ChunkingConfig, chunk_transcript, verify_core_partition
from meeting_intelligence.v2.contracts import sha256_text
from meeting_intelligence.v2.extraction import extract_document_events
from meeting_intelligence.v2.provider import (
    FakeProvider,
    LLMClientProvider,
    ProviderError,
    ProviderRequest,
    ReplayProvider,
    redact_detail,
)
from meeting_intelligence.v2.transcript import parse_transcript_v2


def _make_sample_doc():
    raw = "\n".join(
        [
            "09:00 | Lan | Chốt dùng hệ thống S nếu kiểm thử đạt 100 lượt.",
            "09:01 | Huy | Tôi nhận viết tài liệu web, hạn thứ Sáu.",
            "09:02 | Mai | Tôi nhận viết tài liệu mobile, hạn thứ Sáu.",
            "09:03 | Bình | Tôi xác nhận nhận tài liệu web thay Huy.",
        ]
    )
    return parse_transcript_v2(raw)


def test_real_provider_fails_closed_without_network_opt_in_and_redacts_secrets():
    prov = LLMClientProvider(allow_network=False)
    req = ProviderRequest(
        stage="extraction",
        scope_id="chunk_test",
        system_prompt="sys",
        user_prompt="usr",
        response_schema_name="Test",
        response_json_schema={"type": "object"},
        max_output_tokens=128,
        est_input_tokens=64,
    )
    with pytest.raises(ProviderError) as exc:
        prov.call(req)
    assert exc.value.error_code == "provider_error"
    assert prov.engine_mode == "llm_api"

    leaked = r"Bearer gsk_1234567890abcdef api_key=SECRET_XYZ C:\Users\Alice\secret.txt"
    clean = redact_detail(leaked)
    assert "gsk_" not in clean
    assert "SECRET_XYZ" not in clean
    assert "Alice" not in clean


def test_quarantine_invalid_ids_quotes_schema_and_trigger_ownership():
    doc = _make_sample_doc()
    cfg = ChunkingConfig(
        model_context_limit=2048,
        configured_input_limit=2048,
        system_prompt_tokens=100,
        schema_overhead_tokens=100,
        output_reserve_tokens=400,
        safety_margin_tokens=100,
        core_target_tokens=110,
        left_overlap_tokens=80,
        right_overlap_tokens=80,
        max_chunk_input_tokens=500,
    )
    chunks = chunk_transcript(doc, cfg)
    assert len(chunks) >= 2

    c0 = chunks[0]
    c1 = chunks[1]
    u0 = doc.utterances[0]
    seg_other = c1.core_segments[0]
    other_quote_len = min(15, len(seg_other.text))
    other_quote = seg_other.text[:other_quote_len]

    def handler(req: ProviderRequest, attempt: int):
        if req.scope_id == c0.chunk_id:
            return {
                "events": [
                    # 1. Valid core event
                    {
                        "kind": "decision",
                        "event_type": "conditional_agreement",
                        "topic_hint": "hệ thống S",
                        "speech_act": "conditional_agreement",
                        "trigger": {"utterance_id": u0.id, "quote": "Chốt dùng hệ thống S"},
                        "patches": [
                            {
                                "field": "condition",
                                "op": "set",
                                "value": "kiểm thử đạt 100 lượt",
                                "evidence": [{"utterance_id": u0.id, "quote": "nếu kiểm thử đạt 100 lượt"}],
                            }
                        ],
                        "content": "Dùng hệ thống S",
                    },
                    # 2. Invalid utterance ID -> quarantined
                    {
                        "kind": "action",
                        "event_type": "assignment",
                        "topic_hint": "fake",
                        "speech_act": "assignment",
                        "trigger": {"utterance_id": "L999", "quote": "không tồn tại"},
                    },
                    # 3. Valid utterance ID, fabricated quote -> quarantined
                    {
                        "kind": "action",
                        "event_type": "assignment",
                        "topic_hint": "fake quote",
                        "speech_act": "assignment",
                        "trigger": {"utterance_id": u0.id, "quote": "trích dẫn bịa đặt"},
                    },
                    # 4. Forbidden authority_verified -> quarantined
                    {
                        "kind": "decision",
                        "event_type": "agreement",
                        "topic_hint": "hệ thống S",
                        "speech_act": "authority_verified",
                        "trigger": {"utterance_id": u0.id, "quote": "Chốt dùng hệ thống S"},
                    },
                    # 5. Non-owner trigger lying in c1's core (c0's right overlap) -> non_owner_overlap (not core!)
                    {
                        "kind": "action",
                        "event_type": "assignment",
                        "topic_hint": "overlap task",
                        "speech_act": "assignment",
                        "trigger": {
                            "utterance_id": seg_other.utterance_id,
                            "start_char": seg_other.start_char,
                            "end_char": seg_other.start_char + other_quote_len,
                            "quote": other_quote,
                        },
                    },
                ]
            }
        return {"events": []}

    provider = FakeProvider(handler)
    budget = WorkBudget(BudgetConfig(max_provider_attempts=10, max_input_tokens_total=50_000, max_output_tokens_total=10_000))
    ledger = extract_document_events(doc, chunks, provider, budget, chunk_config=cfg)

    assert ledger.extraction_complete is True
    assert len(ledger.validated_envelopes) == 1
    assert ledger.validated_envelopes[0].event.topic_hint == "hệ thống S"
    # Invalid ID + fabricated quote + forbidden authority quarantined; never reach validated_envelopes!
    reasons = {q.reason_code for q in ledger.quarantined}
    assert "invalid_trigger_unknown_utterance_id" in reasons
    assert "invalid_trigger_quote_not_found" in reasons
    assert "forbidden_authority_claim" in reasons
    # Overlap trigger tracked separately if seg_other was in c0's right_context, or quarantined if out of scope
    if any(
        s.utterance_id == seg_other.utterance_id and s.start_char <= seg_other.start_char < s.end_char
        for s in c0.right_context
    ):
        assert len(ledger.non_owner_overlap_envelopes) == 1
    else:
        assert "out_of_chunk_scope" in reasons


def test_overflow_triggers_bounded_split_and_preserves_partition():
    doc = _make_sample_doc()
    cfg = ChunkingConfig(
        model_context_limit=4096,
        configured_input_limit=4096,
        system_prompt_tokens=100,
        schema_overhead_tokens=100,
        output_reserve_tokens=400,
        safety_margin_tokens=100,
        core_target_tokens=1000,
        left_overlap_tokens=50,
        right_overlap_tokens=50,
        max_chunk_input_tokens=1500,
        max_split_depth=2,
    )
    chunks = chunk_transcript(doc, cfg)
    assert len(chunks) == 1
    parent_id = chunks[0].chunk_id

    def handler(req: ProviderRequest, attempt: int):
        if req.scope_id == parent_id:
            raise ProviderError("context_overflow", "HTTP 400 context_length_exceeded", status_code=400)
        # Child chunks succeed cleanly
        return {"events": []}

    provider = FakeProvider(handler)
    budget = WorkBudget(BudgetConfig(max_provider_attempts=10, max_input_tokens_total=50_000, max_output_tokens_total=10_000))
    ledger = extract_document_events(doc, chunks, provider, budget, chunk_config=cfg)

    assert ledger.extraction_complete is True
    assert len(ledger.effective_chunks) == 2
    assert all(c.parent_chunk_id == parent_id and c.split_depth == 1 for c in ledger.effective_chunks)
    assert verify_core_partition(doc, ledger.effective_chunks).valid
    assert any(r.scope_id == parent_id and r.status == "context_overflow" for r in ledger.receipts)
    assert sum(1 for r in ledger.receipts if r.status == "ok") == 2


def test_retry_budget_exhaustion_and_cancellation_produce_partial_not_complete():
    doc = _make_sample_doc()
    cfg = ChunkingConfig(
        model_context_limit=2048,
        configured_input_limit=2048,
        system_prompt_tokens=100,
        schema_overhead_tokens=100,
        output_reserve_tokens=400,
        safety_margin_tokens=100,
        core_target_tokens=90,
        left_overlap_tokens=0,
        right_overlap_tokens=0,
        max_chunk_input_tokens=400,
    )
    chunks = chunk_transcript(doc, cfg)
    assert len(chunks) >= 3

    # 1) Retryable 429 on chunk 0 recovers on attempt 2; chunk 1 exhausts attempts budget -> partial!
    def handler(req: ProviderRequest, attempt: int):
        if req.scope_id == chunks[0].chunk_id and attempt == 1:
            raise ProviderError("rate_limited", "HTTP 429", status_code=429, retry_after_s=0.0, retryable=True)
        return {"events": []}

    provider = FakeProvider(handler)
    # Only 2 total provider attempts -> chunk 0 takes 2 attempts (429 + ok), remaining chunks budget_exhausted!
    budget = WorkBudget(BudgetConfig(max_provider_attempts=2, max_input_tokens_total=50_000, max_output_tokens_total=10_000))
    ledger = extract_document_events(doc, chunks, provider, budget, chunk_config=cfg, sleep_fn=lambda _: None)

    assert ledger.extraction_complete is False
    assert len(ledger.completed_chunk_ids) == 1
    assert len(ledger.failed_chunk_ids) == len(chunks) - 1
    assert ledger.stopped_reason == "max_provider_attempts_exhausted"
    assert any(r.status == "rate_limited" for r in ledger.receipts)
    assert any(r.status == "budget_exhausted" for r in ledger.receipts)

    # 2) Cooperative cancellation after chunk 0 stops remaining chunks with zero further calls
    cancel = CancellationToken()

    def cancel_handler(req: ProviderRequest, attempt: int):
        cancel.cancel("user_stop")
        return {"events": []}

    p2 = FakeProvider(cancel_handler)
    b2 = WorkBudget(BudgetConfig(max_provider_attempts=10, max_input_tokens_total=50_000, max_output_tokens_total=10_000), cancellation=cancel)
    ledger2 = extract_document_events(doc, chunks, p2, b2, chunk_config=cfg)
    assert ledger2.extraction_complete is False
    assert len(p2.calls) == 1
    assert ledger2.stopped_reason == "cancelled"
    assert any(r.status == "cancelled" for r in ledger2.receipts)


def test_crash_resume_skips_completed_chunks_and_rejects_hash_mismatch(tmp_path):
    doc = _make_sample_doc()
    cfg = ChunkingConfig(
        model_context_limit=2048,
        configured_input_limit=2048,
        system_prompt_tokens=100,
        schema_overhead_tokens=100,
        output_reserve_tokens=400,
        safety_margin_tokens=100,
        core_target_tokens=90,
        left_overlap_tokens=0,
        right_overlap_tokens=0,
        max_chunk_input_tokens=400,
    )
    chunks = chunk_transcript(doc, cfg)
    assert len(chunks) >= 2

    store = RunStore(tmp_path / "run_resume")
    lock = RunManifestLock(
        run_id="run_resume",
        created_utc=utc_now_iso(),
        engine="mock",
        model_id="fake_provider_v2",
        config_hash=sha256_text("cfg1"),
        code_version="v2.0",
        input_hash=doc.raw_sha256,
        requested_case_ids=[doc.meeting_id],
    )
    store.init_or_verify_lock(lock, allow_resume=False)

    # First run: chunk 0 succeeds, chunk 1 fails with non-retryable provider_error (simulated crash/stop)
    u0 = doc.utterances[0]

    def run1_handler(req: ProviderRequest, attempt: int):
        if req.scope_id == chunks[0].chunk_id:
            return {
                "events": [
                    {
                        "kind": "decision",
                        "event_type": "conditional_agreement",
                        "topic_hint": "hệ thống S",
                        "speech_act": "conditional_agreement",
                        "trigger": {"utterance_id": u0.id, "quote": "Chốt dùng hệ thống S"},
                        "content": "Dùng hệ thống S",
                    }
                ]
            }
        raise ProviderError("provider_error", "Simulated interruption", retryable=False)

    p1 = FakeProvider(run1_handler)
    b1 = WorkBudget(BudgetConfig(max_provider_attempts=10, max_input_tokens_total=50_000, max_output_tokens_total=10_000))
    l1 = extract_document_events(doc, chunks, p1, b1, chunk_config=cfg, store=store, config_hash=lock.config_hash)
    assert l1.extraction_complete is False
    assert chunks[0].chunk_id in l1.completed_chunk_ids

    # Resume with mismatched config_hash MUST raise ResumeMismatchError
    bad_lock = lock.model_copy(update={"config_hash": sha256_text("cfg2")})
    with pytest.raises(ResumeMismatchError):
        store.init_or_verify_lock(bad_lock, allow_resume=True)

    # Resume with exact matching lock skips chunk 0 (0 duplicate calls for chunk 0!) and finishes remaining chunks
    store.init_or_verify_lock(lock, allow_resume=True)
    p2 = FakeProvider(lambda req, attempt: {"events": []})
    b2 = WorkBudget(BudgetConfig(max_provider_attempts=10, max_input_tokens_total=50_000, max_output_tokens_total=10_000))
    l2 = extract_document_events(doc, chunks, p2, b2, chunk_config=cfg, store=store, config_hash=lock.config_hash)
    assert l2.extraction_complete is True
    assert chunks[0].chunk_id not in {c["scope_id"] for c in p2.calls}
    assert len(l2.validated_envelopes) == 1  # Restored from chunk 0 checkpoint!


def test_replay_provider_strict_hash_check():
    req = ProviderRequest(
        stage="extraction",
        scope_id="c1",
        system_prompt="sys",
        user_prompt="usr",
        response_schema_name="RawExtractionBatch",
        response_json_schema={"type": "object"},
        max_output_tokens=200,
        est_input_tokens=50,
    )
    rp = ReplayProvider({("extraction", "c1", req.input_hash()): {"events": []}})
    resp = rp.call(req)
    assert resp.engine_mode == "replay"
    assert resp.payload == {"events": []}

    # Altered prompt changes input_hash -> strict cache miss failure (no fallback)
    altered = req.model_copy(update={"user_prompt": "usr_modified"})
    with pytest.raises(ProviderError, match="Replay cache miss"):
        rp.call(altered)


def test_t03_cold_eyed_malformed_schema_output_truncated_and_path_traversal(tmp_path):
    doc = _make_sample_doc()
    cfg = ChunkingConfig(
        model_context_limit=4096,
        configured_input_limit=4096,
        system_prompt_tokens=100,
        schema_overhead_tokens=100,
        output_reserve_tokens=400,
        safety_margin_tokens=100,
        core_target_tokens=1000,
        left_overlap_tokens=0,
        right_overlap_tokens=0,
        max_chunk_input_tokens=1500,
    )
    chunks = chunk_transcript(doc, cfg)
    assert len(chunks) == 1
    parent_id = chunks[0].chunk_id

    # 1) Malformed extra-field payload rejected, retried once, quarantined if still bad
    p_bad = FakeProvider(lambda req, att: {"events": [], "unexpected_injection": True})
    b_bad = WorkBudget(BudgetConfig(max_provider_attempts=5, max_input_tokens_total=20_000, max_output_tokens_total=5_000))
    l_bad = extract_document_events(doc, chunks, p_bad, b_bad, chunk_config=cfg, max_retries_per_chunk=1)
    assert l_bad.extraction_complete is False
    assert len(p_bad.calls) == 2
    assert all(q.reason_code == "invalid_schema" for q in l_bad.quarantined)

    # 2) output_truncated reconciles actual output tokens (not 0) and splits chunk
    def trunc_handler(req: ProviderRequest, att: int):
        if req.scope_id == parent_id:
            raise ProviderError("output_truncated", "finish_reason=length")
        return {"events": []}

    p_trunc = FakeProvider(trunc_handler)
    b_trunc = WorkBudget(BudgetConfig(max_provider_attempts=10, max_input_tokens_total=20_000, max_output_tokens_total=5_000))
    l_trunc = extract_document_events(doc, chunks, p_trunc, b_trunc, chunk_config=cfg)
    assert l_trunc.extraction_complete is True
    assert b_trunc.output_tokens_used >= cfg.output_reserve_tokens

    # 3) RunStore rejects path traversal in write_artifact_json
    store = RunStore(tmp_path / "run_sec")
    with pytest.raises(ValueError, match="escapes run directory"):
        store.write_artifact_json("../outside.json", {"x": 1})

