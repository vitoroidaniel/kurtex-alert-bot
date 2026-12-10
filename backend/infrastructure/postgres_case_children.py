"""Normalized child projections for native PostgreSQL case transactions."""
from psycopg import sql
from backend.infrastructure.postgres_case_expenses import encoded


def sync_children(conn,schema,case):
    cid=str(case["id"])
    for index,n in enumerate(case.get("workspace_notes") or []):
        if not isinstance(n,dict):
            continue
        ident=str(n.get("id") or f"legacy-{cid}-{index}")
        changed=conn.execute(sql.SQL(
            "INSERT INTO {} AS current_note (id,case_id,author_id,author_name,body,reply_to_id,file_ids_json,mentions_json,pinned,created_at,edited_at,deleted_at) "
            "VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT(id) DO UPDATE SET "
            "body=excluded.body,file_ids_json=excluded.file_ids_json,pinned=excluded.pinned,edited_at=excluded.edited_at,deleted_at=excluded.deleted_at "
            "WHERE current_note.case_id=excluded.case_id").format(sql.Identifier(schema,"case_notes")),
            (ident,cid,str(n.get("author_id") or ""),str(n.get("author") or "Agent"),str(n.get("text") or ""),
             str(n["reply_to_id"]) if n.get("reply_to_id") else None,encoded(n.get("file_ids") or []),encoded(n.get("mentions") or []),
             int(bool(n.get("pinned"))),str(n.get("created_at") or ""),str(n.get("edited_at") or ""),str(n.get("deleted_at") or ""))).rowcount
        if changed!=1:
            raise ValueError("Note identity collision")
    entries=[a for a in case.get("workspace_attachments") or [] if isinstance(a,dict) and a.get("id")]
    ids=[str(a["id"]) for a in entries]
    if len(set(ids))!=len(ids):
        raise ValueError("Duplicate attachment identity")
    table=sql.Identifier(schema,"case_attachments")
    for item in entries:
        changed=conn.execute(sql.SQL(
            "INSERT INTO {} AS current_attachment (id,case_id,name,size,extension,category,proof_type,description,version_num,versions_json,uploaded_by,uploaded_by_id,created_at) "
            "VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT(id) DO UPDATE SET "
            "name=excluded.name,size=excluded.size,extension=excluded.extension,category=excluded.category,proof_type=excluded.proof_type,"
            "description=excluded.description,version_num=excluded.version_num,versions_json=excluded.versions_json WHERE current_attachment.case_id=excluded.case_id"
        ).format(table),(str(item["id"]),cid,str(item.get("name") or ""),int(item.get("size") or 0),
             str(item.get("extension") or ""),str(item.get("category") or "attachment"),str(item.get("proof_type") or ""),
             str(item.get("description") or ""),int(item.get("version_num") or 1),encoded(item.get("versions") or []),
             str(item.get("uploaded_by") or ""),str(item.get("uploaded_by_id") or ""),str(item.get("created_at") or ""))).rowcount
        if changed!=1:
            raise ValueError("Attachment identity collision")
    conn.execute(sql.SQL("DELETE FROM {} WHERE case_id=%s AND NOT(id=ANY(%s::text[]))").format(table),(cid,ids))
