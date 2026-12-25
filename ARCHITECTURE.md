# Architecture

Starr Health Claims Copilot. This file covers the system diagram, the data model and the trade-offs. The plan, data
residency, pilot and success metrics are in [docs/M1_DISCOVERY_ARCHITECTURE_ROLLOUT.md](docs/M1_DISCOVERY_ARCHITECTURE_ROLLOUT.md);
measured results are in [docs/EVALS.md](docs/EVALS.md).

## 1. Summary

The copilot is one FastAPI process with a SQLite database and a small pool of worker threads. A claim is a durable row.
Pages are read by a local OCR engine, classified and mapped to fields with source boxes, enriched with member data from the
SOAP core, checked for fraud signals, and adjudicated by a pure-Python rules engine over `Decimal`. The rules read their
parameters from the policy wording text, plus an optional JSON overlay, and cite a clause for every deduction. The core is
deterministic and the edges are probabilistic: OCR and the optional LLM are the only non-deterministic parts. The LLM never
computes an amount or picks a decision. An officer approves or overrides in a web workbench, and only then is the decision
pushed to the core. Every step writes to a hash-chained audit log.

## 2. System diagram

```mermaid
flowchart LR
    subgraph IN[Entry points]
        UP[Workbench upload<br/>POST /api/claims]
        HOOK[Eval hook<br/>POST /api/eval/claims<br/>ENABLE_EVAL_HOOK=1]
    end
    FETCH[fetch.py<br/>download URLs, SSRF guard]
    HOOK --> FETCH

    subgraph PIPE[Pipeline: Pipeline.process, retried up to COPILOT_MAX_ATTEMPTS]
        direction TB
        Q[(Durable queue<br/>claims row + in-memory wake-up<br/>COPILOT_WORKERS threads)]
        OCR[ingest_ocr<br/>RapidOCR, local<br/>page images + OCR cache]
        EXT[classify_extract<br/>geometry + vocabulary<br/>field -> page, bbox]
        POL[core_policy<br/>member lookup, 1 h cache]
        FR[fraud_checks<br/>4 flags + quality notes]
        RULES[adjudicate<br/>rules.py over Decimal<br/>+ policy.py wording and overlay]
        LLM[Optional fenced LLM<br/>label lines, cite clauses, phrase text]
        FIN[finalize<br/>decision, payable, explanation, cost]
        Q --> OCR --> EXT --> POL --> FR --> RULES --> FIN
        RULES -. advisory only .-> LLM
        LLM -. validated text .-> FIN
    end

    UP --> Q
    FETCH --> Q
    SOAP[(Starr core<br/>SOAP: GetPolicy,<br/>SubmitClaimDecision,<br/>GetClaimStatus)]
    POL <--> SOAP

    FIN --> WB[Officer workbench<br/>web/ vanilla JS<br/>review, correct, approve, override]
    WB -- correct: re-run assemble, fraud, rules --> FR
    WB --> OUT[Outbox<br/>core_pushes row with RequestId<br/>written before the call]
    OUT --> PUSH[push_decision / reconcile<br/>integration.py]
    PUSH <--> SOAP

    DB[(SQLite WAL<br/>copilot.db)]
    AUD[(audit<br/>hash-chained, append-only)]
    PIPE -. state, steps .-> DB
    WB -.-> AUD
    OUT -.-> AUD
    PIPE -.-> AUD
    AUD --- DB
```

Dotted lines are side effects. Only the pipeline stages, the workbench and the outbox exist as separate code paths. There
is no separate queue broker, no separate OCR service and no separate database server.

## 3. Components

| Module | Responsibility |
|---|---|
| `copilot/api.py` | FastAPI app factory, routes, optional bearer token (`WORKBENCH_TOKEN`), eval hook, static workbench |
| `copilot/pipeline.py` | Queue, worker threads, crash recovery, per-claim retries, step timing and cost, finalize, officer corrections |
| `copilot/ocr.py` | Render PDF/image pages, run RapidOCR, cache OCR by file hash, engine and dpi |
| `copilot/hindi.py` | Optional: pick pages the local OCR failed on, send them to the Hindi reader, show the text to the officer |
| `copilot/layout.py`, `copilot/extract.py` | Geometry-aware reading, page classification, fields and bill lines with source boxes |
| `copilot/assemble.py` | Merge page results into one claim record, drop re-sent identical pages |
| `copilot/core_soap.py` | SOAP client: login, session refresh, retries with jitter, `make_request_id` |
| `copilot/fixtures.py` | Offline core stand-in backed by a JSON policy snapshot (evals and tests) |
| `copilot/fraud.py` | `duplicate_bill`, `impossible_dates`, `total_mismatch`, `name_age_mismatch`, plus quality notes |
| `copilot/policy.py` | Parse wording PDFs into clauses and parameters; apply `data/policy_overlay.json` |
| `copilot/rules.py` | Deterministic adjudication; every line and step carries clause ids |
| `copilot/spend.py` | Hard daily and total cap on paid external calls, kept in SQLite (`api_spend`) |
| `copilot/llm.py` | Fenced LLM: line labels, clause relevance, explanation text, grounded chat; citation validator |
| `copilot/integration.py` | Outbox push to the core, reconcile, retry sweep for failed pushes |
| `copilot/store.py` | SQLite schema and access, hash-chained audit, chain verification |
| `copilot/metrics.py`, `web/` | Dashboard numbers; workbench UI (`index.html`, `app.js`, `style.css`) |
| `copilot/fetch.py` | Download hook URLs; refuses non-public addresses |

## 4. Data model

SQLite, WAL mode, one connection per thread. The schema is created by `Store` on start. No foreign keys are declared;
`claim_id` is a logical key that links the tables.

```mermaid
erDiagram
    claims ||--o{ files : has
    claims ||--o{ steps : times
    claims ||--o{ fingerprints : remembers
    claims ||--o{ audit : logs
    claims ||--o{ overrides : "officer changes"
    claims ||--o{ corrections : "officer fixes"
    claims ||--o{ core_pushes : "outbox"
    claims ||--o{ chat : asks
    claims }o--o| policy_cache : "policy_number"

    claims {
        text claim_id PK
        text policy_number
        text status
        int attempts
        text decision
        int payable
        text review_status
        text final_decision
        int final_payable
        int version
    }
    files {
        int id PK
        text claim_id
        text name
        text sha256
    }
    steps {
        int id PK
        text claim_id
        int run
        text step
        real ms
        real cost_inr
    }
    fingerprints {
        int id PK
        text claim_id
        text kind
        text key
    }
    audit {
        int id PK
        text claim_id
        text action
        text prev_hash
        text hash
    }
    overrides {
        int id PK
        text claim_id
        text officer
        text reason
    }
    corrections {
        int id PK
        text claim_id
        text field
        text old
        text new
    }
    core_pushes {
        text request_id PK
        text claim_id
        text status
        text reference
        int attempts
    }
    chat {
        int id PK
        text claim_id
        text role
        text content
    }
    policy_cache {
        text policy_number PK
        text json
        real fetched_at
    }
```

Key columns per table (all columns are in `copilot/store.py`):

| Table | Key columns | Notes |
|---|---|---|
| `claims` | `claim_id` PK, `policy_number`, `status`, `stage`, `progress`, `attempts`, `error`, `source`, `network`, `files_total`, `files_done` | One row per claim; `status` is the pipeline state |
| | `decision`, `payable`, `claim_type`, `cost_inr`, `decided_at` | Copilot proposal |
| | `review_status`, `reviewer`, `final_decision`, `final_payable`, `version` | Officer outcome; `version` is bumped by override and correction |
| | `result_json`, `extraction_json`, `adjudication_json`, `fraud_json`, `core_json` | JSON blobs, parsed to `result`, `extraction`, `adjudication`, `fraud`, `core` on read |
| `files` | `id` PK, `claim_id`, `name`, `sha256`, `path`, `bytes`, `source_url` | `UNIQUE(claim_id, name)`; sha256 drives dedupe |
| `steps` | `claim_id`, `run`, `step`, `status`, `started`, `ms`, `cost_inr`, `detail` | Latency and cost per step per attempt (`run` = attempt number) |
| `fingerprints` | `claim_id`, `kind`, `key`, `meta`, `created_at` | Cross-claim duplicate memory; index `fp_key(kind, key)`; seed rows use `claim_id` of the form `SEED:<claim>` |
| `audit` | `ts`, `claim_id` (nullable), `actor`, `actor_type`, `action`, `detail`, `prev_hash`, `hash` | Append-only; `hash = sha256(prev_hash, ts, claim_id, actor, actor_type, action, detail)` |
| `overrides` | `ts`, `claim_id`, `officer`, `reason`, `from_decision`, `from_payable`, `to_decision`, `to_payable` | One row per officer override |
| `corrections` | `ts`, `claim_id`, `officer`, `field`, `old`, `new`, `reason` | `field` holds the target, `line:<n>` or `field:<name>` |
| `core_pushes` | `request_id` PK, `claim_id`, `decision`, `payable`, `remarks`, `status`, `reference`, `attempts`, `last_error`, `reconciled`, `core_status`, `core_payable` | The outbox; `status` is `pending`, `submitted` or `failed` |
| `policy_cache` | `policy_number` PK, `json`, `fetched_at` | Core `GetPolicy` result, trusted for 3600 s |
| `chat` | `claim_id`, `role`, `content`, `cites` | Officer chat history (retrieval-only unless an LLM is configured) |

In-memory domain objects (not persisted as such; their results are stored in the JSON columns):

- `ClaimFacts` (`rules.py`): claim id, admission and discharge dates, diagnosis, procedure, history, `LineItem`s (description,
  amount, `page_ref` file/page/bbox), room text, rate per day and days, optional `claim_type`.
- `Member` (`rules.py`): plan (`SMART`, `FAMILY`, `SENIOR`), sum insured, first policy start, dob, age.
- `Adjudication` (`rules.py`): `decision` (`approve`, `partial`, `reject`), `billed`, `payable`, `lines`, `steps`, `reasons`,
  `clauses`, `claim_type`, `needs_review`, `citations`.
  - `LineResult`: category (`ROOM`, `PROPORTIONATE`, `FULL`, `NON_PAYABLE`, `UNKNOWN`), billed, payable, reason, clause ids.
  - `Step`: rule, description, amount before and after, clause ids, verbatim quote.
- `PlanRules` (`policy.py`): per-plan clauses (`Clause`: id, text, source), room limits (`Limit`), co-pay rules (`CopayRule`),
  waiting periods, non-payable, proportionate and full term lists, and overlay `ClaimTypeRule`s (keywords, sub-limit,
  waiting months, extra non-payables).

Rule order in `rules.py`: eligibility (waiting periods, exclusions), line routing, room rent and proportion, sub-limits,
co-pay, sum-insured cap.

## 5. Request lifecycle

1. **Submit.** `Pipeline.submit` stores files (sha256 per file), sets `status=queued`, writes a `claim_received` audit row and
   enqueues. Submitting the same `claim_id` with identical bytes and policy number while it is queued, processing or ready is a
   no-op (`deduplicated: true`).
2. **Process.** A worker sets `status=processing` and runs the steps `ingest_ocr`, `classify_extract`, `core_policy`,
   `fraud_checks`, `adjudicate`, `finalize`, each timed into `steps`. On success `status=ready`.
3. **Claim states.** `queued` -> `processing` -> `ready` or `failed`. `reprocess` returns a claim to `queued`. The eval hook
   reports any other value as `processing`.
4. **Retries.** Transient errors (`Transient`, retryable `CoreError`, `OSError`, `TimeoutError`) retry the whole claim up to
   `COPILOT_MAX_ATTEMPTS` (default 3) with back-off `min(30, 1.5 * 2^(attempt-1))` s; each attempt is audited. Other exceptions
   and non-retryable core errors end in `failed` with the error text. One unreadable file is recorded as a quality note and
   does not fail the claim; no readable page at all does.
5. **Crash recovery.** On start every claim in `queued` or `processing` is re-queued. The queue is only a wake-up.
6. **Decision.** `finalize` turns the engine result into `decision`. It becomes `query` if a fraud flag is raised, no bill is
   found, a bill line is unrecognised, or member data is unavailable. The `payable` is still the engine's figure.
7. **Review.** `review_status` is `pending`, `approved` or `overridden`. An override needs a reason of at least 5 characters and
   bumps `version`. A correction re-runs assemble, fraud, rules and finalize without re-running OCR, resets review to
   `pending` and bumps `version`.
8. **Push (outbox).** `push_decision` computes `RequestId = uuid5(NAMESPACE_URL, "starr-claims-copilot/{claim}/{decision}/{amount}/v{version}")`,
   writes a `core_pushes` row with `status=pending` and an audit row, then calls `SubmitClaimDecision`. Success sets
   `submitted` with the reference; failure sets `failed` with `last_error`. A repeat push of a submitted `RequestId` returns the
   stored result without a call. An override changes `version`, so the new decision gets a new `RequestId`. Auto-push after
   decision is off unless `CORE_AUTO_PUSH` is set.
9. **Reconcile.** `GetClaimStatus` is compared with the pushed decision (reference and payable within 0.5); the verdict
   (`matched` or `mismatch`) is stored in `core_pushes.reconciled`.
10. **Core sessions.** The SOAP client refreshes the session before it goes stale (300 s TTL minus 30 s, or 25 calls minus 2)
    and again on `SESSION_EXPIRED`; a re-login does not count as a failed attempt. `SYSTEM_BUSY`, 5xx and transport errors
    retry up to 5 attempts with exponential back-off and jitter.

## 6. Trade-offs

| Choice | Alternative | Why | Cost |
|---|---|---|---|
| SQLite (WAL) plus in-process worker threads | Postgres with Celery/Redis or SQS | One process to deploy and no broker; the claim row is the source of truth and the queue only wakes workers, so a restart loses nothing | Single node; no horizontal scale or cross-node locking. The M1 doc names Postgres and an SQS-compatible queue as the later step |
| Local RapidOCR | Vision LLM as the primary reader | Templated documents, no page image leaves the box, about INR 0.02 per claim, boxes for source highlighting | About 3.5 s per page and about 99% of the 17 s per claim; weak on handwriting (used only for name checks). Hindi pages can go to an optional advisory reader, off by default ([docs/HINDI.md](docs/HINDI.md)) |
| Rules as data: parameters parsed from the wording, plus a JSON overlay | Hard-coded limits in Python | A new wording or a change request moves the parameters, not the code; each parameter keeps its clause id and verbatim quote | Narrow regexes over the PDF text can break on a reworded clause. The overlay holds rule *versions* with an `effective_from` date (M7: version 2027.1), so the engine picks the rule set by admission date and a later version never changes an earlier claim ([docs/CHANGE_REQUEST.md](docs/CHANGE_REQUEST.md)) |
| `Decimal`, per-line half-up rounding to whole rupees | Float, or round once at the end | Exact and reproducible; per-line rounding matches the gold amounts (CLM010, CLM015) | The rounding point was learned from gold and should be confirmed with Starr |
| LLM fenced out of amounts and decisions | LLM reads the policy and decides | Amounts and boundary dates (day 30, month 24, age 61) must be exact and testable; citations are validated (clause exists, quote is verbatim) | Unknown bill lines go to the officer as `query`. Clause suggestions were measured with Sarvam on the sample diagnoses ([docs/EVALS.md](docs/EVALS.md)); the Bedrock path has not been run against the real service |
| Fraud flags are four fixed deterministic checks | A scoring model | Each flag points at a page box; false accusations are costly; softer findings stay as quality notes | Misses fraud patterns outside the four checks |
| Whole-claim retry with back-off | Per-step checkpointing | Simple; OCR is cached by file hash, so a retry skips the slow step | Later steps redo work on retry |
| Outbox plus deterministic `RequestId` | Call the core inline and hope | The core creates a new submission unless the id repeats; persisting first makes ambiguous timeouts safe | Failed pushes wait for a manual push; `retry_failed_pushes` exists in `integration.py` but nothing schedules it |
| Vanilla JS workbench, no build step | React or similar SPA | Static files served by FastAPI; nothing to build or deploy | Less structure as the UI grows |
| Hash-chained audit in SQLite | Plain log table or external WORM store | Tamper evidence with no extra service; `GET /api/audit/verify` walks the chain | Detects edits but does not prevent them, and an attacker with write access could rebuild the whole chain; one global chain serialises writes with `BEGIN IMMEDIATE` |
| Officer decides, then push | Auto-decide and push | The core owns payment; the copilot proposes (auto-push is opt-in) | Officer time is still on the path |
| `APPROVE_TOLERANCE` 5% | A fixed rule | Inferred from two gold points (1.3% approve, 9.1% partial) | An assumption to confirm with Starr |

## 7. Data residency

No page image or OCR text leaves the deployment by default: OCR is local, the LLM is off (`LLM_PROVIDER=none`), and the core is
reached over TLS. For production the LLM should be Bedrock in `ap-south-1`; the public Anthropic provider is refused unless
`LLM_ALLOW_PUBLIC_API=1`, for non-production use. `LLM_PROVIDER=sarvam` sends diagnosis, procedure and history text (patient name
removed) to an external Indian service, so like the Hindi reader it needs Starr's approval before real claims. The optional Hindi reader (`HINDI_READER=sarvam`, off by default) is the one
feature that sends page images out; each one is audited, and it needs Starr's approval first ([docs/HINDI.md](docs/HINDI.md)). Deploy region, encryption, retention, access and secrets are described in
section 3 of [docs/M1_DISCOVERY_ARCHITECTURE_ROLLOUT.md](docs/M1_DISCOVERY_ARCHITECTURE_ROLLOUT.md). Items there such as OIDC
SSO, roles and a deletion job are plans; the code has an optional bearer token only.
