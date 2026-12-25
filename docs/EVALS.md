# Evals

`python evals/run_evals.py --pack <unzipped pack> --tag <name>` runs all claims of the pack **through the production pipeline**
(OCR -> extraction -> core policy -> fraud -> rules), in pack order, sequentially, against one fresh database - so cross-claim
duplicate detection behaves exactly as it will live. Output: `evals/out/<tag>/report.{json,md}`; committed snapshots in
`evals/results/`.

Core policy data comes from `evals/fixtures/policies.json`, a snapshot of the SOAP sandbox's `GetPolicy` for the 58 policies in the
pack (refresh: `scripts/snapshot_policies.py`; or `--live-core`). No LLM is used, so a run is deterministic. OCR results are cached on
disk keyed by file hash; the report substitutes the OCR time recorded on the first (cold) run so latency/cost describe a cold run.

## Metrics

| Metric | Definition |
|---|---|
| Field-level F1 | patient_name, admission_date, discharge_date, diagnosis, total_billed vs gold; a wrong value counts as FP and FN, a missing one as FN. total_billed within INR 0.5; text compared ignoring case/spacing/punctuation. |
| Payable error | absolute INR difference to gold: MAE, median, share within INR 1, within 1% |
| Decision accuracy | exact match of approve / partial / reject / query; confusion matrix reported |
| Fraud flags | precision/recall on the gold claims whose gold reason names a planted problem (total mismatch, date before admission); counts of each flag over all 60 claims are listed for inspection |
| INR per claim | worker-seconds (OCR + other steps) x `COMPUTE_INR_PER_CPU_S` (INR 0.0012/s, ~INR 4.3 per vCPU-hour) + LLM tokens x price (zero here) |
| Latency per step | mean / p50 / p90 ms for ingest_ocr, classify_extract, core_policy, fraud_checks, adjudicate, finalize; plus end to end |

## Baseline result (60 claims, 20 scored against gold)

| | |
|---|---|
| Field F1 (micro-average) | **1.00** (every field 1.00) |
| Decision accuracy | **1.00** (6 approve, 12 partial, 2 query) |
| Payable amount | **exact on 20/20** (MAE INR 0) |
| Fraud flags on gold claims | precision 1.00, recall 1.00 |
| Flags over all 60 claims | total_mismatch 2 (CLM008, CLM041), impossible_dates 1 (CLM016), name_age_mismatch 2 (CLM023, CLM049), duplicate_bill 2 (CLM032 of CLM004, CLM056 of CLM021) |
| Cost | ~INR 0.02 per claim |
| Latency | ~17 s per claim end to end, ~99% of it local OCR (about 3.5 s per page) |

Honest caveats:

- The 20 gold claims were used while developing the extraction and the rules, so these numbers are *fit* to them. Two things were
  deliberately learned from the gold (and documented): amounts round per reduced line to whole rupees, and a discharge date
  that is impossible on the documents is reported as the date implied by the billed room-days (flagged, with the documents' own
  value kept). The 40 unscored claims are the check that nothing was tuned to a single case: they produce only the planted
  anomalies listed above, plus waiting-period rejections that read correctly against the wording.
- Gold has no waiting-period reject case and no Family-plan cataract case; those paths are covered by unit tests, not by gold.
- `approve` vs `partial` when only non-payables are removed is a threshold (`APPROVE_TOLERANCE`, 5%) inferred from two gold points
  (CLM001: 650 of 51,950 = 1.3% -> approve; CLM002: 3,000 of 32,900 = 9.1% -> partial). It is the one parameter we would ask Starr to confirm.
- Handwritten prescriptions are read less reliably; they only feed name checks, with a looser threshold, and never amounts.

## Clause suggestions with Sarvam (25 Dec)

Real `sarvam-105b`. Expected clauses were set by hand from the wordings: 3.2 and 4.3 for cataract, 3.2 for the other listed
conditions, 3.1 for accidents (its exception), 5.2 for cosmetic or self-inflicted. 3.1 and the day-care clause CR27.1 are also
accepted elsewhere, because they cover many claims; they are not counted as wrong.

**Final version** (one short question per clause; the app quotes the clause text):

| Cases | Runs | Expected clauses found | Wrong clauses |
|---|---|---|---|
| Sample pack, 21 distinct plan and diagnosis pairs | 42 | 28 of 28 | 1 |
| Change-request claims, 5 | 10 | 12 of 12 | 0 |
| 6 cases written to challenge earlier versions | 12 | 12 of 14 | 1 |
| 12 new cases, written before the only run on them (synonyms, and traps such as hip for knee) | 12 | 8 of 8 | 0 |
| **Total** | **76** | **60 of 62** | **2** |

Known miss: a head injury from a fall at home is not recognised as an accident. About INR 0.01 per claim, 4 to 5 calls.

What did not work, and why it changed:

| Tried | Result |
|---|---|
| "Which clauses are relevant?" | listed nearly the whole policy; half the answers were cut off |
| "At most 3" | cataract clauses for a hernia, none for an accident |
| All clauses in one call, a verdict for each | 21 of 21 on the cases it was tuned on, then missed clauses at random on others, including a live cataract claim |
| The same, three times with a majority vote | still missed 8 of 27 |
| Letting the model think first | 21 times the output, 7 s per call, mostly no usable answer |

The suggestions are not used in any other number in this file.

## OCR resolution: 170 vs 130 dpi (24 Dec)

The free deployment VM is slow (OCR about 50 to 90 s per claim), so a lower OCR resolution was tested on all 60 claims:

| dpi | OCR per claim (laptop, mean) | gold decisions / amounts / fields | all 60 claims vs 170 dpi |
|---|---|---|---|
| 170 (default) | 29.5 s | 1.0 / 1.0 / 1.0 | - |
| 130 | 12.1 s | 1.0 / 1.0 / 1.0 | CLM057 changes: approve -> query with a false `total_mismatch` |

At 130 dpi the printed total "96,900.00" on CLM057's scan is misread as "00006'96", which raises a fraud flag on a clean
claim. Kept at 170 dpi: a wrong fraud flag costs more than a minute of latency. (`OCR_DPI=130 python evals/run_evals.py
--pack data_raw --tag dpi130 --cache var/evals_dpi130` reproduces it.)
