# Eval report - baseline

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
- payable error: {'mae_inr': 0, 'median_abs_err_inr': 0.0, 'within_1_inr': 1.0, 'within_1_pct': 1.0}
- confusion: {'approve->approve': 6, 'partial->partial': 12, 'query->query': 2}

## Fraud flags (gold claims)

- precision 1.0, recall 1.0
- mismatches: []
- flags over all 60 claims: {'total_mismatch': 2, 'impossible_dates': 1, 'name_age_mismatch': 2, 'duplicate_bill': 2}

## Cost and latency

- INR per claim: {'mean': 0.0205, 'max': 0.031}
- end to end (s): {'mean': 17.12, 'p50': 16.5, 'p90': 21.69}

| step | mean ms | p50 | p90 |
|---|---|---|---|
| ingest_ocr | 17103.0 | 16487.3 | 21678.4 |
| classify_extract | 3.1 | 2.8 | 4.2 |
| core_policy | 0.1 | 0.1 | 0.1 |
| fraud_checks | 0.1 | 0.1 | 0.1 |
| adjudicate | 0.4 | 0.3 | 0.3 |
| finalize | 0.8 | 0.7 | 0.8 |