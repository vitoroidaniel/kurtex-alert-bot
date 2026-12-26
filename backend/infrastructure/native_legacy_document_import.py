"""Import known legacy documents only from a verified write-frozen file snapshot.

Existing transactional kv_state values are authoritative. Missing files must
be explicitly recorded as absent by the snapshot producer; a missing manifest
entry or checksum mismatch blocks migration. No production file is modified.
"""
import hashlib
import json
from pathlib import Path
from psycopg import sql
from backend.infrastructure.postgres_documents import PostgresDocuments

DOCUMENTS={
    "knowledge-notes":("knowledge_notes.json",list),
    "intelligence-state":("kurtex_intelligence_state.json",dict),
    "issue-summaries":("issue_summaries.json",dict),
    "ai-maintenance-knowledge":("ai_maintenance_knowledge.json",list),
    "ai-settings":("ai_settings.json",dict),
}
MAX_BYTES=32*1024*1024

def import_documents(pg,schema,snapshot_directory,file_manifest):
    root=Path(snapshot_directory).resolve(strict=True)
    manifest=json.loads(Path(file_manifest).read_text(encoding="utf-8"))
    if manifest.get("write_frozen") is not True:
        raise ValueError("A write-frozen file inventory is required")
    entries=manifest.get("files")
    if not isinstance(entries,dict):
        raise ValueError("Missing file inventory")
    repository=PostgresDocuments(pg,schema)
    reports={}
    with pg.transaction() as conn:
        for key,(filename,kind) in DOCUMENTS.items():
            doc_key=repository._key("document:"+key)
            existing=conn.execute(sql.SQL("SELECT version,data_json FROM {} WHERE key=%s FOR UPDATE")
                                  .format(repository.table),(doc_key,)).fetchone()
            if existing is not None:
                value=repository._decode(existing)["value"]
                if not isinstance(value,kind):
                    raise ValueError("Invalid migrated document type: "+key)
                reports[key]="existing_database_value_preserved"
                continue
            entry=entries.get(filename)
            if not isinstance(entry,dict):
                raise ValueError("Unverified legacy file status: "+filename)
            path=root/filename
            if entry.get("absent") is True:
                if path.exists() or path.is_symlink():
                    raise ValueError("Manifest/file discrepancy: "+filename)
                value=kind()
                status="verified_absent_initialized"
            else:
                if path.is_symlink() or not path.is_file() or path.stat().st_size>MAX_BYTES:
                    raise ValueError("Invalid legacy document: "+filename)
                raw=path.read_bytes()
                if len(raw)!=entry.get("size") or hashlib.sha256(raw).hexdigest()!=entry.get("sha256"):
                    raise ValueError("Legacy document checksum mismatch: "+filename)
                value=json.loads(raw.decode("utf-8"))
                if not isinstance(value,kind):
                    raise ValueError("Invalid legacy document type: "+filename)
                status="verified_file_imported"
            encoded=repository._encode(value)
            conn.execute(sql.SQL("INSERT INTO {} (key,version,data_json) VALUES(%s,1,%s)")
                         .format(repository.table),(doc_key,encoded))
            row=conn.execute(sql.SQL("SELECT version,data_json FROM {} WHERE key=%s")
                             .format(repository.table),(doc_key,)).fetchone()
            if repository._decode(row)!={"version":1,"value":value}:
                raise ValueError("Legacy document reconciliation failed: "+key)
            reports[key]=status
    return reports
