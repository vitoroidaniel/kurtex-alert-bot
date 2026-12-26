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
            c.execute("CREATE TABLE case_units(case_id TEXT,position INTEGER,unit_number TEXT,source_text TEXT,equipment_type TEXT,PRIMARY KEY(case_id,position))")
            c.execute("INSERT INTO case_units VALUES('synthetic-case-1',0,'QA-100','QA-100','truck')")
            c.execute("CREATE TABLE unit_tag_pending(case_id TEXT PRIMARY KEY)")
            c.execute("INSERT INTO unit_tag_pending VALUES('synthetic-case-2')")
            c.execute("CREATE TABLE unit_number_history(case_id TEXT,original TEXT,replacement TEXT,changed_at TEXT)")
            for _ in range(2):
                c.execute("INSERT INTO unit_number_history VALUES('synthetic-case-1',NULL,'QA-100',?)",(now,))
            c.execute("CREATE TABLE case_field_versions(id TEXT PRIMARY KEY,case_id TEXT,actor_id TEXT,created_at TEXT,changes_json TEXT)")
            c.execute("INSERT INTO case_field_versions VALUES('edit','synthetic-case-1','101',?,'{}')",(now,))
        security_events.record(source,101,"restore apply","success","synthetic-case-1")
        target=root/"verified-core";target.mkdir()
        path=target/"kurtex.sqlite3"
        snapshot(source/"kurtex.sqlite3",path)
        original=checksum(path)
        manifest=target/"manifest.json"
        import sqlite3
        from contextlib import closing
        from backend.infrastructure.core_domain_migration import SCHEDULE_SOURCE
        schedule=target/SCHEDULE_SOURCE
        with closing(sqlite3.connect(schedule)) as c:
            c.execute("CREATE TABLE ts_payroll_payouts(period_key TEXT,user_id TEXT,user_name TEXT,status TEXT,note TEXT,paid_at TEXT,updated_by TEXT,updated_at TEXT,PRIMARY KEY(period_key,user_id))")
            for user in ("102","101"):
                c.execute("INSERT INTO ts_payroll_payouts VALUES('2026-12',?,'QA','paid','',?,'qa',?)",(user,now,now))
            c.execute("CREATE TABLE ts_member_colors(user_id TEXT PRIMARY KEY,user_name TEXT,color TEXT)")
            c.execute("CREATE TABLE ts_blocks(id TEXT PRIMARY KEY,user_id TEXT,user_name TEXT,title TEXT,"
                      "shift_kind TEXT,start_date TEXT,end_date TEXT,start_time TEXT,end_time TEXT,color TEXT,"
                      "note TEXT,created_by TEXT,created_at TEXT,updated_at TEXT)")
            c.execute("INSERT INTO ts_member_colors VALUES('101','QA','sky')")
            c.execute("INSERT INTO ts_blocks VALUES('qa','101','QA','Duty','day','2026-12-10','2026-12-10',"
                      "'08:00','16:00','sky','','QA',?,?)",(now,now))
            c.execute("CREATE TABLE IF NOT EXISTS ts_member_rates (user_id TEXT PRIMARY KEY, user_name TEXT NOT NULL DEFAULT '', pay_mode TEXT NOT NULL DEFAULT 'hourly', rate REAL NOT NULL DEFAULT 0, night_rate REAL, updated_by TEXT NOT NULL DEFAULT '', updated_at TEXT NOT NULL)")
            c.execute("INSERT INTO ts_member_rates VALUES(?,?,?,?,?,?,?)",('sample', 'sample', 'sample', 1.25, 1.25, 'sample', 'sample'))
            c.execute("CREATE TABLE IF NOT EXISTS ts_payroll_settings (id TEXT PRIMARY KEY, break_minutes INTEGER NOT NULL DEFAULT 0, break_min_hours REAL NOT NULL DEFAULT 6.0, overtime_enabled INTEGER NOT NULL DEFAULT 0, overtime_weekly_hours REAL NOT NULL DEFAULT 40.0, overtime_multiplier REAL NOT NULL DEFAULT 1.5, holiday_multiplier REAL NOT NULL DEFAULT 1.0, paid_vacation INTEGER NOT NULL DEFAULT 0, paid_sick INTEGER NOT NULL DEFAULT 0, paid_leave_hours REAL NOT NULL DEFAULT 8.0, updated_by TEXT NOT NULL DEFAULT '', updated_at TEXT NOT NULL)")
            c.execute("INSERT INTO ts_payroll_settings VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",('sample', 1, 1.25, 1, 1.25, 1.25, 1.25, 1, 1, 1.25, 'sample', 'sample'))
            c.execute("CREATE TABLE IF NOT EXISTS ts_payroll_adjustments (id TEXT PRIMARY KEY, user_id TEXT NOT NULL, user_name TEXT NOT NULL DEFAULT '', effective_date TEXT NOT NULL, kind TEXT NOT NULL DEFAULT 'bonus', amount REAL NOT NULL, reason TEXT NOT NULL DEFAULT '', created_by TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL)")
            c.execute("INSERT INTO ts_payroll_adjustments VALUES(?,?,?,?,?,?,?,?,?)",('sample', 'sample', 'sample', 'sample', 'sample', 1.25, 'sample', 'sample', 'sample'))
            c.execute("CREATE TABLE IF NOT EXISTS ts_audit_log (id TEXT PRIMARY KEY, action TEXT NOT NULL, entity_type TEXT NOT NULL, entity_id TEXT NOT NULL DEFAULT '', summary TEXT NOT NULL, actor_name TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL)")
            c.execute("INSERT INTO ts_audit_log VALUES(?,?,?,?,?,?,?)",('sample', 'sample', 'sample', 'sample', 'sample', 'sample', 'sample'))
            c.commit()
        manifest.write_text(json.dumps({"files":[{"name":p.name,"size":p.stat().st_size,"sha256":checksum(p)}
                                                 for p in (path,schedule)]}))
        records=load(target,manifest)
        schema="kurtex_core_"+uuid.uuid4().hex
        assert len(records["unit_number_history"]) == 2
        assert records["case_units"][0][-1] == "truck"
        assert [r[1] for r in records["ts_payroll_payouts"]] == ["101", "102"]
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
