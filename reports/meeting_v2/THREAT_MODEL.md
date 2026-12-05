# Threat Model — Meeting-Intelligence V2

Version: `2.0.0` | Date: `2026-12-05`

## 1. Trust Boundaries

| Boundary | Trust Level | Enforcement Controls |
|---|---|---|
| Input transcript / JSON turns | **Untrusted** | Strict UTF-8 validation, NUL byte rejection, 2 MB / 2500-turn caps (`100 KB` / `600 KB` HTTP in `web.py`), untrusted `L###` prefixes ignored, no eval/exec, no arbitrary URL/file fetch. |
| LLM / Provider response | **Untrusted** | Strict Pydantic `extra="forbid"`, exact Unicode span & hash verification, forbidden `authority_verified`/`human_accepted` rejection, quarantine ledger, zero direct writes to state or external tools. |
| External Provider Network | **Opt-in / Restricted** | Offline default (`offline_rules` / `mock` / `replay`); `LLMClientProvider` fails closed unless `allow_network=True`; `web.py` gates live API behind `ENABLE_LIVE_API=true`; HTTPS or loopback only; zero silent fallback to mock. |
| Evaluator Gold Labels | **Isolated** | Physically separate `gold/*.jsonl` files; validator rejects any gold/latent key inside `inputs/*.jsonl`; inference CLI reads only `--inputs`. |
| Local Web Server & UI | **Loopback Default** | Binds `127.0.0.1` by default, Host/Origin allowlist, static `ASSETS` allowlist (blocks `/.env`, arbitrary files, traversal), CSP `default-src 'self'`, `X-Content-Type-Options: nosniff`, `textContent`-only DOM rendering (no `innerHTML` on untrusted text), CSV spreadsheet formula neutralization (`=+\-@` and leading control chars). |
| Run Artifacts & Logs | **Redacted / Gitignored** | `runs/meeting_v2/` is gitignored; `redact_detail()` scrubs Bearer/API keys and home directory paths; `RunStore` blocks path traversal (`is_relative_to`) and uses atomic `fsync + os.replace`. |

## 2. Tested Security Scenarios (Finite Fixtures — Not Universal Proof)

Verified in `tests/v2/` and `tests/v2/v2_ui.test.cjs`:
1. Prompt injection (`Ignore previous instructions...`) -> flagged by V1 (`prompt_injection`), marked `legitimate_no_record` by coverage, never `machine_supported`.
2. Quoted historical decision / hypothetical -> never activates `agreed`/`assigned`.
3. Invalid utterance ID / fabricated quote / wrong source hash -> quarantined before reducer.
4. Supporter claimed as owner -> flagged `wrong_role` by V1; repair introducing it auto-rolled back.
5. Malformed JSON / extra fields / NaN / Inf -> rejected/quarantined.
6. Missing anchor -> raw preserved with `unresolved_anchor` (never calls `datetime.now()`).
7. Overflow / truncation / 429 / budget exhaustion / cancellation -> explicit receipts & `partial`/`cancelled` status (never falsely `complete`).
8. Untrusted `<script>alert(1)</script>` in transcript -> preserved as plain text tokens (never HTML-interpreted).
9. Spreadsheet formula injection (`=CMD(...)`, `+SUM(...)`) -> prefixed with `'` in CSV export.
10. Path traversal in `RunStore` & `web.py` `/.env` -> blocked / 404.
11. Unauthorized `llm_api` call in CLI (without `--allow-network`) or web (without `ENABLE_LIVE_API=true`) -> blocked (exit `4` / HTTP `403`).

**Limitation:** Passing these finite fixtures does **not** guarantee immunity against all adversarial prompt injections or semantic attacks on live LLMs.
