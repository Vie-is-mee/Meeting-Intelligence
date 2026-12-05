"""Staged & End-to-End Evaluator for Meeting-Intelligence V2.

Key statistical and evaluation guarantees:
- Exact maximum-weight bipartite matching (1-1, deterministic tie-breaking, never
  matches on LLM issue_key alone, never allows duplicate prediction double-match).
- Distinguishes recognized-target recall vs strict fully-correct recall.
- Separates supported_record_precision from required_record_recall_e2e (never
  computes invalid F1 across mismatched scopes!).
- Planned denominator ALWAYS retains failed/not_run/missing cases (operational recall).
- Zero denominator returns None ('N/A'), NEVER 100%.
- Group-level macro averages and seeded 2,000-draw paired group bootstrap.
- AuditBench 1-1 error matching proving no-op auditor achieves 0.0 recall.
"""
from __future__ import annotations

import math
import random
import re
import unicodedata
from typing import Any, Sequence

_NON_WORD_RE = re.compile(r"[^\w]+", re.UNICODE)
_STOP = {
    "chốt", "chọn", "dùng", "phương", "án", "việc", "làm", "viết", "cho", "của",
    "và", "là", "đã", "sẽ", "có", "cần", "với", "tại", "về", "các", "một",
}


def _norm(text: str | None) -> str:
    if not text:
        return ""
    nfd = unicodedata.normalize("NFD", text.casefold())
    clean = "".join(ch for ch in nfd if unicodedata.category(ch) != "Mn")
    clean = clean.replace("đ", "d")
    return " ".join(_NON_WORD_RE.sub(" ", clean).split())


def _toks(text: str | None) -> set[str]:
    stop_clean = {_norm(w) for w in _STOP}
    return {t for t in _norm(text).split() if t and t not in stop_clean}


def _safe_ratio(num: int, den: int) -> dict[str, Any]:
    return {
        "n": num,
        "N": den,
        "value": round(num / den, 4) if den > 0 else None,
        "display": f"{num}/{den} ({100.0 * num / den:.1f}%)" if den > 0 else "N/A (0/0)",
    }


def _max_weight_bipartite_match(
    n_left: int,
    n_right: int,
    weights: dict[tuple[int, int], float],
) -> list[tuple[int, int]]:
    """Exact maximum-weight 1-1 bipartite matching (Hungarian / Kuhn-Munkres algorithm).

    Deterministic tie-breaking: edges with weight <= 0 are disallowed.
    """
    if n_left == 0 or n_right == 0 or not weights:
        return []
    dim = max(n_left, n_right)
    # Build cost matrix to minimize: cost = max_w - weight (disallowed edges have weight 0)
    max_w = max(weights.values(), default=1.0) + 1.0
    cost = [[max_w] * dim for _ in range(dim)]
    for (i, j), w in weights.items():
        if w > 0.0:
            cost[i][j] = max_w - w

    u = [0.0] * (dim + 1)
    v = [0.0] * (dim + 1)
    p = [0] * (dim + 1)
    way = [0] * (dim + 1)

    for i in range(1, dim + 1):
        p[0] = i
        j0 = 0
        minv = [math.inf] * (dim + 1)
        used = [False] * (dim + 1)
        while True:
            used[j0] = True
            i0 = p[j0]
            delta = math.inf
            j1 = 0
            for j in range(1, dim + 1):
                if not used[j]:
                    cur = cost[i0 - 1][j - 1] - u[i0] - v[j]
                    if cur < minv[j]:
                        minv[j] = cur
                        way[j] = j0
                    if minv[j] < delta:
                        delta = minv[j]
                        j1 = j
            for j in range(dim + 1):
                if used[j]:
                    u[p[j]] += delta
                    v[j] -= delta
                else:
                    minv[j] -= delta
            j0 = j1
            if p[j0] == 0:
                break
        while True:
            j1 = way[j0]
            p[j0] = p[j1]
            j0 = j1
            if j0 == 0:
                break

    pairs: list[tuple[int, int]] = []
    for j in range(1, dim + 1):
        i = p[j]
        if 1 <= i <= n_left and 1 <= j <= n_right:
            if weights.get((i - 1, j - 1), 0.0) > 0.0:
                pairs.append((i - 1, j - 1))
    pairs.sort()
    return pairs


def _record_pair_compatibility(pred: dict[str, Any], gold: dict[str, Any]) -> tuple[bool, float, dict[str, bool]]:
    """Assess whether prediction semantically targets the same entity as gold (never using issue_key!)."""
    if pred.get("kind") != gold.get("kind"):
        return False, 0.0, {}

    pred_surface = f"{pred.get('topic', '')} {pred.get('content', '')}"
    gold_aliases = " ".join([gold.get("topic", ""), gold.get("meaning", ""), *gold.get("aliases", [])])
    p_toks = _toks(pred_surface)
    g_toks = _toks(gold_aliases)

    # Check utterance overlap via trigger/evidence spans
    pred_utts: set[str] = set()
    for step in pred.get("timeline", []):
        ts = step.get("trigger_span") or {}
        if ts.get("utterance_id"):
            pred_utts.add(ts["utterance_id"])
    for b in (pred.get("field_evidence") or {}).values():
        for sp in b.get("current_support", []):
            if sp.get("utterance_id"):
                pred_utts.add(sp["utterance_id"])
    gold_utts = {sp["utterance_id"] for sp in gold.get("trigger_spans", []) if sp.get("utterance_id")}

    utt_overlap = len(pred_utts & gold_utts) / len(gold_utts) if gold_utts else 0.0
    lex_jaccard = len(p_toks & g_toks) / len(p_toks | g_toks) if (p_toks | g_toks) else 0.0
    lex_recall = len(p_toks & g_toks) / len(g_toks) if g_toks else 0.0

    # Contrasting domain guard prevents web matching mobile in evaluation too!
    for contrast in ({"web", "mobile"}, {"ios", "android"}, {"csv", "pdf"}, {"staging", "production"}, {"backend", "frontend"}, {"excel", "json"}):
        if (p_toks & contrast) and (g_toks & contrast) and (p_toks & contrast).isdisjoint(g_toks & contrast):
            return False, 0.0, {}

    admissible = (lex_recall >= 0.5) or (lex_jaccard >= 0.4) or (utt_overlap >= 0.5 and (len(p_toks & g_toks) >= 1))
    if not admissible:
        return False, 0.0, {}

    state_ok = pred.get("semantic_state") == gold.get("expected_state")
    owner_ok = _norm(pred.get("owner_current")) == _norm(gold.get("owner_current"))
    sup_ok = _norm(pred.get("supporter_current")) == _norm(gold.get("supporter_current"))

    p_due = pred.get("due_current")
    g_due = gold.get("due_current")
    if g_due is None:
        due_ok = p_due is None or p_due.get("raw") is None
    else:
        due_ok = p_due is not None and _norm(p_due.get("raw")) == _norm(g_due.get("raw"))

    cond_ok = _norm(pred.get("condition_current")) == _norm(gold.get("condition_current"))
    ev_ok = len(pred_utts & gold_utts) > 0 if gold_utts else True

    field_checks = {
        "state": state_ok,
        "owner": owner_ok,
        "supporter": sup_ok,
        "due": due_ok,
        "condition": cond_ok,
        "evidence": ev_ok,
    }
    # Deterministic weight favoring exact field accuracy & evidence overlap
    weight = 1.0 + 0.4 * lex_jaccard + 0.4 * utt_overlap + 0.25 * sum(1 for v in field_checks.values() if v)
    return True, weight, field_checks


def evaluate_e2e_predictions(
    predictions_by_case: dict[str, dict[str, Any]],
    gold_cases: Sequence[dict[str, Any]],
    *,
    engine_actual: str,
    split_label: str,
) -> dict[str, Any]:
    """Score V2 ResultV2 payloads against frozen gold_cases using planned denominator."""
    planned = len(gold_cases)
    attempted = 0
    completed = 0

    total_required = 0
    recognized_required = 0
    strict_correct_required = 0
    completed_required_total = 0
    completed_required_correct = 0

    total_predicted = 0
    supported_predicted = 0

    matched_state_correct = 0
    matched_state_total = 0

    # Non-null field precision & recall counters (no all-null inflation!)
    field_stats: dict[str, dict[str, int]] = {
        f: {"tp": 0, "pred_nonnull": 0, "gold_nonnull": 0}
        for f in ("owner", "supporter", "due", "condition")
    }
    temporal_resolvable_total = 0
    temporal_resolvable_exact = 0
    temporal_unresolved_total = 0
    temporal_unresolved_correct = 0

    spans_total = 0
    spans_valid = 0

    cov_gold_triggers = 0
    cov_covered_triggers = 0

    high_risk_machine_supported = 0
    high_risk_machine_supported_unsupported = 0

    strict_case_passes = 0
    true_neg_total = 0
    true_neg_abstained = 0

    per_case: list[dict[str, Any]] = []
    by_group: dict[str, list[dict[str, float]]] = {}

    for gcase in gold_cases:
        cid = gcase["case_id"]
        gid = gcase["group_id"]
        req_recs = gcase.get("required_records") or []
        total_required += len(req_recs)
        for gr in req_recs:
            if gr.get("owner_current") is not None:
                field_stats["owner"]["gold_nonnull"] += 1
            if gr.get("supporter_current") is not None:
                field_stats["supporter"]["gold_nonnull"] += 1
            if gr.get("due_current") is not None and gr["due_current"].get("raw") is not None:
                field_stats["due"]["gold_nonnull"] += 1
                g_status = gr["due_current"].get("resolution_status")
                if g_status == "resolved":
                    temporal_resolvable_total += 1
                elif g_status in {"unresolved_anchor", "ambiguous", "invalid_date", "event_bound"}:
                    temporal_unresolved_total += 1
            if gr.get("condition_current") is not None:
                field_stats["condition"]["gold_nonnull"] += 1

        if len(req_recs) == 0:
            true_neg_total += 1

        # Gold triggers for coverage candidate recall
        g_ev_utts = [ev["utterance_id"] for ev in gcase.get("gold_events", [])]
        cov_gold_triggers += len(g_ev_utts)

        pred_doc = predictions_by_case.get(cid)
        if pred_doc is None:
            per_case.append(
                {
                    "case_id": cid,
                    "group_id": gid,
                    "status": "NOT_RUN",
                    "required_total": len(req_recs),
                    "required_correct": 0,
                    "strict_pass": False,
                }
            )
            by_group.setdefault(gid, []).append({"recall": 0.0 if req_recs else 0.0, "strict_pass": 0.0})
            continue

        attempted += 1
        is_complete = pred_doc.get("run_status") == "complete"
        if is_complete:
            completed += 1
            completed_required_total += len(req_recs)

        pred_recs = pred_doc.get("records") or []
        total_predicted += len(pred_recs)

        # Coverage candidate recall (source-centric scanner independent of extractor)
        cov = pred_doc.get("coverage") or {}
        cov_cands = cov.get("candidates") or []
        scanned_actionable_utts = {
            c["trigger_span"]["utterance_id"]
            for c in cov_cands
            if c.get("status") != "legitimate_no_record"
        }
        for uid in g_ev_utts:
            if uid in scanned_actionable_utts:
                cov_covered_triggers += 1

        # Structural citation validity across predicted records
        doc_obj = pred_doc.get("document") or {}
        doc_utts = {u["id"]: u["text"] for u in doc_obj.get("utterances", [])}
        doc_sha = doc_obj.get("raw_sha256")
        for pr in pred_recs:
            for bundle in (pr.get("field_evidence") or {}).values():
                for sp in bundle.get("current_support", []):
                    spans_total += 1
                    u_t = doc_utts.get(sp.get("utterance_id"))
                    if (
                        u_t is not None
                        and sp.get("source_sha256") == doc_sha
                        and 0 <= sp.get("start_char", -1) < sp.get("end_char", -1) <= len(u_t)
                        and u_t[sp["start_char"] : sp["end_char"]] == sp.get("quote")
                    ):
                        spans_valid += 1

        # Non-null predicted field counts
        for pr in pred_recs:
            if pr.get("owner_current") is not None:
                field_stats["owner"]["pred_nonnull"] += 1
            if pr.get("supporter_current") is not None:
                field_stats["supporter"]["pred_nonnull"] += 1
            if pr.get("due_current") is not None and pr["due_current"].get("raw") is not None:
                field_stats["due"]["pred_nonnull"] += 1
            if pr.get("condition_current") is not None:
                field_stats["condition"]["pred_nonnull"] += 1

        # Bipartite 1-1 matching between pred_recs and req_recs
        weights: dict[tuple[int, int], float] = {}
        checks_cache: dict[tuple[int, int], dict[str, bool]] = {}
        for i, pr in enumerate(pred_recs):
            for j, gr in enumerate(req_recs):
                ok, w, ch = _record_pair_compatibility(pr, gr)
                if ok:
                    weights[(i, j)] = w
                    checks_cache[(i, j)] = ch

        matched_pairs = _max_weight_bipartite_match(len(pred_recs), len(req_recs), weights)
        matched_pred_indices = {i for i, _ in matched_pairs}
        case_correct = 0

        for i, j in matched_pairs:
            pr = pred_recs[i]
            gr = req_recs[j]
            ch = checks_cache[(i, j)]
            recognized_required += 1
            matched_state_total += 1
            if ch["state"]:
                matched_state_correct += 1

            # Non-null field TP tracking
            if gr.get("owner_current") is not None and ch["owner"]:
                field_stats["owner"]["tp"] += 1
            if gr.get("supporter_current") is not None and ch["supporter"]:
                field_stats["supporter"]["tp"] += 1
            if gr.get("due_current") is not None and gr["due_current"].get("raw") is not None:
                if ch["due"]:
                    field_stats["due"]["tp"] += 1
                p_due = pr.get("due_current") or {}
                g_due = gr["due_current"]
                if g_due.get("resolution_status") == "resolved":
                    if (
                        p_due.get("resolution_status") == "resolved"
                        and p_due.get("normalized_start") == g_due.get("normalized_start")
                        and p_due.get("normalized_end") == g_due.get("normalized_end")
                        and p_due.get("precision") == g_due.get("precision")
                        and p_due.get("relation") == g_due.get("relation")
                    ):
                        temporal_resolvable_exact += 1
                elif g_due.get("resolution_status") in {"unresolved_anchor", "ambiguous", "invalid_date", "event_bound"}:
                    if p_due.get("resolution_status") == g_due.get("resolution_status") and p_due.get("normalized_start") is None:
                        temporal_unresolved_correct += 1
            if gr.get("condition_current") is not None and ch["condition"]:
                field_stats["condition"]["tp"] += 1

            fully_ok = all(ch.values())
            if fully_ok:
                strict_correct_required += 1
                case_correct += 1
                if is_complete:
                    completed_required_correct += 1
                supported_predicted += 1
            elif ch["evidence"]:
                # Grounded partially right match still counted separate from strict_correct
                pass

            # Safe release risk check on high-risk machine_supported predictions
            if pr.get("kind") in {"decision", "action"} and pr.get("publication_status") == "machine_supported":
                high_risk_machine_supported += 1
                if not fully_ok:
                    high_risk_machine_supported_unsupported += 1

        # Unmatched predictions: check high-risk safe release risk
        for i, pr in enumerate(pred_recs):
            if i in matched_pred_indices:
                continue
            if pr.get("kind") in {"decision", "action"} and pr.get("publication_status") == "machine_supported":
                high_risk_machine_supported += 1
                high_risk_machine_supported_unsupported += 1

        if len(req_recs) == 0:
            abstained = is_complete and len(pred_recs) == 0
            if abstained:
                true_neg_abstained += 1
            case_strict = abstained
            case_recall = 1.0 if abstained else 0.0
        else:
            case_strict = is_complete and (case_correct == len(req_recs)) and (len(pred_recs) == len(req_recs))
            case_recall = case_correct / len(req_recs)

        if case_strict:
            strict_case_passes += 1

        per_case.append(
            {
                "case_id": cid,
                "group_id": gid,
                "status": pred_doc.get("run_status"),
                "required_total": len(req_recs),
                "required_correct": case_correct,
                "predicted_total": len(pred_recs),
                "strict_pass": case_strict,
            }
        )
        by_group.setdefault(gid, []).append(
            {"recall": case_recall, "strict_pass": 1.0 if case_strict else 0.0}
        )

    group_macro_recall = (
        round(
            sum(sum(v["recall"] for v in rows) / len(rows) for rows in by_group.values()) / len(by_group),
            4,
        )
        if by_group
        else None
    )
    group_macro_strict = (
        round(
            sum(sum(v["strict_pass"] for v in rows) / len(rows) for rows in by_group.values()) / len(by_group),
            4,
        )
        if by_group
        else None
    )

    return {
        "engine_actual": engine_actual,
        "split": split_label,
        "annotation_mode": "synthetic_oracle",
        "independence_claim": False,
        "planned_cases": planned,
        "attempted_cases": attempted,
        "completed_cases": completed,
        "metrics": {
            "pipeline_completion_planned": _safe_ratio(completed, planned),
            "pipeline_completion_attempted": _safe_ratio(completed, attempted),
            "required_record_recall_e2e": _safe_ratio(strict_correct_required, total_required),
            "required_record_recall_completed": _safe_ratio(completed_required_correct, completed_required_total),
            "recognized_target_recall_e2e": _safe_ratio(recognized_required, total_required),
            "supported_record_precision": _safe_ratio(supported_predicted, total_predicted),
            "final_state_accuracy_matched": _safe_ratio(matched_state_correct, matched_state_total),
            "field_metrics_nonnull": {
                fname: {
                    "precision": _safe_ratio(st["tp"], st["pred_nonnull"]),
                    "recall": _safe_ratio(st["tp"], st["gold_nonnull"]),
                }
                for fname, st in field_stats.items()
            },
            "temporal_resolvable_exact": _safe_ratio(temporal_resolvable_exact, temporal_resolvable_total),
            "temporal_unresolved_correct": _safe_ratio(temporal_unresolved_correct, temporal_unresolved_total),
            "citation_structural_validity": _safe_ratio(spans_valid, spans_total),
            "coverage_candidate_recall": _safe_ratio(cov_covered_triggers, cov_gold_triggers),
            "safe_release_risk": _safe_ratio(high_risk_machine_supported_unsupported, high_risk_machine_supported),
            "true_negative_abstention": _safe_ratio(true_neg_abstained, true_neg_total),
            "strict_case_pass": _safe_ratio(strict_case_passes, planned),
            "group_macro_recall": group_macro_recall,
            "group_macro_strict_pass": group_macro_strict,
            "num_groups": len(by_group),
        },
        "per_case": per_case,
    }


def evaluate_audit_bench(
    findings_by_case: dict[str, list[dict[str, Any]]],
    gold_cases: Sequence[dict[str, Any]],
    *,
    auditor_label: str,
) -> dict[str, Any]:
    """1-1 evaluation on D5 AuditBench (corrupted positives + clean negative controls).

    A no-op auditor returning [] achieves recall=0/N_pos (0.0%), NOT perfect!
    """
    total_planted = 0
    matched_planted = 0
    total_findings = 0
    clean_cases = 0
    clean_false_holds = 0
    per_case: list[dict[str, Any]] = []

    for gcase in gold_cases:
        cid = gcase["case_id"]
        planted = gcase.get("planted_errors") or []
        preds = [f for f in (findings_by_case.get(cid) or []) if f.get("disposition") != "rejected"]
        total_planted += len(planted)
        total_findings += len(preds)

        if not gcase.get("is_corrupted"):
            clean_cases += 1
            if preds:
                clean_false_holds += 1
            per_case.append({"case_id": cid, "is_corrupted": False, "findings": len(preds), "false_hold": bool(preds)})
            continue

        # 1-1 bipartite matching of findings to planted errors
        weights: dict[tuple[int, int], float] = {}
        for i, pf in enumerate(preds):
            pf_utts = {
                sp.get("utterance_id")
                for sp in [*(pf.get("evidence_spans") or []), *(pf.get("counter_spans") or [])]
                if sp.get("utterance_id")
            }
            for j, pe in enumerate(planted):
                cat_ok = pf.get("category") == pe.get("category")
                rec_ok = pe.get("target_record_id") is None or pf.get("target_record_id") == pe.get("target_record_id")
                field_ok = pe.get("field") is None or pf.get("field") == pe.get("field")
                utt_ok = bool(pf_utts & set(pe.get("expected_utterance_ids", [])))
                if cat_ok and rec_ok and utt_ok:
                    weights[(i, j)] = 2.0 if field_ok else 1.5

        matches = _max_weight_bipartite_match(len(preds), len(planted), weights)
        matched_planted += len(matches)
        per_case.append(
            {
                "case_id": cid,
                "is_corrupted": True,
                "planted": len(planted),
                "matched": len(matches),
                "findings": len(preds),
            }
        )

    return {
        "auditor_label": auditor_label,
        "annotation_mode": "synthetic_oracle",
        "metrics": {
            "audit_precision": _safe_ratio(matched_planted, total_findings),
            "audit_recall": _safe_ratio(matched_planted, total_planted),
            "clean_false_hold_rate": _safe_ratio(clean_false_holds, clean_cases),
        },
        "per_case": per_case,
    }


def evaluate_linking_b_cubed(
    predicted_clusters: dict[str, str],
    gold_clusters: dict[str, str],
) -> dict[str, Any]:
    """Compute pairwise P/R/F1 and B-cubed P/R/F1 on aligned mention subset."""
    aligned = sorted(set(predicted_clusters.keys()) & set(gold_clusters.keys()))
    n = len(aligned)
    if n == 0:
        return {
            "aligned_mentions": 0,
            "b_cubed_precision": None,
            "b_cubed_recall": None,
            "b_cubed_f1": None,
            "pairwise_precision": None,
            "pairwise_recall": None,
            "pairwise_f1": None,
        }

    # B-cubed
    bc_p_sum = 0.0
    bc_r_sum = 0.0
    for m in aligned:
        p_same = {x for x in aligned if predicted_clusters[x] == predicted_clusters[m]}
        g_same = {x for x in aligned if gold_clusters[x] == gold_clusters[m]}
        inter = len(p_same & g_same)
        bc_p_sum += inter / len(p_same)
        bc_r_sum += inter / len(g_same)
    bc_p = bc_p_sum / n
    bc_r = bc_r_sum / n
    bc_f1 = (2 * bc_p * bc_r / (bc_p + bc_r)) if (bc_p + bc_r) > 0 else 0.0

    # Pairwise
    tp = fp = fn = 0
    for i in range(n):
        for j in range(i + 1, n):
            mi, mj = aligned[i], aligned[j]
            same_p = predicted_clusters[mi] == predicted_clusters[mj]
            same_g = gold_clusters[mi] == gold_clusters[mj]
            if same_p and same_g:
                tp += 1
            elif same_p and not same_g:
                fp += 1
            elif not same_p and same_g:
                fn += 1
    pw_p = tp / (tp + fp) if (tp + fp) > 0 else None
    pw_r = tp / (tp + fn) if (tp + fn) > 0 else None
    pw_f1 = (2 * pw_p * pw_r / (pw_p + pw_r)) if (pw_p and pw_r and (pw_p + pw_r) > 0) else (0.0 if (pw_p is not None and pw_r is not None) else None)

    return {
        "aligned_mentions": n,
        "b_cubed_precision": round(bc_p, 4),
        "b_cubed_recall": round(bc_r, 4),
        "b_cubed_f1": round(bc_f1, 4),
        "pairwise_precision": round(pw_p, 4) if pw_p is not None else None,
        "pairwise_recall": round(pw_r, 4) if pw_r is not None else None,
        "pairwise_f1": round(pw_f1, 4) if pw_f1 is not None else None,
    }


def paired_group_bootstrap(
    scores_a: dict[str, float],
    scores_b: dict[str, float],
    *,
    n_draws: int = 2000,
    seed: int = 20261205,
) -> dict[str, Any]:
    """95% percentile bootstrap of paired group-level differences (B - A)."""
    common_groups = sorted(set(scores_a.keys()) & set(scores_b.keys()))
    n = len(common_groups)
    if n == 0:
        return {"n_groups": 0, "mean_diff": None, "ci_low": None, "ci_high": None, "note": "No overlapping groups."}
    diffs = [scores_b[g] - scores_a[g] for g in common_groups]
    obs_mean = sum(diffs) / n
    rng = random.Random(seed)
    boot_means: list[float] = []
    for _ in range(n_draws):
        sample = [diffs[rng.randrange(n)] for _ in range(n)]
        boot_means.append(sum(sample) / n)
    boot_means.sort()
    lo = boot_means[int(0.025 * n_draws)]
    hi = boot_means[int(0.975 * n_draws)]
    note = "Descriptive only (small sample n_groups < 10)." if n < 10 else "Paired group bootstrap (2000 draws)."
    return {
        "n_groups": n,
        "mean_diff": round(obs_mean, 4),
        "ci_low": round(lo, 4),
        "ci_high": round(hi, 4),
        "n_draws": n_draws,
        "seed": seed,
        "note": note,
    }
