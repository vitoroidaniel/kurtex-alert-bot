"""Build the frozen bundle that final_import_coordinator reads, from the volume of the stopped application.

The source is only read. Every file on the volume has to be known: imported,
kept in the bucket, or not needed by the new application. An unknown file stops
the build, so that nothing is left behind unnoticed. Stopping the writers is the
operator's work: this tool records their confirmation and proves by two equal
inventories that the volume stood still, it does not stop anything itself.
"""
import argparse
from fnmatch import fnmatchcase
import json
import os
from pathlib import Path
import shutil
import sqlite3
import time
import uuid

from backend.infrastructure.final_import_coordinator import HEX40,REQUIRED_FILES,inspect_bundle
from backend.infrastructure.media_copy_manifest import inventory as media_inventory
from backend.infrastructure.media_layout import KINDS,directory as media_directory
from backend.infrastructure.native_legacy_document_import import DOCUMENTS
from backend.storage.migration_guard import LEGACY
from backend.storage.migration_inventory import checksum
from backup_start import snapshot

SESSIONS="telegram_report_sessions.pickle"
PUSH="mobile/kurtex_push.sqlite3"
# What happens to a file of the old volume; the first matching rule counts.
RULES=(
    ("database",("*.sqlite3",)),
    ("database_journal",("*.sqlite3-wal","*.sqlite3-journal")),
    ("document",tuple(filename for filename,_ in DOCUMENTS.values())),
    ("telegram_drafts",(SESSIONS,)),
    ("media",("ai_media/*","ai-media/*","feedback_uploads/*","ai_knowledge_files/*")),
    ("workspace_original",("workspace_uploads/*",)),
    # Read into the database by earlier versions of the application; kept only as history.
    ("retired",(*LEGACY,"ai_chats.json")),
    # The new services get these values from their environment.
    ("configuration",("settings.json","dashboard_secret")),
    ("runtime_state",("bot_runtime.json","backup_status.json","restore_drill_status.json","release_health.json","offsite_*.json",
                      ".kurtex-bot.lock",".kurtex-db-initialized","telegram_media_cache/*","lost+found/*")),
)


def use(name):
    for kind,patterns in RULES:
        if any(fnmatchcase(name,pattern) and ("/" in name)==("/" in pattern) for pattern in patterns):return kind
    return None


def volume(root):
    """Every file with its size and checksum.

    SQLite's shared memory file and an empty journal come and go with readers; they hold no data."""
    files={}
    for path in sorted(root.rglob("*")):
        name=path.relative_to(root).as_posix()
        if path.is_symlink():raise ValueError("Symlink on the volume: "+name)
        if path.is_dir() or name.endswith(".sqlite3-shm"):continue
        if not path.is_file():raise ValueError("Unexpected entry on the volume: "+name)
        before=path.stat()
        if name.endswith((".sqlite3-wal",".sqlite3-journal")) and not before.st_size:continue
        sha=checksum(path)
        after=path.stat()
        if (before.st_size,before.st_mtime_ns)!=(after.st_size,after.st_mtime_ns):raise RuntimeError("The volume is still being written: "+name)
        files[name]={"size":before.st_size,"sha256":sha}
    return files


def described(files,archive_only=()):
    unknown=[]
    for name,entry in files.items():
        entry["use"]=use(name) or ("archive_only" if name in archive_only else None)
        if entry["use"] is None:unknown.append(name)
    if unknown:
        raise ValueError(str(len(unknown))+" files on the volume have no known use, for example: "+", ".join(unknown[:10])+
                         ". Import them, or name each one with --archive-only after checking it")
    missing=set(archive_only)-{name for name,entry in files.items() if entry["use"]=="archive_only"}
    if missing:raise ValueError("Named with --archive-only but absent or already known: "+", ".join(sorted(missing)))
    return files


def write(path,value):
    path.write_text(json.dumps(value,sort_keys=True,indent=1)+"\n",encoding="utf-8")


def seal(root):
    for path in root.rglob("*"):
        path.chmod(0o555 if path.is_dir() else 0o444)
    root.chmod(0o555)


def discard(root):
    if not root.exists():return
    for path in (root,*root.rglob("*")):
        if path.is_dir():path.chmod(0o755)
    shutil.rmtree(root)


def build(source,push,output,*,release_sha,review,archive_only=(),settle=30,import_id=None,writers_stopped=False,deployments_drained=False):
    """Returns (bundle checksum, import id, summary). Removes its own unfinished output."""
    source,push,output=Path(source),Path(push),Path(output)
    if writers_stopped is not True or deployments_drained is not True or not str(review or "").strip():
        raise ValueError("The operator has to confirm the stopped writers and the ended deployments, with a reference")
    if not HEX40.fullmatch(release_sha or ""):raise ValueError("Exact release commit required")
    ident=import_id or uuid.uuid4().hex
    if source.is_symlink() or not source.is_dir() or not (source/"kurtex.sqlite3").is_file():raise ValueError("The volume of the old application is required")
    if push.is_symlink() or not push.is_file():raise ValueError("The database of the mobile push service is required")
    if output.exists():raise ValueError("The output folder already exists")
    for path in (output,push):
        if path.resolve().is_relative_to(source.resolve()):raise ValueError("Keep the bundle and the push database outside the source volume")
    if not (source/SESSIONS).is_file():raise ValueError("The volume has no "+SESSIONS)
    first=volume(source)
    # The unfinished work of one look is not proof of a stop, so look again after a while.
    time.sleep(settle)
    if volume(source)!=first:raise RuntimeError("The volume changed between two inventories; a writer is still running")
    files=described(first,archive_only)
    try:
        (output/"mobile").mkdir(parents=True)
        databases=[]
        for name in sorted(name for name,entry in files.items() if entry["use"]=="database"):
            snapshot(source/name,output/name)
            databases.append({"name":name,"size":(output/name).stat().st_size,"sha256":checksum(output/name)})
        write(output/"database-manifest.json",{"files":databases})
        snapshot(push,output/PUSH)
        documents=[filename for filename,_ in DOCUMENTS.values()]
        for name in (SESSIONS,*documents):
            if name in files:shutil.copyfile(source/name,output/name)
        for folder in KINDS:
            original=media_directory(source,folder)
            if original.is_dir():shutil.copytree(original,output/original.name)
        write(output/"media-manifest.json",media_inventory(output,checksum(output/"database-manifest.json")))
        write(output/"volume-inventory.json",{"format":1,"write_frozen":True,
            "files":{**files,**{name:{"absent":True} for name in documents if name not in files}}})
        for name,entry in files.items():
            if entry["use"] in ("telegram_drafts","document","media") and checksum(output/name)!=entry["sha256"]:raise RuntimeError("Copy differs from the volume: "+name)
        if volume(source)!={name:{"size":entry["size"],"sha256":entry["sha256"]} for name,entry in files.items()}:
            raise RuntimeError("The volume changed while it was copied; a writer is still running")
        write(output/"freeze-receipt.json",{"import_id":ident,"database_manifest_sha256":checksum(output/"database-manifest.json"),
            "volume_inventory_sha256":checksum(output/"volume-inventory.json"),"writer_shutdown_confirmed":True,
            "stable_inventory_confirmed":True,"old_deployments_drained":True,"operator_review_reference":str(review).strip()})
        write(output/"cutover-bundle.json",{"format":1,"import_id":ident,"release_sha":release_sha,
            "members":{name:checksum(output/name) for name in REQUIRED_FILES}})
        digest=checksum(output/"cutover-bundle.json")
        seal(output)
        inspect_bundle(output,digest)
    except BaseException:
        discard(output)
        raise
    counts={}
    for entry in files.values():counts[entry["use"]]=counts.get(entry["use"],0)+1
    return digest,ident,{"databases":len(databases),"volume_files":counts,"push_snapshot_sha256":checksum(output/PUSH)}


def main():
    if os.getenv("KURTEX_MAINTENANCE_MODE")!="on":raise RuntimeError("Only while the old application is stopped with KURTEX_MAINTENANCE_MODE=on")
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--source",type=Path,required=True,help="volume of the old application")
    p.add_argument("--push",type=Path,required=True,help="copy of the mobile push database")
    p.add_argument("--output",type=Path,required=True,help="new folder outside the volume")
    p.add_argument("--release-sha",required=True,help="commit that the new services will run")
    p.add_argument("--writers-stopped",action="store_true",help="you checked that bot, API, jobs and push are stopped")
    p.add_argument("--deployments-drained",action="store_true",help="you checked that no old deployment is running")
    p.add_argument("--review",required=True,help="where this check is written down")
    p.add_argument("--archive-only",action="append",default=[],metavar="FILE",help="a file that the new application does not need")
    p.add_argument("--settle",type=int,default=30,help="seconds between the two inventories")
    a=p.parse_args()
    if a.settle<10:p.error("--settle needs at least 10 seconds")
    try:
        digest,ident,summary=build(a.source,a.push,a.output,release_sha=a.release_sha,review=a.review,archive_only=a.archive_only,
            settle=a.settle,writers_stopped=a.writers_stopped,deployments_drained=a.deployments_drained)
    except (ValueError,RuntimeError,sqlite3.Error) as exc:raise SystemExit("No bundle was made: "+str(exc))
    print("[FINAL BUNDLE] "+json.dumps({"import_id":ident,"bundle_sha256":digest,**summary},sort_keys=True),flush=True)


if __name__=="__main__":main()
