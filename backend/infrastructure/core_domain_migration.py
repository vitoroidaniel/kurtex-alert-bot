"""Mainline account, operations and support-domain shadow import.

Preserves canonical source values in new rehearsal tables, not active app tables.
Ephemeral presence/session state is deliberately not activated by this importer.
"""
from contextlib import closing
from pathlib import Path
import sqlite3
import re
from backend.storage.migration_inventory import inventory,checksum,identifier
from backend.infrastructure.case_domain_migration import summarize,TEXT,INT

def fields(text, ints=""):
    numeric=set(ints.split())
    return tuple((name,INT if name in numeric else TEXT) for name in text.split())

# Column names and keys are explicit. Never infer a target from live data.
TABLES={
 "meta": (fields("key value"),("key",)),
 "case_units": (fields("case_id position unit_number source_text equipment_type","position"),("case_id","position")),
 # A log without a key of its own.
 "unit_number_history": (fields("case_id original replacement changed_at"),()),
 "users": (fields("id name username role extra_json updated_at","id"),("id",)),
 "shifts": (fields("id name start_time end_time days_json timezone enabled created_at updated_at","enabled"),("id",)),
 "user_shifts": (fields("user_id shift_id","user_id"),("user_id","shift_id")),
 "active_alerts": (fields("alert_id created_at taken_by_id data_json updated_at","taken_by_id"),("alert_id",)),
 "preferences": (fields("user_id data_json updated_at"),("user_id",)),
 "role_permissions": (fields("role pages_json"),("role",)),
 "notifications": (fields("id user_key created_at seen data_json","seen"),("id",)),
 "kv_state": (fields("key version data_json","version"),("key",)),
 "bot_feedback": (fields("id user_id user_name username user_role category message status admin_note internal_note resolution_reason resolved_by created_at updated_at diagnostics assigned_to resolved_at reporter_seen_at hidden_at known_title fixed_in","user_id"),("id",)),
 "bot_feedback_messages": (fields("id feedback_id author_id author_name sender_role message media_type telegram_file_id file_name mime_type created_at local_file_key","id"),("id",)),
 "bot_feedback_events": (fields("id feedback_id kind note actor_id actor_name by_team created_at","id by_team"),("id",)),
 "bot_feedback_followers": (fields("feedback_id user_id created_at","user_id"),("feedback_id","user_id")),
 "dashboard_release_notes": (fields("id version title body created_by created_at","id"),("id",)),
 "dashboard_release_plans": (fields("id version title body fixed_json publish_at created_by created_at","id"),("id",)),
 "feedback_private_notes": (fields("id feedback_id author_id author_name body file_key file_name mime_type pinned created_at edited_at","id pinned"),("id",)),
 "feedback_note_reactions": (fields("note_id user_id vote","note_id vote"),("note_id","user_id")),
 "security_events": (fields("id created_at actor_id action outcome case_id","id"),("id",)),
}
OPTIONAL={"security_events"}

def in_order(rows,keys):
    """Tables without a key have no order of their own; compare them sorted."""
    return rows if keys else sorted(rows,key=repr)

# Presence contains live session identifiers and drafts; expire it during future cutover.
# unit_tag_pending is a to-do list that is emptied at once and fills itself again from the cases.
EPHEMERAL={"workspace_presence","unit_tag_pending"}

def load(directory,manifest):
    if manifest is None:raise ValueError("Verified manifest required")
    root=Path(directory)
    core=next(x for x in inventory(root,manifest)["databases"] if x["name"]=="kurtex.sqlite3")
    source={t["name"]:t for t in core["tables"]}
    from backend.infrastructure.case_domain_migration import TABLES as CASE_TABLES
    unmapped=set(source)-set(TABLES)-set(CASE_TABLES)-EPHEMERAL
    # Future schema additions must be reviewed, rather than silently excluded.
    if unmapped:raise ValueError("Unmapped core tables: "+",".join(sorted(unmapped)))
    result={}
    with closing(sqlite3.connect((root/"kurtex.sqlite3").resolve().as_uri()+"?mode=ro&immutable=1",uri=True)) as c:
        c.execute("PRAGMA query_only=ON")
        for name,(cols,keys) in TABLES.items():
            if name not in source:
                if name in OPTIONAL:result[name]=[];continue
                raise ValueError("Missing core table: "+name)
            actual=source[name]
            if {x["name"] for x in actual["columns"]}!={x for x,_ in cols}:
                raise ValueError("Core schema mismatch: "+name)
            pk=tuple(x["name"] for x in sorted((x for x in actual["columns"] if x["pk"]),key=lambda x:x["pk"]))
            if pk!=keys:raise ValueError("Unexpected primary key: "+name)
            query="SELECT "+",".join(identifier(x) for x,_ in cols)+" FROM "+identifier(name)
            if keys:query+=" ORDER BY "+",".join(identifier(k)+" COLLATE BINARY" for k in keys)
            result[name]=in_order(list(c.execute(query)),keys)
    if checksum(root/"kurtex.sqlite3")!=core["sha256"]:raise ValueError("Source snapshot changed")
    return result

def copy_and_verify(pg,rows,schema):
    from psycopg import sql
    if not re.fullmatch(r"kurtex_core_[a-f0-9]{32}",schema):raise ValueError("Isolated rehearsal schema required")
    if set(rows)!=set(TABLES):raise ValueError("Incomplete core-domain mapping")
    expected={k:summarize(v) for k,v in rows.items()}
    with pg.transaction() as c:
        c.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
        for name,(cols,keys) in TABLES.items():
            table=sql.Identifier(schema,name)
            declarations=[sql.SQL("{} {}").format(sql.Identifier(col),sql.SQL(kind)) for col,kind in cols]
            if keys:declarations.append(sql.SQL("PRIMARY KEY ({})").format(sql.SQL(",").join(map(sql.Identifier,keys))))
            c.execute(sql.SQL("CREATE TABLE {} ({})").format(table,sql.SQL(",").join(declarations)))
            names=sql.SQL(",").join(sql.Identifier(x) for x,_ in cols)
            cmd=sql.SQL("INSERT INTO {} ({}) VALUES ({})").format(table,names,sql.SQL(",").join(sql.Placeholder() for _ in cols))
            with c.cursor() as cur:
                for offset in range(0,len(rows[name]),500):cur.executemany(cmd,rows[name][offset:offset+500])
            types=dict(cols)
            order=sql.SQL(",").join(sql.SQL('{} COLLATE "C"').format(sql.Identifier(k)) if types[k]==TEXT else sql.Identifier(k) for k in keys)
            query=sql.SQL("SELECT {} FROM {}").format(names,table)
            if keys:query+=sql.SQL(" ORDER BY {}").format(order)
            actual=in_order([tuple(row[col] for col,_ in cols) for row in c.execute(query).fetchall()],keys)
            if summarize(actual)!=expected[name]:
                raise ValueError("Core row reconciliation failed: "+name)
    return {"tables":{name:x["count"] for name,x in expected.items()},"exact_rows_verified":True,"presence_excluded":True}
