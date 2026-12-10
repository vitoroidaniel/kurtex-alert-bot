import unittest

from backend.core.maintenance_report import apply_report


class MaintenanceReportTests(unittest.TestCase):
    def test_delivered_receipt_remains_idempotent_after_a_newer_report(self):
        case = {"id": "fixture", "status": "assigned", "media": []}
        first = {"vehicle_type": "truck", "unit_number": "A", "issue": "First repair"}
        second = {"vehicle_type": "truck", "unit_number": "A", "issue": "Second repair"}
        self.assertTrue(apply_report(case, first, "First", [], "earlier", delivery_receipt="-100:12"))
        self.assertTrue(apply_report(case, second, "Second", [], "later", delivery_receipt="-100:13"))
        case["media"].append(["photo", "original"])
        self.assertFalse(apply_report(case, first, "First", [], "retry", delivery_receipt="-100:12"))
        self.assertEqual(case["reported_at"], "later")
        self.assertEqual(case["report_data"], second)
        self.assertEqual(case["media"], [["photo", "original"]])

    def test_new_report_preserves_concurrently_closed_status(self):
        case = {"status": "done", "closed_at": "already-closed"}
        self.assertTrue(apply_report(case, {}, "Report", [], "after", delivery_receipt="-100:14"))
        self.assertEqual(case["status"], "done")
        self.assertEqual(case["closed_at"], "already-closed")

    def test_invalid_delivery_receipt_leaves_record_unchanged(self):
        case = {"status": "assigned"}
        with self.assertRaises(ValueError):
            apply_report(case, {}, "Report", [], "later", delivery_receipt="invalid-0")
        self.assertEqual(case, {"status": "assigned"})
