"""Read-only migration inventory of a directory of SQLite recovery copies.

Never imports the application, reads row values, contacts Telegram, or changes a DB.
Run on an isolated downloaded recovery point, not the active production volume.
"""
import argparse
from contextlib import closing
import hashlib
import json
from pathlib import Path
import re
import sqlite3

NAME=re.compile(r"[A-Za-z0-9_.-]+\.sqlite3")

def checksum(path):
    h=hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda:stream.read(1024*1024),b""):
            h.update(chunk)
    return h.hexdigest()

def identifier(name):
    return '"'+name.replace('"','""')+'"'

def inspect_database(path):
    if path.is_symlink() or not path.is_file() or not NAME.fullmatch(path.name):
        raise ValueError("Invalid database file")
    # Require standalone snapshots: do not silently ignore uncheckpointed WAL.
    for suffix in ("-wal","-journal","-shm"):
        if path.with_name(path.name+suffix).exists():
            raise ValueError("Use a standalone verified backup, not an active SQLite database")
    with closing(sqlite3.connect(path.resolve().as_uri()+"?mode=ro&immutable=1",uri=True)) as conn:
        conn.row_factory=sqlite3.Row
        conn.execute("PRAGMA query_only=ON")
        conn.execute("PRAGMA trusted_schema=OFF")
        conn.execute("BEGIN")
        if [tuple(r) for r in conn.execute("PRAGMA integrity_check")]!=[("ok",)]:
            raise ValueError("SQLite integrity check failed: "+path.name)
        tables=[]
        for row in conn.execute("SELECT name,type,wr,strict FROM pragma_table_list WHERE schema='main' ORDER BY name"):
            name=row["name"]
            if name.startswith("sqlite_"):
                continue
            cols=[dict(c) for c in conn.execute("SELECT cid,name,type,\"notnull\",pk,hidden FROM pragma_table_xinfo(?)",(name,))]
            indexes=[]
            for idx in conn.execute("SELECT name,\"unique\",origin,partial FROM pragma_index_list(?)",(name,)):
                entry=dict(idx)
                entry["columns"]=[dict(c) for c in conn.execute("SELECT seqno,cid,name,\"desc\",coll,\"key\" FROM pragma_index_xinfo(?)",(idx["name"],))]
                indexes.append(entry)
            fks=[dict(x) for x in conn.execute("SELECT id,seq,\"table\",\"from\",\"to\",on_update,on_delete,match FROM pragma_foreign_key_list(?)",(name,))]
            # Virtual tables and views can have module-specific behavior. Inventory them without executing them.
            count=conn.execute("SELECT count(*) FROM "+identifier(name)).fetchone()[0] if row["type"]=="table" else None
            tables.append({"name":name,"kind":row["type"],"row_count":count,"columns":cols,"indexes":indexes,
                           "foreign_keys":fks,"without_rowid":bool(row["wr"]),"strict":bool(row["strict"])})
        triggers=[dict(r) for r in conn.execute("SELECT name,tbl_name FROM sqlite_master WHERE type='trigger' ORDER BY name")]
        fk_violations=sum(1 for _ in conn.execute("PRAGMA foreign_key_check"))
        return {"name":path.name,"bytes":path.stat().st_size,"sha256":checksum(path),
                "user_version":conn.execute("PRAGMA user_version").fetchone()[0],
                "foreign_key_violations":fk_violations,"tables":tables,"triggers":triggers}

def inventory(directory,manifest=None):
    root=Path(directory)
    if not root.is_dir():
        raise ValueError("Recovery directory does not exist")
    files=sorted(root.glob("*.sqlite3"))
    if not files or not any(x.name=="kurtex.sqlite3" for x in files):
        raise ValueError("Core case database not found")
    expected={}
    if manifest is not None:
        doc=json.loads(Path(manifest).read_text(encoding="utf-8"))
        for row in doc["files"]:
            name=row["name"]
            if not NAME.fullmatch(name) or name in expected:
                raise ValueError("Invalid or duplicate manifest file")
            expected[name]=(row["sha256"],row["size"])
        if set(expected)!={x.name for x in files}:
            raise ValueError("Snapshot inventory does not match manifest files")
    results=[]
    for path in files:
        if path.is_symlink():raise ValueError("Symlink not allowed")
        if manifest is not None:
            sha,size=expected[path.name]
            if path.stat().st_size!=size or checksum(path)!=sha:
                raise ValueError("Snapshot checksum mismatch: "+path.name)
        results.append(inspect_database(path))
    return {"format":1,"manifest_verified":manifest is not None,
            "databases":results,"database_count":len(results),
            "table_count":sum(len(x["tables"]) for x in results),
            "foreign_key_violations":sum(x["foreign_key_violations"] for x in results)}

def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory",type=Path)
    parser.add_argument("--manifest",type=Path,required=True)
    parser.add_argument("--output",type=Path,required=True)
    args=parser.parse_args()
    result=inventory(args.directory,args.manifest)
    # Never overwrite anything, particularly source DB files.
    with args.output.open("x",encoding="utf-8") as handle:
        json.dump(result,handle,indent=2)
        handle.write("\n")

if __name__=="__main__":
    main()
