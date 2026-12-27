import unittest

from clinical_platform.privacy import PrivacyContext, generate_salt, redact_preview


class TestPrivacy(unittest.TestCase):
    def test_pseudonymization_stability_and_salt_isolation(self):
        salt1 = generate_salt()
        salt2 = generate_salt()
        ctx1 = PrivacyContext(salt1, shift_dates=True)
        ctx1_dup = PrivacyContext(salt1, shift_dates=True)
        ctx2 = PrivacyContext(salt2, shift_dates=True)

        p1 = ctx1.pseudonymize("PAT", "raw-uuid-123")
        self.assertEqual(p1, ctx1_dup.pseudonymize("PAT", "raw-uuid-123"))
        self.assertNotEqual(p1, ctx2.pseudonymize("PAT", "raw-uuid-123"))
        self.assertNotIn("raw-uuid-123", p1)
        self.assertTrue(p1.startswith("PAT-"))

    def test_date_shifting_preserves_order(self):
        ctx = PrivacyContext(generate_salt(), shift_dates=True)
        shift = ctx.patient_shift_days("patient-abc")
        self.assertTrue(-180 <= shift <= 180)
        d1 = ctx.shift_date("2020-01-10", shift)
        d2 = ctx.shift_date("2020-01-11", shift)
        self.assertLess(d1, d2)

        ctx_no = PrivacyContext(generate_salt(), shift_dates=False)
        self.assertEqual(ctx_no.patient_shift_days("patient-abc"), 0)
        self.assertEqual(ctx_no.shift_date("2020-01-10", 0), "2020-01-10")

    def test_redact_preview_strips_pii(self):
        preview = redact_preview(
            {
                "Id": "abc-123",
                "SSN": "999-11-2222",
                "FIRST": "Alice",
                "LAST": "Smith",
                "ADDRESS": "123 Secret St",
                "CODE": "4548-4",
                "UNITS": "mg/dL",
            }
        )
        for secret in ("abc-123", "999-11-2222", "Alice", "Smith", "123 Secret St"):
            self.assertNotIn(secret, preview)
        self.assertIn("4548-4", preview)
        self.assertIn("mg/dL", preview)


if __name__ == "__main__":
    unittest.main()
