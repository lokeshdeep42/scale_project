# Eval report - cr_after

Claims run: 8 (ready 8); gold-scored: 8

## Extraction (field-level F1)

| field | F1 |
|---|---|
| patient_name | 1.0 |
| admission_date | 1.0 |
| discharge_date | 1.0 |
| diagnosis | 1.0 |
| total_billed | 1.0 |
| micro_avg | 1.0 |

## Adjudication

- decision accuracy: **1.0**
- decision and amount both right (within INR 1): **1.0**
- claim_type accuracy (gold claims that state one): 1.0
- payable error: {'mae_inr': 0, 'median_abs_err_inr': 0.0, 'within_1_inr': 1.0, 'within_1_pct': 1.0}
- confusion: {'approve->approve': 2, 'partial->partial': 6}

## Fraud flags (gold claims)

- precision None, recall None
- mismatches: []
- flags over all 8 claims: {}

## Cost and latency

- INR per claim: {'mean': 0.0229, 'max': 0.0286}
- end to end (s): {'mean': 19.09, 'p50': 18.71, 'p90': 21.46}

| step | mean ms | p50 | p90 |
|---|---|---|---|
| ingest_ocr | 19065.0 | 18689.7 | 21431.7 |
| classify_extract | 11.1 | 9.9 | 14.3 |
| core_policy | 0.1 | 0.1 | 0.2 |
| fraud_checks | 0.2 | 0.2 | 0.2 |
| adjudicate | 6.1 | 0.4 | 14.3 |
| finalize | 2.1 | 1.0 | 4.7 |