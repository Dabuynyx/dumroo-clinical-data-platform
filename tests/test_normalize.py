import unittest

from clinical_platform.normalize import (
    calendar_age_years,
    normalize_date,
    normalize_generic_drug,
    normalize_observation,
)


class TestNormalize(unittest.TestCase):
    def test_normalize_date_formats(self):
        self.assertEqual(normalize_date("2020-05-14"), ("2020-05-14", None))
        self.assertEqual(normalize_date("2020-05-14T23:59:59Z"), ("2020-05-14", None))
        self.assertEqual(normalize_date("2020-05-14T08:15:00+05:30"), ("2020-05-14", None))
        self.assertEqual(normalize_date(""), (None, None))
        self.assertEqual(normalize_date("   "), (None, None))

    def test_normalize_date_rejects_bad_dates(self):
        self.assertEqual(normalize_date("2020-02-30"), (None, "impossible_calendar_date"))
        self.assertEqual(normalize_date("2019-02-29"), (None, "impossible_calendar_date"))
        self.assertEqual(normalize_date("14/05/2020"), (None, "invalid_date_format"))
        self.assertEqual(normalize_date("1850-01-01"), (None, "date_out_of_range"))
        self.assertEqual(normalize_date("2099-01-01"), (None, "date_out_of_range"))

    def test_calendar_age_years_exact(self):
        self.assertEqual(calendar_age_years("2000-05-15", "2018-05-14"), 17)
        self.assertEqual(calendar_age_years("2000-05-15", "2018-05-15"), 18)
        self.assertEqual(calendar_age_years("2000-05-15", "2018-05-16"), 18)

    def test_normalize_generic_drug(self):
        self.assertEqual(
            normalize_generic_drug("24 HR Metformin hydrochloride 500 MG Extended Release Oral Tablet"),
            "metformin",
        )
        self.assertEqual(normalize_generic_drug("Carbamazepine[Tegretol]"), "carbamazepine")
        self.assertEqual(
            normalize_generic_drug("Acetaminophen 325 MG / Oxycodone Hydrochloride 5 MG Oral Tablet"),
            "acetaminophen / oxycodone",
        )
        self.assertEqual(normalize_generic_drug("Warfarin Sodium 5 MG Oral Tablet"), "warfarin")
        self.assertEqual(normalize_generic_drug("lisinopril 10 MG Oral Tablet"), "lisinopril")

    def test_normalize_observation_units(self):
        # Canonical HbA1c %
        num, txt, unit, err = normalize_observation("4548-4", "6.2", "%", "numeric")
        self.assertIsNone(err)
        self.assertAlmostEqual(num, 6.2)
        self.assertIsNone(txt)
        self.assertEqual(unit, "%")

        # Converted HbA1c mmol/mol -> % (IFCC 48 mmol/mol ~= 6.54%)
        num, _, unit, err = normalize_observation("4548-4", "48", "mmol/mol", "numeric")
        self.assertIsNone(err)
        self.assertEqual(unit, "%")
        self.assertAlmostEqual(num, 6.542, places=2)

        # Multi-unit LOINC conversions from real dataset
        num, _, unit, err = normalize_observation("10834-0", "3.2", "g/dL", "numeric")
        self.assertEqual((num, unit, err), (32.0, "g/L", None))

        num, _, unit, err = normalize_observation("6768-6", "80", "[iU]/L", "numeric")
        self.assertEqual((num, unit, err), (80.0, "U/L", None))

        num, _, unit, err = normalize_observation("33914-3", "72.5", "mL/min", "numeric")
        self.assertEqual((num, unit, err), (72.5, "mL/min/{1.73_m2}", None))

        # Wrong unit rejected
        self.assertEqual(normalize_observation("4548-4", "120", "mg/dL", "numeric")[3], "incompatible_unit")
        # Non-numeric / implausible rejected
        self.assertEqual(normalize_observation("4548-4", "abc", "%", "numeric")[3], "non_numeric_value")
        self.assertEqual(normalize_observation("4548-4", "NaN", "%", "numeric")[3], "non_finite_value")
        self.assertEqual(normalize_observation("4548-4", "99", "%", "numeric")[3], "implausible_lab_value")


if __name__ == "__main__":
    unittest.main()
