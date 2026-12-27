# Verified Demo Output

All outputs below were captured directly from executing this repository against the official **Coherent Data Set** (MITRE, CC BY 4.0; stored externally at `/tmp/coherent-clinical-data-csv`, never committed) and the built-in synthetic adversarial fixture.

## 1. Automated Test Suite

```text
$ python3 -m unittest discover -s tests -v
test_adversarial_inputs_and_suppression (test_bad_inputs.TestBadInputs.test_adversarial_inputs_and_suppression) ... ok
test_research_question_edge_cases_and_differencing_alert (test_end_to_end.TestEndToEnd.test_research_question_edge_cases_and_differencing_alert) ... ok
test_calendar_age_years_exact (test_normalize.TestNormalize.test_calendar_age_years_exact) ... ok
test_normalize_date_formats (test_normalize.TestNormalize.test_normalize_date_formats) ... ok
test_normalize_date_rejects_bad_dates (test_normalize.TestNormalize.test_normalize_date_rejects_bad_dates) ... ok
test_normalize_generic_drug (test_normalize.TestNormalize.test_normalize_generic_drug) ... ok
test_normalize_observation_units (test_normalize.TestNormalize.test_normalize_observation_units) ... ok
test_date_shifting_preserves_order (test_privacy.TestPrivacy.test_date_shifting_preserves_order) ... ok
test_pseudonymization_stability_and_salt_isolation (test_privacy.TestPrivacy.test_pseudonymization_stability_and_salt_isolation) ... ok
test_redact_preview_strips_pii (test_privacy.TestPrivacy.test_redact_preview_strips_pii) ... ok

----------------------------------------------------------------------
Ran 10 tests in 0.016s

OK
```

## 2. Full Pipeline Run — Official Dataset (Date-Shifted `±180d`)

Command:
```bash
python3 -m clinical_platform run --data-dir /tmp/coherent-clinical-data-csv --out-dir /tmp/clinical-out-shifted
```

Key verified output:
- **Rows read**: `1,891,032` (`patients`: `3,539`, `conditions`: `35,874`, `medications`: `371,210`, `observations`: `1,480,409`)
- **Rows loaded**: `1,889,647` (`patients`: `3,539`, `conditions`: `35,874`, `medications`: `371,074`, `observations`: `1,479,160`)
- **Rows rejected (audited)**: `1,385`
  - `medications.csv` / `duplicate_row`: `66`
  - `medications.csv` / `stop_before_start`: `70`
  - `observations.csv` / `duplicate_row`: `1,249`
- **Units converted**: `14,680` observation rows
- **Timestamps normalized to `YYYY-MM-DD`**: `1,850,304` (`371,144` medications + `1,479,160` observations)
- **Integrity score**: `99.9268%`
- **PII leak scan**: `PASS` (`0` leaks across `500` patient IDs, `500` SSNs, `500` names)
- **Research question answer**: **`66`** (identical to unshifted run: **`66`**)
- **Database size**: `366.11 MB`
- **Runtime**: `16.707 s` (`patients`: `0.032s`, `conditions`: `0.149s`, `medications`: `2.449s`, `observations`: `6.914s`, `indexing`: `2.047s`, `pii_scan`: `4.899s`)
- **Peak memory**: `463,733,480` bytes (~`442 MB`)
- **Warm query median latency**: `8.3 ms` (`[130.87, 8.3, 8.2, 7.46, 8.37]` ms across 5 runs)

## 3. Independent Raw-CSV Cross-Check

```text
INDEPENDENT RAW CSV VERIFICATION:
  Total patients: 3539
  With T2D (44054006): 382
  With metformin: 215
  T2D + metformin, age < 18: 0
  T2D + metformin, age >= 18: 215
  Adult T2D + metformin + HbA1c > 5.7% on later calendar day: 66
```

## 4. Bad-Input & Singling-Out Demonstration

Command:
```bash
python3 -m clinical_platform demo-bad-inputs
```

All 6 malformed/adversarial inputs rejected and audited; valid cohort returns `12`; singling-out query (`HbA1c > 15.0%`) is suppressed (`count: null, suppressed: true`):

```json
{
  "rejections": [
    {"source_file": "conditions.csv", "reason": "impossible_calendar_date", "count": 1},
    {"source_file": "medications.csv", "reason": "stop_before_start", "count": 1},
    {"source_file": "observations.csv", "reason": "duplicate_row", "count": 1},
    {"source_file": "observations.csv", "reason": "incompatible_unit", "count": 1},
    {"source_file": "observations.csv", "reason": "non_numeric_value", "count": 1},
    {"source_file": "observations.csv", "reason": "unknown_patient", "count": 1}
  ],
  "pii_scan": {"checked_patient_ids": 12, "checked_ssns": 12, "checked_names": 24, "leaks_found": 0, "leaks": [], "status": "PASS"},
  "valid_cohort_query": {"count": 12, "suppressed": false, "suppression_threshold": 10},
  "singling_out_query": {"count": null, "suppressed": true, "suppression_threshold": 10}
}
```
