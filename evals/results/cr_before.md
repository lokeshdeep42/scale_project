# Eval report - cr_before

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

- decision accuracy: **0.25**
- payable error: {'mae_inr': 4025, 'median_abs_err_inr': 3000.0, 'within_1_inr': 0.25, 'within_1_pct': 0.25}
- confusion: {'approve->approve': 1, 'approve->query': 1, 'partial->partial': 1, 'partial->query': 5}

## Fraud flags (gold claims)

- precision 0.0, recall None
- mismatches: [{'claim_id': 'CR001', 'expected': [], 'got': ['impossible_dates']}, {'claim_id': 'CR002', 'expected': [], 'got': ['impossible_dates']}, {'claim_id': 'CR003', 'expected': [], 'got': ['impossible_dates']}, {'claim_id': 'CR004', 'expected': [], 'got': ['impossible_dates']}, {'claim_id': 'CR005', 'expected': [], 'got': ['impossible_dates']}, {'claim_id': 'CR007', 'expected': [], 'got': ['impossible_dates']}]
- flags over all 8 claims: {'impossible_dates': 6}

## Cost and latency

- INR per claim: {'mean': 0.0455, 'max': 0.0664}
- end to end (s): {'mean': 37.95, 'p50': 34.05, 'p90': 51.24}

| step | mean ms | p50 | p90 |
|---|---|---|---|
| ingest_ocr | 37880.2 | 34006.8 | 51119.4 |
| classify_extract | 22.3 | 18.1 | 32.7 |
| core_policy | 0.1 | 0.1 | 0.2 |
| fraud_checks | 2.7 | 0.2 | 8.6 |
| adjudicate | 26.5 | 0.4 | 66.1 |
| finalize | 4.1 | 1.0 | 9.6 |