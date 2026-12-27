# Mini Clinical Data Platform

**Dumroo Hackathon 2026 — Problem 3 (Healthcare)**

A zero-dependency Python 3 pipeline that ingests the four Coherent Clinical Data CSV files into a single pseudonymized, normalized, indexed SQLite store (`clinical.db`), audits every rejection and transformation rule, enforces `k >= 10` small-cell suppression, flags potential multi-query differencing attacks, and exposes both a CLI and HTTP JSON API.

> **No clinical data is included in this repository.** Pass any folder matching the four-CSV layout via `--data-dir`.

## Requirements

- Python 3.10+ (standard library only; no `pip install` required)
- Source folder containing: `patients.csv`, `conditions.csv`, `medications.csv`, `observations.csv`

## One-Command Execution

Run the full pipeline (ingest → validate → normalize → pseudonymize → date-shift → PII leak scan → answer research question):

```bash
python3 -m clinical_platform run --data-dir /path/to/coherent-clinical-data-csv --out-dir output
```

Disable date shifting (for verification comparisons):

```bash
python3 -m clinical_platform run --data-dir /path/to/coherent-clinical-data-csv --out-dir output_raw --no-shift-dates
```

Use an explicit hex salt (at least 32 hex chars) for reproducible pseudonymized IDs across runs:

```bash
python3 -m clinical_platform run --data-dir /path/to/data --out-dir output --salt "$(python3 -c 'import secrets; print(secrets.token_hex(32))')"
```

## Querying & Live Demo

Run the built-in adversarial / bad-input demonstration (zero external files needed):

```bash
python3 -m clinical_platform demo-bad-inputs
```

Run a custom aggregate cohort query (never returns individual rows; suppresses counts `< 10`):

```bash
python3 -m clinical_platform query \
  --db output/clinical.db \
  --diagnosis-code 44054006 \
  --medication-generic metformin \
  --min-age 18 \
  --lab-code 4548-4 \
  --lab-op ">" \
  --lab-value 5.7 \
  --lab-after-first-med
```

View non-identifying database statistics and audit summary:

```bash
python3 -m clinical_platform stats --db output/clinical.db
```

Start the HTTP JSON query API:

```bash
python3 -m clinical_platform serve --db output/clinical.db --port 8080
```

Endpoints:
- `GET /health` — liveness check
- `GET /stats` — aggregate table counts, rejection summary, normalization audit
- `GET /research-question` — official cohort count
- `POST /query` — declarative cohort query JSON (supports `diagnosis_code`, `medication_generic`, `medication_code`, `min_age_at_first_med`, `lab_code`, `lab_op`, `lab_value`, `lab_after_first_med`, `session_id`)

## Verified Results (Coherent Data Set)

| Metric | Value |
| --- | --- |
| Total rows read | 1,891,032 |
| Total rows loaded | 1,889,647 |
| Total rows rejected (audited) | 1,385 |
| Integrity score | 99.9268% |
| Research question answer (unshifted) | **66** |
| Research question answer (date-shifted `±180d`) | **66** |
| Independent raw-CSV script verification | **66** |
| Post-build PII leak scan | **PASS** (0 leaks) |
| Full build time (incl. indexing + PII scan + SHA-256) | **16.71 s** (shifted) / **15.68 s** (unshifted) |
| Peak memory footprint | **~442 MB** |
| Research question query latency (warm median) | **8.3 ms** |
| Output database size | **366.11 MB** |

## Testing

```bash
python3 -m unittest discover -s tests -v
```

See [DESIGN.md](DESIGN.md) for architecture, normalization rules, privacy/differencing analysis, limitations, and AI log. See [DEMO.md](DEMO.md) for verified command outputs.
