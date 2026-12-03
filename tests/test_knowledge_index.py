import tempfile
import unittest
from pathlib import Path
from backend.ai.knowledge_index import KnowledgeIndex, chunks, fingerprint, possible_conflicts

class KnowledgeIndexTests(unittest.TestCase):
    def test_chunk_overlap(self):
        value="abc def "*500
        result=list(chunks(value))
        self.assertGreater(len(result),1)
        self.assertEqual(result[0][0],0)
        self.assertLess(result[1][0],1400)
    def test_fallback_and_edit_delete(self):
        with tempfile.TemporaryDirectory() as tmp:
            idx=KnowledgeIndex(Path(tmp)/"index.sqlite",embed=lambda texts:None)
            items=[{"id":"a","title":"Brake chamber","content":"Air brake chamber leaking","source":"manual"}]
            self.assertEqual(idx.search("brake chamber",items)[0]["id"],"a")
            self.assertEqual(idx.stats()["usage"][0]["retrievals"],1)
            items[0].update(title="Fuel filter",content="Diesel fuel filter clogged")
            self.assertEqual(idx.search("brake chamber",items),[])
            self.assertEqual(idx.search("fuel filter",items)[0]["id"],"a")
            self.assertEqual(idx.search("fuel",[]),[])
            self.assertEqual(idx.stats()["chunks"],0)
    def test_fingerprint(self):
        self.assertEqual(fingerprint("A  B"),fingerprint("a b"))
    def test_conflict_review(self):
        items=[{"id":"a","title":"brake chamber pressure","content":"Never adjust"},{"id":"b","title":"brake chamber pressure","content":"Adjust"}]
        self.assertEqual(possible_conflicts(items)[0]["kind"],"possible_conflict")
    def test_semantic_without_keyword_overlap(self):
        with tempfile.TemporaryDirectory() as tmp:
            idx=KnowledgeIndex(Path(tmp)/"index.sqlite",embed=lambda texts:[[1.0,0.0] for _ in texts])
            items=[{"id":"a","title":"Cooling","content":"Refrigeration compressor"}]
            self.assertEqual(idx.search("temperature control",items)[0]["id"],"a")
