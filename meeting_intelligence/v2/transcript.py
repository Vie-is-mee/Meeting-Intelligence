"""Immutable source transcript parser and exact Unicode span validator.

Preserves raw source bytes/characters untouched; NFC normalization is stored
strictly in UtteranceV2.shadow_nfc for retrieval, never as authoritative text.
"""
from __future__ import annotations

import re
import unicodedata
from typing import Any, Sequence

from .contracts import (
    EvidenceSpan,
    PARSER_VERSION,
    SpanRole,
    TranscriptDocument,
    UtteranceV2,
    sha256_text,
    stable_id,
)

DEFAULT_MAX_UTTERANCES = 2500
DEFAULT_MAX_BYTES = 2_000_000  # 2 MB UTF-8

_ID_PREFIX_RE = re.compile(r"^L\d{3,}\s*[|:]\s*")
_TIME_PREFIX_RE = re.compile(r"^(?P<time>\d{1,2}:\d{2}(?::\d{2})?)\s*[|\-–]\s*(?P<rest>.+)$")
_SPEAKER_COLON_RE = re.compile(r"^(?P<speaker>[^:|]{1,50})\s*:\s*(?P<text>.+)$")
_NUMERIC_ONLY_RE = re.compile(r"^\d{1,2}$")
_LINE_RE = re.compile(r"[^\r\n]*(?:\r\n|\r|\n)?")


class SpanResolutionError(ValueError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def _normalize_speaker_key(name: str) -> str:
    nfc = unicodedata.normalize("NFC", name)
    return " ".join(nfc.casefold().split())


def _build_char_to_byte_map(text: str) -> list[int]:
    """Map each Unicode code-point index 0..len(text) to UTF-8 byte offset."""
    offsets = [0] * (len(text) + 1)
    acc = 0
    for idx, ch in enumerate(text):
        acc += len(ch.encode("utf-8"))
        offsets[idx + 1] = acc
    return offsets


def _parse_line_metadata(line_raw: str, line_start: int) -> tuple[str | None, str | None, str, int, int] | None:
    """Return (timestamp_raw, speaker_raw, text, text_raw_start, text_raw_end) or None if blank.

    Guarantees raw_text[text_raw_start:text_raw_end] == text verbatim.
    """
    # Trim leading/trailing whitespace on the line while preserving exact slice offsets.
    stripped_leading = len(line_raw) - len(line_raw.lstrip())
    stripped_trailing = len(line_raw) - len(line_raw.rstrip())
    core_start = line_start + stripped_leading
    core_end = line_start + len(line_raw) - stripped_trailing
    if core_end <= core_start:
        return None
    segment = line_raw[stripped_leading : len(line_raw) - stripped_trailing]
    cursor = core_start

    # Strip untrusted user-supplied L001| / L001: prefix.
    m_id = _ID_PREFIX_RE.match(segment)
    if m_id:
        cursor += m_id.end()
        segment = segment[m_id.end() :]
        lead = len(segment) - len(segment.lstrip())
        cursor += lead
        segment = segment[lead:]

    if not segment:
        return None

    timestamp_raw: str | None = None
    speaker_raw: str | None = None

    m_time = _TIME_PREFIX_RE.match(segment)
    if m_time:
        timestamp_raw = m_time.group("time")
        rest_start = m_time.start("rest")
        cursor += rest_start
        segment = segment[rest_start:]
        lead = len(segment) - len(segment.lstrip())
        cursor += lead
        segment = segment[lead:]

    # Support '09:00 | Lan | text' and 'Lan | text' (speaker in pipe format never contains ':').
    if " | " in segment:
        sep_idx = segment.find(" | ")
        cand_speaker = segment[:sep_idx].strip()
        rest_after = segment[sep_idx + 3 :]
        rest_lead = len(rest_after) - len(rest_after.lstrip())
        rest_trimmed = rest_after.strip()
        if cand_speaker and ":" not in cand_speaker and len(cand_speaker) <= 50 and rest_trimmed:
            speaker_raw = cand_speaker
            cursor += sep_idx + 3 + rest_lead
            text_len = len(rest_trimmed)
            return timestamp_raw, speaker_raw, rest_trimmed, cursor, cursor + text_len
    m_spk = _SPEAKER_COLON_RE.match(segment)
    if m_spk and not _NUMERIC_ONLY_RE.match(m_spk.group("speaker").strip()):
        cand_speaker = m_spk.group("speaker").strip()
        rest_start = m_spk.start("text")
        rest_raw = segment[rest_start:]
        rest_lead = len(rest_raw) - len(rest_raw.lstrip())
        rest_trimmed = rest_raw.strip()
        if cand_speaker and rest_trimmed:
            speaker_raw = cand_speaker
            cursor += rest_start + rest_lead
            return timestamp_raw, speaker_raw, rest_trimmed, cursor, cursor + len(rest_trimmed)

    text_trimmed = segment.strip()
    if not text_trimmed:
        return None
    lead = len(segment) - len(segment.lstrip())
    cursor += lead
    return timestamp_raw, speaker_raw, text_trimmed, cursor, cursor + len(text_trimmed)


def _assign_speaker_id(
    speaker_raw: str | None,
    speaker_registry: dict[str, str],
    speaker_aliases: dict[str, str],
) -> str | None:
    if not speaker_raw:
        return None
    norm = _normalize_speaker_key(speaker_raw)
    if norm in speaker_aliases:
        return speaker_aliases[norm]
    if speaker_raw in speaker_aliases:
        return speaker_aliases[speaker_raw]
    if norm not in speaker_registry:
        speaker_registry[norm] = f"p{len(speaker_registry) + 1:02d}"
    return speaker_registry[norm]


def parse_transcript_v2(
    raw: str | bytes | Sequence[dict[str, Any]],
    *,
    meeting_id: str | None = None,
    source_kind: str = "synthetic",
    language: str = "vi",
    locale: str | None = "vi-VN",
    meeting_started_at: str | None = None,
    timezone: str | None = None,
    speaker_aliases: dict[str, str] | None = None,
    agenda_hints: list[str] | None = None,
    max_utterances: int = DEFAULT_MAX_UTTERANCES,
    max_bytes: int = DEFAULT_MAX_BYTES,
) -> TranscriptDocument:
    """Parse raw text, UTF-8 bytes, or structured JSON turn list into immutable TranscriptDocument."""
    if max_utterances < 1:
        raise ValueError("max_utterances must be >= 1.")
    if max_bytes < 1:
        raise ValueError("max_bytes must be >= 1.")

    aliases_norm: dict[str, str] = {}
    if speaker_aliases:
        for k, v in speaker_aliases.items():
            aliases_norm[_normalize_speaker_key(k)] = v
            aliases_norm[k] = v

    if isinstance(raw, (list, tuple)):
        return _parse_json_turns(
            raw,
            meeting_id=meeting_id,
            source_kind=source_kind,
            language=language,
            locale=locale,
            meeting_started_at=meeting_started_at,
            timezone=timezone,
            speaker_aliases=aliases_norm,
            agenda_hints=list(agenda_hints or []),
            max_utterances=max_utterances,
            max_bytes=max_bytes,
        )

    if isinstance(raw, bytes):
        if len(raw) > max_bytes:
            raise ValueError(f"Transcript exceeds max_bytes limit ({len(raw)} > {max_bytes}).")
        try:
            raw_text = raw.decode("utf-8", errors="strict")
        except UnicodeDecodeError as exc:
            raise ValueError(f"Transcript is not valid UTF-8: {exc}") from exc
    elif isinstance(raw, str):
        raw_bytes = raw.encode("utf-8")
        if len(raw_bytes) > max_bytes:
            raise ValueError(f"Transcript exceeds max_bytes limit ({len(raw_bytes)} > {max_bytes}).")
        raw_text = raw
    else:
        raise ValueError("Unsupported raw transcript input type; expected str, bytes, or list of turns.")

    if "\x00" in raw_text:
        raise ValueError("Transcript contains forbidden NUL byte.")
    if not raw_text.strip():
        raise ValueError("Transcript must not be empty or whitespace-only.")

    char_to_byte = _build_char_to_byte_map(raw_text)
    raw_sha = sha256_text(raw_text)
    speaker_registry: dict[str, str] = {}
    utterances: list[UtteranceV2] = []

    line_no = 0
    pos = 0
    text_len = len(raw_text)
    while pos < text_len:
        m = _LINE_RE.match(raw_text, pos)
        if m is None or m.end() == pos:
            break
        line_no += 1
        full_line = m.group(0)
        line_start = m.start()
        line_end = m.end()
        pos = line_end

        # Strip trailing line endings only for parsing, keeping exact raw offsets
        line_no_eol = full_line.rstrip("\r\n")
        if not line_no_eol.strip():
            continue

        parsed = _parse_line_metadata(line_no_eol, line_start)
        if parsed is None:
            continue
        ts_raw, spk_raw, utt_text, txt_start, txt_end = parsed
        assert raw_text[txt_start:txt_end] == utt_text

        n = len(utterances) + 1
        if n > max_utterances:
            raise ValueError(f"Transcript exceeds max_utterances limit ({max_utterances}).")

        spk_id = _assign_speaker_id(spk_raw, speaker_registry, aliases_norm)
        raw_line_end = line_start + len(line_no_eol)
        utterances.append(
            UtteranceV2(
                id=f"L{n:03d}",
                order=n,
                speaker_raw=spk_raw,
                speaker_id=spk_id,
                timestamp_raw=ts_raw,
                start_ms=None,
                end_ms=None,
                text=utt_text,
                raw_line=line_no,
                raw_start=line_start,
                raw_end=raw_line_end,
                text_raw_start=txt_start,
                text_raw_end=txt_end,
                raw_byte_start=char_to_byte[txt_start],
                raw_byte_end=char_to_byte[txt_end],
                shadow_nfc=unicodedata.normalize("NFC", utt_text),
            )
        )

    if not utterances:
        raise ValueError("No valid utterances parsed from transcript.")

    resolved_meeting_id = meeting_id or stable_id("mtg", raw_sha)
    return TranscriptDocument(
        meeting_id=resolved_meeting_id,
        source_kind=source_kind,  # type: ignore[arg-type]
        language=language,
        locale=locale,
        meeting_started_at=meeting_started_at,
        timezone=timezone,
        raw_text=raw_text,
        raw_sha256=raw_sha,
        parser_version=PARSER_VERSION,
        speaker_aliases=dict(speaker_aliases or {}),
        agenda_hints=list(agenda_hints or []),
        utterances=utterances,
    )


def _parse_json_turns(
    turns: Sequence[dict[str, Any]],
    *,
    meeting_id: str | None,
    source_kind: str,
    language: str,
    locale: str | None,
    meeting_started_at: str | None,
    timezone: str | None,
    speaker_aliases: dict[str, str],
    agenda_hints: list[str],
    max_utterances: int,
    max_bytes: int,
) -> TranscriptDocument:
    if not turns:
        raise ValueError("JSON turns list must not be empty.")
    if len(turns) > max_utterances:
        raise ValueError(f"JSON turns exceed max_utterances limit ({max_utterances}).")

    seen_input_orders: set[int] = set()
    validated_rows: list[tuple[int, int, dict[str, Any]]] = []
    for idx, item in enumerate(turns):
        if not isinstance(item, dict):
            raise ValueError(f"Turn at index {idx} must be a dict.")
        text = item.get("text")
        if not isinstance(text, str) or not text.strip():
            raise ValueError(f"Turn at index {idx} requires non-empty string 'text'.")
        if "\x00" in text:
            raise ValueError(f"Turn at index {idx} contains forbidden NUL byte.")
        if "order" in item and item["order"] is not None:
            order_val = item["order"]
            if isinstance(order_val, bool) or not isinstance(order_val, int) or order_val < 1:
                raise ValueError(f"Turn at index {idx} has invalid integer order: {order_val!r}.")
            if order_val in seen_input_orders:
                raise ValueError(f"Duplicate turn order {order_val} in JSON turns.")
            seen_input_orders.add(order_val)
            sort_order = order_val
        else:
            sort_order = idx + 1
            if sort_order in seen_input_orders:
                raise ValueError(f"Implicit turn order collision at index {idx}.")
            seen_input_orders.add(sort_order)
        validated_rows.append((sort_order, idx, item))

    # Sort strictly by explicit order (tie-break input index; never sort solely by wall-clock timestamp).
    validated_rows.sort(key=lambda r: (r[0], r[1]))

    # Reconstruct canonical immutable raw_text preserving each turn's exact text verbatim.
    lines: list[str] = []
    text_spans: list[tuple[int, int, int, int, str, str | None, str | None, int | None, int | None]] = []
    cursor = 0
    for row_idx, (_, _, item) in enumerate(validated_rows):
        ts_raw = item.get("timestamp_raw") or item.get("timestamp")
        spk_raw = item.get("speaker_raw") or item.get("speaker")
        if ts_raw is not None and not isinstance(ts_raw, str):
            raise ValueError(f"Turn {row_idx} timestamp must be string or null.")
        if spk_raw is not None and not isinstance(spk_raw, str):
            raise ValueError(f"Turn {row_idx} speaker must be string or null.")
        ts_raw = ts_raw.strip() if isinstance(ts_raw, str) and ts_raw.strip() else None
        spk_raw = spk_raw.strip() if isinstance(spk_raw, str) and spk_raw.strip() else None
        start_ms = item.get("start_ms")
        end_ms = item.get("end_ms")
        for ms_name, ms_val in (("start_ms", start_ms), ("end_ms", end_ms)):
            if ms_val is not None and (isinstance(ms_val, bool) or not isinstance(ms_val, int)):
                raise ValueError(f"Turn {row_idx} {ms_name} must be an integer or null.")
        # Preserve exact turn text (replace bare CR/LF inside turn text? No: reject or keep exact offset!)
        raw_turn_text = item["text"]
        prefix_parts: list[str] = []
        if ts_raw:
            prefix_parts.append(ts_raw.strip())
        if spk_raw:
            prefix_parts.append(spk_raw.strip())
        prefix = (" | ".join(prefix_parts) + " | ") if prefix_parts else ""
        line = prefix + raw_turn_text
        line_start = cursor
        txt_start = cursor + len(prefix)
        txt_end = txt_start + len(raw_turn_text)
        line_end = txt_end
        lines.append(line)
        text_spans.append((line_start, line_end, txt_start, txt_end, raw_turn_text, spk_raw, ts_raw, start_ms, end_ms))
        cursor = line_end + 1  # '\n' separator

    raw_text = "\n".join(lines)
    raw_bytes = raw_text.encode("utf-8")
    if len(raw_bytes) > max_bytes:
        raise ValueError(f"Serialized JSON turns exceed max_bytes limit ({len(raw_bytes)} > {max_bytes}).")

    char_to_byte = _build_char_to_byte_map(raw_text)
    raw_sha = sha256_text(raw_text)
    speaker_registry: dict[str, str] = {}
    utterances: list[UtteranceV2] = []

    for idx, (l_start, l_end, t_start, t_end, utt_text, spk_raw, ts_raw, start_ms, end_ms) in enumerate(
        text_spans, start=1
    ):
        assert raw_text[t_start:t_end] == utt_text
        spk_id = _assign_speaker_id(spk_raw, speaker_registry, speaker_aliases)
        utterances.append(
            UtteranceV2(
                id=f"L{idx:03d}",
                order=idx,
                speaker_raw=spk_raw.strip() if spk_raw else None,
                speaker_id=spk_id,
                timestamp_raw=ts_raw.strip() if ts_raw else None,
                start_ms=start_ms,
                end_ms=end_ms,
                text=utt_text,
                raw_line=idx,
                raw_start=l_start,
                raw_end=l_end,
                text_raw_start=t_start,
                text_raw_end=t_end,
                raw_byte_start=char_to_byte[t_start],
                raw_byte_end=char_to_byte[t_end],
                shadow_nfc=unicodedata.normalize("NFC", utt_text),
            )
        )

    resolved_meeting_id = meeting_id or stable_id("mtg", raw_sha)
    return TranscriptDocument(
        meeting_id=resolved_meeting_id,
        source_kind=source_kind,  # type: ignore[arg-type]
        language=language,
        locale=locale,
        meeting_started_at=meeting_started_at,
        timezone=timezone,
        raw_text=raw_text,
        raw_sha256=raw_sha,
        parser_version=PARSER_VERSION,
        speaker_aliases={k: v for k, v in speaker_aliases.items()},
        agenda_hints=agenda_hints,
        utterances=utterances,
    )


def from_legacy_utterances(
    utterances: Sequence[Any],
    *,
    meeting_id: str | None = None,
    source_kind: str = "legacy_fixture",
    language: str = "vi",
    meeting_started_at: str | None = None,
    timezone: str | None = None,
) -> TranscriptDocument:
    """Adapt legacy meeting_intelligence.models.Utterance list into TranscriptDocument."""
    turns = [
        {
            "order": u.order,
            "speaker": u.speaker,
            "timestamp": u.timestamp,
            "text": u.text,
        }
        for u in utterances
    ]
    return parse_transcript_v2(
        turns,
        meeting_id=meeting_id,
        source_kind=source_kind,
        language=language,
        meeting_started_at=meeting_started_at,
        timezone=timezone,
    )


def resolve_exact_quote_span(
    doc: TranscriptDocument,
    utterance_id: str,
    quote: str,
    *,
    role: SpanRole = "trigger",
    start_char: int | None = None,
    end_char: int | None = None,
) -> EvidenceSpan:
    """Resolve and strictly validate an exact Unicode code-point EvidenceSpan.

    - If start_char/end_char are provided: verifies exact slice u.text[start:end] == quote.
    - If omitted: succeeds ONLY when quote occurs uniquely once in u.text.
      Repeated substrings raise SpanResolutionError('ambiguous_repeated_quote').
    """
    if not quote:
        raise SpanResolutionError("empty_quote", "Quote must be non-empty.")
    u = doc.utterance_map().get(utterance_id)
    if u is None:
        raise SpanResolutionError("unknown_utterance_id", f"Unknown utterance_id: {utterance_id}")

    if start_char is not None or end_char is not None:
        if start_char is None or end_char is None:
            raise SpanResolutionError("incomplete_offsets", "Both start_char and end_char must be provided together.")
        if start_char < 0 or end_char <= start_char or end_char > len(u.text):
            raise SpanResolutionError(
                "offsets_out_of_bounds",
                f"Offsets [{start_char}:{end_char}] out of bounds for utterance {u.id} (len={len(u.text)}).",
            )
        actual = u.text[start_char:end_char]
        if actual != quote:
            raise SpanResolutionError(
                "quote_mismatch",
                f"Exact quote mismatch at {u.id}[{start_char}:{end_char}].",
            )
        return EvidenceSpan(
            utterance_id=u.id,
            start_char=start_char,
            end_char=end_char,
            quote=quote,
            role=role,
            source_sha256=doc.raw_sha256,
        )

    # Search for exact substring occurrences (no normalization!).
    hits: list[int] = []
    search_from = 0
    while True:
        idx = u.text.find(quote, search_from)
        if idx == -1:
            break
        hits.append(idx)
        search_from = idx + 1
    if not hits:
        raise SpanResolutionError("quote_not_found", f"Quote not found verbatim in utterance {u.id}.")
    if len(hits) > 1:
        raise SpanResolutionError(
            "ambiguous_repeated_quote",
            f"Quote appears {len(hits)} times in {u.id}; explicit start_char/end_char required.",
        )
    s = hits[0]
    e = s + len(quote)
    return EvidenceSpan(
        utterance_id=u.id,
        start_char=s,
        end_char=e,
        quote=quote,
        role=role,
        source_sha256=doc.raw_sha256,
    )
