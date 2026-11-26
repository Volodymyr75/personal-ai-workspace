# ADR-022 — Groq for one-off Google Ads analysis

Status: Accepted, 2026-11-26. Scope: the manual analysis CLI.

The owner accepted GPT-OSS 120B on Groq as sufficient for reports after a one-off
trial on synthetic and approved real data. Use the Groq Free plan and explicitly
select `--provider groq`. Keep the local Ollama option and reuse the interpretation
provider interface, evidence projection and report format from ADR-021.

Require one campaign CSV, one keyword CSV and one search-term CSV for Groq. Include
query coverage calculated from the full local reports. Partial visibility is valid.
Daily campaign rows are filtered by date; aggregate periods must match exactly.

Send one bounded facts package to the fixed Groq HTTPS endpoint. The account
reference, import identifiers, source provenance, filenames and raw CSV stay local.
Campaign and ad group labels and selected keywords and queries are approved for
this workflow. Local fact labels allow citations. Preview the exact facts locally
with `--prepare-only`; known account-reference text and identifier-like numbers in
labels/query text are flagged. The preview can help identify other account names
that appear inside otherwise permitted free text.

Use strict JSON Schema for `openai/gpt-oss-120b` with Groq-compatible constraints
and the existing full validation locally. Treat recommendations as decision support.
The adapter has a fixed model, no tools, redirects, retries or paid fallback.
Billing access depends on the Groq project; use an API key from a Free project.

An experiment-only script would leave manual runs difficult to reproduce. Raw CSV
prompting would also send more data and move calculations into the model. Add a
small provider adapter instead. Scheduling, history and API/Worker integration
remain separate decisions.
