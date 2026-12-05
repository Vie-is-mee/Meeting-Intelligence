# Data Card — Meeting-Intelligence V2 Synthetic Benchmark Suite

Version: `2.0.0` | Seed: `20261205` | Date: `2026-12-05`

## 1. Dataset Summary

The V2 synthetic suite provides deterministic, reproducible Vietnamese meeting transcripts with physically separated independent oracle gold labels across three tracks:
- **`D1_MeetingSim_VI` (48 groups / 48 cases):** Covers 8 balanced strata (6 groups each): straightforward 6-kind extraction, lifecycle revisions (reassignment/clear/pause/cancel), conditional/blocked/reopened decisions, cross-topic parallel tasks & request-vs-action, true-negative non-current scope (quoted/hypothetical/greetings), temporal ambiguity & anchors, synthetic text noise (no-diacritics, NFD, no-punctuation) + minimal pairs, and indirect prompt injection. Includes 8 true-negative abstention groups.
- **`D2_LongMeeting_Stress` (12 base groups / 36 cases):** Places dependent decision/action lifecycles at `head`, `middle`, and `tail` surrounded by 40, 80, and 120 non-committal Vietnamese meeting filler turns while preserving exact causal chronology and gold state.
- **`D5_AuditBench` (24 source-record pairs):** 12 corrupted positive pairs across 6 mutation families (`supporter_as_owner`, `condition_wrong_number`, `missing_late_negation`, `wrong_scope_quoted`, `prompt_injection_accepted`, `missing_entity`) paired with 12 clean controls (including historical cancelled owners, reopened cleared conditions, paused tasks, cross-topic unrelated negations, and clean abstention).

## 2. Privacy, Licensing & Limitations

- **Privacy:** 100% synthetic with fictitious participant names, organizations, and system names. Zero personal, customer, workplace, or private transcript data.
- **Annotation Mode:** `synthetic_oracle` (`independence_claim: false`). Suitable for software/architectural ablations, deterministic state verification, and controlled stress diagnostics — **NOT** a substitute for independent real-world human-annotated Vietnamese meetings (`D4` remains `not_available`).
- **Noise Labeling:** `s7` synthetic text corruptions (`no_diacritics`, `nfd`, `no_punct`) are explicitly labeled **synthetic text noise**, not real audio ASR (`WER/CER/DER`).
- **Leakage Controls:** Disjoint participant pools, domain systems, task objects, `group_id`s, and `template_family` identifiers across `train`, `dev`, and `test_frozen`. Verified automatically via `benchmarks/meeting_v2/validator.py`.
