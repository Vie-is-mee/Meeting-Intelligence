"""T07 end-to-end tests: V2 pipeline, CLI commands, dry-run, replay, V1 compatibility, web API."""
from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request

from meeting_intelligence.v2.cli import main as cli_main
from meeting_intelligence.v2.compatibility import result_v2_to_v1
from meeting_intelligence.v2.pipeline import analyze_v2
from web import InspectionServer


def test_v2_offline_pipeline_compatibility_and_dry_run():
    raw = "\n".join(
        [
            "09:00 | Lan | Chốt dùng hệ thống S nếu kiểm thử đạt 100 lượt.",
            "09:01 | Huy | Tôi nhận viết tài liệu web, hạn ngày mai.",
            "09:02 | Mai | Tôi nhận viết tài liệu mobile, hạn ngày mai.",
            "09:03 | Huy | Tôi không còn phụ trách tài liệu web, Bình nhận thay.",
            "09:04 | Bình | Bỏ hạn ngày mai của việc web.",
            "09:05 | Mai | Hủy việc viết tài liệu mobile, nhu cầu có hướng dẫn mobile vẫn giữ.",
            "09:06 | Lan | Mở lại lựa chọn hệ thống S, hôm nay chưa quyết định.",
        ]
    )
    # 1. Dry-run returns preflight chunk estimates with partial status and zero execution
    dry = analyze_v2(raw, engine="offline_rules", dry_run=True)
    assert dry.run_status == "partial"
    assert dry.coverage_incomplete is True
    assert dry.records == []
    assert dry.token_usage["estimated_input_tokens"] > 0

    # 2. Full offline vertical slice run
    res = analyze_v2(
        raw,
        engine="offline_rules",
        meeting_started_at="2026-11-30T09:00:00+07:00",
        timezone="Asia/Ho_Chi_Minh",
    )
    assert res.run_status == "complete"
    assert res.engine == "offline_rules"
    assert res.coverage is not None and res.coverage.coverage_mode == "lexical_only"

    # Compatibility adapter preserves provenance and never exposes historical cancelled owner as current
    v1 = result_v2_to_v1(res)
    assert v1.engine == "offline_rules"
    cancelled_v1 = [r for r in v1.records if r.kind == "action" and r.meeting_status == "cancelled"]
    assert len(cancelled_v1) == 1
    assert cancelled_v1[0].owner is None
    assert any("lịch sử" in w for w in cancelled_v1[0].warnings)


def test_cli_full_offline_workflow_parse_generate_validate_run_evaluate_replay(tmp_path):
    # 1. parse
    sample_txt = tmp_path / "sample.txt"
    sample_txt.write_text("09:00 | Lan | Chốt dùng hệ thống S.\n09:01 | Huy | Tôi nhận viết tài liệu web.\n", encoding="utf-8")
    parse_out = tmp_path / "parsed.json"
    assert cli_main(["parse", "--input", str(sample_txt), "--out", str(parse_out)]) == 0
    parsed = json.loads(parse_out.read_text(encoding="utf-8"))
    assert len(parsed["document"]["utterances"]) == 2

    # 2. generate-sim & validate-dataset
    bench_dir = tmp_path / "bench"
    assert cli_main(["generate-sim", "--seed", "20261205", "--profile", "mini", "--out", str(bench_dir)]) == 0
    assert cli_main(["validate-dataset", "--manifest", str(bench_dir / "dataset_manifest.json")]) == 0

    # 3. run blocked if llm_api without --allow-network (exit code 4!)
    blocked_out = tmp_path / "blocked_run"
    assert (
        cli_main(
            [
                "run",
                "--inputs",
                str(bench_dir / "inputs" / "d1_meeting_sim_dev.jsonl"),
                "--engine",
                "llm_api",
                "--out",
                str(blocked_out),
            ]
        )
        == 4
    )

    # 4. dry-run returns exit code 3 (partial)
    dry_out = tmp_path / "dry_run"
    assert (
        cli_main(
            [
                "run",
                "--inputs",
                str(bench_dir / "inputs" / "d1_meeting_sim_dev.jsonl"),
                "--engine",
                "offline_rules",
                "--dry-run",
                "--out",
                str(dry_out),
            ]
        )
        == 3
    )

    # 5. offline run on D1 dev + evaluate + replay
    run_d1 = tmp_path / "run_d1_dev"
    assert (
        cli_main(
            [
                "run",
                "--inputs",
                str(bench_dir / "inputs" / "d1_meeting_sim_dev.jsonl"),
                "--config",
                "configs/meeting_v2/offline_rules.json",
                "--out",
                str(run_d1),
            ]
        )
        == 0
    )
    eval_d1 = tmp_path / "eval_d1.json"
    assert (
        cli_main(
            [
                "evaluate",
                "--run",
                str(run_d1),
                "--gold",
                str(bench_dir / "gold" / "d1_meeting_sim_dev.jsonl"),
                "--out",
                str(eval_d1),
            ]
        )
        == 0
    )
    ev_report = json.loads(eval_d1.read_text(encoding="utf-8"))
    assert ev_report["engine_actual"] == "offline_rules"
    assert ev_report["metrics"]["pipeline_completion_planned"]["value"] == 1.0

    # 6. replay saved events.jsonl cleanly
    replay_dir = tmp_path / "replay_d1"
    assert (
        cli_main(
            [
                "replay",
                "--events",
                str(run_d1 / "events.jsonl"),
                "--inputs",
                str(bench_dir / "inputs" / "d1_meeting_sim_dev.jsonl"),
                "--out",
                str(replay_dir),
            ]
        )
        == 0
    )
    assert (replay_dir / "results_by_case.json").is_file()

    # 7. AuditBench CLI run + evaluate
    run_d5 = tmp_path / "run_d5_dev"
    assert (
        cli_main(
            [
                "run",
                "--inputs",
                str(bench_dir / "inputs" / "d5_audit_bench_dev.jsonl"),
                "--config",
                "configs/meeting_v2/offline_rules.json",
                "--out",
                str(run_d5),
            ]
        )
        == 0
    )
    eval_d5 = tmp_path / "eval_d5.json"
    assert (
        cli_main(
            [
                "evaluate",
                "--run",
                str(run_d5),
                "--gold",
                str(bench_dir / "gold" / "d5_audit_bench_dev.jsonl"),
                "--out",
                str(eval_d5),
            ]
        )
        == 0
    )
    d5_report = json.loads(eval_d5.read_text(encoding="utf-8"))
    assert d5_report["metrics"]["audit_recall"]["value"] == 1.0
    assert d5_report["metrics"]["clean_false_hold_rate"]["value"] == 0.0


def test_web_v2_endpoint_security_and_offline_default():
    server = InspectionServer(("127.0.0.1", 0))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_port}"

    def _req(path: str, payload: dict | None = None):
        data = json.dumps(payload).encode("utf-8") if payload is not None else None
        req = urllib.request.Request(
            base + path,
            data=data,
            headers={"Content-Type": "application/json"},
        )
        try:
            resp = urllib.request.urlopen(req, timeout=10)
        except urllib.error.HTTPError as err:
            resp = err
        with resp:
            return resp.status, resp.read(), resp.headers

    try:
        # New V2 static assets served
        st, body, _ = _req("/v2-inspector.js")
        assert st == 200 and b"MeetingV2Inspector" in body

        # Offline V2 analyze succeeds
        st, body, _ = _req(
            "/api/v2/analyze",
            {
                "transcript": "09:00 | Lan | Chốt dùng hệ thống S.\n09:01 | Huy | Tôi nhận viết tài liệu web, hạn ngày mai.",
                "engine": "offline_rules",
                "meeting_started_at": "2026-11-30T09:00:00+07:00",
                "timezone": "Asia/Ho_Chi_Minh",
            },
        )
        assert st == 200
        data = json.loads(body)
        assert data["result"]["run_status"] == "complete"
        assert data["result"]["engine"] == "offline_rules"
        assert len(data["result"]["records"]) == 2

        # Live llm_api blocked by default (403)
        st_live, _, _ = _req(
            "/api/v2/analyze",
            {"transcript": "Lan: Chốt A.", "engine": "llm_api"},
        )
        assert st_live == 403

        # Secret / arbitrary path still 404
        st_sec, _, _ = _req("/.env")
        assert st_sec == 404
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)
