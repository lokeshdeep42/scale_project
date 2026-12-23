# Starr Health Claims Copilot

Claims copilot for Starr Health: reads a claim's scanned bills / discharge summaries / prescriptions / ID, applies the policy
wording with a deterministic rules engine, raises fraud and quality signals, gives an officer a workbench where **every
number links to its source page**, and pushes the officer's decision to the legacy SOAP core with idempotency.

- Plan, architecture, data residency, pilot and risks: [docs/M1_DISCOVERY_ARCHITECTURE_ROLLOUT.md](docs/M1_DISCOVERY_ARCHITECTURE_ROLLOUT.md)
- Architecture, data model, trade-offs: [ARCHITECTURE.md](ARCHITECTURE.md)
- Change request (new claim type + new co-pay rule): pending, see [Feature status](#feature-status); history in [CHANGELOG.md](CHANGELOG.md)
- Evals: [docs/EVALS.md](docs/EVALS.md) · Deployment: [docs/DEPLOY.md](docs/DEPLOY.md)

## Design in one paragraph

Deterministic core, probabilistic edges. OCR (local, no page leaves the box) -> geometry-aware extraction with per-field source
boxes -> member data from the core -> fraud signals -> a pure-Python rules engine over `Decimal` that reads its parameters from
the policy wording text and cites the clause for every deduction. An LLM is optional and fenced: it may label an unknown line,
point at clauses and phrase explanations, never compute an amount or decide. Everything is audited in a hash-chained log.

## Run it (no Docker needed)

Needs Python 3.11 or 3.12 (the OCR engine has no 3.13 wheels yet).

```bash
python -m venv .venv && . .venv/bin/activate                  # Windows: .venv\Scripts\activate
python -m pip install -r requirements.txt
cp .env.example .env                                          # then fill CORE_USER / CORE_PASSWORD with the sandbox login from the brief
set -a && . ./.env && set +a                                  # load it into the shell (the app reads plain environment variables)
python -m uvicorn copilot.main:app --host 0.0.0.0 --port 8000
```

Open http://localhost:8000 for the officer workbench. `GET /healthz` reports the configuration.
Every variable is listed with a comment in [.env.example](.env.example); the main ones:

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
| `PUBLIC_BASE_URL` | unset | pins the origin used in the eval hook's `status_url` behind proxies that rewrite the host |
| `ALLOW_PRIVATE_URLS` | off | lets the eval hook fetch `localhost`/private URLs; local testing only |

## Test logins

The workbench has no user accounts. Each officer types a name in the box at the top right; that name is written to the audit
log with every approve, override, correction and push.

- **Live demo:** open the link and type any officer name. If the deployment sets `WORKBENCH_TOKEN`, the browser asks for it
  once and keeps it in local storage.
- **Eval hook:** no login; it is mounted only when `ENABLE_EVAL_HOOK=1`.
- **SOAP core sandbox:** use the username and password published in the brief, set as `CORE_USER` / `CORE_PASSWORD` in the
  environment (never in the repo).

## Feature status

| Requirement | Status | Where |
|---|---|---|
| M1 discovery, architecture, rollout | Done | [docs/M1_DISCOVERY_ARCHITECTURE_ROLLOUT.md](docs/M1_DISCOVERY_ARCHITECTURE_ROLLOUT.md), [ARCHITECTURE.md](ARCHITECTURE.md) |
| M2 ingestion: multi-file upload, page classification, extraction, async with retries and progress | Done | `copilot/pipeline.py`, `extract.py`, `assemble.py` |
| M3 adjudication: room-rent proportion, co-pay, sub-limits, waiting periods, non-payables, a reason and clause per line | Done | `copilot/rules.py`, `policy.py` |
| M4 fraud: duplicate bills, impossible dates, total mismatch, name/age mismatch | Done | `copilot/fraud.py` |
| M5 workbench: queue, source-page links, approve/override with reason, turnaround metrics | Done | `web/`, `copilot/api.py` |
| M6 SOAP adapter: sessions, retries, idempotency, push and reconcile | Done, verified against the live sandbox | `copilot/core_soap.py`, `integration.py` |
| M7 change request | **Pending**: the details are not yet published in the portal. Rules plug in through the policy overlay | `copilot/policy.py` |
| G1 reproducible evals | Done | `evals/`, [docs/EVALS.md](docs/EVALS.md) |
| G2 audit trail | Done, hash-chained with a verify endpoint | `copilot/store.py`, `GET /api/audit/verify` |
| Bonus: officer chat grounded on one claim | Done (retrieval and templates; LLM optional) | `POST /api/claims/{id}/chat` |
| Bonus: handwritten Hindi | Not done | |
| Bonus: Docker Compose on-prem | Not done | |
| Public deployment | In progress | [docs/DEPLOY.md](docs/DEPLOY.md) |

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

## AI usage log

**Tool:** Claude Code (Anthropic Claude models) in VS Code, used as a pair programmer for code, tests, docs and deployment scripts.

| Date | What AI helped with | How it was checked |
|---|---|---|
| 21 Dec | Scaffold, policy wording parser, rules engine, SOAP adapter, OCR layout, extraction, fraud signals, store, pipeline, API, workbench, eval harness, M1 plan | Unit and end-to-end tests; evals against the 20-claim gold set; SOAP adapter run against the live sandbox and a scripted fake core |
| 21 Dec | Debugging eval misses: amount separators, per-line rounding, lab-name split, bill-number normalisation | Fixes rechecked by rerunning the tests and the gold-set evals |
| 22 Dec | Deployment scripts: Oracle Cloud provisioning, Hugging Face Spaces Dockerfile | Syntax checks; the live deployment is still open |
| 23 Dec | Install fixes (Python pin, test dependency), `.env.example`, README sections, a first draft of ARCHITECTURE.md | Full test suite on Python 3.12 with the claims pack; the app started from `.env.example`; architecture claims checked against the code |

**Where AI is deliberately not used in the product:** payable amounts, decisions, fraud flags, eligibility and waiting periods
come from deterministic, tested code. The optional LLM may only label unknown bill lines, point at clauses, phrase
explanations and answer grounded chat, and every citation it gives is validated against the policy text.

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
