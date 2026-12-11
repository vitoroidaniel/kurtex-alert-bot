"""Storage-level protection across independent chat store instances."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from backend.ai.ai_chat_store import ChatStore, ChatConflict

class ChatStorageTests(unittest.TestCase):
    def test_stale_concurrent_writers(self):
        with TemporaryDirectory() as root:
            store=ChatStore(root)
            store.save("agent",[{"id":"original","messages":[]}])
            _, rev=store.read_versioned("agent")
            def update(i):
                try:
                    ChatStore(root).save("agent",[{"id":"original","messages":[{"content":str(i)}]}],expected_revision=rev)
                    return True
                except ChatConflict:
                    return False
            with ThreadPoolExecutor(max_workers=4) as pool:
                results=list(pool.map(update,range(12)))
            self.assertEqual(sum(results),1)
            self.assertEqual(len(store.read("agent")[0]["messages"]),1)
            self.assertEqual(store.read("other"),[])

    def test_atomic_media_and_missing_snapshot(self):
        with TemporaryDirectory() as root:
            store=ChatStore(root)
            content=b"synthetic-media"*10000
            with ThreadPoolExecutor(max_workers=4) as pool:
                digests=list(pool.map(lambda _:store.put_blob(content),range(12)))
            self.assertEqual(len(set(digests)),1)
            self.assertEqual(store.blob_path(digests[0]).read_bytes(),content)
            self.assertEqual(len(list((Path(root)/"ai_media").iterdir())),1)
            _, rev=store.read_versioned("new")
            store.save("new",[{"id":"first"}],expected_revision=rev)
            with self.assertRaises(ChatConflict):
                store.save("new",[{"id":"second"}],expected_revision=rev)

if __name__=="__main__":
    unittest.main()
