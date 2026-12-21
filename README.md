# Starr Health Claims Copilot

Claims copilot for Starr Health: reads a claim's scanned bills / discharge summaries / prescriptions / ID, applies the policy
wording with a deterministic rules engine, raises fraud and quality signals, gives an officer a workbench where **every
number links to its source page**, and pushes the officer's decision to the legacy SOAP core with idempotency.

- Plan, architecture, data residency, pilot and risks: [docs/M1_DISCOVERY_ARCHITECTURE_ROLLOUT.md](docs/M1_DISCOVERY_ARCHITECTURE_ROLLOUT.md)
- Change request (new claim type + new co-pay rule): [docs/CHANGE_REQUEST.md](docs/CHANGE_REQUEST.md), [CHANGELOG.md](CHANGELOG.md)
- Evals: [docs/EVALS.md](docs/EVALS.md)

## Design in one paragraph

Deterministic core, probabilistic edges. OCR (local, no page leaves the box) -> geometry-aware extraction with per-field source
boxes -> member data from the core -> fraud signals -> a pure-Python rules engine over `Decimal` that reads its parameters from
the policy wording text and cites the clause for every deduction. An LLM is optional and fenced: it may label an unknown line,
point at clauses and phrase explanations, never compute an amount or decide. Everything is audited in a hash-chained log.

## Run it (no Docker needed)

```bash
python -m pip install -r requirements.txt
export CORE_USER=sandbox CORE_PASSWORD=starr-sandbox          # SOAP sandbox credentials from the brief
export CORE_URL=https://d1zpa9eaxy19y4.cloudfront.net/core
export ENABLE_EVAL_HOOK=1                                     # mounts POST /api/eval/claims
python -m uvicorn copilot.main:app --host 0.0.0.0 --port 8000
```

Open http://localhost:8000 for the officer workbench. `GET /healthz` reports the configuration.

| Variable | Default | Meaning |
|---|---|---|
| `ENABLE_EVAL_HOOK` | off | mounts the automated-test hook `POST /api/eval/claims` |
| `CORE_URL`, `CORE_USER`, `CORE_PASSWORD` | sandbox URL, empty | SOAP core; credentials come from the environment only |
| `CORE_AUTO_PUSH` | off | push every proposed decision to the core automatically (the hook/officers can also push explicitly) |
| `OCR_ENGINE` | `rapidocr` | local OCR |
| `LLM_PROVIDER` | `none` | `bedrock` (Mumbai, `ap-south-1`) enables the fenced LLM features; the product works without it |
| `COPILOT_WORKERS` | 2 | pipeline worker threads |
| `COPILOT_DATA_DIR` | `./var` | SQLite DB, uploads, page images, OCR cache |
| `APPROVE_TOLERANCE` | 0.05 | non-payable-only deductions up to this share of the bill still count as `approve` |
| `WORKBENCH_TOKEN` | unset | if set, workbench API requires `Authorization: Bearer <token>` (the eval hook stays open) |

## Evaluation hook (exact contract)

```
POST /api/eval/claims
{"claim_id": "...", "policy_number": "...", "files": ["<url>", ...], "network": true}
-> {"status_url": "https://<host>/api/eval/claims/<claim_id>"}

GET <status_url>
-> {"status": "queued|processing|ready|failed",
    "result": {"decision": "approve|partial|reject|query", "payable_amount": 0,
               "fields": {"patient_name", "admission_date", "discharge_date", "diagnosis", "total_billed"},
               "fraud_flags": ["duplicate_bill|impossible_dates|total_mismatch|name_age_mismatch"]}}
```

Files are downloaded server-side (public addresses only; redirects re-checked; size/time bounded). The hook is only mounted when
`ENABLE_EVAL_HOOK=1`. Re-posting the same claim with the same bytes is a no-op.

## Tests and evals

```bash
python -m pytest                                         # unit + integration tests
python evals/run_evals.py --pack <unzipped claims pack>  # reproducible evals -> evals/out/<tag>/report.{json,md}
```

## Layout

```
copilot/policy.py       policy wording -> clauses + parameters (+ change-request overlay)
copilot/rules.py        deterministic adjudication (every line and step carries a reason + clause)
copilot/ocr.py layout.py textutil.py extract.py assemble.py   ingestion: OCR, geometry, classification, fields with source boxes
copilot/fraud.py        duplicate_bill / impossible_dates / total_mismatch / name_age_mismatch, with evidence
copilot/pipeline.py     async durable queue, retries, per-step timing/cost, officer corrections
copilot/core_soap.py    SOAP client: sessions, retries, idempotent RequestId
copilot/integration.py  outbox push + reconcile
copilot/llm.py          fenced optional LLM (validated citations, template fallbacks, grounded chat)
copilot/store.py        SQLite: claims, audit (hash chain), overrides, outbox, fingerprints
copilot/api.py main.py  FastAPI app + eval hook
web/                    officer workbench (no build step)
evals/                  gold set, fixtures, run_evals.py
```
