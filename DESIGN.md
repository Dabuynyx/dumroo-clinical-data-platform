# Design, Limits & AI Log

## Architecture

A single-store, zero-dependency Python 3 pipeline writing to one indexed SQLite database (`clinical.db`) with eight tables: `patients`, `conditions`, `medications`, `observations`, `rejected_rows`, `normalization_audit`, `query_audit`, and `metadata`. Zero external packages are required, keeping setup instantaneous and eliminating supply-chain risk.

All clinical questions are executed as declarative cohort queries (`clinical_platform/query.py`) rather than hardcoded SQL scripts—answering a new finalist research question takes a CLI flag or JSON payload, not a pipeline rewrite.

## Normalization Rules & Real-Dataset Impact

Measured on the official 4-file Coherent Data Set (`1,891,032` rows read → `1,889,647` loaded, `1,385` rejected):

- **Dates (`YYYY-MM-DD`)**: Truncated ISO-8601 UTC timestamps (`medications.csv`: `371,144` rows; `observations.csv`: `1,479,160` rows) to calendar dates **as written** in the files. Rejected impossible dates (e.g., `2020-02-30`), out-of-range years (`<1900` or `>2026`), and `STOP < START` (`70` medication rows).
- **Generic drug names**: Stripped leading release prefixes (`24 HR`, `12 HR`), bracketed brands (`[Humulin]`, `[Tegretol]`), dosages, route/form words, and salt suffixes (`hydrochloride`, including source typo `hydrocholoride`). All `28,065` metformin rows (`RxNorm 860975`) map cleanly to `metformin`.
- **Lab units (`14,680` rows converted)**:
  - `10834-0` (Globulin): `g/dL → g/L` (`× 10`)
  - `6768-6`, `1742-6`, `1920-8` (ALP, ALT, AST): `[iU]/L → U/L` (`1:1`)
  - `33914-3` (eGFR): `mL/min → mL/min/{1.73_m2}` (`1:1`)
  - `4548-4` (HbA1c): `%` canonical; `mmol/mol → %` via `(v / 10.929) + 2.15`; other units rejected (`incompatible_unit`). Values outside `(0, 30]%` rejected (`implausible_lab_value`).
- **Deduplication**: Removed `1,249` exact duplicate observation rows (compact 12-byte BLAKE2b hash set for low RAM) and `66` clinical-key duplicate medication rows (same `START`, `STOP`, `PATIENT`, `ENCOUNTER`, `CODE`, `DESCRIPTION`; differed only in billing columns `BASE_COST`/`PAYER_COVERAGE`/`TOTALCOST`). Logged all removals to `rejected_rows`.
- **Blank optional fields**: Converted to SQL `NULL` and counted (`DEATHDATE`: `2,000`; `MARITAL`: `292`; condition `STOP`: `22,007`; medication `STOP`: `11,819`; medication `REASON*`: `83,146`; observation `UNITS`: `51,831`).
- **Referential integrity**: Every condition, medication, and observation must reference a known patient loaded from `patients.csv`; orphans are rejected as `unknown_patient`.

## Privacy, Date Shifting & Multi-Query Differencing

- **De-identification**: Replaced raw `Id`/`PATIENT` UUIDs with per-run HMAC-SHA256 tokens (`PAT-<16 hex>`). Dropped `SSN`, `DRIVERS`, `PASSPORT`, `PREFIX`, `FIRST`, `LAST`, `SUFFIX`, `MAIDEN`, `ADDRESS`, `CITY`, `COUNTY`, `ZIP`, `BIRTHPLACE`, `LAT`, `LON`, `ENCOUNTER`, and `PAYER`. Rejection previews redact all PII columns before storage.
- **Per-patient date shifting**: Deterministic HMAC-derived offset in `[-180, +180]` days applied identically across all four tables for each patient. Preserves temporal ordering and yields the exact same research question answer (`66`).
- **Small-cell suppression**: Every query returns only `COUNT(DISTINCT patient_id)` and suppresses results `< 10` (`count: null, suppressed: true`).
- **Bonus / Original feature**: Automated **post-build PII leak scanner** + **SHA-256 dataset provenance checksums** + **per-session query differencing detector** integrated into `ingestion_report.json` and `query_audit`. Inspired by clinical research data-trust governance where de-identification must be verified empirically after ETL, not merely assumed in code.

### How to Handle Multi-Query Differencing Attacks (Written Explanation)

Small-cell suppression (`k < 10`) blocks a single query returning `1`, but an attacker can subtract two large allowed queries—for example, `Q1: adults with T2D and HbA1c >= 5.7%` (count `67`) minus `Q2: adults with T2D and HbA1c > 5.7%` (count `66`)—to isolate **1 patient** with `HbA1c == 5.7%`.

In production, this should be mitigated with layered controls:
1. **Stateful session/user auditing & differencing detection** (basic version implemented in `query_audit`): compare each query's count (and ideally patient-set overlap) against prior queries from the same user/organization and block or alert when `0 < |A \ B| < k`.
2. **Differential privacy**: add calibrated Laplace/Gaussian noise to counts under a tracked per-user privacy budget (`ε`), which limits information leakage across arbitrary compositions and automatically halts access when the budget is exhausted.
3. **Query rounding / binning & fixed intervals**: round reported counts to multiples of 5 or 10 and disallow arbitrary numeric cut-points (e.g., `5.71` vs `5.70`) or exact calendar dates.
4. **Access controls & rate limiting**: authenticate researchers, bind queries to approved protocols, and rate-limit exploratory queries so repeated probing cannot reconstruct a cohort.

## Known Limitations & What Was Left Out

1. **Leap-year boundary edge case on date shifting**: Shifting `BIRTHDATE` and `START` by a constant day offset can shift exact calendar-year age by ±1 day for someone born on Feb 28/29 whose milestone spans a different leap-year pattern. Verified invariant on the real dataset (`66` both ways), though a future improvement could restrict offsets to multiples of `365`/`1461` days if strict age invariance is required across arbitrary synthetic inputs.
2. **Generic drug parser is heuristic**: Built without an external RxNorm API dependency. One minor artifact (`acetaminophen / ml / ...` from `MG/ML` slash splitting) was caught during audit and fixed by adding bare unit tokens to `_FORM_WORDS`; complex multi-ingredient biologics still rely on string stripping rather than authoritative RxNorm CUI ingredient lookup.
3. **PII leak scan samples up to 500 values per category** (`patient_id`, `SSN`, `name`) to keep runtime under 5 seconds on the 1.5M-row database; exact equality is checked via indexed/chunked queries rather than substring scanning across all 1.5M text rows.
4. **Differencing detection is count-based, not set-based**: Checks `0 < |prev_count - curr_count| < 10` within the same `session_id`; does not resist collusion across multiple session IDs or identical-count cohort swaps (see differential privacy discussion above).
5. **No authentication / TLS on HTTP API**: `serve` binds to `127.0.0.1` for local research demos; production deployment requires TLS termination and OAuth/JWT auth.
6. **Exact-row observation dedup uses a 12-byte BLAKE2b digest** (`96`-bit collision resistance — negligible collision risk at `1.48M` rows, ~`10^-17`).

## AI Log

- **What AI was used for**: Rapidly profiling the four Coherent CSV schemas and anomaly distributions, writing the Python stdlib ingestion/normalization/query modules, generating edge-case unit and bad-input tests, and drafting documentation.
- **What AI got wrong / caught during verification**:
  1. Initial assumption that `medications.csv` had zero duplicates missed **66 clinical-key duplicates** (same encounter/drug/timestamps, differing only in billing columns `BASE_COST`/`PAYER_COVERAGE`/`TOTALCOST`). Fixed by deduplicating on the clinical key and explicitly auditing the 66 removals.
  2. Initial assumption that `STOP >= START` held for all medications missed **70 rows with `STOP < START`**. Verified they were rejected and excluded from `clinical.db`.
  3. Initial generic drug parser split `MG/ML` on `/` and left a stray `"ml"` token in `Acetaminophen 21.7 MG/ML / Dextromethorphan ...`. Fixed by adding bare unit tokens (`mg`, `ml`, `mcg`, `unt`, `actuat`, `meq`) to `_FORM_WORDS`.
  4. Initial HTTP API smoke test called `subprocess` with too short a startup wait and hit a timeout; switched verification to an ephemeral port with `ThreadingHTTPServer`.
- **What was rejected / kept simple**: Rejected adding pandas, DuckDB, FastAPI, or Docker—pure Python 3 + SQLite achieved **16.7 s** ingestion of 1.89M rows and **8.3 ms** query latency with zero setup friction.
