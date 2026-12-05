"""Deterministic event deduplication, entity registry, and coreference linking.

Key guarantees:
- Event global IDs are independent of LLM-generated issue_key_hint.
- Duplicate injection and chunk-order shuffling are strictly invariant.
- Hard blockers prevent false merges across kinds, distinct named targets
  (e.g., web vs mobile, gói A vs gói B), or incompatible scopes.
- Orphan updates and close multi-candidate ambiguities go to unresolved_events
  instead of auto-merging or fabricating active records.
"""
from __future__ import annotations

import math
import re
import unicodedata
from collections import Counter
from dataclasses import dataclass, field
from typing import Sequence

from .contracts import (
    EntityRelation,
    ExtractedEvent,
    LinkCandidate,
    ResolvedEvent,
    TranscriptDocument,
    sha256_canonical,
    stable_id,
)
from .extraction import ExtractedEventEnvelope

_NON_WORD_RE = re.compile(r"[^\w]+", re.UNICODE)

# Generic Vietnamese meeting nouns that MUST NOT cause false merges on their own.
_GENERIC_STOP = {
    "chốt", "chọn", "quyết", "định", "phương", "án", "lựa", "đề", "xuất",
    "việc", "công", "nhiệm", "vụ", "tài", "liệu", "báo", "cáo", "demo",
    "bản", "hướng", "dẫn", "kế", "hoạch", "nhu", "cầu", "yêu", "của",
    "cho", "với", "trong", "được", "cần", "đang", "làm", "viết", "giao",
    "nhận", "thay", "hủy", "bỏ", "hạn", "deadline", "tạm", "dừng", "hoãn",
    "mở", "lại", "rút", "này", "đó", "một", "các", "và", "hoặc", "nhưng",
    "nếu", "khi", "về", "là", "đã", "sẽ", "chưa", "không", "tôi", "mình",
    "anh", "chị", "em", "team", "nhóm", "phòng", "hôm", "nay", "ngày",
    "tuần", "thứ", "trước", "sau", "thêm", "mới", "cũ", "sửa", "đổi",
    "hệ", "thống", "dự", "họp", "buổi", "xác", "minh", "kiểm", "tra",
    "thử", "nghiệm", "triển", "khai", "xử", "lý", "chuẩn", "bị",
}

# Mutually contrasting target domains/tags: if cluster has one and event has another, HARD BLOCK!
_CONTRAST_GROUPS: list[set[str]] = [
    {"web", "mobile", "ios", "android", "desktop", "backend", "frontend", "api"},
    {"staging", "production", "prod", "dev", "sandbox"},
    {"q1", "q2", "q3", "q4"},
    {"csv", "pdf", "xlsx", "excel", "json", "xml"},
]

_NAMED_OPTION_RE = re.compile(
    r"(?i)\b(?P<noun>gói|mẫu|thư\s+viện|phương\s+án|hệ\s+thống|nhà\s+cung\s+cấp|nhánh|phiên\s+bản|bản)\s+"
    r"(?P<tag>[a-z0-9]{1,8})\b"
)

_UPDATE_ONLY_EVENT_TYPES = {
    "reassignment",
    "deadline_change",
    "action_paused",
    "action_cancelled",
    "reopen",
    "withdrawal",
    "execution_blocked",
    "condition_reported_met",
    "condition_reported_unmet",
    "issue_reported_resolved",
    "request_changed",
    "request_withdrawn",
}


def _strip_accents(text: str) -> str:
    nfd = unicodedata.normalize("NFD", text)
    no_marks = "".join(ch for ch in nfd if unicodedata.category(ch) != "Mn")
    return no_marks.replace("đ", "d").replace("Đ", "D")


def _normalize_text(text: str) -> str:
    return " ".join(unicodedata.normalize("NFC", text).casefold().split())


def _tokenize_distinctive(text: str, *, accentless: bool = False) -> list[str]:
    norm = _normalize_text(text)
    if accentless:
        norm = _strip_accents(norm)
    raw_tokens = [t for t in _NON_WORD_RE.split(norm) if t]
    stop = {_strip_accents(w) for w in _GENERIC_STOP} if accentless else _GENERIC_STOP
    # Keep single-letter identifiers (e.g. 's', 'a', 'b', 'x') and digits when not stopwords
    return [t for t in raw_tokens if t not in stop and (len(t) >= 2 or t.isalnum())]


def _extract_named_options(text: str) -> dict[str, set[str]]:
    """Extract structured named options like {'gói': {'a'}, 'hệ thống': {'s'}}."""
    norm = _normalize_text(text)
    found: dict[str, set[str]] = {}
    for m in _NAMED_OPTION_RE.finditer(norm):
        noun = " ".join(m.group("noun").split())
        tag = m.group("tag").casefold()
        if tag in _GENERIC_STOP:
            continue
        found.setdefault(noun, set()).add(tag)
    return found


def _event_text_surface(event: ExtractedEvent) -> str:
    parts = [event.topic_hint]
    if event.content:
        parts.append(event.content)
    if event.candidate_references:
        parts.extend(event.candidate_references)
    parts.append(event.trigger.quote)
    return " ".join(p for p in parts if p)


def _canonical_patches_signature(event: ExtractedEvent) -> str:
    canonical_patches = sorted(
        (
            {
                "field": p.field,
                "op": p.op,
                "value": _normalize_text(p.value) if p.value else None,
                "reason": _normalize_text(p.reason) if p.reason else None,
            }
            for p in event.patches
        ),
        key=lambda d: d["field"],
    )
    return sha256_canonical(canonical_patches)


def compute_global_event_id(event: ExtractedEvent) -> str:
    """Deterministic event ID independent of LLM-generated issue_key_hint."""
    ref_tokens = sorted(set(_tokenize_distinctive(_event_text_surface(event))))[:8]
    ref_key = "|".join(ref_tokens)
    patch_sig = _canonical_patches_signature(event)
    return stable_id(
        "gev",
        event.kind,
        event.event_type,
        event.trigger.utterance_id,
        str(event.trigger.start_char),
        str(event.trigger.end_char),
        str(event.within_turn_ordinal),
        patch_sig,
        ref_key,
    )


def deduplicate_envelopes(
    doc: TranscriptDocument,
    envelopes: Sequence[ExtractedEventEnvelope],
) -> list[ResolvedEvent]:
    """Deduplicate extracted events deterministically, preserving conflicts for review."""
    utt_order = {u.id: u.order for u in doc.utterances}

    # Sort deterministically independent of chunk execution order.
    ordered = sorted(
        envelopes,
        key=lambda env: (
            utt_order[env.event.trigger.utterance_id],
            env.event.trigger.start_char,
            env.event.trigger.end_char,
            env.event.within_turn_ordinal,
            env.event.kind,
            env.event.event_type,
            compute_global_event_id(env.event),
            env.chunk_id,
            env.raw_response_hash,
        ),
    )

    by_gid: dict[str, ResolvedEvent] = {}
    # Track trigger-slot conflicts: same (kind, event_type, utterance_id, start, end, ordinal)
    # with DIFFERENT semantic patch signatures across windows -> mark conflict & hold!
    slot_to_gids: dict[tuple[str, str, str, int, int, int], list[str]] = {}

    for env in ordered:
        ev = env.event
        gid = compute_global_event_id(ev)
        if gid in by_gid:
            existing = by_gid[gid]
            if env.chunk_id not in existing.source_chunk_ids:
                existing.source_chunk_ids.append(env.chunk_id)
            if ev.event_local_id not in existing.local_event_ids:
                existing.local_event_ids.append(ev.event_local_id)
            if env.raw_response_hash not in existing.raw_response_hashes:
                existing.raw_response_hashes.append(env.raw_response_hash)
            # Merge support spans deduplicated by span_key
            seen_sp = {s.span_key() for s in existing.support_spans}
            for sp in ev.support_spans:
                if sp.span_key() not in seen_sp:
                    existing.support_spans.append(sp)
                    seen_sp.add(sp.span_key())
            continue

        resolved = ResolvedEvent(
            global_event_id=gid,
            source_chunk_ids=[env.chunk_id],
            local_event_ids=[ev.event_local_id],
            linked_entity_id=None,
            link_status="new",
            trigger_order=utt_order[ev.trigger.utterance_id],
            within_turn_ordinal=ev.within_turn_ordinal,
            kind=ev.kind,
            event_type=ev.event_type,
            topic_hint=ev.topic_hint,
            issue_key_hint=ev.issue_key_hint,
            speaker_id=ev.speaker_id,
            scope=ev.scope,
            speech_act=ev.speech_act,
            polarity=ev.polarity,
            modality=ev.modality,
            trigger=ev.trigger,
            support_spans=list(ev.support_spans),
            candidate_references=list(ev.candidate_references),
            patches=list(ev.patches),
            content=ev.content,
            raw_response_hashes=[env.raw_response_hash],
            warnings=list(ev.warnings),
        )
        by_gid[gid] = resolved
        slot_key = (
            ev.kind,
            ev.event_type,
            ev.trigger.utterance_id,
            ev.trigger.start_char,
            ev.trigger.end_char,
            ev.within_turn_ordinal,
        )
        slot_to_gids.setdefault(slot_key, []).append(gid)

    # Mark trigger-slot conflicts without preferring either candidate automatically.
    for slot_gids in slot_to_gids.values():
        if len(slot_gids) > 1:
            all_hashes = sorted(
                {h for gid in slot_gids for h in by_gid[gid].raw_response_hashes}
            )
            for gid in slot_gids:
                item = by_gid[gid]
                item.link_status = "ambiguous"
                item.conflict_candidate_hashes = all_hashes
                msg = "Conflicting extraction patches on identical trigger span; held for review."
                if msg not in item.warnings:
                    item.warnings.append(msg)

    result = list(by_gid.values())
    result.sort(
        key=lambda e: (
            e.trigger_order,
            e.trigger.start_char,
            e.within_turn_ordinal,
            e.kind,
            e.event_type,
            e.global_event_id,
        )
    )
    return result


@dataclass
class _EntityCluster:
    entity_id: str
    kind: str
    scope: str
    events: list[ResolvedEvent] = field(default_factory=list)
    distinctive_tokens: set[str] = field(default_factory=set)
    accentless_tokens: set[str] = field(default_factory=set)
    named_options: dict[str, set[str]] = field(default_factory=dict)
    contrast_tags: set[str] = field(default_factory=set)
    aliases: set[str] = field(default_factory=set)
    last_trigger_order: int = 0

    def add_event(self, ev: ResolvedEvent) -> None:
        self.events.append(ev)
        self.last_trigger_order = max(self.last_trigger_order, ev.trigger_order)
        surface = " ".join(
            p for p in [ev.topic_hint, ev.content or "", *ev.candidate_references] if p
        )
        toks = set(_tokenize_distinctive(surface))
        acc_toks = set(_tokenize_distinctive(surface, accentless=True))
        self.distinctive_tokens.update(toks)
        self.accentless_tokens.update(acc_toks)
        for noun, tags in _extract_named_options(surface).items():
            self.named_options.setdefault(noun, set()).update(tags)
        for group in _CONTRAST_GROUPS:
            self.contrast_tags.update(acc_toks & group)
        for ref in [ev.topic_hint, *ev.candidate_references]:
            n = _normalize_text(ref)
            if n and len(n) >= 2:
                self.aliases.add(n)


def _bm25_similarity(
    query_tokens: list[str],
    doc_tokens_list: list[list[str]],
    target_idx: int,
    *,
    k1: float = 1.5,
    b: float = 0.75,
) -> float:
    """Normalized stdlib BM25Okapi score in [0, 1] over cluster token bags."""
    if not query_tokens or not doc_tokens_list:
        return 0.0
    n_docs = len(doc_tokens_list)
    avgdl = sum(len(d) for d in doc_tokens_list) / max(1, n_docs)
    if avgdl <= 0:
        return 0.0
    df: Counter[str] = Counter()
    for d in doc_tokens_list:
        for tok in set(d):
            df[tok] += 1
    doc_counter = Counter(doc_tokens_list[target_idx])
    dl = len(doc_tokens_list[target_idx])

    raw_score = 0.0
    max_possible = 0.0
    idf_base = 2.0 if n_docs <= 2 else 1.0
    for q in set(query_tokens):
        idf = math.log(idf_base + (n_docs - df[q] + 0.5) / (df[q] + 0.5))
        max_possible += idf * (k1 + 1.0)
        tf = doc_counter[q]
        if tf > 0:
            denom = tf + k1 * (1.0 - b + b * (dl / avgdl))
            raw_score += idf * (tf * (k1 + 1.0)) / denom
    if max_possible <= 0:
        return 0.0
    return min(1.0, max(0.0, raw_score / max_possible))


def _check_hard_blockers(event: ResolvedEvent, cluster: _EntityCluster) -> list[str]:
    blockers: list[str] = []
    if event.kind != cluster.kind:
        blockers.append("incompatible_kind")
        return blockers

    if event.scope in {"historical", "hypothetical", "quoted", "meta"} and cluster.scope == "current_meeting":
        blockers.append("non_current_scope_mismatch")

    surface = " ".join(
        p for p in [event.topic_hint, event.content or "", *event.candidate_references] if p
    )
    ev_acc_tokens = set(_tokenize_distinctive(surface, accentless=True))

    # Contrasting domain/platform tags (e.g. web vs mobile, staging vs production, csv vs pdf)
    for group in _CONTRAST_GROUPS:
        ev_tags = ev_acc_tokens & group
        cl_tags = cluster.contrast_tags & group
        if ev_tags and cl_tags and ev_tags.isdisjoint(cl_tags):
            blockers.append(f"contrasting_domain:{sorted(ev_tags)[0]}!={sorted(cl_tags)[0]}")

    # Contrasting named options (e.g. gói A vs gói B, hệ thống S vs hệ thống T).
    # For decisions, "phương án A" vs "phương án B" on the SAME topic is a competing
    # option (proposal/counterproposal/agreement), NOT a distinct entity blocker.
    ev_opts = _extract_named_options(surface)
    ev_topic_norm = _normalize_text(event.topic_hint)
    same_decision_topic = (
        event.kind == "decision"
        and ev_topic_norm in cluster.aliases
        and bool(_tokenize_distinctive(ev_topic_norm))
    )
    for noun, ev_vals in ev_opts.items():
        if same_decision_topic and noun in {"phương án", "lựa chọn"}:
            continue
        cl_vals = cluster.named_options.get(noun)
        if cl_vals and ev_vals.isdisjoint(cl_vals):
            blockers.append(f"contrasting_named_option:{noun}:{sorted(ev_vals)[0]}!={sorted(cl_vals)[0]}")

    return blockers


def _score_cluster_match(
    event: ResolvedEvent,
    cluster: _EntityCluster,
    all_clusters_same_kind: list[_EntityCluster],
    cluster_idx: int,
    max_order: int,
) -> tuple[float, dict[str, float], list[str]]:
    blockers = _check_hard_blockers(event, cluster)
    if blockers:
        return 0.0, {"lexical": 0.0, "referent": 0.0, "scope": 0.0, "recency": 0.0}, blockers

    surface = " ".join(
        p for p in [event.topic_hint, event.content or "", *event.candidate_references] if p
    )
    ev_toks = _tokenize_distinctive(surface)
    ev_set = set(ev_toks)
    ev_acc_set = set(_tokenize_distinctive(surface, accentless=True))

    # 1. Lexical feature (0.45): combine distinctive Jaccard + BM25 + accentless fallback
    union_exact = ev_set | cluster.distinctive_tokens
    jaccard_exact = (len(ev_set & cluster.distinctive_tokens) / len(union_exact)) if union_exact else 0.0
    union_acc = ev_acc_set | cluster.accentless_tokens
    jaccard_acc = (len(ev_acc_set & cluster.accentless_tokens) / len(union_acc)) if union_acc else 0.0
    overlap_recall = (
        len(ev_acc_set & cluster.accentless_tokens) / len(ev_acc_set) if ev_acc_set else 0.0
    )
    doc_bags = [sorted(c.distinctive_tokens) for c in all_clusters_same_kind]
    bm25 = _bm25_similarity(ev_toks, doc_bags, cluster_idx)
    lexical = max(
        0.5 * jaccard_exact + 0.5 * bm25,
        0.45 * jaccard_acc + 0.35 * overlap_recall + 0.20 * bm25,
    )
    if not (ev_acc_set & cluster.accentless_tokens):
        lexical = 0.0

    # 2. Explicit referent feature (0.30): exact alias match or shared named option tag
    referent = 0.0
    ev_refs = {_normalize_text(r) for r in [event.topic_hint, *event.candidate_references] if r}
    ev_refs_acc = {_strip_accents(r) for r in ev_refs}
    cl_aliases_acc = {_strip_accents(a) for a in cluster.aliases}
    # Require alias to contain at least one distinctive token (so bare "demo" or "tài liệu" doesn't score 1.0!)
    meaningful_alias_hit = False
    for r_norm in ev_refs:
        if r_norm in cluster.aliases and _tokenize_distinctive(r_norm):
            meaningful_alias_hit = True
            break
    if meaningful_alias_hit:
        referent = 1.0
    elif any(
        r_acc in cl_aliases_acc and _tokenize_distinctive(r_acc, accentless=True)
        for r_acc in ev_refs_acc
    ):
        referent = 0.9
    else:
        ev_opts = _extract_named_options(surface)
        for noun, vals in ev_opts.items():
            if noun in cluster.named_options and (vals & cluster.named_options[noun]):
                referent = max(referent, 0.9)
        if referent == 0.0 and len(ev_acc_set & cluster.accentless_tokens) >= 1 and overlap_recall >= 0.8:
            referent = 0.65

    # 3. Scope compatibility (0.15)
    scope_score = 1.0 if event.scope == cluster.scope else 0.25

    # 4. Recency (weak feature: 0.10)
    dist = max(0, event.trigger_order - cluster.last_trigger_order)
    recency = math.exp(-dist / max(8.0, float(max_order)))

    # If BOTH lexical and referent are 0, cannot link on scope/recency alone!
    if lexical == 0.0 and referent == 0.0:
        total = 0.0
    else:
        total = round(
            min(1.0, 0.45 * lexical + 0.30 * referent + 0.15 * scope_score + 0.10 * recency),
            4,
        )

    features = {
        "lexical": round(lexical, 4),
        "referent": round(referent, 4),
        "scope": round(scope_score, 4),
        "recency": round(recency, 4),
    }
    return total, features, []


class LinkingResult:
    def __init__(
        self,
        linked_events: list[ResolvedEvent],
        unresolved_events: list[ResolvedEvent],
        candidates: list[LinkCandidate],
        relations: list[EntityRelation],
    ) -> None:
        self.linked_events = linked_events
        self.unresolved_events = unresolved_events
        self.candidates = candidates
        self.relations = relations


def link_events(
    doc: TranscriptDocument,
    envelopes: Sequence[ExtractedEventEnvelope],
    *,
    create_link_threshold: float = 0.78,
    update_link_threshold: float = 0.62,
    ambiguity_margin: float = 0.12,
) -> LinkingResult:
    """Deduplicate and link events chronologically into stable entity clusters."""
    resolved_events = deduplicate_envelopes(doc, envelopes)
    max_order = max((u.order for u in doc.utterances), default=1)

    clusters: list[_EntityCluster] = []
    linked_events: list[ResolvedEvent] = []
    unresolved_events: list[ResolvedEvent] = []
    all_candidates: list[LinkCandidate] = []

    for ev in resolved_events:
        # Conflict-flagged events from overlapping extraction windows stay unresolved/ambiguous.
        if ev.link_status == "ambiguous" and ev.conflict_candidate_hashes:
            unresolved_events.append(ev)
            all_candidates.append(
                LinkCandidate(
                    source_event_id=ev.global_event_id,
                    target_entity_id=None,
                    score=0.0,
                    candidate_rank=1,
                    hard_blockers=["trigger_patch_conflict"],
                    evidence_spans=[ev.trigger],
                    status="ambiguous",
                    reason="Competing extraction patches on identical trigger span.",
                )
            )
            continue

        same_kind = [c for c in clusters if c.kind == ev.kind]
        scored: list[tuple[float, _EntityCluster, dict[str, float], list[str]]] = []
        for c_idx, cl in enumerate(same_kind):
            sc, feats, blockers = _score_cluster_match(ev, cl, same_kind, c_idx, max_order)
            scored.append((sc, cl, feats, blockers))

        # Deterministic tie-break by score descending then entity_id ascending.
        scored.sort(key=lambda item: (-item[0], item[1].entity_id))

        eligible = [s for s in scored if not s[3] and s[0] > 0.0]
        is_update_only = ev.event_type in _UPDATE_ONLY_EVENT_TYPES

        # Record top candidates for auditability
        for rank, (sc, cl, feats, blockers) in enumerate(scored[:3], start=1):
            all_candidates.append(
                LinkCandidate(
                    source_event_id=ev.global_event_id,
                    target_entity_id=cl.entity_id,
                    score=sc,
                    features=feats,
                    candidate_rank=rank,
                    hard_blockers=blockers,
                    evidence_spans=[ev.trigger],
                    status="rejected" if blockers else "ambiguous",
                    reason=(
                        "Hard blockers: " + ", ".join(blockers)
                        if blockers
                        else f"Candidate score={sc:.3f}"
                    ),
                )
            )

        if is_update_only:
            if not eligible or eligible[0][0] < update_link_threshold:
                # Orphan update (e.g., deadline_change/cancel/reopen without valid target) -> hold!
                ev.linked_entity_id = None
                ev.link_status = "orphan_unresolved"
                ev.warnings.append(
                    f"Orphan update event ({ev.event_type}) without confident target entity; held unresolved."
                )
                unresolved_events.append(ev)
                all_candidates.append(
                    LinkCandidate(
                        source_event_id=ev.global_event_id,
                        target_entity_id=None,
                        score=eligible[0][0] if eligible else 0.0,
                        candidate_rank=1,
                        evidence_spans=[ev.trigger],
                        status="rejected",
                        reason="No eligible existing entity met update_link_threshold.",
                    )
                )
                continue

            top_sc, top_cl, top_feats, _ = eligible[0]
            second_sc = eligible[1][0] if len(eligible) > 1 else 0.0
            if len(eligible) > 1 and (top_sc - second_sc) < ambiguity_margin:
                ev.linked_entity_id = None
                ev.link_status = "ambiguous"
                ev.warnings.append(
                    f"Ambiguous coreference between {top_cl.entity_id} ({top_sc:.2f}) and "
                    f"{eligible[1][1].entity_id} ({second_sc:.2f}); held for review."
                )
                unresolved_events.append(ev)
                continue

            ev.linked_entity_id = top_cl.entity_id
            ev.link_status = "linked"
            top_cl.add_event(ev)
            linked_events.append(ev)
            # Mark winning candidate as linked
            all_candidates.append(
                LinkCandidate(
                    source_event_id=ev.global_event_id,
                    target_entity_id=top_cl.entity_id,
                    score=top_sc,
                    features=top_feats,
                    candidate_rank=1,
                    evidence_spans=[ev.trigger],
                    status="linked",
                    reason=f"Linked update to {top_cl.entity_id} (score={top_sc:.3f}, margin={top_sc - second_sc:.3f}).",
                )
            )
            continue

        # Creation / affirmation event types (proposal, counterproposal, agreement, assignment, etc.)
        # counterproposal/agreement/conditional_agreement with an explicit matching decision topic
        # link at update_link_threshold because option text naturally differs from prior proposals.
        eff_create_threshold = (
            update_link_threshold
            if ev.event_type in {"counterproposal", "agreement", "conditional_agreement", "unresolved"}
            else create_link_threshold
        )
        if eligible:
            top_sc, top_cl, top_feats, _ = eligible[0]
            second_sc = eligible[1][0] if len(eligible) > 1 else 0.0
            # Link to existing cluster only with strong distinctive match and clear margin.
            if top_sc >= eff_create_threshold and (len(eligible) == 1 or (top_sc - second_sc) >= ambiguity_margin):
                ev.linked_entity_id = top_cl.entity_id
                ev.link_status = "linked"
                top_cl.add_event(ev)
                linked_events.append(ev)
                all_candidates.append(
                    LinkCandidate(
                        source_event_id=ev.global_event_id,
                        target_entity_id=top_cl.entity_id,
                        score=top_sc,
                        features=top_feats,
                        candidate_rank=1,
                        evidence_spans=[ev.trigger],
                        status="linked",
                        reason=f"Linked to existing entity {top_cl.entity_id} (score={top_sc:.3f}).",
                    )
                )
                continue
            # Close ambiguity between multiple existing clusters -> hold rather than silently false-merge
            if (
                len(eligible) > 1
                and top_sc >= eff_create_threshold
                and (top_sc - second_sc) < ambiguity_margin
            ):
                ev.linked_entity_id = None
                ev.link_status = "ambiguous"
                ev.warnings.append(
                    f"Ambiguous entity match ({top_cl.entity_id} vs {eligible[1][1].entity_id}); held for review."
                )
                unresolved_events.append(ev)
                continue

        # Create a brand new stable entity cluster
        ent_id = stable_id("ent", doc.meeting_id, ev.kind, ev.global_event_id)
        new_cl = _EntityCluster(entity_id=ent_id, kind=ev.kind, scope=ev.scope)
        ev.linked_entity_id = ent_id
        ev.link_status = "new"
        new_cl.add_event(ev)
        clusters.append(new_cl)
        linked_events.append(ev)
        all_candidates.append(
            LinkCandidate(
                source_event_id=ev.global_event_id,
                target_entity_id=ent_id,
                score=1.0,
                candidate_rank=1,
                evidence_spans=[ev.trigger],
                status="new",
                reason=f"Created new entity {ent_id}.",
            )
        )

    # Build explicit cross-kind entity relations (NEVER merge across kinds!)
    relations: list[EntityRelation] = []
    for i, c1 in enumerate(clusters):
        for c2 in clusters[i + 1 :]:
            if c1.kind == c2.kind:
                continue
            shared = c1.accentless_tokens & c2.accentless_tokens
            union = c1.accentless_tokens | c2.accentless_tokens
            jaccard = (len(shared) / len(union)) if union else 0.0
            shared_domain = bool(shared & c1.contrast_tags & c2.contrast_tags)
            if len(shared) < 2 and not (shared_domain and jaccard >= 0.5):
                continue
            # Check no contrasting domain tags
            contrasted = False
            for group in _CONTRAST_GROUPS:
                if (c1.contrast_tags & group) and (c2.contrast_tags & group) and (c1.contrast_tags & group).isdisjoint(c2.contrast_tags & group):
                    contrasted = True
                    break
            if contrasted:
                continue
            rel_type = "related_to"
            src_id, dst_id = c1.entity_id, c2.entity_id
            if c1.kind == "action" and c2.kind == "request":
                rel_type = "fulfills"
            elif c2.kind == "action" and c1.kind == "request":
                rel_type = "fulfills"
                src_id, dst_id = c2.entity_id, c1.entity_id
            relations.append(
                EntityRelation(
                    source_entity_id=src_id,
                    target_entity_id=dst_id,
                    relation_type=rel_type,  # type: ignore[arg-type]
                    evidence_spans=[c1.events[0].trigger, c2.events[0].trigger],
                    reason=f"Cross-kind lexical overlap on {sorted(shared)[:4]}; kept separate.",
                )
            )

    return LinkingResult(
        linked_events=linked_events,
        unresolved_events=unresolved_events,
        candidates=all_candidates,
        relations=relations,
    )
