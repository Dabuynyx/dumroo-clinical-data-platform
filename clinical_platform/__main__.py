"""CLI entrypoint for the Mini Clinical Data Platform."""

from __future__ import annotations

import argparse
import csv
import json
import tempfile
from pathlib import Path

from .api import serve_api
from .ingest import run_pipeline
from .query import execute_cohort_query, get_database_stats, research_question_spec


def _write_csv(path: Path, header: list[str], rows: list[list[str]]) -> None:
    with path.open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(header)
        w.writerows(rows)


def run_bad_inputs_demo() -> dict[str, object]:
    """Build a synthetic adversarial dataset and verify every bad input is caught."""
    with tempfile.TemporaryDirectory(prefix="clinical_bad_inputs_") as tmp:
        data_dir = Path(tmp) / "raw"
        out_dir = Path(tmp) / "out"
        data_dir.mkdir()

        # 12 valid synthetic adult T2D patients on metformin with HbA1c > 5.7%
        pat_rows = []
        cond_rows = []
        med_rows = []
        obs_rows = []
        for i in range(1, 13):
            pid = f"SYN-PAT-{i:03d}"
            pat_rows.append([pid, "1970-05-01", "", f"999-00-{i:04d}", f"D{i}", f"P{i}", "Ms.", f"First{i}", f"Last{i}", "", "", "M", "white", "nonhispanic", "F", "TestCity", f"{i} Main St", "Boston", "Massachusetts", "Suffolk", "02101", "42.3", "-71.0", "100", "50"])
            cond_rows.append(["2015-01-01", "", pid, f"ENC-{i}", "44054006", "Diabetes"])
            med_rows.append(["2016-01-10T09:00:00Z", "", pid, "PAY-1", f"ENC-{i}", "860975", "24 HR Metformin hydrochloride 500 MG Extended Release Oral Tablet", "10", "5", "1", "10", "44054006", "Diabetes"])
            obs_rows.append(["2016-06-15T10:00:00Z", pid, f"ENC-{i}", "4548-4", "Hemoglobin A1c/Hemoglobin.total in Blood", "6.4", "%", "numeric"])

        # Bad Input 1: Impossible calendar date (2020-02-30)
        cond_rows.append(["2020-02-30", "", "SYN-PAT-001", "ENC-BAD-1", "44054006", "Diabetes"])
        # Bad Input 2: Unknown/orphan patient record
        obs_rows.append(["2020-03-01T00:00:00Z", "GHOST-PATIENT-999", "ENC-BAD-2", "4548-4", "Hemoglobin A1c/Hemoglobin.total in Blood", "7.1", "%", "numeric"])
        # Bad Input 3: Wrong/incompatible unit for HbA1c (mg/dL instead of % or mmol/mol)
        obs_rows.append(["2020-03-02T00:00:00Z", "SYN-PAT-001", "ENC-BAD-3", "4548-4", "Hemoglobin A1c/Hemoglobin.total in Blood", "120", "mg/dL", "numeric"])
        # Bad Input 4: Non-numeric / implausible HbA1c value
        obs_rows.append(["2020-03-03T00:00:00Z", "SYN-PAT-002", "ENC-BAD-4", "4548-4", "Hemoglobin A1c/Hemoglobin.total in Blood", "N/A", "%", "numeric"])
        # Bad Input 5: Duplicate observation row
        obs_rows.append(["2016-06-15T10:00:00Z", "SYN-PAT-001", "ENC-1", "4548-4", "Hemoglobin A1c/Hemoglobin.total in Blood", "6.4", "%", "numeric"])
        # Bad Input 6: Medication with STOP < START
        med_rows.append(["2020-05-10T00:00:00Z", "2020-05-01T00:00:00Z", "SYN-PAT-001", "PAY-1", "ENC-BAD-6", "860975", "24 HR Metformin hydrochloride 500 MG Extended Release Oral Tablet", "10", "5", "1", "10", "", ""])

        _write_csv(
            data_dir / "patients.csv",
            ["Id", "BIRTHDATE", "DEATHDATE", "SSN", "DRIVERS", "PASSPORT", "PREFIX", "FIRST", "LAST", "SUFFIX", "MAIDEN", "MARITAL", "RACE", "ETHNICITY", "GENDER", "BIRTHPLACE", "ADDRESS", "CITY", "STATE", "COUNTY", "ZIP", "LAT", "LON", "HEALTHCARE_EXPENSES", "HEALTHCARE_COVERAGE"],
            pat_rows,
        )
        _write_csv(data_dir / "conditions.csv", ["START", "STOP", "PATIENT", "ENCOUNTER", "CODE", "DESCRIPTION"], cond_rows)
        _write_csv(data_dir / "medications.csv", ["START", "STOP", "PATIENT", "PAYER", "ENCOUNTER", "CODE", "DESCRIPTION", "BASE_COST", "PAYER_COVERAGE", "DISPENSES", "TOTALCOST", "REASONCODE", "REASONDESCRIPTION"], med_rows)
        _write_csv(data_dir / "observations.csv", ["DATE", "PATIENT", "ENCOUNTER", "CODE", "DESCRIPTION", "VALUE", "UNITS", "TYPE"], obs_rows)

        report = run_pipeline(data_dir=data_dir, out_dir=out_dir, shift_dates=True, compute_checksums=False)
        db_path = out_dir / "clinical.db"

        # Valid cohort query (12 patients -> allowed)
        q_valid = execute_cohort_query(db_path, research_question_spec(), session_id="demo")
        # Bad Input 7: Singling-out query (impossible threshold matching < 10 patients -> suppressed)
        q_small = execute_cohort_query(
            db_path,
            {
                "diagnosis_code": "44054006",
                "lab_code": "4548-4",
                "lab_op": ">",
                "lab_value": 15.0,
            },
            session_id="demo",
        )

        return {
            "rejections": report["rejections"],
            "pii_scan": report["pii_scan"],
            "valid_cohort_query": q_valid,
            "singling_out_query": q_small,
        }


def main() -> None:
    parser = argparse.ArgumentParser(prog="clinical_platform", description="Mini Clinical Data Platform CLI")
    sub = parser.add_subparsers(dest="command", required=True)

    p_run = sub.add_parser("run", help="Ingest CSVs, normalize, pseudonymize, and answer the research question")
    p_run.add_argument("--data-dir", required=True, help="Directory containing the four CSV files")
    p_run.add_argument("--out-dir", default="output", help="Directory for clinical.db and ingestion_report.json")
    p_run.add_argument("--no-shift-dates", action="store_true", help="Disable per-patient date shifting")
    p_run.add_argument("--salt", default=None, help="Optional hex salt (>=32 hex chars) for reproducible pseudonymization")
    p_run.add_argument("--skip-pii-scan", action="store_true", help="Skip post-build PII leak scan")

    p_q = sub.add_parser("query", help="Run a privacy-preserving aggregate cohort query")
    p_q.add_argument("--db", required=True, help="Path to clinical.db")
    p_q.add_argument("--diagnosis-code", default=None)
    p_q.add_argument("--medication-generic", default=None)
    p_q.add_argument("--medication-code", default=None)
    p_q.add_argument("--min-age", type=int, default=None)
    p_q.add_argument("--lab-code", default=None)
    p_q.add_argument("--lab-op", default=">")
    p_q.add_argument("--lab-value", type=float, default=None)
    p_q.add_argument("--lab-after-first-med", action="store_true")
    p_q.add_argument("--session-id", default="cli")

    p_stats = sub.add_parser("stats", help="Show non-identifying database statistics and audit summary")
    p_stats.add_argument("--db", required=True, help="Path to clinical.db")

    p_serve = sub.add_parser("serve", help="Start the HTTP JSON query API")
    p_serve.add_argument("--db", required=True, help="Path to clinical.db")
    p_serve.add_argument("--host", default="127.0.0.1")
    p_serve.add_argument("--port", type=int, default=8080)

    sub.add_parser("demo-bad-inputs", help="Run synthetic bad-input and singling-out demonstration")

    args = parser.parse_args()

    if args.command == "run":
        report = run_pipeline(
            data_dir=args.data_dir,
            out_dir=args.out_dir,
            shift_dates=not args.no_shift_dates,
            salt_hex=args.salt,
            verify_pii=not args.skip_pii_scan,
        )
        answer = execute_cohort_query(Path(args.out_dir) / "clinical.db", research_question_spec(), session_id="pipeline-run")
        print(json.dumps({"ingestion_report": report, "research_question_answer": answer}, indent=2))
    elif args.command == "query":
        spec = {
            "diagnosis_code": args.diagnosis_code,
            "medication_generic": args.medication_generic,
            "medication_code": args.medication_code,
            "min_age_at_first_med": args.min_age,
            "lab_code": args.lab_code,
            "lab_op": args.lab_op,
            "lab_value": args.lab_value,
            "lab_after_first_med": args.lab_after_first_med,
        }
        print(json.dumps(execute_cohort_query(args.db, spec, session_id=args.session_id), indent=2))
    elif args.command == "stats":
        print(json.dumps(get_database_stats(args.db), indent=2))
    elif args.command == "serve":
        serve_api(args.db, host=args.host, port=args.port)
    elif args.command == "demo-bad-inputs":
        print(json.dumps(run_bad_inputs_demo(), indent=2))


if __name__ == "__main__":
    main()
