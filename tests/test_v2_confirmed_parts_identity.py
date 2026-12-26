"""Regression coverage for agent-confirmed Parts Manual identities."""
import unittest
from backend.ai import parts_ai_lookup as lookup


class ConfirmedPartsIdentityTests(unittest.TestCase):
    def test_agent_confirmed_identities_override_wrong_component(self):
        cases = {
            "S-25395": ("Leveling Valve", "air"),
            "171.H105": ("Leveling Valve", "air"),
            "SA40010211": ("Slack Adjuster", "brakes"),
            "SAK043197": ("Slack Adjuster", "brakes"),
            "YC260305M": ("Double Spring", "other"),
            "RP8005-H12-M12": ("Brake Chamber Fitting with Spring", "brakes"),
        }
        for code, identity in cases.items():
            with self.subTest(code=code):
                self.assertEqual(lookup.confirmed_identity(code, "Oil Filter"), identity)
        self.assertIsNone(lookup.confirmed_identity("SAK0431979"))

    def test_exact_product_evidence(self):
        exact={"title":"S-25395 Leveling Valve"}
        rows=[exact,{"title":"S-253959 Leveling Valve"},{"title":"S-25395 Brake Chamber"},
              {"title":"S-25395 Leveling Valve","url":"https://example.org/search?q=S-25395"}]
        self.assertEqual(lookup.exact_identity_evidence("S-25395",rows,"Leveling Valve"),[exact])

    def test_exact_code_does_not_override_conflicting_photo_family(self):
        photo = {
            "image_url": "https://cdn.example.com/S-25395.jpg",
            "source_url": "https://www.finditparts.com/products/S-25395",
            "title": "S-25395 Oil Filter",
        }
        self.assertFalse(lookup.photo_matches_product(photo, "S-25395", "Oil Filter"))
        photo["title"] = "S-25395 Leveling Valve"
        self.assertTrue(lookup.photo_matches_product(photo, "S-25395"))

    def test_fitting_is_not_complete_brake_chamber(self):
        photo = {
            "image_url": "https://cdn.example.com/RP8005-H12-M12.jpg",
            "source_url": "https://www.finditparts.com/products/RP8005-H12-M12",
            "title": "RP8005-H12-M12 Brake Chamber",
        }
        self.assertFalse(lookup.photo_matches_product(photo, "RP8005-H12-M12"))
