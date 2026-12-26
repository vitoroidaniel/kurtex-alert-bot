"""Synthetic AI snapshots and content-addressed media verification."""
import json
import os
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


def verify_knowledge_http(pg,schema):
    from concurrent.futures import ThreadPoolExecutor
    from types import SimpleNamespace
    from flask import Flask,g,jsonify,request,session
    from api.routes import native_knowledge,native_ai
    from api.native_chat import register as register_chats
    import io
    from backend.infrastructure.postgres_documents import PostgresDocuments
    from backend.infrastructure.native_document_state import NativeDocumentState,SettingsDocument
    from backend.infrastructure.postgres_knowledge_index import PostgresKnowledgeIndex
    from backend.infrastructure.postgres_learning import PostgresLearningStore
    from backend.infrastructure.postgres_fleet_knowledge import PostgresFleetKnowledgeStore
    from backend.infrastructure.postgres_chat_store import PostgresChatStore
    from unittest.mock import patch
    core="kurtex_core_"+schema.removeprefix("kurtex_ai_")
    with pg.transaction() as conn:
        conn.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(core)))
        conn.execute(sql.SQL("CREATE TABLE {} (key text PRIMARY KEY,version bigint,data_json text)").format(sql.Identifier(core,"kv_state")))
    try:
        docs=PostgresDocuments(pg,core)
        docs.create("document:ai-maintenance-knowledge",[{"id":"manual","title":"QA","content":"Synthetic maintenance content"}])
        idx=PostgresKnowledgeIndex(pg,schema,embed=lambda texts:[[1.0]+[0.0]*1023 for _ in texts])
        services=SimpleNamespace(document=lambda key,kind:NativeDocumentState(docs,key,kind),
            ai_settings=lambda:SettingsDocument(docs,"ai-settings",dict),
            knowledge_index=idx,learning=PostgresLearningStore(pg,schema),
            fleet_knowledge=PostgresFleetKnowledgeStore(pg,schema),
            chats=PostgresChatStore(pg,schema,SimpleNamespace()),roster=SimpleNamespace(get_all_user_dicts=lambda:[]),
            cases=SimpleNamespace(report_candidates=lambda:[{"id":"source-case","issue_text":"Brake inspection","status":"done"}]))
        app=Flask(__name__)
        app.config.update(TESTING=True,SECRET_KEY="synthetic-test-only-key")
        @app.before_request
        def auth():
            uid=request.headers.get("X-Fixture-UID")
            if uid not in ("101","102"):return jsonify(error="Unauthorized"),401
            g.native_actor={"id":uid,"role":"developer" if uid=="102" else "agent"}
            session["user"]={"id":uid}
            g.native_pages={"cases","ai_assistant"}
        class Provider:
            model="synthetic"
            calls=[]
            image_calls=[]
            fail=False
            def configured(self):return True
            def _cf_ai(self,messages,*_,**kwargs):
                self.calls.append(messages)
                self.image_calls.append(kwargs.get("images",[]))
                if self.fail:raise RuntimeError("Synthetic failure")
                return "Inspect brake wear using the reviewed lesson [L1]."
            def _cf_ai_stream(self,messages,*args,**kwargs):
                yield self._cf_ai(messages,*args,**kwargs)
        provider=Provider()
        native_knowledge.register(app,services,provider._cf_ai)
        research=[]
        def search(query,limit):
            research.append(query)
            return {"status":"available","results":[{"citation":1,"title":"Fixture source","snippet":"Inspect brake wear","url":"https://example.test/brakes","source_type":"unverified","evidence_level":"snippet"}]}
        register_chats(app,services.chats,lambda:services.document("ai-maintenance-knowledge",list).read())
        native_ai.register(app,services,provider,web_search=search)
        def req(method,url,status=200,uid="102",**kwargs):
            response=app.test_client().open(url,method=method,headers={"X-Fixture-UID":uid},**kwargs)
            assert response.status_code==status,(method,url,response.status_code,response.get_json())
            return response.get_json()
        base="/api/ai/knowledge"
        req("GET",base,status=403,uid="101")
        req("POST",base+"/upload",uid="101",status=403,data={"file":(io.BytesIO(b"fixture"),"test.txt")})
        uploaded=req("POST",base+"/upload",status=201,data={"file":(io.BytesIO(b"Fixture brake inspection manual"),"fixture.txt")})
        assert uploaded["content"]=="Fixture brake inspection manual"
        req("POST",base+"/upload",status=409,data={"file":(io.BytesIO(b"Fixture brake inspection manual"),"same.txt")})
        req("POST",base+"/upload",status=400,data={"file":(io.BytesIO(b"not an Office archive"),"invalid.docx")})
        req("DELETE",base+"/"+uploaded["id"])
        req("POST",base,status=400,json={"tags":"bad"})
        payload={"title":"QA brakes","content":"Verified brake inspection notes","tags":["brake"]}
        def create(_):return app.test_client().post(base,json=payload,headers={"X-Fixture-UID":"102"})
        with ThreadPoolExecutor(max_workers=2) as pool:
            responses=list(pool.map(create,range(2)))
        assert sorted(r.status_code for r in responses)==[201,409]
        ident=next(r.get_json()["id"] for r in responses if r.status_code==201)
        assert req("GET",base+"/analytics")["documents"]==2
        req("PUT",base+"/"+ident,json={"content":"Updated brake inspection notes"})
        with patch.object(idx,"sync_transaction",side_effect=RuntimeError("synthetic failure")):
            try:req("DELETE",base+"/"+ident)
            except RuntimeError:pass
            else:raise AssertionError("Index failure must roll back document edit")
        assert any(x["id"]==ident for x in req("GET",base)["items"])
        req("DELETE",base+"/"+ident)
        assert req("GET",base+"/analytics")["documents"]==1
        assert req("POST",base+"/reindex")["embedded_chunks"]>=1
        lesson=services.learning.capture("test-review","chat","QA","Unverified evidence")
        req("PATCH","/api/ai/learning/"+lesson,status=403,uid="101",json={"status":"approved"})
        req("PATCH","/api/ai/learning/"+lesson,json={"status":"approved","title":"Brake review","content":"Reviewed brake inspection procedure with supporting evidence"})
        assert any(x["id"]==lesson for x in services.learning.matches("brake"))
        fleet="/api/ai/fleet-knowledge"
        req("POST",fleet,status=403,uid="101")
        req("POST",fleet)
        assert any(c["case_id"]=="source-case" for c in services.fleet_knowledge.matches("brake inspection"))
        req("POST",fleet+"/import-csv",data={"file":(io.BytesIO(b"id,issue_text,status\nsource-case,Wrong,done\nexternal-case,Air suspension,done\n"),"qa.csv")})
        assert any(c["case_id"]=="source-case" for c in services.fleet_knowledge.matches("brake inspection"))
        assert any(c["case_id"]=="external-case" for c in services.fleet_knowledge.matches("air suspension"))
        # The real PostgreSQL chat repository is used with a synthetic model.
        base="/api/ai/chat"
        payload={"message":"How to inspect truck brakes?","request_id":"qa-native-generation"}
        result=req("POST",base,uid="101",json=payload)
        assert result["answer"] and any(x["id"]==lesson for x in result["knowledge_sources"])
        assert len(provider.calls)==1
        assert req("POST",base,uid="101",json=payload)["replayed"] and len(provider.calls)==1
        req("POST",base,uid="101",status=409,json={**payload,"message":"Another brake question"})
        req("POST",base,uid="102",status=404,json={**payload,"chat_id":result["chat_id"]})
        saved=services.chats.read("101")
        provider.fail=True
        with patch("api.routes.native_ai.notify") as told:
            req("POST",base,uid="101",status=503,json={"message":"Why do truck brakes fade on a hill?","chat_id":result["chat_id"]})
        assert told.call_count==1
        assert services.chats.read("101")==saved
        provider.fail=False
        req("POST",base,uid="101",status=400,json={"message":"Inspect truck brakes","chat_id":result["chat_id"],"attachment_ids":["not-owned"]})
        asked={"message":"What is the official brake lining specification for a trailer?","chat_id":result["chat_id"],"request_id":"qa-research","web_search":True}
        web=req("POST",base,uid="101",json=asked)
        assert web["research_status"]=="available" and len(web["sources"])==1 and len(research)==1
        assert req("POST",base,uid="101",json=asked)["replayed"] and len(research)==1
        # Actual persisted owner-scoped media, not a request-provided blob.
        import hashlib
        raw=b"\xff\xd8\xfffixture"
        digest=hashlib.sha256(raw).hexdigest()
        services.chats.media=SimpleNamespace(read_blob=lambda key: raw if key==digest else None)
        chats,revision=services.chats.read_versioned("101")
        owned=next(c for c in chats if c["id"]==result["chat_id"])
        owned["attachments"]=[{"id":"owned-image","kind":"image","mime":"image/jpeg","blob":digest},{"id":"notes","kind":"document","content":"Fixture manual text"}]
        services.chats.save("101",chats,expected_revision=revision)
        visual=req("POST",base,uid="101",json={"message":"Inspect truck brakes","chat_id":result["chat_id"],"attachment_ids":["owned-image","notes"],"request_id":"visual-fixture"})
        assert visual["answer"] and len(provider.image_calls[-1])==1 and provider.image_calls[-1][0].startswith("data:image/jpeg;base64,")
        assert any("Fixture manual text" in str(m["content"]) for m in provider.calls[-1])
        req("POST",base,uid="102",status=404,json={"message":"Inspect truck brakes","chat_id":result["chat_id"],"attachment_ids":["owned-image"]})
        response=app.test_client().post(base,json={"message":"How do I inspect the brake drum of a trailer?","stream":True},headers={"X-Fixture-UID":"101"})
        assert b"event: done" in response.data and b"event: delta" in response.data
    finally:
        with pg.transaction() as conn:conn.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(core)))


def verify_parts_http(pg):
    """Isolated PostgreSQL catalog and job contract; no live enrichment calls."""
    from flask import Flask,g,jsonify,request,session
    from api import native_stores
    from api.routes import parts_catalog,parts_import
    from backend.ai.parts.identity import use_identity_source
    from backend.infrastructure import store_workers
    from backend.storage import db as stores_db
    from backend.infrastructure.auxiliary_domain_migration import PARTS
    from backend.infrastructure.parts_repositories import PartsRepositories
    from types import SimpleNamespace
    from unittest.mock import patch
    ident=uuid.uuid4().hex
    schema="kurtex_aux_"+ident
    integer={"id","position","size","total","processed","imported","skipped","stop","created_at","checked_at","expires_at"}
    real={"started_at","updated_at","started","updated","lease_until"}
    with pg.transaction() as conn:
        conn.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
        for table,names in PARTS.items():
            key={"parts_visual_assets":"digest","parts_visual_gallery":"identity"}.get(table,"id")
            columns=[]
            for name in names.split():
                kind="text"
                if name=="data":kind="bytea"
                elif name in real and table in ("parts_import_jobs","parts_manual_import_lock"):kind="double precision"
                elif name in integer and (name not in ("id","created_at") or (name=="id" and table=="parts_manual_import_lock") or (name=="created_at" and table=="parts_visual_assets")):kind="bigint"
                columns.append(sql.SQL("{} {}{}").format(sql.Identifier(name),sql.SQL(kind),sql.SQL(" PRIMARY KEY" if name==key else "")))
            conn.execute(sql.SQL("CREATE TABLE {} ({})").format(sql.Identifier(schema,table),sql.SQL(",").join(columns)))
        from backend.infrastructure.parts_recovery import prepare
        prepare(conn,schema)
        from backend.infrastructure.store_runtime_schema import prepare_parts
        prepare_parts(conn,schema)
    try:
        parts=PartsRepositories.from_import(pg,ident)
        app=Flask(__name__)
        app.config.update(TESTING=True,SECRET_KEY="synthetic-test-only-key")
        @app.before_request
        def auth():
            uid=request.headers.get("X-Fixture-UID")
            if uid not in ("101","102"):return jsonify(error="Unauthorized"),401
            g.native_actor={"id":uid,"role":"developer" if uid=="102" else "agent"}
            session["user"]={"id":uid,"name":"Fixture"}
        def role(_):return g.native_actor["role"]
        def unavailable(*args,**kwargs):raise AssertionError("External enrichment must not run in the API")
        ai_calls=[]
        def fixture_ai(messages,**kwargs):
            ai_calls.append(messages)
            return json.dumps({"part_number":"QA-9001","name":"Fixture brake part","manufacturer":"Fixture","category":"brakes","summary":"Fixture technical overview"})
        parts_catalog.register(app,app.logger,role,fixture_ai,lambda:True,**parts.catalog_dependencies())
        # Explicit synthetic discovery inputs; catalog and queue are real PG.
        smart=SimpleNamespace(list_all=lambda:[{"id":"fixture","name":"Parts","fields":[{"key":"pn","label":"Part number"}]}],
            get_list_with_entries=lambda ident:({},[{"values":{"pn":"QA-9002"}},{"values":{"pn":"QA-9002"}}]))
        fleet=SimpleNamespace(schema="kurtex_sheets_"+ident,part_import_sources=lambda:[])
        parts_import.register(app,app.logger,role,unavailable,lambda:False,lambda:[],lambda c:False,lambda n:False,
            **parts.import_dependencies(smart,fleet))
        def req(method,url,status=200,uid="102",**kwargs):
            response=app.test_client().open(url,method=method,headers={"X-Fixture-UID":uid},**kwargs)
            assert response.status_code==status,(method,url,response.status_code,response.get_json())
            return response.get_json()
        native_stores.bind(app,SimpleNamespace(parts=parts))
        # The import queue below runs outside requests, as in the worker service.
        store_workers.choose_database(parts.catalog)
        base="/api/parts-manual"
        req("POST",base+"/ai-enrich",uid="101",status=400,json=["invalid"])
        from backend.ai import parts_ai_lookup as lookup
        found=[{"title":"Fixture QA-9001 Fixture brake part","url":"https://www.finditparts.com/products/qa-9001","snippet":"Fixture brake part QA-9001 by Fixture"}]
        # Without a source nothing is invented; with one the AI may describe the part.
        for web,used in (([],False),(found,True)):
            with patch.dict(os.environ,{"PARTS_VISUAL_V2":"0"}),patch.object(lookup,"search_part_web",return_value=(web,"fixture")),patch.object(lookup,"search_part_images",return_value=([],"fixture")),patch.object(lookup,"search_part_shopping",return_value=([],"fixture")):
                enriched=req("POST",base+"/ai-enrich",uid="101",json={"part_number":"QA-9001","name":"Fixture brake part","manufacturer":"Fixture"})
            assert enriched["ai_used"] is used and len(ai_calls)==int(used) and enriched["draft"]["part_number"]=="QA-9001",(web,enriched)
        assert parts.catalog.list_parts()==[]
        item=req("POST",base,status=201,uid="101",json={"name":"Fixture brake part","part_number":"QA-9001",
            "summary":"Original technical description","estimated_price":"$120"})["item"]
        url=base+"/"+item["id"]
        assert req("GET",base+"?q=QA-9001")["total"]==1
        edited=req("PUT",url,json={"summary":"Reviewed technical description"})["item"]
        assert edited["summary"]=="Reviewed technical description"
        unchanged=parts.catalog.refresh_dynamic_fields(item["id"],edited,{"photos":[{}]})
        assert unchanged["estimated_price"]=="$120" and unchanged["summary"]==edited["summary"]
        priced=parts.catalog.refresh_dynamic_fields(item["id"],edited,{"price_quotes":[{"shop":"Fixture supplier","price":"$130","price_num":130}],"estimated_price":"$130"})
        assert priced["estimated_price"]=="$130" and priced["summary"]==edited["summary"]
        assert parts.catalog.refresh_dynamic_fields(item["id"],edited,{"price_quotes":priced["price_quotes"],"estimated_price":"$1"}) is None
        assert parts.catalog.get_part(item["id"])["estimated_price"]=="$130"
        req("GET",base+"/import-sources",status=403,uid="101")
        source=req("GET",base+"/import-sources")["sources"][0]
        assert source["new_count"]==1
        job=req("POST",base+"/import-job",status=202,json={"source_ids":[source["id"]]})["job"]
        assert job["status"]=="queued" and job["total"]==1
        req("POST",base+"/maintenance",status=409,json={"action":"delete_all","confirmation":"DELETE ALL PARTS","expected_count":1})
        jid,lease=parts.jobs.claim()
        assert jid==job["id"]
        index,record=parts.jobs._next_item(jid,lease)
        draft={"name":"Fixture imported part","part_number":"QA-9002"}
        assert not parts.jobs._finish_item(jid,"stale-lease",index,record,draft,False)
        assert parts.jobs._finish_item(jid,lease,index,record,draft,False)
        assert not parts.jobs._finish_item(jid,lease,index,record,draft,False)
        assert parts.jobs._next_item(jid,lease) is None
        assert req("GET",base+"/import-job")["job"]["status"]=="complete"
        # Fuzzy search can return neighboring part numbers; verify exact identity.
        assert sum(i["part_number"]=="QA-9002" for i in req("GET",base+"?q=QA-9002")["items"])==1
        resume=parts.jobs.create("102","Fixture","Interrupted import",[
            {"part_number":"QA-9003"},{"part_number":"QA-9004"}])
        rid,old_lease=parts.jobs.claim()
        assert rid==resume["id"]
        index,record=parts.jobs._next_item(rid,old_lease)
        assert parts.jobs._finish_item(rid,old_lease,index,record,{"name":"Fixture one","part_number":"QA-9003"},False)
        assert parts.jobs.release(rid,old_lease)
        next_id,new_lease=parts.jobs.claim()
        assert next_id==rid and new_lease!=old_lease
        index,record=parts.jobs._next_item(rid,new_lease)
        assert index==1 and record["part_number"]=="QA-9004"
        assert not parts.jobs.release(rid,old_lease)
        parts.jobs.stop("102",rid)
        assert parts.jobs._next_item(rid,new_lease) is None
        retry=parts.jobs.retry("102","Fixture",rid)
        assert retry["total"]==1
        tid,lease=parts.jobs.claim()
        index,record=parts.jobs._next_item(tid,lease)
        assert index==0 and record["part_number"]=="QA-9004"
        assert parts.jobs._finish_item(tid,lease,index,record,{"name":"Fixture two","part_number":"QA-9004"},False)
        assert parts.jobs._next_item(tid,lease) is None
        assert sum(p["part_number"]=="QA-9003" for p in parts.catalog.list_parts())==1
        maintenance=base+"/maintenance"
        def batches():
            return req("GET",maintenance+"?recovery=1")["batches"]
        def restore(batch, status=200, uid="102"):
            return req("POST",maintenance,status=status,uid=uid,json={
                "action":"restore","batch_id":batch,"confirmation":"RESTORE PARTS"})
        req("GET",maintenance+"?recovery=1",status=403,uid="101")
        assert not batches()
        photo_id=uuid.uuid4().hex
        raw=b"synthetic-photo-bytes"
        with parts.catalog.write_tx() as db:
            db.execute("INSERT INTO parts_manual_photos(id,part_id,position,data,url) VALUES(%s,%s,0,%s,'')",
                       (photo_id,item["id"],raw))
            db.execute("INSERT INTO parts_manual_photos(id,part_id,position,data,url) VALUES(%s,%s,1,%s,'')",
                       (uuid.uuid4().hex,item["id"],b"second"))
        req("POST",url+"/manual-photos",json={"action":"delete","photo_id":photo_id})
        photo_batch=batches()[0]["id"]
        assert parts.photos.read(photo_id) is None
        restore(photo_batch,403,"101")
        restore(photo_batch)
        assert parts.photos.read(photo_id)==raw
        assert parts.photos.list_many([item["id"]])[item["id"]][0]["manual_id"]==photo_id
        req("DELETE",url,uid="101")
        req("GET",url,status=404)
        deleted=batches()[0]
        assert deleted["actor_id"]=="101" and deleted["photo_count"]==2
        restore(deleted["id"])
        restore(deleted["id"],409)
        assert parts.catalog.get_part(item["id"])==priced and parts.photos.read(photo_id)==raw
        current=parts.catalog.list_parts()
        with parts.catalog.write_tx() as db:
            db.execute("INSERT INTO parts_visual_gallery VALUES('fixture','[]',1,2)")
        req("POST",maintenance,json={"action":"delete_all","confirmation":"DELETE ALL PARTS","expected_count":len(current)})
        clear=batches()[0]
        assert not parts.catalog.list_parts() and clear["item_count"]==len(current)
        # Force a conflict on the last table to prove item and photo inserts roll back together.
        with parts.catalog.write_tx() as db:
            db.execute("INSERT INTO parts_visual_gallery VALUES('fixture','[]',3,4)")
        restore(clear["id"],409)
        assert not parts.catalog.list_parts() and batches()[0]["id"]==clear["id"]
        with parts.catalog.write_tx() as db:
            assert db.execute("SELECT COUNT(*) FROM parts_manual_photos").fetchone()[0]==0
            assert db.execute("DELETE FROM parts_visual_gallery WHERE checked_at=3").rowcount==1
        restore(clear["id"])
        assert parts.catalog.list_parts()==current and parts.photos.read(photo_id)==raw and not batches()
    finally:
        stores_db.use_database(None);use_identity_source(None)
        with pg.transaction() as conn:
            conn.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))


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
                verify_parts_http(pg)
                verify_knowledge_http(pg,schema)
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
                        "native_chat_http":True,"chat_revision_conflict":True,"chat_media_ownership":True,
                        "parts_catalog_http":True,"parts_job_lease_fencing":True,"parts_refresh_preserves_description":True}
            finally:
                with pg.transaction() as c:
                    c.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))


if __name__=="__main__":
    print("[AI DOMAIN REHEARSAL] "+json.dumps(run(),sort_keys=True))
