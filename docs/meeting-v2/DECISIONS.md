# Architectural Decision Records (DECISIONS.md) — Meeting-Intelligence V2

Updated: 2026-12-05

## ADR-001: Preserve Active Branch (`mission3/improvement-20261021`) and Isolate V2 Package
- **Issue:** The V2 technical spec surveyed `main` (`439f672a3204238100158570ebcf80f0551b85fd`), whereas the active workspace is checked out on `mission3/improvement-20261021` (`d431b36d81209780d6b7e17f0a00924dd8051f63`) with uncommitted local modifications (`docs/DEMO_RUNBOOK.md`, `docs/MISSION2_SUBMISSION.md`) and untracked Mission 3 files.
- **Evidence:** `git status --short --branch`, `git log -n 15`, `python -m pytest -q tests` (293 passed, 25 subtests), `node --test` (13 passed).
- **Alternatives:** (a) Checkout `main` or reset working tree (violates non-destructive rule); (b) Mutate existing `meeting_intelligence/*.py` (breaks Mission 3 tests and baseline provenance); (c) Keep all legacy/Mission 3 modules and user edits untouched and build V2 strictly in `meeting_intelligence/v2/`, `benchmarks/meeting_v2/`, `tests/v2/`, `configs/meeting_v2/`, `reports/meeting_v2/`, `docs/meeting-v2/`.
- **Choice:** **(c)** Full isolation for V2 package plus non-breaking compatibility adapter (`meeting_intelligence/v2/compatibility.py`) and additive UI support.
- **Verification / Rollback:** Legacy suite (`pytest -q tests` excluding `tests/v2` and `node --test`) must stay 100% passing. Rollback is simply removing untracked V2 paths.

## ADR-002: Verify Baseline A via Detached Worktree + `verify_manifest`
- **Issue:** Spec Section 1.2 suggests running `python scripts/baseline_checkpoint.py --verify` inside a detached worktree of `baseline-a-20261014`, but `scripts/baseline_checkpoint.py` was committed after tag `4aecdc91f1c526773c7bae0a7dfdebfe5e658d2d`.
- **Evidence:** Detached worktree at `baseline-a-20261014` raised `[Errno 2] scripts/baseline_checkpoint.py`. Calling `scripts.baseline_checkpoint.verify_manifest(manifest, root=worktree)` verified `19/19` files (`0 errors`), and `pytest -q tests` in that worktree passed `113 passed, 5 subtests`. Verified `main` (`439f672` in `tmp/m2-submission`) also matches `19/19` files (`0 errors`).
- **Choice:** Record exact verification command using `verify_manifest` against detached `baseline-a-20261014` worktree and keep `docs/evaluation/baseline_a_20261014.json` untouched.

## ADR-003: Zero-Network Offline Lane, No Unnecessary Installs, Conservative Token Counter
- **Issue:** Environment is CPU-only (`NO_NVIDIA_GPU`), `hypothesis` and `rank_bm25` are not installed, and `tiktoken` may fetch BPE encodings over the network if uncached. Live paid API calls are unauthorized for P0.
- **Evidence:** Runtime audit (`Python 3.11.8`, `pydantic 2.12.5`, `pytest 9.2.0`, `defusedxml 0.7.1`, `tiktoken 0.14.0`, `PyYAML 6.0.4`, `Node v22.20.0`, `NO_NVIDIA_GPU`).
- **Alternatives:** (a) Install extra packages or force `tiktoken` download; (b) Implement pure-Python zero-network conservative Unicode token estimator (labeled `is_exact=False, mode="conservative_unicode_v2"`), stdlib BM25Okapi scorer, and seeded deterministic randomized property tests in pytest.
- **Choice:** **(b)** Guarantees `import meeting_intelligence.v2` and the entire P0 offline lane never trigger network calls, while preserving a clean `TokenCounter` protocol for pluggable model-specific tokenizers in Lane B.

## ADR-004: Include `action_paused` / `paused` State in V2 Transition Matrix
- **Issue:** Spec Section 7.1 was drafted against `main` (`439f672`) before Mission 3 added `action_paused` -> `paused` (with `execution_status="blocked"`, historical owner retained, resumable only via explicit assignment/reassignment, never reactivated by `deadline_change`).
- **Evidence:** `meeting_intelligence/models.py:10,16` and `meeting_intelligence/resolver.py:228-243` on HEAD `d431b36`.
- **Choice:** Include `action_paused` / `paused` as a first-class action transition in V2 so V2 is strictly a superset of both Baseline A and Mission 3 semantics.

## ADR-005: Separate Semantic State, Field Provenance, and Publication/Review Policy
- **Issue:** Legacy `auditor.py` and `verifier.py` directly mutate `record.meeting_status = 'unverified'` and null out fields when findings fire, conflating meeting semantics with review trust and causing false-hold regressions.
- **Evidence:** MI-04, MI-05, MI-07, and 11 regex suppression workarounds in `meeting_intelligence/auditor.py:71-452`.
- **Choice:** `reducer.py` is the sole pure deterministic writer of `semantic_state`, `*_current`, and `*_history`. `evidence.py`, `coverage.py`, and `audit.py` emit typed non-mutating `FindingV2` and `CoverageCandidate` objects; `policy.py` computes `publication_status` and `ready_for_export`. `compatibility.py` projects V2 records to V1 views without overwriting V2 provenance or exposing historical cancelled owners as active assignees.

## ADR-006: Full P0 Synthetic Benchmark Targets with Strictly Independent Oracle
- **Issue:** Spec lists P0 targets of 48 D1 scenario groups (24 train/dev construction, 12 dev selection, 12 frozen test), 12 D2 base stress groups, and 24 D5 AuditBench pairs (12 corrupted / 12 clean), with an independent oracle that must not import production V2 core logic.
- **Choice:** Implement the full P0 target sizes deterministically via seeded generator (`benchmarks/meeting_v2/generators/`) and standalone reference oracle (`benchmarks/meeting_v2/oracle.py`) verified by an automated AST import-isolation test confirming zero imports from `meeting_intelligence.v2.{reducer,linking,extraction,evidence,coverage,audit,pipeline}`.

## ADR-007: Explicit Test Paths and `runs/meeting_v2/` Gitignore
- **Issue:** Running bare `python -m pytest -q` fails with module import mismatch because local `tmp/m2-submission/tests/` is a separate detached git worktree inside `tmp/`. Also `.gitignore` did not yet ignore `runs/meeting_v2/`.
- **Choice:** Add `runs/meeting_v2/`, `*.sqlite-wal`, `*.sqlite-shm` to `.gitignore`; always invoke `python -m pytest -q tests` (full suite) or `python -m pytest -q tests/v2` (V2 suite) in CI and documentation without touching the user's `tmp/m2-submission` worktree.
