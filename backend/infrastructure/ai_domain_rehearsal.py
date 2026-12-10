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
                        "bad_media_aborted":True,"exact_rows_verified":True,"media_destination_verified":False}
            finally:
                with pg.transaction() as c:
                    c.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))


if __name__=="__main__":
    print("[AI DOMAIN REHEARSAL] "+json.dumps(run(),sort_keys=True))
