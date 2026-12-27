import unittest

from clinical_platform.__main__ import run_bad_inputs_demo


class TestBadInputs(unittest.TestCase):
    def test_adversarial_inputs_and_suppression(self):
        result = run_bad_inputs_demo()
        reasons = {(r["source_file"], r["reason"]): r["count"] for r in result["rejections"]}

        self.assertEqual(reasons[("conditions.csv", "impossible_calendar_date")], 1)
        self.assertEqual(reasons[("observations.csv", "unknown_patient")], 1)
        self.assertEqual(reasons[("observations.csv", "incompatible_unit")], 1)
        self.assertEqual(reasons[("observations.csv", "non_numeric_value")], 1)
        self.assertEqual(reasons[("observations.csv", "duplicate_row")], 1)
        self.assertEqual(reasons[("medications.csv", "stop_before_start")], 1)

        self.assertEqual(result["pii_scan"]["status"], "PASS")
        self.assertEqual(result["pii_scan"]["leaks_found"], 0)

        self.assertEqual(result["valid_cohort_query"]["count"], 12)
        self.assertFalse(result["valid_cohort_query"]["suppressed"])

        self.assertIsNone(result["singling_out_query"]["count"])
        self.assertTrue(result["singling_out_query"]["suppressed"])


if __name__ == "__main__":
    unittest.main()
