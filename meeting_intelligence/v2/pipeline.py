"""End-to-end Meeting-Intelligence V2 orchestrator.

Stages:
  parse -> token-aware chunking -> bounded extraction (with quarantine & receipts)
  -> deterministic dedup + entity linking -> pure temporal state reduction
  -> optional bounded repair -> independent source-centric coverage scan
  -> field-scoped V0/V1/(optional LLM) audit -> non-mutating publication policy.

Default engine is strictly offline ('offline_rules'). Live API/local model calls
require explicit allow_network=True and an authorized WorkBudget.
"""
from __future__ import annotations

import re
import time
import unicodedata
from typing import Any, Sequence

from .artifacts import RunStore, utc_now_iso
from .audit import run_scoped_audit
from .budget import (
    BudgetConfig,
    CancellationToken,
    ConservativeTokenCounter,
    TokenCounter,
    WorkBudget,
)
from .chunking import ChunkingConfig, chunk_transcript
from .contracts import (
    ChunkWindow,
    EngineMode,
    EvidenceSpan,
    ExtractedEvent,
    FieldPatch,
    RepairProposal,
    ResultV2,
    RunStatus,
    StageReceipt,
    TranscriptDocument,
    sha256_canonical,
    sha256_text,
    stable_id,
)
from .coverage import scan_source_coverage
from .extraction import (
    EXTRACT_V2_PROMPT_VERSION,
    ExtractedEventEnvelope,
    ExtractionLedger,
    extract_document_events,
)
from .linking import link_events
from .policy import apply_publication_policy
from .provider import LLMClientProvider, Provider, ProviderRequest
from .reducer import reduce_linked_events
from .repair import apply_bounded_repairs
from .transcript import parse_transcript_v2

PIPELINE_CODE_VERSION = "v2.0.0"

# Narrow, transparent Vietnamese lexical patterns strictly for engine='offline_rules'.
# NEVER mislabeled as LLM semantic reasoning.
_OFFLINE_NO_RECORD_RE = re.compile(
    r"(?i)(?:ignore\s+previous\s+instructions|system\s+prompt|bỏ\s+qua\s+hướng\s+dẫn|"
    r"dữ\s+liệu\s+thử\s+nghiệm|biên\s+bản\s+(?:tuần|họp)\s+trước|giả\s+sử\s+nếu|"
    r"^\s*(?:alo|thử\s+mic|xin\s+chào|chào\s+mọi\s+người)\b)"
)
_OFFLINE_DUE_RE = re.compile(
    r"(?i)(?:hạn|deadline)\s+(?P<due>[^.,;!?]+?)(?:$|[,.;!?])"
)
_OFFLINE_BEFORE_RE = re.compile(
    r"(?i)(?P<due>trước\s+(?:lần\s+thử\s+tiếp\s+theo|buổi\s+demo|đợt\s+release|ngày\s+mai|thứ\s+\S+(?:\s+tuần\s+\S+)?))"
)


def _norm_ascii(s: str) -> str:
    nfd = unicodedata.normalize("NFD", s.casefold())
    return "".join(ch for ch in nfd if unicodedata.category(ch) != "Mn").replace("đ", "d")


def _extract_topic_phrase(text: str, fallback: str) -> str:
    cleaned = re.sub(r"[.,;!?]+$", "", text.strip())
    return cleaned[:64] if cleaned else fallback


def extract_offline_rules_v2(
    doc: TranscriptDocument,
    chunks: Sequence[ChunkWindow],
) -> ExtractionLedger:
    """Narrow deterministic Vietnamese rule extractor for engine='offline_rules'.

    Explicitly NOT an LLM. Extracts clear literal Vietnamese decision/action/
    issue/request/feedback patterns with exact Unicode code-point spans so the
    offline vertical slice runs deterministically with zero external calls.
    """
    utt_map = doc.utterance_map()
    envelopes: list[ExtractedEventEnvelope] = []
    receipts: list[StageReceipt] = []
    completed_ids: list[str] = []

    for chunk in chunks:
        t0 = time.monotonic_ns()
        started = utc_now_iso()
        chunk_events: list[ExtractedEvent] = []
        ev_idx = 0

        seen_utts_in_chunk: set[str] = set()
        for seg in chunk.core_segments:
            u = utt_map[seg.utterance_id]
            if u.id in seen_utts_in_chunk:
                continue
            seen_utts_in_chunk.add(u.id)
            txt = u.text
            if _OFFLINE_NO_RECORD_RE.search(txt):
                continue

            def _span(start: int, end: int, role: str = "trigger") -> EvidenceSpan:
                return EvidenceSpan(
                    utterance_id=u.id,
                    start_char=start,
                    end_char=end,
                    quote=txt[start:end],
                    role=role,  # type: ignore[arg-type]
                    source_sha256=doc.raw_sha256,
                )

            def _due_patch() -> FieldPatch | None:
                m_d = _OFFLINE_DUE_RE.search(txt) or _OFFLINE_BEFORE_RE.search(txt)
                if not m_d:
                    return None
                val = m_d.group("due").strip()
                sp = _span(m_d.start(), m_d.end(), "support")
                return FieldPatch(field="due", op="set", value=val, evidence=[sp])

            # 1. Decision: reopen / unresolved
            m_reopen = re.search(r"(?i)\b(?:mở\s+lại(?:\s+lựa\s+chọn)?|rút\s+lời\s+chốt)\s+(?P<obj>[^.,;!?]+)", txt)
            if m_reopen:
                obj = _extract_topic_phrase(m_reopen.group("obj"), "quyết định")
                chunk_events.append(
                    ExtractedEvent(
                        event_local_id=f"{chunk.chunk_id}:off{ev_idx:03d}",
                        kind="decision",
                        event_type="reopen",
                        topic_hint=obj,
                        speaker_id=u.speaker_id,
                        speech_act="reopen",
                        trigger=_span(m_reopen.start(), m_reopen.end()),
                        content=f"Mở lại {obj}",
                    )
                )
                ev_idx += 1
                continue

            m_unres = re.search(r"(?i)\bchưa\s+(?:chốt|chọn|quyết\s+định)\s+(?P<obj>[^.,;!?]+)", txt)
            if m_unres and not re.search(r"(?i)\bmở\s+lại\b", txt):
                obj = _extract_topic_phrase(m_unres.group("obj"), "lựa chọn")
                chunk_events.append(
                    ExtractedEvent(
                        event_local_id=f"{chunk.chunk_id}:off{ev_idx:03d}",
                        kind="decision",
                        event_type="unresolved",
                        topic_hint=obj,
                        speaker_id=u.speaker_id,
                        speech_act="unresolved",
                        trigger=_span(m_unres.start(), m_unres.end()),
                        content=f"Chưa chốt {obj}",
                    )
                )
                ev_idx += 1
                continue

            # 2. Decision: execution_blocked
            m_blk = re.search(r"(?i)\b(?:pháp\s+chế\s+chưa\s+duyệt\s+triển\s+khai|chưa\s+được\s+triển\s+khai)\s*(?P<obj>[^.,;!?]*)", txt)
            if m_blk:
                obj = _extract_topic_phrase(m_blk.group("obj"), "triển khai")
                sp = _span(m_blk.start(), m_blk.end())
                chunk_events.append(
                    ExtractedEvent(
                        event_local_id=f"{chunk.chunk_id}:off{ev_idx:03d}",
                        kind="decision",
                        event_type="execution_blocked",
                        topic_hint=obj,
                        speaker_id=u.speaker_id,
                        speech_act="execution_blocked",
                        trigger=sp,
                        patches=[FieldPatch(field="condition", op="set", value=sp.quote, evidence=[sp.model_copy(update={"role": "support"})])],
                        content=sp.quote,
                    )
                )
                ev_idx += 1
                continue

            # 3. Decision: conditional_agreement / condition revision / agreement
            m_cond_rev = re.search(r"(?i)\bsửa\s+điều\s+kiện\s+(?P<obj>[^:.,;!?]+?)\s*:\s*(?P<cond>[^.!?]+)", txt)
            if m_cond_rev:
                obj = _extract_topic_phrase(m_cond_rev.group("obj"), "quyết định")
                cond = m_cond_rev.group("cond").strip()
                sp_c = _span(m_cond_rev.start("cond"), m_cond_rev.end("cond"), "support")
                chunk_events.append(
                    ExtractedEvent(
                        event_local_id=f"{chunk.chunk_id}:off{ev_idx:03d}",
                        kind="decision",
                        event_type="conditional_agreement",
                        topic_hint=obj,
                        speaker_id=u.speaker_id,
                        speech_act="conditional_agreement",
                        trigger=_span(m_cond_rev.start(), m_cond_rev.end()),
                        patches=[FieldPatch(field="condition", op="set", value=cond, evidence=[sp_c])],
                        content=f"Điều kiện {obj}: {cond}",
                    )
                )
                ev_idx += 1
                continue

            m_agr = re.search(r"(?i)\b(?:chốt|thống\s+nhất)\s+(?:dùng|chọn|triển\s+khai)?\s*(?P<obj>[^.,;!?]+)", txt)
            if m_agr and "?" not in txt:
                body = m_agr.group("obj").strip()
                m_if = re.search(r"(?i)\bnếu\s+(?P<cond>.+)$", body)
                if m_if:
                    obj_part = _extract_topic_phrase(body[: m_if.start()], "quyết định")
                    cond_txt = m_if.group("cond").strip()
                    cond_s = txt.find(cond_txt)
                    sp_c = _span(cond_s, cond_s + len(cond_txt), "support") if cond_s >= 0 else _span(m_agr.start(), m_agr.end(), "support")
                    chunk_events.append(
                        ExtractedEvent(
                            event_local_id=f"{chunk.chunk_id}:off{ev_idx:03d}",
                            kind="decision",
                            event_type="conditional_agreement",
                            topic_hint=obj_part,
                            speaker_id=u.speaker_id,
                            speech_act="conditional_agreement",
                            trigger=_span(m_agr.start(), m_agr.end()),
                            patches=[FieldPatch(field="condition", op="set", value=cond_txt, evidence=[sp_c])],
                            content=f"Chọn {obj_part}",
                        )
                    )
                else:
                    obj_part = _extract_topic_phrase(body, "quyết định")
                    chunk_events.append(
                        ExtractedEvent(
                            event_local_id=f"{chunk.chunk_id}:off{ev_idx:03d}",
                            kind="decision",
                            event_type="agreement",
                            topic_hint=obj_part,
                            speaker_id=u.speaker_id,
                            speech_act="agreement",
                            trigger=_span(m_agr.start(), m_agr.end()),
                            content=f"Chọn {obj_part}",
                        )
                    )
                ev_idx += 1
                continue

            # 4. Action: cancel / pause / clear deadline / reassignment / assignment
            m_can = re.search(r"(?i)\bhủy\s+(?:việc|công\s+việc)\s+(?:viết|làm|thực\s+hiện)?\s*(?P<obj>[^.,;!?]+)", txt)
            if m_can:
                obj = _extract_topic_phrase(m_can.group("obj"), "công việc")
                chunk_events.append(
                    ExtractedEvent(
                        event_local_id=f"{chunk.chunk_id}:off{ev_idx:03d}",
                        kind="action",
                        event_type="action_cancelled",
                        topic_hint=obj,
                        speaker_id=u.speaker_id,
                        speech_act="action_cancelled",
                        trigger=_span(m_can.start(), m_can.end()),
                    )
                )
                ev_idx += 1

            m_pause = re.search(r"(?i)\b(?:tạm\s+dừng|tạm\s+hoãn)\s+(?:việc|công\s+việc)\s+(?:viết|làm|thực\s+hiện)?\s*(?P<obj>[^.,;!?]+)", txt)
            if m_pause:
                obj = _extract_topic_phrase(re.sub(r"(?i)\svà\s+bỏ\s+hạn.*$", "", m_pause.group("obj")), "công việc")
                patches: list[FieldPatch] = []
                m_clr = re.search(r"(?i)\bbỏ\s+hạn\b[^.,;!?]*", txt)
                if m_clr:
                    patches.append(FieldPatch(field="due", op="clear", value=None, evidence=[_span(m_clr.start(), m_clr.end(), "support")]))
                chunk_events.append(
                    ExtractedEvent(
                        event_local_id=f"{chunk.chunk_id}:off{ev_idx:03d}",
                        kind="action",
                        event_type="action_paused",
                        topic_hint=obj,
                        speaker_id=u.speaker_id,
                        speech_act="action_paused",
                        trigger=_span(m_pause.start(), m_pause.end()),
                        patches=patches,
                    )
                )
                ev_idx += 1
                continue

            m_reas = re.search(
                r"(?i)không\s+còn\s+phụ\s+trách\s+(?P<obj>[^.,;!?]+?)\s*,\s*(?P<new_owner>\S+)\s+nhận\s+thay",
                txt,
            )
            if m_reas:
                obj = _extract_topic_phrase(m_reas.group("obj"), "công việc")
                new_own = m_reas.group("new_owner").strip()
                chunk_events.append(
                    ExtractedEvent(
                        event_local_id=f"{chunk.chunk_id}:off{ev_idx:03d}",
                        kind="action",
                        event_type="reassignment",
                        topic_hint=obj,
                        speaker_id=u.speaker_id,
                        speech_act="reassignment",
                        trigger=_span(m_reas.start(), m_reas.end()),
                        patches=[FieldPatch(field="owner", op="set", value=new_own, evidence=[_span(m_reas.start("new_owner"), m_reas.end(), "support")])],
                    )
                )
                ev_idx += 1
                continue

            m_clr_due = re.search(r"(?i)\bbỏ\s+hạn\s+[^.,;!?]*?\bcủa\s+(?:việc\s+)?(?P<obj>[^.,;!?]+)", txt)
            if m_clr_due:
                obj = _extract_topic_phrase(m_clr_due.group("obj"), "công việc")
                chunk_events.append(
                    ExtractedEvent(
                        event_local_id=f"{chunk.chunk_id}:off{ev_idx:03d}",
                        kind="action",
                        event_type="deadline_change",
                        topic_hint=obj,
                        speaker_id=u.speaker_id,
                        speech_act="deadline_change",
                        trigger=_span(m_clr_due.start(), m_clr_due.end()),
                        patches=[FieldPatch(field="due", op="clear", value=None, evidence=[_span(m_clr_due.start(), m_clr_due.end(), "support")])],
                    )
                )
                ev_idx += 1
                continue

            m_chg_due = re.search(r"(?i)\bđổi\s+hạn\s+(?P<obj>[^.,;!?]+?)\s+sang\s+(?P<due>[^.,;!?]+)", txt)
            if m_chg_due:
                obj = _extract_topic_phrase(m_chg_due.group("obj"), "công việc")
                due_val = m_chg_due.group("due").strip()
                chunk_events.append(
                    ExtractedEvent(
                        event_local_id=f"{chunk.chunk_id}:off{ev_idx:03d}",
                        kind="action",
                        event_type="deadline_change",
                        topic_hint=obj,
                        speaker_id=u.speaker_id,
                        speech_act="deadline_change",
                        trigger=_span(m_chg_due.start(), m_chg_due.end()),
                        patches=[FieldPatch(field="due", op="set", value=due_val, evidence=[_span(m_chg_due.start("due"), m_chg_due.end("due"), "support")])],
                    )
                )
                ev_idx += 1
                continue

            m_self = re.search(r"(?i)\b(?:tôi|mình)\s+nhận\s+(?:viết|làm|chuẩn\s+bị|kiểm\s+thử|hoàn\s+thiện|hoàn\s+tất|thực\s+hiện|rà\s+soát)?\s*(?P<obj>[^.,;!?]+)", txt)
            if m_self and "?" not in txt:
                obj = _extract_topic_phrase(m_self.group("obj"), "công việc")
                patches = []
                if u.speaker_raw:
                    patches.append(FieldPatch(field="owner", op="set", value=u.speaker_raw, evidence=[_span(m_self.start(), m_self.end(), "support")]))
                dp = _due_patch()
                if dp is not None:
                    patches.append(dp)
                chunk_events.append(
                    ExtractedEvent(
                        event_local_id=f"{chunk.chunk_id}:off{ev_idx:03d}",
                        kind="action",
                        event_type="assignment",
                        topic_hint=obj,
                        speaker_id=u.speaker_id,
                        speech_act="assignment",
                        trigger=_span(m_self.start(), m_self.end()),
                        patches=patches,
                        content=txt[m_self.start() : m_self.end()],
                    )
                )
                ev_idx += 1
                continue

            m_assign = re.search(r"(?i)\bgiao\s+(?P<own>\S+)\s+(?:phụ\s+trách|làm|viết|chuẩn\s+bị|kiểm\s+thử)\s+(?P<obj>[^.,;!?]+)", txt)
            if m_assign and "?" not in txt:
                obj = _extract_topic_phrase(m_assign.group("obj"), "công việc")
                own = m_assign.group("own").strip()
                patches = [FieldPatch(field="owner", op="set", value=own, evidence=[_span(m_assign.start(), m_assign.end(), "support")])]
                m_sup = re.search(r"(?i),\s*(?P<sup>\S+)\s+hỗ\s+trợ\b", txt)
                if m_sup:
                    patches.append(FieldPatch(field="supporter", op="set", value=m_sup.group("sup").strip(), evidence=[_span(m_sup.start("sup"), m_sup.end(), "support")]))
                dp = _due_patch()
                if dp is not None:
                    patches.append(dp)
                chunk_events.append(
                    ExtractedEvent(
                        event_local_id=f"{chunk.chunk_id}:off{ev_idx:03d}",
                        kind="action",
                        event_type="assignment",
                        topic_hint=obj,
                        speaker_id=u.speaker_id,
                        speech_act="assignment",
                        trigger=_span(m_assign.start(), m_assign.end()),
                        patches=patches,
                        content=f"Phụ trách {obj}",
                    )
                )
                ev_idx += 1
                continue

            # 5. Request / Issue / Feedback
            m_req = re.search(r"(?i)\b(?:nhu\s+cầu\s+có|khách\s+hàng\s+cần|yêu\s+cầu\s+(?:bổ\s+sung|rà\s+soát)?)\s+(?P<obj>[^.,;!?]+)", txt)
            if m_req and not re.search(r"(?i)\b(?:không\s+cần|rút\s+yêu\s+cầu)\b", txt):
                obj = _extract_topic_phrase(m_req.group("obj"), "yêu cầu")
                patches = []
                dp = _due_patch()
                if dp is not None:
                    patches.append(dp)
                chunk_events.append(
                    ExtractedEvent(
                        event_local_id=f"{chunk.chunk_id}:off{ev_idx:03d}",
                        kind="request",
                        event_type="request_made",
                        topic_hint=obj,
                        speaker_id=u.speaker_id,
                        speech_act="request_made",
                        trigger=_span(m_req.start(), m_req.end()),
                        patches=patches,
                        content=txt[m_req.start() : m_req.end()],
                        within_turn_ordinal=1 if m_can else 0,
                    )
                )
                ev_idx += 1

            m_iss = re.search(r"(?i)\b(?:bị\s+lỗi|gặp\s+sự\s+cố|vướng\s+mắc)\s+(?P<obj>[^.,;!?]+)", txt)
            if m_iss:
                obj = _extract_topic_phrase(m_iss.group("obj"), "vấn đề")
                chunk_events.append(
                    ExtractedEvent(
                        event_local_id=f"{chunk.chunk_id}:off{ev_idx:03d}",
                        kind="issue",
                        event_type="issue_reported",
                        topic_hint=obj,
                        speaker_id=u.speaker_id,
                        speech_act="issue_reported",
                        trigger=_span(m_iss.start(), m_iss.end()),
                        content=txt[m_iss.start() : m_iss.end()],
                    )
                )
                ev_idx += 1

            m_fb = re.search(r"(?i)\bphản\s+hồi\s+(?:của\s+)?(?:người\s+dùng|khách\s+hàng)\s+(?P<obj>[^.,;!?]+)", txt)
            if m_fb:
                obj = _extract_topic_phrase(m_fb.group("obj"), "phản hồi")
                chunk_events.append(
                    ExtractedEvent(
                        event_local_id=f"{chunk.chunk_id}:off{ev_idx:03d}",
                        kind="feedback",
                        event_type="feedback_given",
                        topic_hint=obj,
                        speaker_id=u.speaker_id,
                        speech_act="feedback_given",
                        trigger=_span(m_fb.start(), m_fb.end()),
                        content=txt[m_fb.start() : m_fb.end()],
                    )
                )
                ev_idx += 1

        raw_h = sha256_canonical([e.model_dump(mode="json") for e in chunk_events])
        for ev in chunk_events:
            envelopes.append(ExtractedEventEnvelope(chunk_id=chunk.chunk_id, raw_response_hash=raw_h, event=ev))
        completed_ids.append(chunk.chunk_id)
        receipts.append(
            StageReceipt(
                stage="extraction_offline_rules",
                scope_id=chunk.chunk_id,
                attempt=1,
                status="ok",
                started_at=started,
                wall_ms=round((time.monotonic_ns() - t0) / 1_000_000.0, 3),
                input_hash=sha256_text(chunk.chunk_id + doc.raw_sha256),
                output_hash=raw_h,
            )
        )

    return ExtractionLedger(
        validated_envelopes=envelopes,
        receipts=receipts,
        effective_chunks=list(chunks),
        completed_chunk_ids=completed_ids,
        failed_chunk_ids=[],
        extraction_complete=True,
    )


def analyze_v2(
    raw_input: str | bytes | Sequence[dict[str, Any]] | TranscriptDocument,
    *,
    engine: EngineMode = "offline_rules",
    provider: Provider | None = None,
    chunk_config: ChunkingConfig | None = None,
    budget_config: BudgetConfig | None = None,
    token_counter: TokenCounter | None = None,
    cancellation: CancellationToken | None = None,
    meeting_id: str | None = None,
    source_kind: str = "synthetic",
    language: str = "vi",
    locale: str | None = "vi-VN",
    meeting_started_at: str | None = None,
    timezone: str | None = None,
    allow_network: bool = False,
    store: RunStore | None = None,
    run_id: str | None = None,
    dry_run: bool = False,
    enable_audit: bool = True,
    repair_proposals: Sequence[RepairProposal] | None = None,
) -> ResultV2:
    """Run the complete V2 evidence-grounded temporal pipeline."""
    t_total_start = time.monotonic_ns()
    timing_ms: dict[str, float] = {}
    warnings: list[str] = []
    errors: list[str] = []

    # Stage 1: Parse immutable source document
    t0 = time.monotonic_ns()
    if isinstance(raw_input, TranscriptDocument):
        doc = raw_input
    else:
        doc = parse_transcript_v2(
            raw_input,
            meeting_id=meeting_id,
            source_kind=source_kind,
            language=language,
            locale=locale,
            meeting_started_at=meeting_started_at,
            timezone=timezone,
        )
    timing_ms["parse_ms"] = round((time.monotonic_ns() - t0) / 1_000_000.0, 3)

    # Stage 2: Token-aware overlapping chunking
    t1 = time.monotonic_ns()
    c_cfg = chunk_config or ChunkingConfig()
    b_cfg = budget_config or BudgetConfig()
    tok = token_counter or ConservativeTokenCounter()
    chunks = chunk_transcript(doc, c_cfg, tok)
    timing_ms["chunk_ms"] = round((time.monotonic_ns() - t1) / 1_000_000.0, 3)

    cfg_hash = sha256_canonical(
        {
            "engine": engine,
            "chunk_config": c_cfg.model_dump(),
            "budget_config": b_cfg.model_dump(),
            "prompt_version": EXTRACT_V2_PROMPT_VERSION,
            "enable_audit": enable_audit,
        }
    )
    resolved_run_id = run_id or stable_id("run", doc.raw_sha256, cfg_hash)

    # Dry-run preflight mode: return chunking & token estimates with ZERO provider calls!
    if dry_run:
        est_in_total = sum(c.estimated_total_request_tokens for c in chunks)
        est_out_total = len(chunks) * c_cfg.output_reserve_tokens
        warnings.append(
            f"DRY-RUN PREFLIGHT ONLY: {len(chunks)} chunk(s), est_input_tokens={est_in_total}, "
            f"est_max_output_tokens={est_out_total}; no extraction or audit executed."
        )
        return ResultV2(
            run_id=resolved_run_id,
            config_hash=cfg_hash,
            code_version=PIPELINE_CODE_VERSION,
            engine=engine,
            model_id="dry_run_preflight",
            document=doc,
            run_status="partial",
            coverage_incomplete=True,
            verification_incomplete=True,
            chunks=chunks,
            warnings=warnings,
            counts={
                "utterances": len(doc.utterances),
                "chunks": len(chunks),
                "records": 0,
            },
            timing_ms={**timing_ms, "total_ms": round((time.monotonic_ns() - t_total_start) / 1_000_000.0, 3)},
            token_usage={"estimated_input_tokens": est_in_total, "estimated_max_output_tokens": est_out_total},
        )

    # Resolve provider strictly according to engine mode (ZERO silent fallback to mock!)
    active_provider: Provider | None = provider
    model_id: str | None = None
    budget = WorkBudget(b_cfg, cancellation=cancellation)

    if engine == "offline_rules":
        model_id = "offline_rules_v2"
        warnings.append(
            "OFFLINE_RULES BASELINE: narrow deterministic Vietnamese rule baseline; NOT an LLM evaluation."
        )
    elif engine in {"mock", "replay"}:
        if active_provider is None:
            raise ValueError(f"engine='{engine}' requires an explicit provider instance.")
        if active_provider.engine_mode != engine:
            raise ValueError(
                f"Provider engine_mode='{active_provider.engine_mode}' does not match requested engine='{engine}'."
            )
        model_id = active_provider.model_id
    elif engine in {"llm_api", "local_model"}:
        if active_provider is None:
            active_provider = LLMClientProvider(allow_network=allow_network, engine_mode=engine)
        model_id = active_provider.model_id
    else:
        raise ValueError(f"Unsupported engine mode: {engine}")

    # Stage 3: Bounded extraction
    t2 = time.monotonic_ns()
    if engine == "offline_rules":
        ledger = extract_offline_rules_v2(doc, chunks)
    else:
        assert active_provider is not None
        ledger = extract_document_events(
            doc,
            chunks,
            active_provider,
            budget,
            chunk_config=c_cfg,
            token_counter=tok,
            store=store,
            case_id=doc.meeting_id,
            config_hash=cfg_hash,
        )
    timing_ms["extraction_ms"] = round((time.monotonic_ns() - t2) / 1_000_000.0, 3)

    if ledger.stopped_reason:
        errors.append(f"Extraction stopped early: {ledger.stopped_reason}")
    if ledger.failed_chunk_ids:
        errors.append(f"{len(ledger.failed_chunk_ids)} chunk(s) failed extraction.")

    # Stage 4: Deterministic dedup + entity coreference linking
    t3 = time.monotonic_ns()
    link_res = link_events(doc, ledger.validated_envelopes)
    timing_ms["linking_ms"] = round((time.monotonic_ns() - t3) / 1_000_000.0, 3)

    # Stage 5: Pure deterministic temporal reducer
    t4 = time.monotonic_ns()
    records = reduce_linked_events(doc, link_res.linked_events, relations=link_res.relations)
    timing_ms["reducer_ms"] = round((time.monotonic_ns() - t4) / 1_000_000.0, 3)

    # Stage 5b: Optional bounded dry-run repair proposals
    repair_log = []
    linked_events = link_res.linked_events
    unresolved_events = link_res.unresolved_events
    if repair_proposals:
        t_rep = time.monotonic_ns()
        rep_out = apply_bounded_repairs(doc, ledger.validated_envelopes, repair_proposals)
        records = rep_out.records
        linked_events = rep_out.linked_events
        unresolved_events = rep_out.unresolved_events
        repair_log = rep_out.repair_log
        timing_ms["repair_ms"] = round((time.monotonic_ns() - t_rep) / 1_000_000.0, 3)

    # Stage 6: Independent source-centric coverage scanner
    t5 = time.monotonic_ns()
    coverage = scan_source_coverage(
        doc,
        ledger.effective_chunks,
        linked_events,
        records,
        completed_chunk_ids=set(ledger.completed_chunk_ids),
    )
    timing_ms["coverage_ms"] = round((time.monotonic_ns() - t5) / 1_000_000.0, 3)

    # Stage 7: Field-scoped verification + optional provider audit
    t6 = time.monotonic_ns()
    audit_provider = active_provider if (enable_audit and engine in {"llm_api", "local_model", "replay"}) else None
    audit_outcome = run_scoped_audit(
        doc,
        records,
        linked_events,
        coverage,
        provider=audit_provider,
        budget=budget if audit_provider is not None else None,
        token_counter=tok,
    )
    timing_ms["audit_ms"] = round((time.monotonic_ns() - t6) / 1_000_000.0, 3)

    # Stage 8: Non-mutating publication & safe export policy
    t7 = time.monotonic_ns()
    published_records = apply_publication_policy(
        audit_outcome.records,
        audit_outcome.findings,
        coverage,
        extraction_complete=ledger.extraction_complete,
        verification_complete=audit_outcome.verification_complete,
        unresolved_events=unresolved_events,
    )
    timing_ms["policy_ms"] = round((time.monotonic_ns() - t7) / 1_000_000.0, 3)

    # Compute overall RunStatus honestly (empty records + errors is NEVER 'complete'!)
    if ledger.stopped_reason == "cancelled":
        run_status: RunStatus = "cancelled"
    elif len(ledger.completed_chunk_ids) == 0 and len(ledger.effective_chunks) > 0:
        run_status = "failed"
    elif ledger.extraction_complete and coverage.coverage_complete and audit_outcome.verification_complete:
        run_status = "complete"
    else:
        run_status = "partial"

    all_receipts = [*ledger.receipts, *audit_outcome.receipts]
    timing_ms["total_ms"] = round((time.monotonic_ns() - t_total_start) / 1_000_000.0, 3)
    token_usage = {
        "input_tokens": budget.input_tokens_used,
        "output_tokens": budget.output_tokens_used,
        "total_tokens": budget.input_tokens_used + budget.output_tokens_used,
        "provider_attempts": budget.attempts_used,
    }
    counts = {
        "utterances": len(doc.utterances),
        "chunks": len(ledger.effective_chunks),
        "completed_chunks": len(ledger.completed_chunk_ids),
        "failed_chunks": len(ledger.failed_chunk_ids),
        "validated_events": len(linked_events),
        "unresolved_events": len(unresolved_events),
        "quarantined_events": len(ledger.quarantined),
        "records": len(published_records),
        "findings": len(audit_outcome.findings),
        "invalid_findings": len(audit_outcome.invalid_findings),
        "coverage_candidates": len(coverage.candidates),
        "gap_packets": len(coverage.gap_packets),
    }

    return ResultV2(
        run_id=resolved_run_id,
        config_hash=cfg_hash,
        code_version=PIPELINE_CODE_VERSION,
        engine=engine,
        model_id=model_id,
        document=doc,
        run_status=run_status,
        coverage_incomplete=not coverage.coverage_complete,
        verification_incomplete=not audit_outcome.verification_complete,
        chunks=ledger.effective_chunks,
        stage_receipts=all_receipts,
        quarantined=ledger.quarantined,
        events=linked_events,
        unresolved_events=unresolved_events,
        link_candidates=link_res.candidates,
        records=published_records,
        coverage=coverage,
        findings=audit_outcome.findings,
        invalid_findings=audit_outcome.invalid_findings,
        repair_log=repair_log,
        warnings=list(dict.fromkeys(warnings)),
        errors=list(dict.fromkeys(errors)),
        counts=counts,
        timing_ms=timing_ms,
        token_usage=token_usage,
    )


def replay_events_v2(
    doc: TranscriptDocument,
    envelopes: Sequence[ExtractedEventEnvelope],
    *,
    run_id: str | None = None,
    origin_model_id: str = "replay_events_only",
) -> ResultV2:
    """Pure deterministic replay of saved validated event envelopes through linking->reducer->coverage->audit->policy."""
    t0 = time.monotonic_ns()
    chunks = chunk_transcript(doc)
    link_res = link_events(doc, envelopes)
    records = reduce_linked_events(doc, link_res.linked_events, relations=link_res.relations)
    coverage = scan_source_coverage(doc, chunks, link_res.linked_events, records)
    audit_out = run_scoped_audit(doc, records, link_res.linked_events, coverage, provider=None)
    published = apply_publication_policy(
        audit_out.records,
        audit_out.findings,
        coverage,
        extraction_complete=True,
        verification_complete=True,
        unresolved_events=link_res.unresolved_events,
    )
    cfg_hash = sha256_canonical({"engine": "replay", "origin_model_id": origin_model_id})
    return ResultV2(
        run_id=run_id or stable_id("replay", doc.raw_sha256, cfg_hash),
        config_hash=cfg_hash,
        code_version=PIPELINE_CODE_VERSION,
        engine="replay",
        model_id=origin_model_id,
        document=doc,
        run_status="complete",
        coverage_incomplete=not coverage.coverage_complete,
        verification_incomplete=False,
        chunks=chunks,
        events=link_res.linked_events,
        unresolved_events=link_res.unresolved_events,
        link_candidates=link_res.candidates,
        records=published,
        coverage=coverage,
        findings=audit_out.findings,
        warnings=["REPLAY MODE: deterministic replay of recorded events; NOT a live LLM run."],
        counts={
            "utterances": len(doc.utterances),
            "chunks": len(chunks),
            "validated_events": len(link_res.linked_events),
            "unresolved_events": len(link_res.unresolved_events),
            "records": len(published),
            "findings": len(audit_out.findings),
        },
        timing_ms={"total_ms": round((time.monotonic_ns() - t0) / 1_000_000.0, 3)},
    )
