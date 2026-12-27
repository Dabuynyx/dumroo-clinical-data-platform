import csv
import tempfile
import unittest
from pathlib import Path

from clinical_platform.ingest import run_pipeline
from clinical_platform.query import execute_cohort_query, research_question_spec


def _write_csv(path: Path, header: list[str], rows: list[list[str]]) -> None:
    with path.open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(header)
        w.writerows(rows)


class TestEndToEnd(unittest.TestCase):
    def test_research_question_edge_cases_and_differencing_alert(self):
        with tempfile.TemporaryDirectory() as tmp:
            raw = Path(tmp) / "raw"
            raw.mkdir()
            pat_rows, cond_rows, med_rows, obs_rows = [], [], [], []

            # 12 qualifying patients (age >= 18, T2D 44054006, metformin, HbA1c > 5.7% on a strictly LATER day)
            for i in range(1, 13):
                pid = f"P-{i}"
                pat_rows.append([pid, "1980-06-01", "", f"999-01-{i:04d}", "", "", "", f"Name{i}", f"Fam{i}", "", "", "S", "white", "nonhispanic", "M", "City", "Addr", "Boston", "MA", "Suffolk", "02101", "42", "-71", "1", "1"])
                cond_rows.append(["2021-01-01", "", pid, "E1", "44054006", "Diabetes"])  # Any date allowed
                med_rows.append(["2019-06-01T08:00:00Z", "", pid, "PAY", "E1", "860975", "24 HR Metformin hydrochloride 500 MG Extended Release Oral Tablet", "1", "0", "1", "1", "", ""])
                obs_rows.append(["2019-06-02T08:00:00Z", pid, "E2", "4548-4", "HbA1c", "5.8", "%", "numeric"])

            # Non-qualifying 1: Under 18 on first metformin date
            pat_rows.append(["P-YOUNG", "2002-06-02", "", "999-02-0001", "", "", "", "Young", "One", "", "", "S", "white", "nonhispanic", "M", "City", "Addr", "Boston", "MA", "Suffolk", "02101", "42", "-71", "1", "1"])
            cond_rows.append(["2018-01-01", "", "P-YOUNG", "EY", "44054006", "Diabetes"])
            med_rows.append(["2020-06-01T12:00:00Z", "", "P-YOUNG", "PAY", "EY", "860975", "24 HR Metformin hydrochloride 500 MG Extended Release Oral Tablet", "1", "0", "1", "1", "", ""])
            obs_rows.append(["2020-06-05T12:00:00Z", "P-YOUNG", "EY2", "4548-4", "HbA1c", "7.0", "%", "numeric"])

            # Non-qualifying 2: HbA1c on SAME calendar day as first metformin (not strictly later)
            pat_rows.append(["P-SAMEDAY", "1980-01-01", "", "999-02-0002", "", "", "", "Same", "Day", "", "", "S", "white", "nonhispanic", "M", "City", "Addr", "Boston", "MA", "Suffolk", "02101", "42", "-71", "1", "1"])
            cond_rows.append(["2018-01-01", "", "P-SAMEDAY", "ES", "44054006", "Diabetes"])
            med_rows.append(["2020-06-01T08:00:00Z", "", "P-SAMEDAY", "PAY", "ES", "860975", "24 HR Metformin hydrochloride 500 MG Extended Release Oral Tablet", "1", "0", "1", "1", "", ""])
            obs_rows.append(["2020-06-01T23:00:00Z", "P-SAMEDAY", "ES2", "4548-4", "HbA1c", "8.0", "%", "numeric"])

            # Non-qualifying 3: HbA1c exactly 5.7% (must be > 5.7%)
            pat_rows.append(["P-BORDER", "1980-01-01", "", "999-02-0003", "", "", "", "Border", "Line", "", "", "S", "white", "nonhispanic", "M", "City", "Addr", "Boston", "MA", "Suffolk", "02101", "42", "-71", "1", "1"])
            cond_rows.append(["2018-01-01", "", "P-BORDER", "EB", "44054006", "Diabetes"])
            med_rows.append(["2020-06-01T08:00:00Z", "", "P-BORDER", "PAY", "EB", "860975", "24 HR Metformin hydrochloride 500 MG Extended Release Oral Tablet", "1", "0", "1", "1", "", ""])
            obs_rows.append(["2020-06-05T08:00:00Z", "P-BORDER", "EB2", "4548-4", "HbA1c", "5.7", "%", "numeric"])

            # Non-qualifying 4: Prediabetes (15777000) instead of Type 2 Diabetes (44054006)
            pat_rows.append(["P-PRE", "1980-01-01", "", "999-02-0004", "", "", "", "Pre", "Diab", "", "", "S", "white", "nonhispanic", "M", "City", "Addr", "Boston", "MA", "Suffolk", "02101", "42", "-71", "1", "1"])
            cond_rows.append(["2018-01-01", "", "P-PRE", "EP", "15777000", "Prediabetes"])
            med_rows.append(["2020-06-01T08:00:00Z", "", "P-PRE", "PAY", "EP", "860975", "24 HR Metformin hydrochloride 500 MG Extended Release Oral Tablet", "1", "0", "1", "1", "", ""])
            obs_rows.append(["2020-06-05T08:00:00Z", "P-PRE", "EP2", "4548-4", "HbA1c", "6.5", "%", "numeric"])

            _write_csv(raw / "patients.csv", ["Id", "BIRTHDATE", "DEATHDATE", "SSN", "DRIVERS", "PASSPORT", "PREFIX", "FIRST", "LAST", "SUFFIX", "MAIDEN", "MARITAL", "RACE", "ETHNICITY", "GENDER", "BIRTHPLACE", "ADDRESS", "CITY", "STATE", "COUNTY", "ZIP", "LAT", "LON", "HEALTHCARE_EXPENSES", "HEALTHCARE_COVERAGE"], pat_rows)
            _write_csv(raw / "conditions.csv", ["START", "STOP", "PATIENT", "ENCOUNTER", "CODE", "DESCRIPTION"], cond_rows)
            _write_csv(raw / "medications.csv", ["START", "STOP", "PATIENT", "PAYER", "ENCOUNTER", "CODE", "DESCRIPTION", "BASE_COST", "PAYER_COVERAGE", "DISPENSES", "TOTALCOST", "REASONCODE", "REASONDESCRIPTION"], med_rows)
            _write_csv(raw / "observations.csv", ["DATE", "PATIENT", "ENCOUNTER", "CODE", "DESCRIPTION", "VALUE", "UNITS", "TYPE"], obs_rows)

            out_noshift = Path(tmp) / "out_noshift"
            out_shift = Path(tmp) / "out_shift"
            r1 = run_pipeline(raw, out_noshift, shift_dates=False, compute_checksums=False)
            r2 = run_pipeline(raw, out_shift, shift_dates=True, compute_checksums=False)
            self.assertEqual(r1["pii_scan"]["status"], "PASS")
            self.assertEqual(r2["pii_scan"]["status"], "PASS")

            a1 = execute_cohort_query(out_noshift / "clinical.db", research_question_spec(), session_id="t")
            a2 = execute_cohort_query(out_shift / "clinical.db", research_question_spec(), session_id="t")
            self.assertEqual(a1["count"], 12)
            self.assertEqual(a2["count"], 12)

            # Follow-up query including >= 5.7 adds P-BORDER (diff = 1 < 10) -> differencing_alert should fire
            a_diff = execute_cohort_query(
                out_shift / "clinical.db",
                {
                    **research_question_spec(),
                    "lab_op": ">=",
                },
                session_id="t",
            )
            self.assertEqual(a_diff["count"], 13)
            self.assertTrue(a_diff["differencing_alert"])


if __name__ == "__main__":
    unittest.main()
