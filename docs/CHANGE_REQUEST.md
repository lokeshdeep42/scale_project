# M7 change request: day-care claims and the non-network co-pay

Starr Health approved two rule changes for the new policy year. They apply to claims **admitted on or after 1 Jan 2027**;
claims admitted earlier keep today's rules. Shipped 24 Dec 2026 (see [CHANGELOG.md](../CHANGELOG.md), 1.1.0).

## What the client asked for

1. **Day-care claims.** A treatment finished in under 24 hours (cataract surgery, dialysis, chemotherapy, lithotripsy,
   tonsillectomy, endoscopic procedures) is a day-care claim when the discharge summary says "day care" / "day-care", or
   admission and discharge are on the same date. No room-rent cap and no proportionate deduction (there is no room stay).
   Non-payables (5.1), waiting periods, the cataract sub-limit and co-pay still apply. The claim type is shown in the
   workbench and in the decision reason.
2. **Non-network co-pay.** A hospital outside Starr's network carries a 15% co-pay, applied after every other deduction, on
   top of any age co-pay (Smart 10% at 61+, Senior 20%), and never above 30% co-pay in total. The test hook's
   `"network"` flag says whether the hospital is in network; in the workbench it comes from the hospital, and the officer
   sets it when it is unknown.
3. The test hook result gains `"claim_type": "inpatient" | "daycare"`; nothing else in the hook changes.

## How it is built

**Rules are versioned by admission date.** `data/policy_overlay.json` holds a `versions` list. Version `2027.1`
(`effective_from: 2027-01-01`) adds two clauses (`CR27.1` day-care, `CR27.2` non-network co-pay), a day-care rule, a 15%
co-pay rule that applies only when `network` is false, and a 30% co-pay cap. `policy.RuleBook` builds every version once
(each is the previous version plus its overlay, deep-copied, so 2027 rules never leak into 2026) and
`plans_on(admission_date)` returns the rule set for a claim. The admission date, not the processing date, picks the
version, so a claim admitted on 31 Dec 2026 and processed in February still gets the 2026 rules. An unreadable admission
date falls back to the processing date and says so in the reasons.

**Engine changes (`copilot/rules.py`)**, all deterministic, over `Decimal`:

| Rule | Implementation |
|---|---|
| Claim type | `care_type()`: `daycare` if the rule version defines day-care and the discharge summary's admission-type line contains a marker (`day care`, `day-care`, `daycare`), or admission date == discharge date; else `inpatient`. Versions without day-care always say `inpatient` |
| No room-rent cap for day-care | the room-rent factor stays 1: the room line is paid as billed and proportionate lines are not reduced; each line cites `CR27.1` |
| Still applies to day-care | non-payables, waiting periods, exclusions, cataract sub-limit, co-pay: unchanged code paths |
| Co-pays add up, capped | applicable co-pays are summed (20% + 15% = 35%), capped by the version's `copay_cap_pct` (30%), and applied once after all deductions and sub-limits, before the sum-insured cap. One audit step shows the sum and the cap |
| Network unknown | the non-network co-pay is not applied and an open item ("network status unknown") sends the claim to `query`, so nothing is paid on a guess |
| Reason | every decision's reasons end with `Claim type: inpatient` or `Claim type: day-care (<why>; clause CR27.1): room-rent limit and proportionate deduction not applied` |

Worked example from the brief (unit test `test_brief_example_senior_non_network_capped_at_30_pct`): Senior plan, non-network,
INR 50,000 after deductions: 20% + 15% = 35%, capped at 30%, INR 35,000 paid.

**Where the facts come from.**

- Day-care wording: the extractor keeps the discharge-summary line that mentions day care (`care_note`, with its source box,
  shown in the workbench as "day-care note").
- Network status: the hook's `network` flag; for workbench uploads, the hospital name read from the bill / discharge summary
  is looked up in `data/network_hospitals.json` (Starr's provider list; demo data until the provider team sends the real one);
  otherwise unknown. The officer can set or correct it on the claim page (`POST /api/claims/{id}/network`, reason required),
  which re-runs the rules on the stored extraction without re-running OCR. Audited as `network_status_set`.
- The result records `claim_type`, `procedure_type` (cataract etc., which still drives sub-limits), `rules_version`,
  `network` and `network_source` (submitted / network list / officer).

**Two fixes the change needed.**

- Until now the pipeline read the hook's `network: false` as "do not call the core system" and adjudicated from the
  documents alone. The flag means the hospital network; the core is now always consulted.
- A date after the processing date used to raise `impossible_dates`. 2027 claims can reach us before the server's calendar
  does (test traffic, pre-dated scans), so every 2027 claim was flagged and sent to `query`. A future date is now an
  officer-visible quality note (`future_date`); `impossible_dates` is kept for dates that contradict each other (discharge
  before admission, bill before admission, lab sample after discharge).

## Rollout without breaking the queue

- **Nothing already decided changes.** A decision is stored with its result and, from now on, its `rules_version`. The
  new rules only change what a claim admitted on or after 1 Jan 2027 computes; every claim in the system today was admitted
  in 2026, so re-running any of them gives the same answer (the 20-claim gold set is unchanged, below).
- **Queued claims are safe across the deploy.** The queue is the database, not memory: on restart every `queued` /
  `processing` claim is re-queued and processed by the new code, which picks the rule version by admission date, so a
  2026 claim waiting in the queue gets the 2026 rules.
- **Additive schema migration.** Two nullable columns (`network_source`, `rules_version`) are added with `ALTER TABLE ... ADD
  COLUMN` at start-up if missing; no row is rewritten. Old rows keep `network = 1` (the hook's old default), which is the
  right reading of what the hook sent.
- **Hook contract.** Only `claim_type` is added. Results stored before the change carried procedure types (`cataract`) in
  that slot; the hook maps anything but `daycare` to `inpatient`, so old results answer in the new vocabulary.
- **Rules are data and the switch is a date.** The 2027 rules are live in the code now but cannot affect a claim until a
  2027 admission arrives. Rolling back is removing the version from the overlay, no code change.
- **Order of release.** Tests and evals green (below) -> deploy (`oracle_setup.sh update`: pull, reinstall, restart; the
  service restarts in seconds and re-queues any in-flight claim) -> smoke-test one 2026 and one 2027 claim through the hook.

## Tests and evals

- Unit tests: `tests/test_change_request.py` (12 tests): version by admission date on both sides of the cut-off, the brief's
  worked example, co-pays adding under the cap, network vs non-network, unknown network, day-care by same date and by
  wording, day-care keeping non-payables, waiting periods, the cataract sub-limit and co-pay.
- End to end: `tests/test_change_request_e2e.py` runs real OCR on the new cases through the HTTP API: the hook reports
  `claim_type: daycare`; a workbench upload resolves non-network from the network list; an unknown hospital is held as
  `query`, the officer sets it and the claim is recomputed and audited.
- Eval cases: 8 new claims in `evals/cr_pack/` (bill + discharge summary rendered as image PDFs in the pack's layout by
  `evals/make_cr_pack.py`, extraction checked by `evals/check_cr_pack.py`), gold in `evals/gold/gold_cr.json`:

| Case | What it tests | Gold |
|---|---|---|
| CR001 | Day-care cataract (same day + "Day care"), room over the limit, network | approve 38,000 |
| CR002 | Non-network inpatient, Family (no age co-pay) | partial 28,900 |
| CR003 | Non-network inpatient, Senior: 20% + 15% capped at 30% | partial 33,600 |
| CR004 | Day-care dialysis + non-network, Smart aged 66: 10% + 15% | partial 15,000 |
| CR005 | Day-care cataract + non-network, Senior: sub-limit then capped co-pay | partial 21,000 |
| CR006 | Control: same-day "day care" admitted 15 Dec 2026, non-network: old rules | partial 22,000 |
| CR007 | Admitted on the cut-off day, non-network | partial 17,000 |
| CR008 | Control: admitted 20 Dec 2026, non-network: no co-pay | approve 18,000 |

Results (`python evals/run_evals.py --pack evals/cr_pack --tag cr_after`; "before" is the same run on the previous release):

| Eval set | Metric | Before | After |
|---|---|---|---|
| CR cases (8) | decision accuracy | 0.25 | **1.0** |
| | decision and amount both right | 2/8 | **8/8** |
| | `claim_type` right | not reported | **8/8** |
| | payable MAE | INR 4,025 | **INR 0** |
| | false `impossible_dates` flags | 6 | **0** |
| | field F1 | 1.0 | 1.0 |
| Original pack, 20 gold claims | decision accuracy / amounts within INR 1 / field F1 | 1.0 / 1.0 / 1.0 | **1.0 / 1.0 / 1.0**; all 60 claims: same decision, amount and fraud flags as before |

Reports: `evals/results/cr_before.md`, `evals/results/cr_after.md`, `evals/results/pack_after.md` (and `baseline.md` for the
previous release).

## Limits

- The eval documents are generated, so they are cleaner than real scans; the extraction on them is checked, but they do not
  measure OCR robustness. The amounts and rules are what they test.
- Starr's real provider-network list is not available; `data/network_hospitals.json` holds demo entries, and until the real
  list is loaded most uploads will ask the officer for the network status (the hook path is unaffected).
- Day-care detection trusts the dates and the "day care" wording. The procedure list in the brief is descriptive; a long
  stay with "day care" written on it would still count as day-care (the officer sees why in the reason).
