# M1 - Discovery, architecture and rollout plan

Starr Health claims copilot. Audience: Starr's claims head, IT/security lead and the five pilot officers.

## 1. Discovery: what we learned and what we still need to confirm

**The problem as measured.** 40,000 claims a month, 10-40 pages each, 4-day turnaround, regulator pushing for faster. An officer
spends most of a claim's time *reading and re-keying*, not judging. The judgement (does a clause apply, is something off) is a
small part of the effort, and it is the part that must stay with a human.

**What the sample pack tells us about the real input** (60 claims, 20 with gold answers):

- Five document types repeat: final bill, discharge summary, handwritten prescription, member ID card, lab report. File names say nothing about content, so classification has to be done on the page.
- Phone photos are skewed a few degrees; scans carry speckle noise; handwriting appears on prescriptions. Bills and discharge summaries are printed and templated, which makes geometry-aware extraction far more reliable than free-text reading.
- Pages are re-sent (identical bytes under two names). A re-sent page is *not* fraud; the same bill under a *different claim* is.
- Tampering seen in the gold set: printed bill total that disagrees with the lines (CLM008), discharge date before admission (CLM016). Others in the pack: name/age differences between documents, duplicate bills.
- Member facts (plan, age, sum insured, first policy start) are **not on the documents reliably** - they live in the core system behind a slow SOAP API with expiring sessions. The ID card photo is a convenience, not the source of truth.
- Policy economics are rule-shaped: room-rent cap per day (1% of SI for Smart, flat INR for Family and Senior), proportionate deduction of nursing/doctor/surgeon/anaesthetist/OT, non-payable list, cataract sub-limit, co-pay (Smart: 10% at 61+, Senior: 20% always, Family: none), waiting periods. The gold amounts reproduce exactly from these rules, which is why they are code and not prompts.

**Open questions for Starr (we proceeded on the stated assumption; each is a configuration, not a rebuild):**

| Question | Assumption used |
|---|---|
| Is a claim with only non-payable deductions "approve" or "partial"? Gold shows both (CLM001 approve at 1.3% off, CLM002 partial at 9.1% off). | Deductions <= 5% of billed that are *only* non-payables stay `approve`. Config `APPROVE_TOLERANCE`; to be fixed by Starr's policy ops. |
| Network vs non-network hospital rules, day-care list (Annexure II), pre-/post-hospitalisation | Out of scope for the sample wordings; the policy overlay mechanism takes them without code. |
| Aggregate sum-insured utilisation across a policy year | Not visible in the sandbox; single-claim cap only. Flagged as a gap for pilot. |
| Who owns the final payment instruction? | The core system. The copilot proposes; an officer commits; only then do we push. |
| Retention period for scanned documents | Assumed 8 years (IRDAI record norms); configurable. To be confirmed with compliance. |

## 2. Architecture

```
                 officers (browser)                         test / upstream systems
                        |                                              |
                 +------v-------------------- SFC-style API (FastAPI, one container) -----------v------+
                 |  Workbench UI   |  /api/claims ...   |  /api/eval/claims (flag-gated test hook)    |
                 +------+----------+---------+----------+---------------------------------------------+
                        |                    |
                        |            durable queue (SQLite WAL now; Postgres+SQS-compatible later)
                        |                    |
        +---------------v--------------------v-----------------------------------------------+
        |  WORKERS (async, retried, resumable)                                              |
        |  1 ingest/OCR  2 classify+extract  3 member lookup  4 fraud  5 adjudicate  6 final  |
        |   RapidOCR       geometry+vocab      SOAP adapter     rules     RULES ENGINE (pure) |
        |   (local)        field->box source   session/retry    +signals  + cited clauses     |
        +----+--------------------------------------+--------------------------+-------------+
             |                                      |                          |
     page images + OCR cache               audit log (hash-chained)      LLM (optional, fenced)
     (encrypted volume, India)             overrides, corrections        Bedrock Mumbai only
                                                    |
                                      outbox -> SOAP SubmitClaimDecision (RequestId) -> reconcile
```

**Deterministic core, probabilistic edges.** The model-free path produces the decision and every rupee. An LLM (when enabled) is
confined to labelling an unrecognised bill line, pointing at relevant clauses, phrasing explanations, and answering officer
questions grounded in one claim's documents. See section 4.

**Why these choices**

- *Local OCR by default.* Bills/discharge summaries are templated; geometry-aware extraction on a local OCR engine gives per-field source boxes for free (needed for the "click a number, see the page" requirement), costs fractions of a rupee per claim, and no page image leaves the deployment. A vision model as a second opinion on low-confidence pages is a possible later step; it is not built.
- *Async with durable state.* A claim is a database row; the queue is only a wake-up. Crash, redeploy or core outage never loses a claim. Steps are individually timed, which drives both the progress bar and the latency numbers.
- *Outbox for the core.* The decision-to-push contract is persisted before the network call, with a deterministic `RequestId`, so retries after an ambiguous timeout cannot double-submit.
- *Overlay for policy change.* Wording parameters are read from the policy text; Starr's later rule changes arrive as a reviewed JSON overlay with their own clause ids and quotes (see `docs/CHANGE_REQUEST.md`).

## 3. Data residency

Principle: **personal health data and policy data never leave India, and never leave Starr's control boundary unencrypted.**

This is the target for production. The code today has local OCR, the LLM switched off by default, secrets in the environment and the
hash-chained audit; the encrypted volume, SSO, roles, view logging and the deletion job are planned (section 7).

| Layer | Approach |
|---|---|
| Compute and storage | Deploy in an Indian region (AWS ap-south-1 Mumbai / Azure Central India) inside Starr's own account/VPC, or on-prem. Page images, OCR output and the database live on an encrypted volume in-region. |
| OCR | Local model (default). No third-party call. An optional Hindi reader (off by default) sends unreadable pages to an external service; only with Starr's approval, see [HINDI.md](HINDI.md). |
| LLM | Off by default. If enabled: Claude on Amazon Bedrock pinned to `ap-south-1` via VPC endpoint (no public internet path), sending *extracted text and clause text only, never page images*. The public Anthropic API is refused by code unless explicitly overridden for non-production use. Prompt/response logging is disabled at the provider; we log hashes and token counts only. |
| Core system | Already Starr's; reached over TLS (private link in production). |
| Minimisation | LLM prompts carry no name/ID where the task doesn't need it; the chat feature sends one claim's documents only. |
| Retention and deletion | Retention configurable per Starr policy; a deletion job removes page images and OCR cache by claim (planned). Audit rows keep hashes, not documents. |
| Access | Planned: officer SSO (OIDC) in front of the workbench, roles (officer, senior officer, auditor), and a log of who viewed which claim. Today: one optional shared token, and every action (not views) is audited under the name the officer types. The audit chain is tamper-evident (each entry hashes the previous). |
| Secrets | Environment / secret manager only; none in the repo. |

## 4. Which decisions are kept out of the LLM, and why

| Decision | Who makes it | Why not the model |
|---|---|---|
| Any amount, percentage, proportion, cap | Rules engine, `Decimal` arithmetic | Must be exact, reproducible and explainable to a regulator; an LLM can be fluent and wrong by one digit. |
| Approve / partial / reject / query | Rules engine + fraud signals | Contractual outcome; needs a stable, testable policy. |
| Waiting-period eligibility, co-pay applicability (age at admission) | Date arithmetic in code | Boundary conditions (day 30, month 24, age 61) are where models slip. |
| Fraud flags (duplicate, impossible dates, total vs lines, name/age) | Deterministic comparisons with evidence boxes | A false accusation is costly; each flag must point at the exact page region. |
| Whether a citation is real | Validator: clause must exist and the quote must be verbatim | Prevents invented clauses. |
| What the LLM *may* do | Label unknown line items, find relevant clauses, phrase explanations, grounded chat | All advisory; outputs are validated and shown to the officer, never applied to a number silently. |

## 5. How an officer can trust a number

1. Every extracted value has a **source link**: click it and the page opens with the box highlighted.
2. Every bill line shows **billed -> payable with the reason and clause id**; the calculation steps show before/after for each deduction, with the policy sentence quoted.
3. The total is a **sum of lines the officer can see**, not an opaque figure; printed total vs summed total is checked and any difference is a flag.
4. An officer can **correct a misread value**; the engine re-runs and shows old vs new payable. The correction is audited.
5. Approve or **override with a mandatory reason**; both are logged with the system's original proposal beside them.
6. The same inputs always give the same output: evals are reproducible byte for byte, and there is no model in the amount path.

## 6. Rollout plan - pilot with 5 officers

**Weeks 0-1 - Foundation.** Deploy in Starr's Mumbai account; connect to the core sandbox; load the three wordings; security review (residency, access, retention). Shadow-mode list of 500 historical claims to measure extraction accuracy before any officer sees output.

**Weeks 2-3 - Shadow pilot (5 officers, no commits).** Officers process their normal queue *and* open the copilot view. Nothing is pushed to the core. We measure agreement between the copilot's proposed decision/amount and the officer's final one, and time-to-decide with and without. Weekly calibration: every disagreement is classified as copilot error, policy ambiguity, or officer error; policy ambiguities become overlay rules.

**Weeks 4-6 - Assisted pilot.** The 5 officers decide inside the workbench; approved decisions are pushed to the core (RequestId-idempotent) and reconciled nightly. Fraud-flagged and `query` claims are routed first. A senior officer samples 10% of straight-through approvals.

**Week 7 - Go / no-go.** Against the thresholds below. Expansion path: 5 -> 20 officers -> one product line -> all, gated each time by the same metrics.

### Success metrics (pilot exit criteria)

| Metric | Target |
|---|---|
| Median turnaround, receipt to decision (pilot cohort) | <= 1 working day (from 4 days) |
| Officer time per claim | -50% vs the pilot officers' own baseline |
| Field extraction accuracy (patient, dates, diagnosis, total) | >= 97% on bills/discharge summaries |
| Payable amount within INR 1 of the officer's final | >= 92% of non-flagged claims |
| Decision agreement with the officer | >= 90% |
| Fraud-flag precision (flags the officer upholds) | >= 80%; recall on seeded/known cases >= 95% |
| Override rate with a reason code | tracked; <= 15% and falling |
| Wrongful payment attributable to the copilot | 0 |
| Core reconciliation | 100% of pushed decisions matched |
| Cost per claim (compute + model) | < INR 5 |

### Risks and mitigations

| Risk | Mitigation |
|---|---|
| OCR misreads a digit and changes a payable | Printed-total vs line-sum check flags it; low-confidence pages are marked; officer can correct and re-run; shadow period measures it before payments depend on it. |
| Handwriting (prescriptions, Hindi) degrades names | Handwritten documents get lower weight and looser name thresholds; names are validated against the core record. |
| False fraud alarms erode officer trust | Four precise definitions, evidence-linked; soft observations stay as quality notes, not flags; flag precision is a pilot metric. |
| Over-reliance ("automation bias") | Officer must actively approve; sampled QA of straight-through claims; override reasons reviewed weekly. |
| Core system slow/unavailable/session churn | Session refresh, bounded retries, outbox + idempotent RequestId, reconciliation; nothing is guessed: if the core stays down after all retries the claim ends as `failed` and can be re-run, and an unknown policy number goes to `query`. |
| Policy changes mid-week (the client will change scope) | Parameters live in the wording/overlay, not in code; change = overlay + gold cases + eval re-run (demonstrated in the CR). |
| Residency / privacy breach | In-region deployment, LLM off by default; Bedrock-Mumbai for production, with an optional Sarvam clause reader for the demo (no names, pages or amounts sent); no images to models (the optional Hindi reader is off by default); officer actions audited. |
| Model drift or prompt injection through documents | The model never sets amounts/decisions; its output is validated; document text is treated as data. |
| Scope: cross-claim fraud needs history | Fingerprint store seeded with the sample pack and grows with every claim; production moves it to a shared database. |

## 7. What is built in this repository vs planned

Built and tested: ingestion/OCR/classification/extraction with source boxes, async queue with retries and progress, rules engine, fraud signals, officer workbench, SOAP adapter with outbox/reconcile, hash-chained audit, evals, change-request mechanism, optional fenced LLM layer.
Planned for production hardening: SSO/RBAC, view logging, a deletion job, Postgres + a managed queue, an approved in-India or self-hosted reader for handwritten Hindi (an optional Sarvam reader is built, off by default), encrypted object storage, load testing at 40k/month.

**Capacity estimate (not load-tested).** OCR dominates, at about 3.5 s per page on a laptop. The sample pack has about 5 pages per claim, so about 200 claims an hour per worker. Real claims have 10 to 40 pages: at 25 pages one claim takes about 90 s, so about 40 an hour per worker. 40,000 claims a month is about 55 an hour around the clock, or about 230 an hour if they arrive only in working hours (22 days of 8 hours), which needs about 6 workers.
