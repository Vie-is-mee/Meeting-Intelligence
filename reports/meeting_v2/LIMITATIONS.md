# Limitations & Known Blockers — Meeting-Intelligence V2

Updated: `2026-12-05`

## 1. Explicit Scope Boundaries

1. **No Live LLM Claims Yet (`T08` Blocked):** The current workspace has no authorized paid LLM API budget and no local NVIDIA GPU (`NO_NVIDIA_GPU`). All P0 runs execute strictly on CPU in `offline_rules`, `mock`, `replay`, or `o1_oracle_diagnostic_not_real_llm` modes. **No claim of live LLM accuracy improvement over Baseline A (`A_live`) is made.**
2. **Offline Rules != LLM:** `engine="offline_rules"` is a narrow deterministic Vietnamese lexical extractor built to validate the end-to-end V2 architecture offline. It does not handle free-form paraphrases, implicit coreference, or noisy colloquial speech the way a real LLM does.
3. **Lexical-Only Coverage (`coverage_mode="lexical_only"`):** In P0 without an authorized semantic classifier/LLM scanner, `coverage.py` uses a high-recall Vietnamese lexicon. It explicitly labels itself `lexical_only` and does not claim semantic completeness.
4. **Synthetic Same-Author Benchmarks (`independence_claim=false`):** `D1_MeetingSim_VI`, `D2_LongMeeting_Stress`, and `D5_AuditBench` are synthetically generated with an independent state oracle. While mathematically rigorous for catching architectural, coreference, temporal, and audit bugs, they do not measure real-world Vietnamese meeting generalization.
5. **External Public Datasets (`D3`, `T09`) & Consented Real Vietnamese Meetings (`D4`, `T10`):** Deferred until explicit download/license authorization (`AMI`, `QMSum`, `MeetingBank`) and consented human-annotated transcripts are available.
6. **Synthetic Text Noise != Audio ASR:** `s7` corruptions (`no_diacritics`, `nfd`, `no_punct`) test text-level robustness only; no real audio ASR (`WER/CER/DER`) was executed.
7. **Authority & Approval:** `authority_state` is always `"unknown"` unless verified via external human metadata. Meeting statements do not represent organizational approval, and the system executes zero external actions.

## 2. Active Blockers for Lane B (T08–T13)

- `BLOCKED_NO_LIVE_API_AUTH`: Requires explicit user authorization and budget cap to execute matched `A_live` vs `V2` live pilot (`T08`, `T11`).
- `BLOCKED_EXTERNAL_DATA_AUTH`: Requires explicit authorization to download AMI / QMSum / MeetingBank text annotations (`T09`).
- `BLOCKED_NO_HUMAN_ANNOTATORS`: Independent human evaluation & consented real Vietnamese transcripts (`T10`).
- `BLOCKED_NO_GPU`: Local 3B/4B quantized model inference / QLoRA SFT benchmarks (`T12`, `T13`) require GPU hardware + checkpoint download approval.
