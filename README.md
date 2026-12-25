# Starr Health Claims Copilot

Claims copilot for Starr Health: reads a claim's scanned bills / discharge summaries / prescriptions / ID, applies the policy
wording with a deterministic rules engine, raises fraud and quality signals, gives an officer a workbench where **every
number links to its source page**, and pushes the officer's decision to the legacy SOAP core with idempotency.

- Plan, architecture, data residency, pilot and risks: [docs/M1_DISCOVERY_ARCHITECTURE_ROLLOUT.md](docs/M1_DISCOVERY_ARCHITECTURE_ROLLOUT.md)
- Architecture, data model, trade-offs: [ARCHITECTURE.md](ARCHITECTURE.md)
- Change request M7 (day-care claims + non-network co-pay, from 1 Jan 2027): [docs/CHANGE_REQUEST.md](docs/CHANGE_REQUEST.md); history in [CHANGELOG.md](CHANGELOG.md)
- Evals: [docs/EVALS.md](docs/EVALS.md) · Deployment: [docs/DEPLOY.md](docs/DEPLOY.md)

## Design in one paragraph

Deterministic core, probabilistic edges. OCR (local; no page leaves the box unless the optional Hindi reader is switched on) -> geometry-aware extraction with per-field source
boxes -> member data from the core -> fraud signals -> a pure-Python rules engine over `Decimal` that reads its parameters from
the policy wording text and cites the clause for every deduction. An LLM is optional and fenced: it may label an unknown line,
point at clauses and phrase explanations, never compute an amount or decide. Everything is audited in a hash-chained log.

## Run it

With Docker: `cp .env.example .env`, fill `CORE_USER` / `CORE_PASSWORD`, then `docker compose up -d --build`
(details: [docs/DEPLOY.md](docs/DEPLOY.md#docker-compose-on-prem)). Without Docker:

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
| `HINDI_READER`, `SARVAM_API_KEY` | `none`, empty | `sarvam` sends pages the local OCR cannot read to an external service ([docs/HINDI.md](docs/HINDI.md)) |
| `LLM_PROVIDER` | `none` | `bedrock` (Mumbai, `ap-south-1`) enables the fenced LLM features; `sarvam` enables clause suggestions only ([docs/DEPLOY.md](docs/DEPLOY.md#sarvam-features-key-cost-and-data)); the product works without either |
| `SARVAM_DAILY_INR`, `SARVAM_TOTAL_INR` | 5, 50 | hard cap on paid Sarvam calls, counted at twice the list price |
| `COPILOT_WORKERS` | 2 | pipeline worker threads |
| `COPILOT_DATA_DIR` | `./var` | SQLite DB, uploads, page images, OCR cache |
| `APPROVE_TOLERANCE` | 0.05 | non-payable-only deductions up to this share of the bill still count as `approve` |
| `WORKBENCH_TOKEN` | unset | if set, workbench API requires `Authorization: Bearer <token>` (the eval hook stays open) |
| `PUBLIC_BASE_URL` | unset | pins the origin used in the eval hook's `status_url` behind proxies that rewrite the host |
| `ALLOW_PRIVATE_URLS` | off | lets the eval hook fetch `localhost`/private URLs; local testing only |

## Test logins

The workbench has no user accounts. Each officer types a name in the box at the top right; that name is written to the audit
log with every approve, override, correction and push.

- **Live demo:** https://150-230-143-98.sslip.io (Oracle Cloud, Hyderabad; http://150.230.143.98 also works). Open it and type any officer name; no token is needed. If the deployment sets `WORKBENCH_TOKEN`, the browser asks for it
  once and keeps it in local storage.
- **Eval hook:** no login; it is mounted only when `ENABLE_EVAL_HOOK=1`.
- **SOAP core sandbox:** use the username and password published in the brief, set as `CORE_USER` / `CORE_PASSWORD` in the
  environment. They are not in the current files; two early commits contain that shared sandbox password.

## Feature status

| Requirement | Status | Where |
|---|---|---|
| M1 discovery, architecture, rollout | Done | [docs/M1_DISCOVERY_ARCHITECTURE_ROLLOUT.md](docs/M1_DISCOVERY_ARCHITECTURE_ROLLOUT.md), [ARCHITECTURE.md](ARCHITECTURE.md) |
| M2 ingestion: multi-file upload, page classification, extraction, async with retries and progress | Done | `copilot/pipeline.py`, `extract.py`, `assemble.py` |
| M3 adjudication: room-rent proportion, co-pay, sub-limits, waiting periods, non-payables, a reason and clause per line | Done | `copilot/rules.py`, `policy.py` |
| M3 LLM interpretation of policy clauses, with citations | Done, optional: Sarvam suggests the clauses that matter for the diagnosis, procedure and history; the app quotes them from the policy text. Never used for amounts or decisions | `copilot/llm.py`, `copilot/spend.py`, [docs/EVALS.md](docs/EVALS.md) |
| M4 fraud: duplicate bills, impossible dates, total mismatch, name/age mismatch | Done | `copilot/fraud.py` |
| M5 workbench: queue, source-page links, approve/override with reason, turnaround metrics | Done | `web/`, `copilot/api.py` |
| M6 SOAP adapter: sessions, retries, idempotency, push and reconcile | Done, verified against the live sandbox | `copilot/core_soap.py`, `integration.py` |
| M7 change request: day-care claims, non-network co-pay, rules versioned by admission date | Done, with unit tests, 8 new eval cases and a rollout plan | [docs/CHANGE_REQUEST.md](docs/CHANGE_REQUEST.md), `data/policy_overlay.json`, `copilot/rules.py` |
| G1 reproducible evals | Done | `evals/`, [docs/EVALS.md](docs/EVALS.md) |
| G2 audit trail | Done, hash-chained with a verify endpoint | `copilot/store.py`, `GET /api/audit/verify` |
| Bonus: officer chat grounded on one claim | Done (retrieval and templates; LLM optional) | `POST /api/claims/{id}/chat` |
| Bonus: handwritten Hindi | Partly: optional reader (Sarvam; off by default, on in the live demo), shown to the officer and never used in a decision. Real service got 94% of words exactly right on one real handwritten page (a diary page, not a medical one), and all of 4 made-up pages | `copilot/hindi.py`, [docs/HINDI.md](docs/HINDI.md) |
| Bonus: Docker Compose on-prem | Done: `docker compose up -d --build`; OCR runs with no internet | `docker-compose.yml`, [docs/DEPLOY.md](docs/DEPLOY.md#docker-compose-on-prem) |
| Public deployment | Live at https://150-230-143-98.sslip.io (Oracle Cloud Always Free, Hyderabad; eval hook, clause suggestions and Hindi reader on). Small free VM: about 1 to 1.5 min per claim | [docs/DEPLOY.md](docs/DEPLOY.md) |

## Evaluation hook (exact contract)

```
POST /api/eval/claims
{"claim_id": "...", "policy_number": "...", "files": ["<url>", ...], "network": true}
-> {"status_url": "https://<host>/api/eval/claims/<claim_id>"}

GET <status_url>
-> {"status": "queued|processing|ready|failed",
    "result": {"decision": "approve|partial|reject|query", "payable_amount": 0,
               "fields": {"patient_name", "admission_date", "discharge_date", "diagnosis", "total_billed"},
               "fraud_flags": ["duplicate_bill|impossible_dates|total_mismatch|name_age_mismatch"],
               "claim_type": "inpatient|daycare"}}
```

Files are downloaded server-side (public addresses only; redirects re-checked; size/time bounded). The hook is only mounted when
`ENABLE_EVAL_HOOK=1`. Re-posting the same claim with the same bytes and the same `network` flag is a no-op. `network` says
whether the hospital is in Starr's network (non-network claims admitted from 1 Jan 2027 carry a 15% co-pay). `claim_type` was
added by the M7 change request; the rest of the contract is unchanged.

## Tests and evals

```bash
python -m pytest                                         # unit + integration tests
python evals/run_evals.py --pack <unzipped claims pack>  # reproducible evals -> evals/out/<tag>/report.{json,md}
python evals/run_evals.py --pack evals/cr_pack --tag cr  # the 8 change-request cases (in the repo)
```

### Change request (M7) evals: before and after

8 new cases of our own (day-care, non-network, both together, the cut-off day and two pre-2027 controls), run through the
full pipeline (OCR, extraction, core lookup, fraud checks, rules). "Before" is the previous release on the same files.

| Eval set | Metric | Before | After |
|---|---|---|---|
| CR cases (8) | decision accuracy | 0.25 | **1.0** |
| | decision and amount both right | 2/8 | **8/8** |
| | `claim_type` right | not reported | **8/8** |
| | payable mean abs. error | INR 4,025 | **INR 0** |
| | false `impossible_dates` flags | 6 | **0** |
| Original pack, 20 gold claims | decision accuracy / amounts within INR 1 / field F1 | 1.0 / 1.0 / 1.0 | **1.0 / 1.0 / 1.0**; all 60 claims: same decision, amount and fraud flags as before |

Before the change, every 2027 claim was flagged `impossible_dates` (a date after the processing date) and sent to an officer
with the 2026 amount; the two 2026 controls were already right. Per-case detail: [docs/CHANGE_REQUEST.md](docs/CHANGE_REQUEST.md);
reports in `evals/results/`.

## AI usage log

**Tool:** Claude Code (Anthropic Claude models) in VS Code, used as a pair programmer for code, tests, docs and deployment scripts.

| Date | What AI helped with | How it was checked |
|---|---|---|
| 21 Dec | Scaffold, policy wording parser, rules engine, SOAP adapter, OCR layout, extraction, fraud signals, store, pipeline, API, workbench, eval harness, M1 plan | Unit and end-to-end tests; evals against the 20-claim gold set; SOAP adapter run against the live sandbox and a scripted fake core |
| 21 Dec | Debugging eval misses: amount separators, per-line rounding, lab-name split, bill-number normalisation | Fixes rechecked by rerunning the tests and the gold-set evals |
| 22 Dec | Deployment scripts: Oracle Cloud provisioning, Hugging Face Spaces Dockerfile | Syntax checks; the live deployment is still open |
| 23 Dec | Install fixes (Python pin, test dependency), `.env.example`, README sections, a first draft of ARCHITECTURE.md | Full test suite on Python 3.12 with the claims pack; the app started from `.env.example`; architecture claims checked against the code |
| 24 Dec | M7 change request: versioned rules, day-care and network co-pay in the engine, officer network control, the 8 eval documents and their generator, CHANGE_REQUEST.md; an Oracle Cloud launcher script | Expected amounts worked out by hand from the wordings before running; unit + end-to-end tests; before/after evals; full 60-claim regression against the gold set |
| 24 Dec | Docker Compose install; found and switched off onnxruntime's default telemetry | Built and run locally: health, three M7 claims, restart, backup, offline OCR; telemetry connections counted before (3) and after (0). The SOAP login was not exercised from the container |
| 24 Dec | Optional Hindi reader (Sarvam) and a fix for false name mismatches on Hindi pages | Client tested over HTTP against a stand-in written from the published API docs; pipeline tests with a synthetic Hindi page; 60-claim regression. Not run against the real service |
| 25 Dec | First runs against the real Sarvam service; fixes for wrong highlights when a page comes back as one block, Hindi month names, and an age written next to the name | 4 made-up Hindi pages read exactly (none real handwriting); highlight boxes checked by eye on the page image; full test suite (55) |
| 25 Dec | First real handwritten Hindi page. The app would have skipped it, because the local OCR silently drops lines it cannot read; those lines now count when picking pages | 94% of words right against a transcription made by the assistant before it saw the result; rule re-measured on every sample-pack page; tests for the skipped-page case |
| 25 Dec | Clause suggestions with a real LLM (Sarvam), spending cap, HTTPS setup script | Scored against the real model on 44 cases (60 of 62 expected clauses found, 2 wrong in 76 runs). An earlier version looked perfect on the cases it was tuned on and then missed a live claim, so it was replaced ([docs/EVALS.md](docs/EVALS.md)); tests on what is sent, the cap and failures; full 60-claim regression |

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
copilot/llm.py          fenced optional LLM (clause suggestions, validated citations, template fallbacks, grounded chat)
copilot/spend.py        hard spending cap for paid external calls
copilot/store.py        SQLite: claims, audit (hash chain), overrides, outbox, fingerprints
copilot/api.py main.py  FastAPI app + eval hook
web/                    officer workbench (no build step)
evals/                  gold set, fixtures, run_evals.py
```
