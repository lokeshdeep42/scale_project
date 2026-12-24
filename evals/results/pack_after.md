# Eval report - pack_after

Claims run: 60 (ready 60); gold-scored: 20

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
- claim_type accuracy (gold claims that state one): None
- payable error: {'mae_inr': 0, 'median_abs_err_inr': 0.0, 'within_1_inr': 1.0, 'within_1_pct': 1.0}
- confusion: {'approve->approve': 6, 'partial->partial': 12, 'query->query': 2}

## Fraud flags (gold claims)

- precision 1.0, recall 1.0
- mismatches: []
- flags over all 60 claims: {'total_mismatch': 2, 'impossible_dates': 1, 'name_age_mismatch': 2, 'duplicate_bill': 2}

## Cost and latency

- INR per claim: {'mean': 0.0354, 'max': 0.1269}
- end to end (s): {'mean': 29.56, 'p50': 28.4, 'p90': 55.61}

| step | mean ms | p50 | p90 |
|---|---|---|---|
| ingest_ocr | 29497.9 | 28379.5 | 55559.2 |
| classify_extract | 13.1 | 9.8 | 25.0 |
| core_policy | 0.4 | 0.1 | 0.6 |
| fraud_checks | 0.4 | 0.2 | 0.3 |
| adjudicate | 3.8 | 0.5 | 2.2 |
| finalize | 5.2 | 1.5 | 8.0 |