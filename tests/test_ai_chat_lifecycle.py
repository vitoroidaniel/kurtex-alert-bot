"""Exercise extracted chat routes without production services."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from flask import Flask, session
from backend.ai.ai_chat_store import ChatStore
from api.routes import ai_chats

class ChatLifecycleTests(unittest.TestCase):
    def test_owner_isolation_and_lifecycle(self):
        with TemporaryDirectory() as root:
            app=Flask(__name__)
            app.secret_key="synthetic-only"
            app.testing=True
            store=ChatStore(Path(root))
            owner=lambda:str(session["user"]["id"])
            ai_chats.register(app,app.logger,lambda fn:fn,
                              lambda:store.read(owner()),lambda c:store.save(owner(),c),
                              lambda t:t[:30],lambda:"2026-12-10T12:00:00Z",
                              lambda s:s,lambda:[{"id":"qa","title":"QA"}],
                              lambda f:("note.txt",{"kind":"document","mime":"text/plain","content":"qa"}),
                              lambda:store,lambda:False,lambda:"synthetic",lambda:False,lambda raw:{})
            c=app.test_client()
            self.assertEqual(c.get("/api/ai/chats").status_code,401)
            with c.session_transaction() as sess:sess["user"]={"id":1}
            chat=c.post("/api/ai/chats",json={"title":"Original"})
            self.assertEqual(chat.status_code,201)
            path="/api/ai/chats/"+chat.json["id"]
            self.assertEqual(c.patch(path,json={"title":"Renamed"}).json["title"],"Renamed")
            self.assertEqual(c.patch(path+"/context",json={"knowledge_ids":["qa","invalid","qa"]}).json["knowledge_ids"],["qa"])
            with c.session_transaction() as sess:sess["user"]={"id":2}
            self.assertEqual(c.get(path).status_code,404)
            self.assertEqual(c.delete(path).status_code,404)
            self.assertEqual(c.get("/api/ai/chats").json["items"],[])
            with c.session_transaction() as sess:sess["user"]={"id":1}
            self.assertEqual(c.get(path).status_code,200)
            self.assertEqual(c.delete(path).status_code,200)
            self.assertEqual(c.get("/api/ai/chats").json["items"],[])

if __name__=="__main__":
    unittest.main()
