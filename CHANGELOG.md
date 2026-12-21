# Changelog

## 1.0.0 - baseline (2026-12-21)

- Ingestion: multi-file upload, page classification (bill / discharge / prescription / id / other), field extraction with source boxes, async queue with retries and progress
- Adjudication: deterministic rules read from the wording (room-rent cap + proportionate deduction, non-payables, cataract sub-limit, co-pay, waiting periods, sum-insured cap), reason + clause on every line
- Fraud signals: duplicate_bill, impossible_dates, total_mismatch, name_age_mismatch
- Officer workbench, overrides with mandatory reason, corrections, hash-chained audit log, turnaround metrics
- SOAP core adapter: session handling, retries, idempotent RequestId, reconcile
- Evals: field F1, payable error, decision accuracy, fraud precision/recall, INR per claim, step latency
