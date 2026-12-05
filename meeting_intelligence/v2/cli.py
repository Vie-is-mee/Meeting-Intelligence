"""Reproducible offline-first CLI for Meeting-Intelligence V2.

Exit codes:
  0   - Completed successfully
  2   - Configuration, validation, or usage error
  3   - Partial run (some chunks/cases incomplete)
  4   - Provider / budget / network authorization blocked
  130 - Interrupted by caller
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from benchmarks.meeting_v2.generators.meeting_sim import write_benchmark_bundle
from benchmarks.meeting_v2.scorer.metrics import evaluate_audit_bench, evaluate_e2e_predictions
from benchmarks.meeting_v2.validator import validate_benchmark_manifest

from .artifacts import (
    ResumeMismatchError,
    RunManifestLock,
    RunStore,
    atomic_write_json,
    utc_now_iso,
)
from .audit import run_scoped_audit
from .budget import BudgetConfig
from .chunking import ChunkingConfig, chunk_transcript
from .contracts import RecordV2, ResolvedEvent, sha256_canonical, sha256_text
from .coverage import scan_source_coverage
from .extraction import ExtractedEventEnvelope
from .pipeline import PIPELINE_CODE_VERSION, analyze_v2, replay_events_v2
from .transcript import parse_transcript_v2


def _load_jsonl(path: Path) -> list[dict[str, Any]]:
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def _cmd_parse(args: argparse.Namespace) -> int:
    in_path = Path(args.input)
    if not in_path.is_file():
        print(f"Input file not found: {in_path}", file=sys.stderr)
        return 2
    raw = in_path.read_bytes()
    doc = parse_transcript_v2(
        raw,
        meeting_id=args.meeting_id,
        meeting_started_at=args.anchor,
        timezone=args.timezone,
        locale=args.locale,
    )
    chunks = chunk_transcript(doc)
    payload = {
        "document": doc.model_dump(mode="json"),
        "chunks": [c.model_dump(mode="json") for c in chunks],
    }
    atomic_write_json(Path(args.out), payload)
    print(f"Parsed {len(doc.utterances)} utterances -> {len(chunks)} chunk(s); sha256={doc.raw_sha256[:12]}")
    return 0


def _cmd_generate_sim(args: argparse.Namespace) -> int:
    manifest = write_benchmark_bundle(Path(args.out), seed=args.seed, profile=args.profile)
    print(
        f"Generated benchmark profile={args.profile} seed={args.seed} -> {args.out} "
        f"(D1={manifest['tracks']['d1_meeting_sim']['total_cases']}, "
        f"D2={manifest['tracks']['d2_long_stress']['total_cases']}, "
        f"D5={manifest['tracks']['d5_audit_bench']['total_pairs']})"
    )
    return 0


def _cmd_validate_dataset(args: argparse.Namespace) -> int:
    report = validate_benchmark_manifest(Path(args.manifest))
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["valid"] else 2


def _cmd_run(args: argparse.Namespace) -> int:
    inputs_path = Path(args.inputs)
    if not inputs_path.is_file():
        print(f"Inputs file not found: {inputs_path}", file=sys.stderr)
        return 2
    cfg_raw: dict[str, Any] = {}
    if args.config:
        cfg_path = Path(args.config)
        if not cfg_path.is_file():
            print(f"Config file not found: {cfg_path}", file=sys.stderr)
            return 2
        cfg_raw = json.loads(cfg_path.read_text(encoding="utf-8"))

    engine = args.engine or cfg_raw.get("engine", "offline_rules")
    if engine in {"llm_api", "local_model"} and not args.allow_network:
        print(
            "BLOCKED: live/local network engine requires explicit --allow-network and authorized budget.",
            file=sys.stderr,
        )
        return 4

    chunk_cfg = ChunkingConfig.model_validate(cfg_raw.get("chunk_config", {}))
    budget_dict = dict(cfg_raw.get("budget_config", {}))
    if args.max_attempts is not None:
        budget_dict["max_provider_attempts"] = args.max_attempts
    if args.max_total_tokens is not None:
        budget_dict["max_input_tokens_total"] = args.max_total_tokens
    if args.deadline is not None:
        budget_dict["deadline_s"] = args.deadline
    budget_cfg = BudgetConfig.model_validate(budget_dict)

    rows = _load_jsonl(inputs_path)
    out_dir = Path(args.out)
    store = RunStore(out_dir)

    input_hash = sha256_text(inputs_path.read_text(encoding="utf-8"))
    cfg_hash = sha256_canonical(
        {
            "engine": engine,
            "chunk_config": chunk_cfg.model_dump(),
            "budget_config": budget_cfg.model_dump(),
            "dry_run": args.dry_run,
        }
    )
    lock = RunManifestLock(
        run_id=out_dir.name,
        created_utc=utc_now_iso(),
        engine=engine,
        model_id="offline_rules_v2" if engine == "offline_rules" else cfg_raw.get("model_id"),
        config_hash=cfg_hash,
        code_version=PIPELINE_CODE_VERSION,
        input_hash=input_hash,
        requested_case_ids=[r["case_id"] for r in rows],
    )
    try:
        store.init_or_verify_lock(lock, allow_resume=args.resume)
    except ResumeMismatchError as exc:
        print(str(exc), file=sys.stderr)
        return 2

    results_map: dict[str, dict[str, Any]] = {}
    all_events_rows: list[dict[str, Any]] = []
    all_records_rows: list[dict[str, Any]] = []
    all_findings_rows: list[dict[str, Any]] = []
    case_index: list[dict[str, Any]] = []
    any_partial = False
    any_failed = False

    for row in rows:
        cid = row["case_id"]
        if row.get("track") == "D5_AuditBench":
            # AuditBench mode: run V0/V1 verifier + source-centric coverage on frozen candidate_records
            doc = parse_transcript_v2(row["transcript"], meeting_id=cid)
            chunks = chunk_transcript(doc, chunk_cfg)
            recs = [RecordV2.model_validate(r) for r in row.get("candidate_records", [])]
            synth_evs = [
                ResolvedEvent(
                    global_event_id=f"{cid}_{r.record_id}_{st.event_id}",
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
            cov = scan_source_coverage(doc, chunks, synth_evs, recs)
            audit_out = run_scoped_audit(doc, recs, synth_evs, cov, provider=None)
            f_list = [f.model_dump(mode="json") for f in audit_out.findings]
            results_map[cid] = {
                "case_id": cid,
                "track": "D5_AuditBench",
                "run_status": "complete",
                "findings": f_list,
                "invalid_findings": [q.model_dump(mode="json") for q in audit_out.invalid_findings],
            }
            all_findings_rows.extend({"case_id": cid, **f} for f in f_list)
            case_index.append({"case_id": cid, "status": "complete", "findings": len(f_list)})
            continue

        res = analyze_v2(
            row["transcript"],
            engine=engine,  # type: ignore[arg-type]
            chunk_config=chunk_cfg,
            budget_config=budget_cfg,
            meeting_id=row.get("meeting_id") or cid,
            meeting_started_at=row.get("meeting_started_at"),
            timezone=row.get("timezone"),
            locale=row.get("locale", "vi-VN"),
            allow_network=args.allow_network,
            store=store,
            run_id=f"{out_dir.name}:{cid}",
            dry_run=args.dry_run,
        )
        res_dict = res.model_dump(mode="json")
        results_map[cid] = res_dict
        if res.run_status == "partial":
            any_partial = True
        elif res.run_status in {"failed", "cancelled"}:
            any_failed = True
        for ev in res.events:
            all_events_rows.append({"case_id": cid, **ev.model_dump(mode="json")})
        for rec in res.records:
            all_records_rows.append({"case_id": cid, **rec.model_dump(mode="json")})
        for fnd in res.findings:
            all_findings_rows.append({"case_id": cid, **fnd.model_dump(mode="json")})
        case_index.append(
            {
                "case_id": cid,
                "group_id": row.get("group_id"),
                "run_status": res.run_status,
                "records": len(res.records),
                "findings": len(res.findings),
            }
        )

    store.write_artifact_json("results_by_case.json", results_map)
    store.write_artifact_jsonl("case_index.jsonl", case_index)
    store.write_artifact_jsonl("events.jsonl", all_events_rows)
    store.write_artifact_jsonl("records.jsonl", all_records_rows)
    store.write_artifact_jsonl("findings.jsonl", all_findings_rows)
    overall_status = "failed" if any_failed else ("partial" if any_partial else "complete")
    store.write_status(
        {
            "run_id": out_dir.name,
            "engine": engine,
            "status": overall_status,
            "cases_planned": len(rows),
            "cases_written": len(results_map),
            "updated_utc": utc_now_iso(),
        }
    )
    print(f"Run {out_dir.name} ({engine}): status={overall_status}, cases={len(results_map)}/{len(rows)}")
    if any_failed:
        return 4
    if any_partial:
        return 3
    return 0


def _cmd_evaluate(args: argparse.Namespace) -> int:
    run_dir = Path(args.run)
    gold_path = Path(args.gold)
    results_path = run_dir / "results_by_case.json"
    if not results_path.is_file() or not gold_path.is_file():
        print("Missing run results_by_case.json or gold JSONL.", file=sys.stderr)
        return 2

    preds = json.loads(results_path.read_text(encoding="utf-8"))
    golds = _load_jsonl(gold_path)
    lock_path = run_dir / "manifest.lock.json"
    engine_actual = "unknown"
    if lock_path.is_file():
        engine_actual = json.loads(lock_path.read_text(encoding="utf-8")).get("engine", "unknown")

    is_auditbench = args.track == "auditbench" or (golds and golds[0].get("track") == "D5_AuditBench")
    if is_auditbench:
        findings_by_case = {cid: row.get("findings", []) for cid, row in preds.items()}
        report = evaluate_audit_bench(
            findings_by_case,
            golds,
            auditor_label=f"v2_{engine_actual}",
        )
    else:
        split_label = golds[0].get("split", "unknown") if golds else "empty"
        report = evaluate_e2e_predictions(
            preds,
            golds,
            engine_actual=engine_actual,
            split_label=split_label,
        )

    out_path = Path(args.out)
    atomic_write_json(out_path, report)
    print(json.dumps(report["metrics"], ensure_ascii=False, indent=2))
    return 0


def _cmd_replay(args: argparse.Namespace) -> int:
    events_path = Path(args.events)
    inputs_path = Path(args.inputs)
    if not events_path.is_file() or not inputs_path.is_file():
        print("Missing events.jsonl or inputs JSONL.", file=sys.stderr)
        return 2
    in_rows = {r["case_id"]: r for r in _load_jsonl(inputs_path)}
    ev_rows = _load_jsonl(events_path)
    by_case: dict[str, list[ExtractedEventEnvelope]] = {}
    for row in ev_rows:
        cid = row["case_id"]
        # Re-hydrate saved ResolvedEvent back into ExtractedEventEnvelope for pure reducer replay
        from .contracts import ExtractedEvent

        ev_obj = ExtractedEvent(
            event_local_id=(row.get("local_event_ids") or [row["global_event_id"]])[0],
            kind=row["kind"],
            event_type=row["event_type"],
            topic_hint=row["topic_hint"],
            issue_key_hint=row.get("issue_key_hint"),
            speaker_id=row.get("speaker_id"),
            scope=row.get("scope", "current_meeting"),
            speech_act=row["speech_act"],
            polarity=row.get("polarity", "affirmed"),
            modality=row.get("modality", "asserted"),
            trigger=row["trigger"],
            support_spans=row.get("support_spans", []),
            candidate_references=row.get("candidate_references", []),
            patches=row.get("patches", []),
            content=row.get("content"),
            within_turn_ordinal=row.get("within_turn_ordinal", 0),
        )
        by_case.setdefault(cid, []).append(
            ExtractedEventEnvelope(
                chunk_id=(row.get("source_chunk_ids") or ["replay"])[0],
                raw_response_hash=(row.get("raw_response_hashes") or [sha256_text(cid)])[0],
                event=ev_obj,
            )
        )

    out_dir = Path(args.out)
    store = RunStore(out_dir)
    results_map: dict[str, Any] = {}
    for cid, row in in_rows.items():
        doc = parse_transcript_v2(
            row["transcript"],
            meeting_id=row.get("meeting_id") or cid,
            meeting_started_at=row.get("meeting_started_at"),
            timezone=row.get("timezone"),
            locale=row.get("locale", "vi-VN"),
        )
        res = replay_events_v2(doc, by_case.get(cid, []))
        results_map[cid] = res.model_dump(mode="json")

    store.write_artifact_json("results_by_case.json", results_map)
    store.write_status(
        {"run_id": out_dir.name, "engine": "replay", "status": "complete", "cases": len(results_map)}
    )
    print(f"Replayed {len(results_map)} case(s) -> {out_dir}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m meeting_intelligence.v2.cli",
        description="Meeting-Intelligence V2 — Offline-first Evidence-Grounded Temporal Intelligence Lab CLI",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_parse = sub.add_parser("parse", help="Parse transcript into immutable V2 document + token chunks")
    p_parse.add_argument("--input", required=True)
    p_parse.add_argument("--out", required=True)
    p_parse.add_argument("--meeting-id", default=None)
    p_parse.add_argument("--anchor", default=None, help="Explicit ISO meeting_started_at with timezone")
    p_parse.add_argument("--timezone", default=None)
    p_parse.add_argument("--locale", default="vi-VN")

    p_gen = sub.add_parser("generate-sim", help="Generate deterministic D1/D2/D5 synthetic benchmark bundle")
    p_gen.add_argument("--seed", type=int, default=20261205)
    p_gen.add_argument("--profile", choices=["full_p0", "mini"], default="full_p0")
    p_gen.add_argument("--out", required=True)

    p_val = sub.add_parser("validate-dataset", help="Verify checksums, split isolation, leakage, and spans")
    p_val.add_argument("--manifest", required=True)

    p_run = sub.add_parser("run", help="Run V2 pipeline over a JSONL inputs file")
    p_run.add_argument("--inputs", required=True)
    p_run.add_argument("--config", default=None)
    p_run.add_argument("--out", required=True)
    p_run.add_argument("--engine", choices=["offline_rules", "mock", "replay", "llm_api", "local_model"], default=None)
    p_run.add_argument("--max-attempts", type=int, default=None)
    p_run.add_argument("--max-total-tokens", type=int, default=None)
    p_run.add_argument("--deadline", type=float, default=None)
    p_run.add_argument("--resume", action="store_true")
    p_run.add_argument("--dry-run", action="store_true")
    p_run.add_argument("--allow-network", action="store_true")

    p_eval = sub.add_parser("evaluate", help="Evaluate run outputs against physically separate gold JSONL")
    p_eval.add_argument("--run", required=True)
    p_eval.add_argument("--gold", required=True)
    p_eval.add_argument("--out", required=True)
    p_eval.add_argument("--track", choices=["auto", "e2e", "auditbench"], default="auto")

    p_rep = sub.add_parser("replay", help="Replay saved events.jsonl through linking/reducer/coverage/audit")
    p_rep.add_argument("--events", required=True)
    p_rep.add_argument("--inputs", required=True)
    p_rep.add_argument("--out", required=True)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if args.command == "parse":
            return _cmd_parse(args)
        if args.command == "generate-sim":
            return _cmd_generate_sim(args)
        if args.command == "validate-dataset":
            return _cmd_validate_dataset(args)
        if args.command == "run":
            return _cmd_run(args)
        if args.command == "evaluate":
            return _cmd_evaluate(args)
        if args.command == "replay":
            return _cmd_replay(args)
        return 2
    except KeyboardInterrupt:
        return 130
    except ValueError as exc:
        print(f"Validation error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
