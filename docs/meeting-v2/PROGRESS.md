# Progress Ledger — Meeting-Intelligence V2

Updated: 2026-12-05 (UTC+07:00) — **Gate G3 Complete (P0 Offline CPU Lane)**  
Active branch: `mission3/improvement-20261021` (base `d431b36d81209780d6b7e17f0a00924dd8051f63`, local edits uncommitted, no remote push/merge)  
Compute lane: **CPU / Offline** (`Python 3.11.8`, `Node v22.20.0`, `NO_NVIDIA_GPU`, no live paid API authorized)

## Gate & Task Status

| Gate | Task | Status | Evidence / Key Artifacts | Blockers |
|---|---|---|---|---|
| G0 | T00 | `PASS` | Workspace/runtime/code audit; `AUDIT_REGISTER.md`, `DECISIONS.md` (ADR-001..007), `PROGRESS.md`. | None |
| G0 | T01 | `PASS` | Baseline A (`baseline-a-20261014` @ `4aecdc9`) 19/19 SHA256 verified in detached worktree (`113` pytest pass); `main` (`439f672`) 19/19 SHA256 verified; HEAD pre-V2 baseline (`293` pytest + `13` Node) + 8/8 `A_replay` verified. `reports/meeting_v2/baseline_audit.md`, `RUN_REGISTRY.jsonl`. | `A_live` blocked on `BLOCKED_NO_LIVE_API_AUTH`. |
| G1 | T02 | `PASS` | `meeting_intelligence/v2/{__init__,contracts,transcript,budget,chunking}.py` + `tests/v2/test_t02_contracts_transcript_chunking.py` (`10 passed`, incl. 40 randomized property trials, 2500-turn stress, 50-char accented speaker fix). | None |
| G1 | T03 | `PASS` | `meeting_intelligence/v2/{provider,artifacts,extraction}.py` + `tests/v2/test_t03_provider_extraction_artifacts.py` (`7 passed`, incl. quarantine, trigger ownership, overflow split, 429 retry, cancel, crash resume, path traversal). | Live API optional; FakeProvider/ReplayProvider verified. |
| G1 | T04 | `PASS` | `meeting_intelligence/v2/{temporal,linking,reducer}.py` + `tests/v2/test_t04_linking_reducer_temporal.py` (`5 passed`, incl. Spec 7.3 worked example, cancellation non-reactivation, DST, ambiguity/conflict holds, shuffle/duplicate invariance). | None |
| G2 | T05 | `PASS` | `meeting_intelligence/v2/{evidence,coverage,audit,policy,repair}.py` + `tests/v2/test_t05_evidence_coverage_audit_policy_repair.py` (`5 passed`, incl. non-mutating audit, missing-entity coverage, greeting+decision fix, option-swap guard, auto-rollback repair). | Optional semantic NLI/LLM scanner; `coverage_mode='lexical_only'` labeled. |
| G2 | T06 | `PASS` | `benchmarks/meeting_v2/{oracle,validator,generators/meeting_sim,scorer/metrics}.py` + `reports/meeting_v2/{BENCHMARK_PROTOCOL,DATA_CARD}.md` + `tests/v2/test_t06_benchmark_oracle_scorer.py` (`4 passed`, AST zero-production-import oracle, LF SHA256 determinism, O1 100%, D5 AuditBench 100% vs 0% no-op control). | None |
| G3 | T07 | `PASS` | `meeting_intelligence/v2/{compatibility,pipeline,cli}.py`, `configs/meeting_v2/*.json`, `frontend/{v2-inspector.js,v2-panel.css,index.html,review.js}`, `web.py`, `.github/workflows/meeting-v2-ci.yml`, `reports/meeting_v2/{ARCHITECTURE,THREAT_MODEL,LIMITATIONS,REPRODUCE}.md`, `docs/meeting-v2/CV_EVIDENCE.md`, `README.md`, `tests/v2/{test_t07_pipeline_cli_web.py,v2_ui.test.cjs}`. Full suite `327 passed, 25 subtests` + `17/17` Node tests + offline CLI smoke verified. | None (offline lane) |
| G4 | T08 | `BLOCKED` | Controlled live LLM pilot (`A_live` vs `V2`) — `NOT_RUN`. | `BLOCKED_NO_LIVE_API_AUTH` |
| G4 | T09 | `BLOCKED` | External dataset adapters (AMI/QMSum/MeetingBank) — `NOT_RUN`. | `BLOCKED_EXTERNAL_DATA_AUTH` |
| G4 | T10 | `BLOCKED` | Scale to 300 groups + independent human annotation — `NOT_RUN`. | `BLOCKED_NO_HUMAN_ANNOTATORS` |
| G4 | T11 | `BLOCKED` | Controlled live linking/coverage/audit/repair ablations — `NOT_RUN`. | `BLOCKED_NO_LIVE_API_AUTH` |
| G5 | T12–T13 | `BLOCKED` | Local 3B/4B GPU benchmark & optional SFT/ASR/service extensions — `NOT_RUN`. | `BLOCKED_NO_GPU`, `BLOCKED_NO_TRAINING_AUTH` |

## Final Gate G3 Verification Receipts

- `python -m pytest -q tests` -> exit `0` (**`327 passed, 25 subtests passed in 22.38s`** — 293 legacy + 34 V2)
- `node --test tests/deploy.test.cjs tests/review.test.cjs tests/v2/v2_ui.test.cjs` -> exit `0` (**`17 passed, 0 failed`** — 13 legacy + 4 V2 UI)
- `python scripts/baseline_checkpoint.py --verify` -> exit `1` (identical pre-V2 delta: only the 6 Mission 3 core files; **0 historical/Baseline A artifacts altered**)
- Deterministic benchmark generation (`seed=20261205`, `profile=full_p0`, 108 cases: D1=48, D2=36, D5=24): identical manifest SHA256 `52755FBB50F8FA8FB82E6A714BDFA9FC6D8CE728E7AC1F34F648E4F37E077AAE`, `validate-dataset` -> `valid=true`, `0` leakage, `0` near-duplicate pairs.
- Offline CLI dev smokes (`test_frozen` kept sealed & unexposed):
  - `D1 dev` (`offline_rules` narrow baseline, 12 groups): completion `12/12`, e2e recall `23/26 (88.5%)`, supported precision `23/25 (92.0%)`, citation structural validity `85/85 (100.0%)`, temporal exact `4/4` & unresolved `4/4`, coverage recall `34/38 (89.5%)`, safe release risk `0/12 (0.0%)`, true-negative abstention `2/2`, strict pass `9/12 (75.0%)`.
  - `D2 dev` (`offline_rules`, 6 groups / 18 long-stress cases): completion `18/18`, e2e recall `54/54`, citation structural validity `216/216`, coverage recall `108/108`, safe release risk `0/36`.
  - `D5 AuditBench dev` (V0/V1 verifier + source-centric coverage, 12 pairs): precision `6/6 (100.0%)`, recall `6/6 (100.0%)`, clean false-hold `0/6 (0.0%)` (vs no-op control recall `0/6`).
  - `D1 dev` replay (`events.jsonl`): `12/12` cases replayed deterministically (`0` API calls).

## Next Exact Step (Requires User Authorization)

Awaiting user decision/authorization for Lane B (`T08` authorized live API pilot budget OR `T09` external AMI/QMSum text-only download authorization). Do NOT run paid APIs or mutate remote git without explicit user approval.
