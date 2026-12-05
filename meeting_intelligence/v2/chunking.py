"""Token-aware overlapping chunker with lossless long-turn splitting.

Guarantees:
1. Union of core_segments across all chunks covers every character of every
   utterance in the document exactly once (no gaps, no duplicate ownership).
2. Token budget accounts for the entire serialized prompt (system prompt +
   schema overhead + speaker/ID wrapper + left/right overlap + core payload).
3. Bounded recursive split_chunk() preserves exact parent core ownership.
"""
from __future__ import annotations

import json
import re
from typing import Sequence

from pydantic import Field, model_validator

from .budget import ConservativeTokenCounter, TokenCounter
from .contracts import (
    ChunkWindow,
    StrictModel,
    TranscriptDocument,
    UtteranceSegment,
    UtteranceV2,
    sha256_canonical,
    stable_id,
)

# Split boundaries preserve every character by splitting right AFTER punctuation+trailing spaces.
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?…\n])(?:\s+|$)")
_CLAUSE_SPLIT_RE = re.compile(r"(?<=[;:,—–])(?:\s+|$)")


class ChunkingConfig(StrictModel):
    model_context_limit: int = Field(default=8192, ge=512)
    configured_input_limit: int = Field(default=4096, ge=256)
    system_prompt_tokens: int = Field(default=600, ge=0)
    schema_overhead_tokens: int = Field(default=300, ge=0)
    output_reserve_tokens: int = Field(default=1536, ge=64)
    safety_margin_tokens: int = Field(default=256, ge=0)
    core_target_tokens: int = Field(default=1200, ge=32)
    left_overlap_tokens: int = Field(default=200, ge=0)
    right_overlap_tokens: int = Field(default=200, ge=0)
    max_chunk_input_tokens: int = Field(default=2400, ge=64)
    max_split_depth: int = Field(default=2, ge=0, le=4)

    def available_payload_tokens(self) -> int:
        raw_cap = min(self.model_context_limit, self.configured_input_limit)
        avail = (
            raw_cap
            - self.system_prompt_tokens
            - self.schema_overhead_tokens
            - self.output_reserve_tokens
            - self.safety_margin_tokens
        )
        return min(avail, self.max_chunk_input_tokens)

    @model_validator(mode="after")
    def _validate_budgets(self) -> "ChunkingConfig":
        avail = self.available_payload_tokens()
        if avail < 64:
            raise ValueError(
                f"Available payload token budget ({avail}) is too small (<64); "
                "adjust context limits, prompt overhead, or output reserve."
            )
        return self


class PartitionVerification(StrictModel):
    valid: bool
    total_utterances: int
    total_chars: int
    owned_chars: int
    errors: list[str] = Field(default_factory=list)


def serialize_segment_payload(seg: UtteranceSegment, *, role: str) -> str:
    """Canonical compact JSON snippet representing one segment inside a request."""
    obj = {
        "role": role,
        "id": seg.utterance_id,
        "seg": seg.segment_index,
        "start": seg.start_char,
        "end": seg.end_char,
        "spk": seg.speaker_id,
        "text": seg.text,
    }
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))


def serialize_chunk_request(
    chunk_segments_left: Sequence[UtteranceSegment],
    chunk_segments_core: Sequence[UtteranceSegment],
    chunk_segments_right: Sequence[UtteranceSegment],
) -> str:
    speakers: dict[str, str] = {}
    for seg in (*chunk_segments_left, *chunk_segments_core, *chunk_segments_right):
        if seg.speaker_id and seg.speaker_raw and seg.speaker_id not in speakers:
            speakers[seg.speaker_id] = seg.speaker_raw
    payload = {
        "speakers": speakers,
        "left_context": [
            {
                "id": s.utterance_id,
                "seg": s.segment_index,
                "start": s.start_char,
                "end": s.end_char,
                "spk": s.speaker_id,
                "text": s.text,
            }
            for s in chunk_segments_left
        ],
        "core": [
            {
                "id": s.utterance_id,
                "seg": s.segment_index,
                "start": s.start_char,
                "end": s.end_char,
                "spk": s.speaker_id,
                "text": s.text,
            }
            for s in chunk_segments_core
        ],
        "right_context": [
            {
                "id": s.utterance_id,
                "seg": s.segment_index,
                "start": s.start_char,
                "end": s.end_char,
                "spk": s.speaker_id,
                "text": s.text,
            }
            for s in chunk_segments_right
        ],
    }
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


def _split_text_preserving_spans(text: str, base_offset: int, pattern: re.Pattern[str]) -> list[tuple[int, int]]:
    """Split text on regex boundaries into contiguous lossless half-open slices."""
    if not text:
        return []
    spans: list[tuple[int, int]] = []
    start = 0
    for m in pattern.finditer(text):
        end = m.end()
        if end > start:
            spans.append((base_offset + start, base_offset + end))
            start = end
    if start < len(text):
        spans.append((base_offset + start, base_offset + len(text)))
    return spans


def _hard_split_span(
    u: UtteranceV2,
    start: int,
    end: int,
    max_seg_tokens: int,
    counter: TokenCounter,
) -> list[tuple[int, int, bool]]:
    """Binary-search largest contiguous code-point prefix fitting within max_seg_tokens."""
    result: list[tuple[int, int, bool]] = []
    cur = start
    while cur < end:
        # Ensure at least 1 code point advances even under tight budget.
        lo = cur + 1
        hi = end
        best = cur + 1
        while lo <= hi:
            mid = (lo + hi) // 2
            seg = UtteranceSegment(
                segment_id=f"{u.id}#probe",
                utterance_id=u.id,
                utterance_order=u.order,
                segment_index=0,
                start_char=cur,
                end_char=mid,
                text=u.text[cur:mid],
                speaker_raw=u.speaker_raw,
                speaker_id=u.speaker_id,
                timestamp_raw=u.timestamp_raw,
                forced_hard_split=True,
            )
            toks = counter.count_text(serialize_segment_payload(seg, role="core"))
            if toks <= max_seg_tokens:
                best = mid
                lo = mid + 1
            else:
                hi = mid - 1
        # Try to align backward to a whitespace boundary if it keeps >= 50% of the chunk.
        if best < end:
            ws = u.text.rfind(" ", cur + max(1, (best - cur) // 2), best)
            if ws > cur:
                best = ws + 1
        result.append((cur, best, True))
        cur = best
    return result


def split_utterance_if_needed(
    u: UtteranceV2,
    max_seg_tokens: int,
    counter: TokenCounter,
) -> list[UtteranceSegment]:
    """Split a single utterance only if its serialized token count exceeds max_seg_tokens.

    Preserves 100% of characters with exact contiguous half-open offsets.
    """
    full_seg = UtteranceSegment(
        segment_id=f"{u.id}#0",
        utterance_id=u.id,
        utterance_order=u.order,
        segment_index=0,
        start_char=0,
        end_char=len(u.text),
        text=u.text,
        speaker_raw=u.speaker_raw,
        speaker_id=u.speaker_id,
        timestamp_raw=u.timestamp_raw,
        forced_hard_split=False,
    )
    min_probe = UtteranceSegment(
        segment_id=f"{u.id}#min",
        utterance_id=u.id,
        utterance_order=u.order,
        segment_index=0,
        start_char=0,
        end_char=1,
        text=u.text[:1],
        speaker_raw=u.speaker_raw,
        speaker_id=u.speaker_id,
        timestamp_raw=u.timestamp_raw,
    )
    min_overhead = counter.count_text(serialize_segment_payload(min_probe, role="core"))
    safe_cap = max(max_seg_tokens, min_overhead + 24)
    if counter.count_text(serialize_segment_payload(full_seg, role="core")) <= safe_cap:
        return [full_seg]

    def _fits(s: int, e: int) -> bool:
        probe = UtteranceSegment(
            segment_id=f"{u.id}#probe",
            utterance_id=u.id,
            utterance_order=u.order,
            segment_index=0,
            start_char=s,
            end_char=e,
            text=u.text[s:e],
            speaker_raw=u.speaker_raw,
            speaker_id=u.speaker_id,
            timestamp_raw=u.timestamp_raw,
        )
        return counter.count_text(serialize_segment_payload(probe, role="core")) <= safe_cap

    # Step 1: sentence boundaries -> clause boundaries -> hard split
    atomic_spans: list[tuple[int, int, bool]] = []
    for s_start, s_end in _split_text_preserving_spans(u.text, 0, _SENTENCE_SPLIT_RE):
        if _fits(s_start, s_end):
            atomic_spans.append((s_start, s_end, False))
            continue
        for c_start, c_end in _split_text_preserving_spans(u.text[s_start:s_end], s_start, _CLAUSE_SPLIT_RE):
            if _fits(c_start, c_end):
                atomic_spans.append((c_start, c_end, False))
            else:
                atomic_spans.extend(_hard_split_span(u, c_start, c_end, safe_cap, counter))

    # Step 2: greedily coalesce adjacent atomic spans while staying <= max_seg_tokens
    merged: list[tuple[int, int, bool]] = []
    for s, e, hard in atomic_spans:
        if not merged:
            merged.append((s, e, hard))
            continue
        prev_s, prev_e, prev_hard = merged[-1]
        if prev_e == s and _fits(prev_s, e):
            merged[-1] = (prev_s, e, prev_hard or hard)
        else:
            merged.append((s, e, hard))

    segments = [
        UtteranceSegment(
            segment_id=f"{u.id}#{idx}",
            utterance_id=u.id,
            utterance_order=u.order,
            segment_index=idx,
            start_char=s,
            end_char=e,
            text=u.text[s:e],
            speaker_raw=u.speaker_raw,
            speaker_id=u.speaker_id,
            timestamp_raw=u.timestamp_raw,
            forced_hard_split=hard,
        )
        for idx, (s, e, hard) in enumerate(merged)
    ]
    return segments


def _build_chunk_window(
    doc: TranscriptDocument,
    config: ChunkingConfig,
    counter: TokenCounter,
    *,
    chunk_index: int,
    left_segments: list[UtteranceSegment],
    core_segments: list[UtteranceSegment],
    right_segments: list[UtteranceSegment],
    split_depth: int = 0,
    parent_chunk_id: str | None = None,
) -> ChunkWindow:
    cfg_hash = sha256_canonical(config)
    range_key = "|".join(f"{s.utterance_id}:{s.start_char}-{s.end_char}" for s in core_segments)
    chunk_id = stable_id("chunk", doc.raw_sha256, cfg_hash, str(split_depth), range_key)

    core_json = serialize_chunk_request([], core_segments, [])
    full_json = serialize_chunk_request(left_segments, core_segments, right_segments)
    core_tokens = max(1, counter.count_text(core_json))
    full_payload_tokens = max(core_tokens, counter.count_text(full_json))
    context_tokens = max(0, full_payload_tokens - core_tokens)
    total_request_tokens = (
        config.system_prompt_tokens
        + config.schema_overhead_tokens
        + full_payload_tokens
    )
    return ChunkWindow(
        chunk_id=chunk_id,
        chunk_index=chunk_index,
        split_depth=split_depth,
        parent_chunk_id=parent_chunk_id,
        left_context=left_segments,
        core_segments=core_segments,
        right_context=right_segments,
        estimated_core_tokens=core_tokens,
        estimated_context_tokens=context_tokens,
        estimated_total_request_tokens=total_request_tokens,
        token_estimator_mode=counter.mode,
        token_count_is_exact=counter.is_exact,
    )


def chunk_transcript(
    doc: TranscriptDocument,
    config: ChunkingConfig | None = None,
    counter: TokenCounter | None = None,
) -> list[ChunkWindow]:
    """Partition a TranscriptDocument into token-budgeted overlapping ChunkWindows."""
    cfg = config or ChunkingConfig()
    tok = counter or ConservativeTokenCounter()
    avail_payload = cfg.available_payload_tokens()
    # Core payload budget must never exceed available payload budget.
    core_cap = min(cfg.core_target_tokens, avail_payload)
    # Leave room for JSON envelope overhead when sizing single segments.
    envelope_overhead = tok.count_text(serialize_chunk_request([], [], []))
    effective_seg_cap = max(32, core_cap - envelope_overhead)

    # 1. Expand utterances into token-safe segments (splitting long single turns losslessly).
    all_segments: list[UtteranceSegment] = []
    for u in doc.utterances:
        all_segments.extend(split_utterance_if_needed(u, effective_seg_cap, tok))

    # 2. Greedily pack disjoint contiguous core windows fitting within core_cap.
    core_groups: list[tuple[int, int]] = []  # (start_idx, end_idx_exclusive) into all_segments
    idx = 0
    n_seg = len(all_segments)
    while idx < n_seg:
        group_start = idx
        group_end = idx + 1
        while group_end < n_seg:
            cand = all_segments[group_start : group_end + 1]
            cand_tokens = tok.count_text(serialize_chunk_request([], cand, []))
            if cand_tokens <= core_cap:
                group_end += 1
            else:
                break
        core_groups.append((group_start, group_end))
        idx = group_end

    # 3. Attach left and right overlap segments within overlap budgets AND avail_payload.
    chunks: list[ChunkWindow] = []
    for c_idx, (g_start, g_end) in enumerate(core_groups):
        core = all_segments[g_start:g_end]
        left_ctx: list[UtteranceSegment] = []
        right_ctx: list[UtteranceSegment] = []

        if cfg.left_overlap_tokens > 0 and g_start > 0:
            left_acc = 0
            probe_left: list[UtteranceSegment] = []
            for j in range(g_start - 1, -1, -1):
                seg = all_segments[j]
                seg_tok = tok.count_text(serialize_segment_payload(seg, role="left_context"))
                if left_acc + seg_tok > cfg.left_overlap_tokens:
                    break
                trial_left = [seg, *probe_left]
                if tok.count_text(serialize_chunk_request(trial_left, core, right_ctx)) > avail_payload:
                    break
                probe_left = trial_left
                left_acc += seg_tok
            left_ctx = probe_left

        if cfg.right_overlap_tokens > 0 and g_end < n_seg:
            right_acc = 0
            probe_right: list[UtteranceSegment] = []
            for j in range(g_end, n_seg):
                seg = all_segments[j]
                seg_tok = tok.count_text(serialize_segment_payload(seg, role="right_context"))
                if right_acc + seg_tok > cfg.right_overlap_tokens:
                    break
                trial_right = [*probe_right, seg]
                if tok.count_text(serialize_chunk_request(left_ctx, core, trial_right)) > avail_payload:
                    break
                probe_right = trial_right
                right_acc += seg_tok
            right_ctx = probe_right

        chunks.append(
            _build_chunk_window(
                doc,
                cfg,
                tok,
                chunk_index=c_idx,
                left_segments=left_ctx,
                core_segments=core,
                right_segments=right_ctx,
                split_depth=0,
                parent_chunk_id=None,
            )
        )

    verification = verify_core_partition(doc, chunks)
    if not verification.valid:
        raise RuntimeError(f"Chunker violated core partition invariant: {verification.errors}")
    return chunks


def split_chunk(
    chunk: ChunkWindow,
    doc: TranscriptDocument,
    config: ChunkingConfig | None = None,
    counter: TokenCounter | None = None,
) -> list[ChunkWindow]:
    """Split a failed/overflowed chunk into 2 child chunks preserving exact core ownership."""
    cfg = config or ChunkingConfig()
    tok = counter or ConservativeTokenCounter()
    if chunk.split_depth >= cfg.max_split_depth:
        raise ValueError(f"Chunk {chunk.chunk_id} reached max_split_depth ({cfg.max_split_depth}).")

    core = list(chunk.core_segments)
    if len(core) == 1:
        # Split the single core segment in half by code points (preferring whitespace near midpoint).
        seg = core[0]
        if len(seg.text) < 2:
            raise ValueError(f"Cannot split 1-character segment {seg.segment_id}.")
        mid = len(seg.text) // 2
        ws = seg.text.rfind(" ", max(1, mid // 2), min(len(seg.text) - 1, mid + max(1, mid // 2)))
        cut = (ws + 1) if (0 < ws < len(seg.text) - 1) else mid
        left_core = [
            UtteranceSegment(
                segment_id=f"{seg.segment_id}.0",
                utterance_id=seg.utterance_id,
                utterance_order=seg.utterance_order,
                segment_index=seg.segment_index * 2,
                start_char=seg.start_char,
                end_char=seg.start_char + cut,
                text=seg.text[:cut],
                speaker_raw=seg.speaker_raw,
                speaker_id=seg.speaker_id,
                timestamp_raw=seg.timestamp_raw,
                forced_hard_split=True,
            )
        ]
        right_core = [
            UtteranceSegment(
                segment_id=f"{seg.segment_id}.1",
                utterance_id=seg.utterance_id,
                utterance_order=seg.utterance_order,
                segment_index=seg.segment_index * 2 + 1,
                start_char=seg.start_char + cut,
                end_char=seg.end_char,
                text=seg.text[cut:],
                speaker_raw=seg.speaker_raw,
                speaker_id=seg.speaker_id,
                timestamp_raw=seg.timestamp_raw,
                forced_hard_split=True,
            )
        ]
    else:
        split_at = len(core) // 2
        left_core = core[:split_at]
        right_core = core[split_at:]

    # Trim overlap if needed so child payloads stay within avail_payload.
    avail_payload = cfg.available_payload_tokens()

    def _fit_context(
        l_cand: list[UtteranceSegment],
        c_segs: list[UtteranceSegment],
        r_cand: list[UtteranceSegment],
    ) -> tuple[list[UtteranceSegment], list[UtteranceSegment]]:
        if tok.count_text(serialize_chunk_request(l_cand, c_segs, r_cand)) <= avail_payload:
            return l_cand, r_cand
        if tok.count_text(serialize_chunk_request(l_cand, c_segs, [])) <= avail_payload:
            return l_cand, []
        if tok.count_text(serialize_chunk_request([], c_segs, r_cand)) <= avail_payload:
            return [], r_cand
        return [], []

    left_ctx_1, right_ctx_1 = _fit_context(
        list(chunk.left_context[-1:]) if chunk.left_context else [],
        left_core,
        list(right_core[:1]) if cfg.right_overlap_tokens > 0 else [],
    )
    left_ctx_2, right_ctx_2 = _fit_context(
        list(left_core[-1:]) if cfg.left_overlap_tokens > 0 else [],
        right_core,
        list(chunk.right_context[:1]) if chunk.right_context else [],
    )

    child_1 = _build_chunk_window(
        doc,
        cfg,
        tok,
        chunk_index=chunk.chunk_index,
        left_segments=left_ctx_1,
        core_segments=left_core,
        right_segments=right_ctx_1,
        split_depth=chunk.split_depth + 1,
        parent_chunk_id=chunk.chunk_id,
    )
    child_2 = _build_chunk_window(
        doc,
        cfg,
        tok,
        chunk_index=chunk.chunk_index,
        left_segments=left_ctx_2,
        core_segments=right_core,
        right_segments=right_ctx_2,
        split_depth=chunk.split_depth + 1,
        parent_chunk_id=chunk.chunk_id,
    )
    return [child_1, child_2]


def verify_core_partition(doc: TranscriptDocument, chunks: Sequence[ChunkWindow]) -> PartitionVerification:
    """Verify exact lossless, non-overlapping, ordered core coverage of every utterance."""
    errors: list[str] = []
    by_utt: dict[str, list[tuple[int, int, str, str]]] = {u.id: [] for u in doc.utterances}
    prev_pos: tuple[int, int] = (0, -1)

    for chunk in chunks:
        for seg in chunk.core_segments:
            if seg.utterance_id not in by_utt:
                errors.append(f"Chunk {chunk.chunk_id} references unknown utterance {seg.utterance_id}.")
                continue
            cur_pos = (seg.utterance_order, seg.start_char)
            if cur_pos < prev_pos:
                errors.append(
                    f"Out-of-order core segment {seg.segment_id} ({cur_pos} < {prev_pos})."
                )
            prev_pos = cur_pos
            by_utt[seg.utterance_id].append((seg.start_char, seg.end_char, seg.text, chunk.chunk_id))

    total_chars = 0
    owned_chars = 0
    for u in doc.utterances:
        total_chars += len(u.text)
        spans = sorted(by_utt[u.id], key=lambda x: (x[0], x[1]))
        cursor = 0
        rebuilt: list[str] = []
        for s, e, txt, cid in spans:
            if s < cursor:
                errors.append(
                    f"Duplicate core ownership on {u.id} at [{s}:{e}] (cursor={cursor}, chunk={cid})."
                )
            elif s > cursor:
                errors.append(
                    f"Gap in core ownership on {u.id} at [{cursor}:{s}] (chunk={cid})."
                )
            if u.text[s:e] != txt:
                errors.append(f"Segment text mismatch on {u.id}[{s}:{e}] in chunk {cid}.")
            owned_chars += max(0, e - max(s, cursor))
            rebuilt.append(txt)
            cursor = max(cursor, e)
        if cursor != len(u.text):
            errors.append(f"Uncovered tail on {u.id}: covered={cursor} != len={len(u.text)}.")
        if "".join(rebuilt) != u.text:
            errors.append(f"Concatenated core segments do not equal original utterance {u.id}.")

    return PartitionVerification(
        valid=len(errors) == 0,
        total_utterances=len(doc.utterances),
        total_chars=total_chars,
        owned_chars=owned_chars,
        errors=errors,
    )
