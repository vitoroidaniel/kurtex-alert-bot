import json
import unittest
from backend.storage.v2_projection import case_projection

class V2ProjectionTests(unittest.TestCase):
    def test_history_and_money_are_preserved_without_mutating_source(self):
        case = {"id":"case-1","status":"reported","amount":"$1,234.56","unit_number":"T-100",
                "reported_at":"2026-12-01T05:59:00Z","issue_text":"Air leak",
                "workspace_notes":[{"id":"n","text":"Parts ordered"},{"text":"legacy"}],
                "workspace_attachments":[{"id":"a","category":"proof"}],
                "media":[{"file_id":"telegram-file"}],
                "workspace_history":[{"action":"edit"}]}
        before = json.dumps(case)
        summary,notes,files,history = case_projection("case-1",case)
        self.assertEqual(summary[9],"2026-11-30")
        self.assertEqual(summary[12],123456)
        self.assertEqual(summary[16:18],(2,2))
        self.assertEqual([row[2] for row in notes],[0,1])
        self.assertEqual([row[1] for row in files],["workspace_attachments","media"])
        self.assertEqual(json.loads(history[0][6]),{"action":"edit"})
        self.assertEqual(history[0][7],"edit")
        self.assertEqual(notes[0][9],"Parts ordered")
        self.assertEqual(files[1][11],"telegram-file")
        self.assertEqual(json.dumps(case),before)

    def test_test_cases_and_invalid_amounts(self):
        summary,*_ = case_projection("stg-load-v1-1",{"id":"stg-load-v1-1","amount":"CAD 100","issue_text":"Air leak"})
        self.assertIsNone(summary[12])
        self.assertTrue(summary[13])
        with self.assertRaises(ValueError):
            case_projection("wrong",{"id":"different"})
