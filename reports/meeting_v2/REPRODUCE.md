# Reproducibility Guide — Meeting-Intelligence V2 (Offline CPU Lane)

Updated: `2026-12-05` | Code Version: `v2.0.0`

All P0 commands below run strictly **offline on CPU** with zero paid API calls, zero GPU requirements, and zero network downloads.

## 1. Environment Requirements

- Python `3.11+` (`requirements.txt` + `pytest`)
- Node.js `20+` (for built-in `node --test` UI/deployment tests)

```bash
pip install -r requirements.txt pytest
```

## 2. Verify Historical Baseline A (Untouched)

```bash
# Verify current HEAD against Baseline A manifest (expected: only Mission 3 core modules differ; all 13 locked historical artifacts match)
python scripts/baseline_checkpoint.py --verify

# Verify all 19/19 Baseline A hashes at tag baseline-a-20261014 in a clean detached worktree
git worktree add --detach /tmp/meeting-baseline-a baseline-a-20261014
python -c "import json; from pathlib import Path; from scripts.baseline_checkpoint import verify_manifest; m=json.loads(Path('docs/evaluation/baseline_a_20261014.json').read_text(encoding='utf8')); print(verify_manifest(m, root=Path('/tmp/meeting-baseline-a')))"
git worktree remove --force /tmp/meeting-baseline-a
```

## 3. Run All Software, Property, Oracle, and UI Tests

> Note: Pass explicit `tests` or `tests/v2` paths if a local `tmp/` worktree exists in your workspace. On a fresh clone, legacy Mission 3 Stage 3.5 readiness test expects `git worktree add --detach tmp/m2-submission submission-a-ui-v2-20261015`.

```bash
# Legacy Mission 2/3 regression suite + V2 suite combined
python -m pytest -q tests

# V2 suite only (contracts, chunking, extraction, linking, reducer, temporal, audit, coverage, oracle, CLI, web)
python -m pytest -q tests/v2

# Frontend & V2 UI Node tests (XSS escaping, UTF-16 emoji span mapping, CSV formula neutralization)
node --test tests/deploy.test.cjs tests/review.test.cjs tests/v2/v2_ui.test.cjs
```

## 4. Reproduce Deterministic Benchmark Generation, Validation, and Offline Smoke

```bash
# Inspect CLI options
python -m meeting_intelligence.v2.cli --help

# 1) Generate full P0 synthetic benchmark twice and confirm identical manifest SHA256
python -m meeting_intelligence.v2.cli generate-sim --seed 20261205 --profile full_p0 --out runs/meeting_v2/sim-p0
python -m meeting_intelligence.v2.cli generate-sim --seed 20261205 --profile full_p0 --out runs/meeting_v2/sim-p0-check
python -m meeting_intelligence.v2.cli validate-dataset --manifest runs/meeting_v2/sim-p0/dataset_manifest.json

# 2) Run narrow offline_rules baseline on D1 dev (NOT an LLM evaluation; test_frozen kept sealed)
python -m meeting_intelligence.v2.cli run \
  --inputs runs/meeting_v2/sim-p0/inputs/d1_meeting_sim_dev.jsonl \
  --config configs/meeting_v2/offline_rules.json \
  --out runs/meeting_v2/smoke_d1_dev_offline

python -m meeting_intelligence.v2.cli evaluate \
  --run runs/meeting_v2/smoke_d1_dev_offline \
  --gold runs/meeting_v2/sim-p0/gold/d1_meeting_sim_dev.jsonl \
  --out reports/meeting_v2/smoke_d1_dev_offline.json

# 3) Run narrow offline_rules baseline on D2 LongMeeting Stress dev (18 cases / 6 groups)
python -m meeting_intelligence.v2.cli run \
  --inputs runs/meeting_v2/sim-p0/inputs/d2_long_stress_dev.jsonl \
  --config configs/meeting_v2/offline_rules.json \
  --out runs/meeting_v2/smoke_d2_dev_offline

python -m meeting_intelligence.v2.cli evaluate \
  --run runs/meeting_v2/smoke_d2_dev_offline \
  --gold runs/meeting_v2/sim-p0/gold/d2_long_stress_dev.jsonl \
  --out reports/meeting_v2/smoke_d2_dev_offline.json

# 4) Run deterministic V0/V1 verifier + source-centric coverage on D5 AuditBench dev (12 pairs)
python -m meeting_intelligence.v2.cli run \
  --inputs runs/meeting_v2/sim-p0/inputs/d5_audit_bench_dev.jsonl \
  --config configs/meeting_v2/offline_rules.json \
  --out runs/meeting_v2/smoke_d5_dev_audit

python -m meeting_intelligence.v2.cli evaluate \
  --run runs/meeting_v2/smoke_d5_dev_audit \
  --gold runs/meeting_v2/sim-p0/gold/d5_audit_bench_dev.jsonl \
  --out reports/meeting_v2/smoke_d5_dev_audit.json

# 5) Pure deterministic replay of saved events.jsonl (zero extraction calls)
python -m meeting_intelligence.v2.cli replay \
  --events runs/meeting_v2/smoke_d1_dev_offline/events.jsonl \
  --inputs runs/meeting_v2/sim-p0/inputs/d1_meeting_sim_dev.jsonl \
  --out runs/meeting_v2/smoke_d1_dev_replay
```

## 5. Local Interactive Inspection UI

```bash
python -X utf8 web.py
# Open http://127.0.0.1:8765 — scroll to the V2 Lab panel to run offline_rules,
# inspect Current vs History + exact highlighted spans, and export safe Draft JSON/CSV.
```
