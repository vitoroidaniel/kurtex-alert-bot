"""Synthetic AI snapshots and content-addressed media verification."""
import json
import tempfile
import uuid
from pathlib import Path

from psycopg import sql
from backend.ai.ai_chat_store import ChatStore
from backend.ai.ai_learning import LearningStore
from backend.ai.fleet_knowledge import FleetKnowledgeStore
from backend.ai.knowledge_index import KnowledgeIndex
from backend.infrastructure.ai_domain_migration import migrate, SOURCES
from backend.infrastructure.case_domain_rehearsal import fixture
from backend.infrastructure.postgres import Postgres
from backend.infrastructure.validation_probe import settings
from backend.storage.migration_inventory import checksum
from backup_start import snapshot


def verify_chat_http(pg,schema,original_media):
    import io
    import hashlib
    from flask import Flask,g,jsonify,request,session
    from api.native_chat import register
    from backend.infrastructure.postgres_chat_store import PostgresChatStore
    from backend.ai.ai_chat_store import ChatConflict
    class MemoryMedia:
        def __init__(self):self.blobs=dict(original_media)
        def put_blob(self,raw):
            digest=hashlib.sha256(raw).hexdigest()
            self.blobs[digest]=raw
            return digest
        def read_blob(self,digest):return self.blobs[digest]
    media=MemoryMedia()
    store=PostgresChatStore(pg,schema,media)
    app=Flask(__name__)
    app.config.update(TESTING=True,SECRET_KEY="synthetic-test-only-key")
    @app.before_request
    def authenticate():
        uid=request.headers.get("X-Fixture-UID")
        if uid not in ("101","102"):return jsonify(error="Unauthorized"),401
        g.native_actor={"id":uid,"role":"agent"}
        session["user"]={"id":uid}
    register(app,store,lambda:[{"id":"manual","title":"QA"}])
    def req(method,url,status=200,uid="101",**kwargs):
        response=app.test_client().open(url,method=method,headers={"X-Fixture-UID":uid},**kwargs)
        assert response.status_code==status,(method,url,response.status_code,response.get_json())
        return response
    base="/api/ai/chats"
    assert req("GET",base).get_json()["items"][0]["id"]=="qa"
    assert req("GET",base+"/qa/files/v").data==b"synthetic AI video"
    ident=req("POST",base,status=201,json={"title":"QA conversation"}).get_json()["id"]
    item=base+"/"+ident
    req("GET",item,uid="102",status=404)
    req("PATCH",item,json={"title":"Renamed"})
    assert req("GET",item).get_json()["title"]=="Renamed"
    req("PATCH",item+"/context",json={"knowledge_ids":["manual","missing","manual"]})
    assert req("GET",item).get_json()["knowledge_ids"]==["manual"]
    raw=b"Original maintenance notes"
    fid=req("POST",item+"/files",status=201,data={"file":(io.BytesIO(raw),"notes.txt")}).get_json()["id"]
    assert req("GET",item+"/files/"+fid).data==raw
    stored=next(c for c in store.read("101") if c["id"]==ident)["attachments"][0]
    assert stored["blob"]==hashlib.sha256(raw).hexdigest() and "raw_b64" not in stored
    req("GET",item+"/files/"+fid,uid="102",status=404)
    req("DELETE",item+"/files/"+fid)
    req("GET",item+"/files/"+fid,status=404)
    assert media.read_blob(stored["blob"])==raw
    req("PATCH",base+"/qa/files/v/transcript",json={"transcript":"Corrected explanation"})
    assert req("GET",base+"/qa/files/v/transcript").get_json()["transcript"]=="Corrected explanation"
    chats,revision=store.read_versioned("101")
    store.save("101",chats+[{"id":"newer","messages":[]}],expected_revision=revision)
    try:
        store.save("101",chats,expected_revision=revision)
    except ChatConflict:pass
    else:raise AssertionError("Stale chat write accepted")
    assert any(c["id"]=="newer" for c in store.read("101"))
    req("DELETE",item)
    assert req("GET",base+"/qa").get_json()["messages"][0]["content"]=="Synthetic transcript café"


def run():
    url,_,private=settings()
    with tempfile.TemporaryDirectory() as tmp:
        root=Path(tmp)
        target,manifest=fixture(root)
        source=root/"source"
        chat=ChatStore(source)
        digest=chat.put_blob(b"synthetic AI video")
        audio=chat.put_blob(b"synthetic audio")
        chat.save("101",[{"id":"qa","messages":[{"content":"Synthetic transcript café"}],
                         "attachments":[{"id":"v","kind":"video","blob":digest,"audio_blob":audio}]}])
        learning=LearningStore(source/"ai_learning.sqlite3")
        lesson=learning.capture("qa-key","chat","QA title","Synthetic evidence")
        with learning.connect() as c:
            c.execute("UPDATE lessons SET status='approved',content='Synthetic reviewed lesson' WHERE id=?",(lesson,))
        fleet=FleetKnowledgeStore(source/"fleet_knowledge.sqlite3")
        with fleet.connect() as c:
            c.execute("INSERT INTO fleet_cases VALUES('qa','fp','done','brake','{}','complete','2026-12-10')")
            c.execute("INSERT INTO deleted_case_ids VALUES('deleted-qa')")
        index=KnowledgeIndex(source/"ai_knowledge_index.sqlite3",embed=lambda texts:None)
        index.sync([{"id":"manual","title":"QA","content":"Synthetic maintenance content"}])
        with index.connect() as c:
            c.execute("INSERT INTO usage VALUES('manual',3,1.5)")
        for name in SOURCES:
            snapshot(source/name,target/name)
        manifest.write_text(json.dumps({"files":[{"name":p.name,"size":p.stat().st_size,"sha256":checksum(p)} for p in target.glob("*.sqlite3")]}))
        schema="kurtex_ai_"+uuid.uuid4().hex
        bad="kurtex_ai_"+uuid.uuid4().hex
        with Postgres(url,private_only=private) as pg:
            result=migrate(pg,target,manifest,source/"ai_media",schema)
            try:
                assert result["referenced_media_verified"]==2
                assert result["tables"]["lessons"]["count"]==1
                assert result["tables"]["deleted_case_ids"]["count"]==1
                assert result["tables"]["chunks"]["count"]>0
                with pg.transaction(read_only=True) as c:
                    row=c.execute(sql.SQL("SELECT chats FROM {} WHERE id='101'").format(sql.Identifier(schema,"chat_users"))).fetchone()
                    assert json.loads(row["chats"])[0]["messages"][0]["content"]=="Synthetic transcript café"
                verify_chat_http(pg,schema,{digest:b"synthetic AI video",audio:b"synthetic audio"})
                # A corrupted/missing blob aborts the target creation as a whole.
                (source/"ai_media"/audio).write_bytes(b"corrupted fixture")
                try:
                    migrate(pg,target,manifest,source/"ai_media",bad)
                    raise AssertionError("Bad media accepted")
                except ValueError:
                    pass
                with pg.transaction(read_only=True) as c:
                    assert c.execute("SELECT 1 FROM pg_namespace WHERE nspname=%s",(bad,)).fetchone() is None
                return {"tables_verified":len(result["tables"]),"referenced_media_verified":2,
                        "reviewed_lesson_preserved":True,"deleted_case_tombstones_preserved":True,
                        "bad_media_aborted":True,"exact_rows_verified":True,"media_destination_verified":False,
                        "native_chat_http":True,"chat_revision_conflict":True,"chat_media_ownership":True}
            finally:
                with pg.transaction() as c:
                    c.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))


if __name__=="__main__":
    print("[AI DOMAIN REHEARSAL] "+json.dumps(run(),sort_keys=True))
