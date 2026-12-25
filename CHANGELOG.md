# Changelog

## Clause suggestions with a real LLM, spending cap (2026-12-25)

- `LLM_PROVIDER=sarvam` (off by default): for each claim, Sarvam's chat model says which condition-dependent clauses (waiting
  periods, cataract sub-limit, exclusions, day-care) matter for the diagnosis, procedure and history. Shown to the officer in
  "Clauses to check" with the clause text quoted from the policy; one short question per clause. Never used for amounts, decisions or fraud flags.
- It gets no page, name, policy number or amount; chat answers and explanations stay on templates with this provider.
- `copilot/spend.py`: hard daily and total cap on all paid Sarvam calls, kept in the database. At the cap the call is skipped
  and the claim is decided as usual. Answers are cached, so re-running a claim costs nothing.
- `scripts/deploy/enable_extras.sh`: asks for the key (hidden) and sets up HTTPS on the VM.

## Optional Hindi reader (2026-12-24)

- `copilot/hindi.py`: pages the local OCR cannot read can go to Sarvam Document AI (`HINDI_READER=sarvam`, off by default). The
  text is shown to the officer with source links and is searchable in the claim chat. It is never used in fraud checks, rules or
  amounts, and a reader failure never fails a claim. See [docs/HINDI.md](docs/HINDI.md).
- With the reader off, such a page now gets an `unread_page` note instead of passing silently.
- Fix: scraps the local OCR made of a Hindi name no longer raise a false `name_age_mismatch`.
- `GET /healthz` reports the Hindi reader.
- 25 Dec: first runs against the real service (4 made-up pages, none real handwriting, all lines exact). It returned each page as one block, which
  put the highlights in the wrong place; they now use the local OCR's line positions. English labels (`Name:`) on Hindi pages are
  picked up too, as are dates with Hindi month names and an age written next to the name.
- Fix, 25 Dec: a real handwritten Hindi page was not picked for the reader, because the OCR library silently drops lines it is
  less than 50% sure of. Those lines are now recorded (`PageImage.unread`) and count when picking pages. Text used for
  extraction is unchanged. First result on real handwriting (one page): 94% of words exactly right, see docs/HINDI.md.

## Packaging: Docker Compose install, OCR telemetry off (2026-12-24)

- `Dockerfile`, `docker-compose.yml`, `.dockerignore`: on-prem install built from the checkout. Claims live in a named volume,
  policy data is mounted read-only from the host, and the container is unprivileged with a read-only root filesystem.
  See [docs/DEPLOY.md](docs/DEPLOY.md).
- Fix: onnxruntime (the OCR runtime) contacts a Microsoft telemetry endpoint by default. `copilot/ocr.py` now switches that off
  for every way of running the app. Measured on one OCR run: 3 connections before, 0 after, same OCR output.
- `.env.example`: added `COPILOT_NETWORK_HOSPITALS`, `COPILOT_BIND` and `COPILOT_PORT`.

## 1.1.0 - M7 change request: day-care claims, non-network co-pay (shipped 2026-12-24)

**Why:** Starr Health approved two rule changes for the 2027 policy year, for claims admitted on or after 1 Jan 2027.
Details, rollout and eval numbers: [docs/CHANGE_REQUEST.md](docs/CHANGE_REQUEST.md).

- Rules are versioned by admission date: `data/policy_overlay.json` now holds rule versions with an `effective_from` date
  (`2027.1` from 2027-01-01); `policy.RuleBook` picks the version per claim. Admissions before the cut-off keep the 2026 rules.
- New claim type: day-care (discharge summary says "day care" / "day-care", or same-day admission and discharge). Room-rent
  cap and proportionate deduction do not apply; non-payables, waiting periods, cataract sub-limit and co-pay still do.
  Claim type shown in the workbench (claim page and queue) and in the decision reason (clause `CR27.1`).
- New co-pay: 15% for a non-network hospital, after all other deductions, added to any age co-pay, total capped at 30%
  (clause `CR27.2`). Uses the hook's `network` flag; workbench uploads look the hospital up in `data/network_hospitals.json`,
  and the officer sets the status when unknown (`POST /api/claims/{id}/network`, audited, recomputes without OCR). Unknown
  status on a 2027 claim holds it as `query`.
- Test hook result: added `"claim_type": "inpatient" | "daycare"`. Nothing else in the hook changed.
- Fix: the hook's `network: false` was read as "skip the core system"; the core is now always consulted.
- Fix: a date after the processing date is now a `future_date` quality note, not an `impossible_dates` fraud flag (2027 claims
  arrive before the server's calendar reaches 2027).
- Store: additive migration adds `claims.network_source` and `claims.rules_version` (nullable; no rows rewritten).
- Tests: `tests/test_change_request.py` (12 unit tests incl. the 1 Jan 2027 cut-off), `tests/test_change_request_e2e.py`
  (OCR + API). Evals: 8 new cases (`evals/cr_pack`, `evals/gold/gold_cr.json`), before/after in the README.

## 1.0.0 - baseline (2026-12-21)

- Ingestion: multi-file upload, page classification (bill / discharge / prescription / id / other), field extraction with source boxes, async queue with retries and progress
- Adjudication: deterministic rules read from the wording (room-rent cap + proportionate deduction, non-payables, cataract sub-limit, co-pay, waiting periods, sum-insured cap), reason + clause on every line
- Fraud signals: duplicate_bill, impossible_dates, total_mismatch, name_age_mismatch
- Officer workbench, overrides with mandatory reason, corrections, hash-chained audit log, turnaround metrics
- SOAP core adapter: session handling, retries, idempotent RequestId, reconcile
- Evals: field F1, payable error, decision accuracy, fraud precision/recall, INR per claim, step latency
