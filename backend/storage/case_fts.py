"""Opt-in FTS5 token search. Literal and smart search are not changed.

Install only on an isolated backup first; the index and triggers are atomic.
No external content or user-specific secrets are added to the search index.
"""
import re
import sqlite3

FIELDS = ("unit_number", "issue_text", "driver_name", "report_driver",
          "group_name", "agent_name", "description", "comments", "notes")

def document_expr(alias):
    fields = [f"COALESCE(CAST(json_extract({alias}.data_json,'$.{key}') AS TEXT),'')" for key in FIELDS]
    fields.append(f"""COALESCE((SELECT group_concat(
        CASE WHEN n.type='object' THEN json_extract(n.value,'$.text') END, ' ')
        FROM json_each({alias}.data_json,'$.workspace_notes') n),'')""")
    return " || ' ' || ".join(fields)

def install(conn):
    """Caller must own an explicit transaction; fail rather than replace."""
    if not conn.in_transaction:
        raise RuntimeError("Index installation requires a transaction")
    conn.execute("CREATE VIRTUAL TABLE v2_case_fts USING fts5(document, tokenize='unicode61')")
    conn.execute("INSERT INTO v2_case_fts(rowid,document) SELECT c.rowid,"+document_expr("c")+" FROM cases c")
    for name, action, statements in (
        ("v2_case_fts_insert","INSERT","INSERT INTO v2_case_fts(rowid,document) VALUES(new.rowid,"+document_expr("new")+");"),
        ("v2_case_fts_delete","DELETE","DELETE FROM v2_case_fts WHERE rowid=old.rowid;"),
        ("v2_case_fts_update","UPDATE","DELETE FROM v2_case_fts WHERE rowid=old.rowid; INSERT INTO v2_case_fts(rowid,document) VALUES(new.rowid,"+document_expr("new")+");"),
    ):
        conn.execute(f"CREATE TRIGGER {name} AFTER {action} ON cases BEGIN {statements} END")
    count=conn.execute("SELECT count(*) FROM v2_case_fts").fetchone()[0]
    if count!=conn.execute("SELECT count(*) FROM cases").fetchone()[0]:
        raise RuntimeError("Index row count mismatch")
    conn.execute("INSERT INTO v2_case_fts(v2_case_fts) VALUES('integrity-check')")
    return count

def available(conn):
    names={r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE name IN ('v2_case_fts','v2_case_fts_insert','v2_case_fts_delete','v2_case_fts_update')")}
    return len(names)==4

def query_tokens(text):
    if not isinstance(text,str) or len(text)>256:
        raise ValueError("Indexed search requires 1–256 characters.")
    tokens=re.findall(r"[^\W_]+",text,flags=re.UNICODE)
    if not tokens or len(tokens)>12:
        raise ValueError("Indexed search requires 1–12 words.")
    return " AND ".join('"'+token+'"' for token in tokens)
