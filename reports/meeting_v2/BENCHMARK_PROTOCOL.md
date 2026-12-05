# Benchmark Protocol — Meeting-Intelligence V2

Version: `2.0.0` | Date: `2026-12-05`

## 1. Track Separation & Governance

| Track | P0 Size | Splits | Purpose | Independence Claim |
|---|---:|---|---|---|
| `D0` Legacy | 24 + 3 reg (+ 12 N-cases sealed/unrun) | Historical frozen | Regression & baseline provenance only | `false` (development/same-author) |
| `D1` MeetingSim-VI | 48 independent scenario groups (8 strata × 6) | `24 train` / `12 dev` / `12 test_frozen` | Controlled event extraction, linking, temporal reduction, safety, minimal pairs | `false` (synthetic oracle) |
| `D2` LongMeeting Stress | 12 base groups × 3 position/length variants = 36 cases | `6 dev (18)` / `6 test_frozen (18)` | Long-context chunking, trigger relocation (`head/middle/tail`), distant updates | `false` (synthetic oracle) |
| `D5` AuditBench | 24 balanced source-record pairs (12 corrupted / 12 clean) | `12 dev` / `12 test_frozen` | Isolate verifier/audit/coverage precision, recall, no-op control, clean false-hold rate | `false` (controlled mutation oracle) |
| `D3` ExternalMeet (AMI/QMSum/MeetingBank) | Deferred (`T09`, blocked pending license/download auth) | Native splits | Real English native-task evidence localization | External public benchmark |
| `D4` Consented VI | Deferred (`T10`, `not_available`) | N/A | Independent real Vietnamese validation | Blocked until consent |

## 2. Independent Oracle & Physical Gold Separation

- `benchmarks/meeting_v2/oracle.py` computes expected final records, per-field histories, normalized due states, and exact Unicode trigger spans directly from the latent `ScenarioSpec` and rendered turn table.
- Automated AST import testing (`test_oracle_has_zero_production_imports`) verifies **zero imports** from `meeting_intelligence`.
- Inputs (`inputs/<track>_<split>.jsonl`) and gold labels (`gold/<track>_<split>.jsonl`) are physically separate files. Validator (`benchmarks/meeting_v2/validator.py`) rejects any gold/latent key inside inputs, checks zero `group_id` overlap, zero `template_family` overlap, and cross-split 5-gram Jaccard `< 0.85`.

## 3. Metric Contract & Anti-Inflation Rules

1. **Planned Denominator Always Retained:** Failed, partial, or `NOT_RUN` cases remain in `pipeline_completion_planned` and `required_record_recall_e2e` denominators (`n/N`).
2. **No Scope-Mismatched F1:** `supported_record_precision` and `required_record_recall_e2e` are reported separately whenever optional extras are permitted.
3. **Zero Denominator -> `N/A`:** Missing/zero denominators return `None` (`"N/A (0/0)"`), never `100%`.
4. **No All-Null Field Inflation:** Owner/supporter/due/condition precision & recall count strictly non-null gold/predicted values.
5. **1-1 Bipartite Matching:** Uses exact Kuhn-Munkres maximum-weight matching (`_max_weight_bipartite_match`) over admissible semantic pairs (never raw LLM `issue_key`); duplicate predictions cannot double-match a single gold record.
6. **No-Op Auditor Control:** On `D5_AuditBench`, an auditor returning empty findings receives `audit_recall = 0/N_pos (0.0%)`, never perfect.
7. **Distinction of Evaluation Modes:** Every report explicitly labels `engine_actual` (`offline_rules`, `mock`, `replay`, `o1_oracle_diagnostic_not_real_llm`, `llm_api`, `local_model`). Software tests, replays, and O1 oracle diagnostics are never presented as live LLM accuracy.
