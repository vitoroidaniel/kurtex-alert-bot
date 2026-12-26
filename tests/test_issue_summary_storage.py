"""Verify cache import, reuse, bounded fallback and fail-closed legacy file."""
import hashlib
import json
import logging
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock
from backend.ai.issue_summaries import summarize
from backend.storage.document_state import DocumentState

class IssueSummaryTests(unittest.TestCase):
    def test_import_and_reuse(self):
        with TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            path=Path(tmp)/"issue_summaries.json"
            text="A long synthetic brake chamber issue reported"
            key=hashlib.sha1(text.lower().encode()).hexdigest()
            raw=json.dumps({key:"Brake chamber issue"})
            path.write_text(raw)
            state=DocumentState(tmp,"issue-summaries",path,dict)
            ai=Mock(return_value="Coolant leak")
            logger=logging.getLogger(__name__)
            self.assertEqual(summarize(text,state=state,ai_call=ai,logger=logger),("Brake chamber issue",True))
            ai.assert_not_called()
            another="Another long synthetic coolant leak from engine"
            self.assertEqual(summarize(another,state=state,ai_call=ai,logger=logger),("Coolant leak",True))
            ai.assert_called_once()
            self.assertEqual(summarize(another,state=state,ai_call=ai,logger=logger),("Coolant leak",True))
            ai.assert_called_once()
            self.assertEqual(path.read_text(),raw)
            self.assertEqual(len(state.read()),2)

    def test_invalid_legacy_preserved(self):
        with TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            path=Path(tmp)/"issue_summaries.json";path.write_text("invalid")
            state=DocumentState(tmp,"issue-summaries",path,dict)
            ai=Mock(side_effect=RuntimeError("offline"))
            text,generated=summarize("A long synthetic issue with six words",state=state,ai_call=ai,logger=logging.getLogger(__name__))
            self.assertFalse(generated)
            self.assertTrue(text)
            self.assertEqual(path.read_text(),"invalid")

if __name__=="__main__":
    unittest.main()
