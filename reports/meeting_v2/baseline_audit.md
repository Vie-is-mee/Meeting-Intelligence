# Baseline Audit & Historical Freeze Verification (G0 / T01)

Date: 2026-12-05 (UTC+07:00)

## 1. Repository & Environment Fingerprint

- **Active branch:** `mission3/improvement-20261021`
- **Active HEAD:** `d431b36d81209780d6b7e17f0a00924dd8051f63`
- **`main` commit:** `439f672a3204238100158570ebcf80f0551b85fd`
- **`baseline-a-20261014` tag commit:** `4aecdc91f1c526773c7bae0a7dfdebfe5e658d2d`
- **Runtime:** Python `3.11.8`, `pydantic 2.12.5`, `pytest 9.2.0`, `defusedxml 0.7.1`, `tiktoken 0.14.0`, `PyYAML 6.0.4`, Node `v22.20.0`, Windows 10/11 CPU-only (`NO_NVIDIA_GPU`).
- **Credentials & Permissions:** `.env` exists locally (never read or logged); live API calls, paid services, external dataset downloads, remote git mutations, and deployments are **disabled/unauthorized** for the P0 offline lane.
- **Preserved local workspace edits (untouched):** `M docs/DEMO_RUNBOOK.md`, `M docs/MISSION2_SUBMISSION.md`, untracked `.ai-bridge/`, `docs/RECORD_NOW.md`, `docs/evaluation/mission3/m3_stage*.json`, local worktree `tmp/m2-submission` (`439f672`).

## 2. Distinction Between Historical, Replay, Current HEAD, and Live Runs

| Label | Scope / Artifact | Verification Command & Result | What It Proves / Does NOT Prove |
|---|---|---|---|
| `A_historical` | Tag `baseline-a-20261014` (`4aecdc9`), manifest `docs/evaluation/baseline_a_20261014.json` (19 files), run `final_regression_round5_retry2.json` (`ef7e7638...`) | Verified 19/19 SHA256 hashes in clean detached worktree (`0 errors`); `pytest -q tests` -> `113 passed, 5 subtests` (exit `0`). Historical recorded results: `8/8` completed, `5/8` core, `4/8` strict, 16 attempts, 37,817 tokens, 1351.1s incl. cooldown. | Proves historical Baseline A bytes and artifacts are completely intact and reproducible as a software checkpoint. Does NOT prove generalization or current-version LLM scores. |
| `A_main` | Branch `main` (`439f672`, checked out at `tmp/m2-submission`) | `verify_manifest` -> `19/19` SHA256 hashes matched (`0 errors`). | Confirms `main` preserves all 19 Baseline A core/evidence files. |
| `A_current_head` | Branch `mission3/improvement-20261021` (`d431b36`) | `python -m pytest -q tests` -> `293 passed, 25 subtests` (exit `0`); `node --test tests/deploy.test.cjs tests/review.test.cjs` -> `13/13 passed` (exit `0`); `baseline_checkpoint.py --verify` -> exit `1` ONLY on the 6 Mission 3 core python modules (`auditor/extractor/models/pipeline/resolver/verifier.py`); all 13 historical evidence/dataset/demo/requirements files match Baseline A hashes. | Establishes exact pre-V2 regression baseline on active HEAD without touching any historical data or Mission 3 work. |
| `A_replay` | Read-only replay of `final_regression_round5_retry2.json` raw events through HEAD `resolver + verifier` | Replayed `8/8` cases (`H03, LC03, D01, D03, D04, H01, LC01, LC02`), exit `0`, `0` API calls. | Deterministic software replay only; does NOT rerun LLM extraction or audit and is NOT a live model evaluation. |
| `A_live` | Fresh live API run with Baseline A config (`openai/gpt-oss-120b`, temp `0.6`, reasoning `low`) | `NOT_RUN` (`BLOCKED_NO_LIVE_API_AUTH`). | Required before claiming matched live improvement in T08. |

## 3. Dataset Exposure Compliance

Verified via `docs/evaluation/evaluation_split_registry_20261014.json`:
- `datasets/meeting_eval_v1.json` (`D01–D16`, `H01–H08`): `development_or_regression`, `independence_claim: false`.
- `datasets/task_lifecycle_regression_v1.json` (`LC01–LC03`): `development_or_regression`, `independence_claim: false`.
- `datasets/prospective_eval_v2.json` (`N01–N12`): `prospective_synthetic_assistant_labeled_not_run`, `independence_claim: false`, `human_signoff: false`. Expected label files (`prospective_eval_v2_annotations.json`, `prospective_eval_v2_frozen.json`) were **NOT opened or used for tuning**.
- `independent_real_world_benchmark`: `not_available`.
