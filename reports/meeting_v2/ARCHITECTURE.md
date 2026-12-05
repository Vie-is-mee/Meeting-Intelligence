# Architecture — Meeting-Intelligence V2 (Evidence-Grounded Temporal Intelligence Lab)

Version: `2.0.0` | Date: `2026-12-05`

## 1. End-to-End Source-Grounding Pipeline

```mermaid
flowchart TD
  I["Raw Transcript / JSON Turns + Explicit Meeting Anchor"] --> P["Immutable Parser (transcript.py) — SHA256 + Exact Unicode Offsets"]
  P --> C["Token-Aware Chunker (chunking.py) — Disjoint Core + Overlap + Lossless Long-Turn Split"]
  C --> E["Bounded Extraction Ledger (extraction.py / provider.py) — Budgets, Retries, Split, Quarantine"]
  C --> V["Independent Source-Centric Coverage Scanner (coverage.py) — Core Windows + GapPackets"]
  E --> L["Deterministic Dedup & Entity Coreference (linking.py) — BM25/Aliases/Hard Blockers/Ambiguity Hold"]
  L --> R["Pure Temporal State Machine & Date Resolver (reducer.py / temporal.py) — Current vs History"]
  R --> F["Field-Scoped Evidence Verifier (evidence.py) — V0 Structural + V1 Role/Number/Scope/Injection"]
  V --> A["Scoped Audit Packets (audit.py) — Non-Mutating Findings + Invalid-Finding Quarantine"]
  F --> A
  R --> Q["Optional Bounded Dry-Run Repair (repair.py) — Event-Ledger Replay + Auto Rollback"]
  A --> O["Publication & Safe Draft Export Policy (policy.py) — Separate Semantic State vs Trust"]
  O --> U["CLI / Local Web UI / V1 Compatibility Adapter (cli.py, web.py, v2-inspector.js, compatibility.py)"]
  P --> J["Atomic Append-Only RunStore & Hash-Gated Resume (artifacts.py)"]
  E --> J
  A --> J
  J --> B["Physically Separate Evaluator & Independent Oracle (benchmarks/meeting_v2/)"]
```

## 2. Core Architectural Invariants

1. **Immutable Source & Exact Unicode Spans:** `TranscriptDocument.raw_text` is never mutated (NFC is kept strictly in `shadow_nfc` for retrieval). Every `EvidenceSpan` verifies `u.text[start_char:end_char] == quote` and exact `source_sha256`. JS UI converts code-point offsets to UTF-16 code units explicitly (`codePointToUtf16`).
2. **Complete Core Partition:** `verify_core_partition` proves every character of every utterance is owned by strictly one chunk's `core_segments` (zero gaps, zero duplicate ownership), preserved across recursive `split_chunk` overflow recovery.
3. **Quarantine Before Reducer:** Model outputs are untrusted proposals. Invalid schemas, unknown IDs, fabricated/ambiguous quotes, and out-of-scope triggers are quarantined (`QuarantinedItem`) and never reach `linking.py` or `reducer.py`.
4. **Deterministic State Machine & Current-vs-History Separation:** `reducer.py` is the sole pure writer of `semantic_state`, `*_current`, `*_history`, and `timeline`. Null never clears (`FieldPatch(op='clear')` required); cancellation is never reactivated by `deadline_change`; `authority_state` remains `"unknown"`.
5. **Non-Mutating Verification & Independent Coverage:** `evidence.py`, `coverage.py`, and `audit.py` never overwrite `semantic_state`. `coverage.py` scans every core chunk independently of extractor output and explicitly marks `coverage_mode` (`lexical_only` in P0) and `coverage_incomplete`.
6. **Zero Legacy Breakage:** Legacy Mission 2/3 modules and locked Baseline A historical artifacts remain completely intact; `compatibility.py` projects V2 results into legacy views without exposing historical cancelled owners as active assignees.
