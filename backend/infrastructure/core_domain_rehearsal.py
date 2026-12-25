"""Synthetic account, operations and support-domain PostgreSQL rehearsal."""
import json
import tempfile
import uuid
from pathlib import Path
from backend.infrastructure.postgres import Postgres
from backend.infrastructure.validation_probe import settings
from backend.infrastructure.case_domain_rehearsal import fixture
from backend.infrastructure.core_domain_migration import load,copy_and_verify
from backend.storage.migration_inventory import checksum

def run():
    from psycopg import sql
    from backup_start import snapshot
    from backend.storage import db, security_events
    url,_,private=settings()
    with tempfile.TemporaryDirectory() as folder:
        root=Path(folder)
        fixture(root)
        source=root/"source"
        now="2026-12-10T12:00:00+00:00"
        with db.write_tx(source) as c:
            c.execute("INSERT INTO users(id,name,username,role,extra_json) VALUES(101,'Synthetic developer','qa','developer','{}')")
            # Changing a unit number fills the unit tables and their history by itself.
            case=c.execute("SELECT id FROM cases ORDER BY id LIMIT 1").fetchone()[0]
            c.execute("UPDATE cases SET unit_number='R101+T202' WHERE id=?",(case,))
            c.execute("INSERT OR IGNORE INTO case_units(case_id,position,unit_number,source_text) VALUES(?,0,'R101','R101+T202')",(case,))
            c.execute("INSERT INTO shifts(id,name,start_time,end_time,days_json) VALUES('qa','QA','08:00','16:00','[1,2]')")
            c.execute("INSERT INTO user_shifts VALUES(101,'qa')")
            c.execute("INSERT INTO active_alerts(alert_id,data_json) VALUES('qa','{}')")
            c.execute("INSERT INTO preferences(user_id,data_json) VALUES('101','{\"theme\":\"dark\"}')")
            c.execute("INSERT INTO role_permissions VALUES('developer','[\"home\"]')")
            c.execute("INSERT INTO notifications(id,user_key,data_json) VALUES('qa','101','{}')")
            c.execute("INSERT INTO kv_state VALUES('qa',1,'{}')")
            c.execute("INSERT INTO bot_feedback(id,user_id,message,created_at,updated_at) VALUES('qa',101,'Test feedback',?,?)",(now,now))
            c.execute("INSERT INTO bot_feedback_messages(feedback_id,author_id,sender_role,created_at) VALUES('qa','101','developer',?)",(now,))
            c.execute("INSERT INTO bot_feedback_events(feedback_id,kind,created_at) VALUES('qa','resolved',?)",(now,))
            c.execute("INSERT INTO bot_feedback_followers(feedback_id,user_id,created_at) VALUES('qa',101,?)",(now,))
            c.execute("INSERT INTO dashboard_release_notes(title,body,created_by,created_at) VALUES('QA','Synthetic release','101',?)",(now,))
            c.execute("INSERT INTO dashboard_release_plans(title,body,created_by,created_at) VALUES('QA','Synthetic plan','101',?)",(now,))
            note=c.execute("INSERT INTO feedback_private_notes(feedback_id,author_id,author_name,created_at) VALUES('qa','101','QA',?)",(now,)).lastrowid
            c.execute("INSERT INTO feedback_note_reactions VALUES(?,'101',1)",(note,))
            c.execute("INSERT INTO workspace_presence(session_id,user_id,user_name,action,updated_at,expires_at) VALUES('ephemeral',101,'QA','view',0,1)")
        security_events.record(source,101,"restore apply","success","synthetic-case-1")
        target=root/"verified-core";target.mkdir()
        path=target/"kurtex.sqlite3"
        snapshot(source/"kurtex.sqlite3",path)
        original=checksum(path)
        manifest=target/"manifest.json"
        manifest.write_text(json.dumps({"files":[{"name":path.name,"size":path.stat().st_size,"sha256":original}]}))
        records=load(target,manifest)
        schema="kurtex_core_"+uuid.uuid4().hex
        empty=[name for name,rows in records.items() if not rows]
        assert not empty,"Nothing to verify in: "+", ".join(empty)
        with Postgres(url,private_only=private) as pg:
            result=copy_and_verify(pg,records,schema)
            try:
                with pg.transaction(read_only=True) as c:
                    assert c.execute(sql.SQL("SELECT role FROM {} WHERE id=101").format(sql.Identifier(schema,"users"))).fetchone()["role"]=="developer"
                    assert c.execute(sql.SQL("SELECT count(*) AS n FROM {}").format(sql.Identifier(schema,"user_shifts"))).fetchone()["n"]==1
            finally:
                with pg.transaction() as c:
                    c.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))
        assert checksum(path)==original
        return dict(result,source_unchanged=True)

if __name__=="__main__":
    print("[CORE DOMAIN REHEARSAL] "+json.dumps(run(),sort_keys=True),flush=True)
