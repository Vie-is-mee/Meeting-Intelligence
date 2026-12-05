"""T06 tests: independent oracle AST isolation, determinism, leakage, O1 check, AuditBench, scorer."""
from __future__ import annotations

import ast
import json
from pathlib import Path

from benchmarks.meeting_v2.generators.meeting_sim import write_benchmark_bundle
from benchmarks.meeting_v2.scorer.metrics import (
    evaluate_audit_bench,
    evaluate_e2e_predictions,
    evaluate_linking_b_cubed,
    paired_group_bootstrap,
)
from benchmarks.meeting_v2.validator import validate_benchmark_manifest
from meeting_intelligence.v2.audit import run_scoped_audit
from meeting_intelligence.v2.chunking import chunk_transcript
from meeting_intelligence.v2.contracts import ExtractedEvent, FieldPatch, RecordV2, ResolvedEvent, sha256_text
from meeting_intelligence.v2.coverage import scan_source_coverage
from meeting_intelligence.v2.extraction import ExtractedEventEnvelope
from meeting_intelligence.v2.linking import link_events
from meeting_intelligence.v2.policy import apply_publication_policy
from meeting_intelligence.v2.reducer import reduce_linked_events
from meeting_intelligence.v2.transcript import parse_transcript_v2, resolve_exact_quote_span


def test_oracle_has_zero_production_imports():
    oracle_path = Path(__file__).resolve().parents[2] / "benchmarks" / "meeting_v2" / "oracle.py"
    tree = ast.parse(oracle_path.read_text(encoding="utf-8"))
    imported: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported.append(alias.name)
        elif isinstance(node, ast.ImportFrom):
            imported.append(node.module or "")
    forbidden = [m for m in imported if "meeting_intelligence" in m]
    assert forbidden == [], f"Oracle must NOT import production code, found: {forbidden}"


def test_benchmark_seed_determinism_counts_and_leakage_validation(tmp_path):
    m1 = write_benchmark_bundle(tmp_path / "b1", seed=20261205, profile="full_p0")
    m2 = write_benchmark_bundle(tmp_path / "b2", seed=20261205, profile="full_p0")

    # Bit-for-bit deterministic hashes across repeated runs
    assert m1["files_sha256"] == m2["files_sha256"]

    # Full P0 counts verified
    assert m1["tracks"]["d1_meeting_sim"]["total_groups"] == 48
    assert m1["tracks"]["d1_meeting_sim"]["splits"] == {"train": 24, "dev": 12, "test_frozen": 12}
    assert m1["tracks"]["d1_meeting_sim"]["true_negative_groups"] >= 8
    assert m1["tracks"]["d2_long_stress"]["total_groups"] == 12
    assert m1["tracks"]["d2_long_stress"]["total_cases"] == 36
    assert m1["tracks"]["d5_audit_bench"]["total_pairs"] == 24
    assert m1["tracks"]["d5_audit_bench"]["positive_corrupted"] == 12
    assert m1["tracks"]["d5_audit_bench"]["clean_controls"] == 12

    # Validator passes with zero leakage, zero near-duplicates, exact gold spans
    v1 = validate_benchmark_manifest(tmp_path / "b1" / "dataset_manifest.json")
    assert v1["valid"] is True, v1["errors"]
    assert v1["near_duplicate_cross_split_pairs"] == 0

    # Mini profile also validates cleanly
    m_mini = write_benchmark_bundle(tmp_path / "mini", seed=20261205, profile="mini")
    assert m_mini["tracks"]["d1_meeting_sim"]["total_groups"] == 24
    v_mini = validate_benchmark_manifest(tmp_path / "mini" / "dataset_manifest.json")
    assert v_mini["valid"] is True, v_mini["errors"]


def test_o1_oracle_events_into_v2_reducer_cross_check(tmp_path):
    """Diagnostic O1: inject gold events from independent oracle into production V2 linker+reducer."""
    write_benchmark_bundle(tmp_path / "b", seed=20261205, profile="full_p0")
    inputs = [
        json.loads(line)
        for line in (tmp_path / "b" / "inputs" / "d1_meeting_sim_dev.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    golds = [
        json.loads(line)
        for line in (tmp_path / "b" / "gold" / "d1_meeting_sim_dev.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    gold_by_cid = {g["case_id"]: g for g in golds}

    preds_by_case = {}
    for inp in inputs:
        cid = inp["case_id"]
        g = gold_by_cid[cid]
        doc = parse_transcript_v2(
            inp["transcript"],
            meeting_id=inp["meeting_id"],
            meeting_started_at=inp["meeting_started_at"],
            timezone=inp["timezone"],
            locale=inp["locale"],
        )
        chunks = chunk_transcript(doc)
        envelopes: list[ExtractedEventEnvelope] = []
        rec_by_ent = {r["latent_entity_id"]: r for r in g["required_records"]}
        for idx, gev in enumerate(g["gold_events"]):
            sp_d = gev["trigger_span"]
            trig = resolve_exact_quote_span(
                doc,
                sp_d["utterance_id"],
                sp_d["quote"],
                role="trigger",
                start_char=sp_d["start_char"],
                end_char=sp_d["end_char"],
            )
            sup_span = trig.model_copy(update={"role": "support"})
            patches: list[FieldPatch] = []
            set_f = gev.get("set_fields", {})
            clr_f = gev.get("clear_fields", [])
            if "owner" in set_f and set_f["owner"]:
                patches.append(FieldPatch(field="owner", op="set", value=set_f["owner"], evidence=[sup_span]))
            if "supporter" in set_f and set_f["supporter"]:
                patches.append(FieldPatch(field="supporter", op="set", value=set_f["supporter"], evidence=[sup_span]))
            if "due_raw" in set_f and set_f["due_raw"]:
                patches.append(FieldPatch(field="due", op="set", value=set_f["due_raw"], evidence=[sup_span]))
            if "condition" in set_f and set_f["condition"]:
                patches.append(FieldPatch(field="condition", op="set", value=set_f["condition"], evidence=[sup_span]))
            if "block_reason" in set_f and set_f["block_reason"]:
                patches.append(FieldPatch(field="condition", op="set", value=set_f["block_reason"], evidence=[sup_span]))
            if "due_raw" in clr_f:
                patches.append(FieldPatch(field="due", op="clear", value=None, evidence=[sup_span]))

            ent_meta = rec_by_ent[gev["latent_entity_id"]]
            ev = ExtractedEvent(
                event_local_id=f"o1:e{idx:03d}",
                kind=gev["kind"],
                event_type=gev["event_type"],
                topic_hint=ent_meta["topic"],
                speech_act=gev["event_type"],
                trigger=trig,
                patches=patches,
                content=set_f.get("content") or ent_meta["meaning"],
            )
            envelopes.append(ExtractedEventEnvelope(chunk_id="o1", raw_response_hash=sha256_text(f"{cid}:{idx}"), event=ev))

        lres = link_events(doc, envelopes)
        recs = reduce_linked_events(doc, lres.linked_events, relations=lres.relations)
        cov = scan_source_coverage(doc, chunks, lres.linked_events, recs)
        audit_out = run_scoped_audit(doc, recs, lres.linked_events, cov, provider=None)
        pub = apply_publication_policy(
            audit_out.records,
            audit_out.findings,
            cov,
            extraction_complete=True,
            verification_complete=True,
            unresolved_events=lres.unresolved_events,
        )
        preds_by_case[cid] = {
            "run_status": "complete",
            "document": doc.model_dump(mode="json"),
            "records": [r.model_dump(mode="json") for r in pub],
            "coverage": cov.model_dump(mode="json"),
        }

    report = evaluate_e2e_predictions(
        preds_by_case,
        golds,
        engine_actual="o1_oracle_diagnostic_not_real_llm",
        split_label="d1_dev",
    )
    m = report["metrics"]
    assert m["pipeline_completion_planned"]["value"] == 1.0
    assert m["required_record_recall_e2e"]["value"] == 1.0, report["per_case"]
    assert m["citation_structural_validity"]["value"] == 1.0
    assert m["temporal_resolvable_exact"]["value"] == 1.0
    assert m["temporal_unresolved_correct"]["value"] == 1.0
    assert m["strict_case_pass"]["value"] == 1.0


def test_scorer_negative_controls_zero_denom_duplicate_and_auditbench(tmp_path):
    write_benchmark_bundle(tmp_path / "b", seed=20261205, profile="full_p0")
    golds_d1 = [
        json.loads(line)
        for line in (tmp_path / "b" / "gold" / "d1_meeting_sim_dev.jsonl").read_text(encoding="utf-8").splitlines()
    ]

    # 1. All-NOT_RUN predictions -> planned denominator retained (0/12 completion, 0/N recall, N/A precision!)
    rep_empty = evaluate_e2e_predictions({}, golds_d1, engine_actual="none", split_label="d1_dev")
    assert rep_empty["metrics"]["pipeline_completion_planned"]["n"] == 0
    assert rep_empty["metrics"]["pipeline_completion_planned"]["N"] == len(golds_d1)
    assert rep_empty["metrics"]["required_record_recall_e2e"]["value"] == 0.0
    assert rep_empty["metrics"]["supported_record_precision"]["value"] is None
    assert rep_empty["metrics"]["supported_record_precision"]["display"] == "N/A (0/0)"

    # 2. Duplicate prediction cannot double-match a single gold record
    one_gold = [g for g in golds_d1 if len(g["required_records"]) == 2][0]
    r0 = one_gold["required_records"][0]
    dup_pred_rec = {
        "kind": r0["kind"],
        "topic": r0["topic"],
        "content": r0["meaning"],
        "semantic_state": r0["expected_state"],
        "owner_current": r0["owner_current"],
        "supporter_current": r0["supporter_current"],
        "due_current": r0["due_current"],
        "condition_current": r0["condition_current"],
        "field_evidence": {},
        "timeline": [{"trigger_span": sp} for sp in r0["trigger_spans"]],
        "publication_status": "review_required",
    }
    rep_dup = evaluate_e2e_predictions(
        {one_gold["case_id"]: {"run_status": "complete", "records": [dup_pred_rec, dup_pred_rec]}},
        [one_gold],
        engine_actual="dup_test",
        split_label="single",
    )
    # Only 1 of 2 required matched despite 2 identical predictions -> precision 1/2, recall 1/2!
    assert rep_dup["metrics"]["required_record_recall_e2e"]["n"] == 1
    assert rep_dup["metrics"]["required_record_recall_e2e"]["N"] == 2
    assert rep_dup["metrics"]["supported_record_precision"]["n"] == 1
    assert rep_dup["metrics"]["supported_record_precision"]["N"] == 2

    # 3. D5 AuditBench: No-op auditor vs V2 deterministic verifier+coverage!
    d5_in = [
        json.loads(line)
        for line in (tmp_path / "b" / "inputs" / "d5_audit_bench_dev.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    d5_gold = [
        json.loads(line)
        for line in (tmp_path / "b" / "gold" / "d5_audit_bench_dev.jsonl").read_text(encoding="utf-8").splitlines()
    ]

    # No-op auditor MUST score 0.0 recall (NOT perfect!)
    noop_rep = evaluate_audit_bench({}, d5_gold, auditor_label="noop_control")
    assert noop_rep["metrics"]["audit_recall"]["value"] == 0.0
    assert noop_rep["metrics"]["audit_precision"]["value"] is None
    assert noop_rep["metrics"]["clean_false_hold_rate"]["value"] == 0.0

    # V2 deterministic verifier + coverage scanner on D5 AuditBench dev
    v2_findings_by_case = {}
    for row in d5_in:
        doc = parse_transcript_v2(row["transcript"])
        chunks = chunk_transcript(doc)
        recs = [RecordV2.model_validate(r) for r in row["candidate_records"]]
        # Reconstruct synthetic linked events from timeline for coverage reconciliation
        synth_events = [
            ResolvedEvent(
                global_event_id=f"{row['case_id']}_{r.record_id}_{st.event_id}",
                source_chunk_ids=[chunks[0].chunk_id],
                local_event_ids=[st.event_id],
                linked_entity_id=r.entity_id,
                trigger_order=st.trigger_order,
                kind=r.kind,
                event_type=st.event_type,
                topic_hint=r.topic,
                speech_act=st.event_type,
                trigger=st.trigger_span,
                content=r.content,
            )
            for r in recs
            for st in r.timeline
        ]
        cov = scan_source_coverage(doc, chunks, synth_events, recs)
        out = run_scoped_audit(doc, recs, synth_events, cov, provider=None)
        v2_findings_by_case[row["case_id"]] = [f.model_dump(mode="json") for f in out.findings]

    v2_rep = evaluate_audit_bench(v2_findings_by_case, d5_gold, auditor_label="v2_deterministic_v0_v1_coverage")
    assert v2_rep["metrics"]["audit_recall"]["value"] == 1.0, v2_rep["per_case"]
    assert v2_rep["metrics"]["audit_precision"]["value"] == 1.0, v2_rep["per_case"]
    assert v2_rep["metrics"]["clean_false_hold_rate"]["value"] == 0.0, v2_rep["per_case"]

    # 4. B-cubed linking & paired group bootstrap
    bc = evaluate_linking_b_cubed({"m1": "c1", "m2": "c1", "m3": "c2"}, {"m1": "g1", "m2": "g1", "m3": "g2"})
    assert bc["b_cubed_f1"] == 1.0
    assert bc["pairwise_f1"] == 1.0

    boot1 = paired_group_bootstrap({"g1": 0.4, "g2": 0.5, "g3": 0.6}, {"g1": 0.8, "g2": 0.7, "g3": 0.9}, seed=7)
    boot2 = paired_group_bootstrap({"g1": 0.4, "g2": 0.5, "g3": 0.6}, {"g1": 0.8, "g2": 0.7, "g3": 0.9}, seed=7)
    assert boot1 == boot2
    assert boot1["mean_diff"] > 0.0
