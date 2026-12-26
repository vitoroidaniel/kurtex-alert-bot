"""Verify PostgreSQL repository read contracts on the same real backup data.

No generated records, mutation calls or external integrations. These checks
operate only inside the disposable native rehearsal database.
"""
import json
from contextlib import closing
from pathlib import Path
import sqlite3

from backend.infrastructure.case_runtime_schema import prepare as prepare_cases
from backend.infrastructure.core_runtime_schema import prepare as prepare_core
from backend.core.case_snapshot import normalize
from backend.core.app_time import chicago_date_str
from backend.infrastructure.fleet_sheet_runtime_schema import prepare as prepare_sheets
from backend.infrastructure.postgres_case_reader import PostgresCaseReader
from backend.infrastructure.postgres_smart_lists import PostgresSmartLists
from backend.infrastructure.postgres_fleet_sheets import PostgresFleetSheets
from backend.infrastructure.media_layout import ai_directory


def verify(pg, root, suffix, *, final_import=False, ci=False):
    domain="kurtex_domain_"+suffix
    sheets="kurtex_sheets_"+suffix
    prepare_cases(pg,domain,root)
    prepare_core(pg,"kurtex_core_"+suffix,root)
    prepare_sheets(pg,sheets)
    cases=PostgresCaseReader(pg,domain)
    smart=PostgresSmartLists(pg,sheets)
    fleet=PostgresFleetSheets(pg,sheets)
    root=Path(root)
    result={}
    with closing(sqlite3.connect((root/"kurtex.sqlite3").resolve().as_uri()+"?mode=ro&immutable=1",uri=True)) as source:
        source.row_factory=sqlite3.Row
        original={str(r["id"]):json.loads(r["data_json"]) for r in source.execute("SELECT id,data_json FROM cases")}
        cursor=None
        seen=set()
        while True:
            page=cases.page(after=cursor,limit=100)
            for case in page["cases"]:
                cid=str(case["id"])
                if cid in seen or original.get(cid)!=case:
                    raise ValueError("Case page reconciliation failed")
                seen.add(cid)
            cursor=page["next_cursor"]
            if cursor is None:
                break
        if seen!=set(original):
            raise ValueError("Case pagination coverage mismatch")
        result["case_reader"]={"verified":True,"cases":len(seen)}
        # Compare the native indexed board reader with the original canonical
        # visibility rules, using only the existing source records.
        expected_board=[c for raw in original.values() if (c:=normalize(raw)).get("status")=="reported"
                        and not c.get("board_hidden") and not c.get("closed_at")
                        and chicago_date_str(c.get("reported_at")) >= "2026-10-12"]
        actual_board=cases.board_snapshot("reconciliation","read-only")["cases"]
        if {str(c["id"]):c for c in actual_board}!={str(c["id"]):c for c in expected_board}:
            raise ValueError("Native board visibility or record reconciliation failed")
        result["board_reader"]={"verified":True,"cases":len(actual_board)}
        rows=source.execute("SELECT id,columns_json,revision FROM fleet_sheets WHERE archived=0 ORDER BY name,id").fetchall()
        listing=fleet.list_sheets()
        if [r["id"] for r in rows]!=[r["id"] for r in listing]:
            raise ValueError("Fleet Sheets catalog mismatch")
        count=0
        for sheet in rows:
            sid=sheet["id"]
            expected=source.execute("SELECT id,revision,values_json FROM fleet_sheet_rows WHERE sheet_id=? ORDER BY position,id",(sid,)).fetchall()
            offset=0
            actual=[]
            while offset<len(expected) or offset==0:
                detail=fleet.detail(sid,offset,100)
                if detail["total"]!=len(expected) or detail["sheet"]["revision"]!=sheet["revision"]:
                    raise ValueError("Fleet Sheets page revision/count mismatch")
                if detail["sheet"]["columns"]!=json.loads(sheet["columns_json"]):
                    raise ValueError("Fleet Sheets column mismatch")
                actual.extend((r["id"],r["revision"],r["stored_values"]) for r in detail["rows"])
                if not detail["rows"] or len(actual)>=len(expected):
                    break
                offset+=len(detail["rows"])
            if actual!=[(r["id"],r["revision"],json.loads(r["values_json"])) for r in expected]:
                raise ValueError("Fleet Sheets values, revision or order mismatch")
            expected_cursor=source.execute("SELECT COALESCE(MAX(id),0) FROM fleet_sheet_audit WHERE sheet_id=?",(sid,)).fetchone()[0]
            if fleet.sync_cursor(sid)!=expected_cursor:
                raise ValueError("Fleet Sheets audit cursor mismatch")
            count+=len(expected)
        result["fleet_sheet_reader"]={"verified":True,"active_sheets":len(rows),"rows":count}
    with closing(sqlite3.connect((root/"kurtex-smart-lists.sqlite3").resolve().as_uri()+"?mode=ro&immutable=1",uri=True)) as source:
        source.row_factory=sqlite3.Row
        expected=source.execute("SELECT id,fields FROM lists WHERE archived=0 ORDER BY rowid").fetchall()
        if [r["id"] for r in expected]!=[r["id"] for r in smart.list_all()]:
            raise ValueError("Smart Lists order mismatch")
        count=0
        for row in expected:
            sid=row["id"]
            item,entries=smart.get_list_with_entries(sid)
            if item["fields"]!=json.loads(row["fields"]):
                raise ValueError("Smart Lists column mismatch")
            rows=source.execute("SELECT id,values_json,updated_at FROM entries WHERE list_id=? ORDER BY updated_at DESC,id DESC",(sid,)).fetchall()
            if entries!=[{"id":r["id"],"values":json.loads(r["values_json"]),"updated_at":r["updated_at"]} for r in rows]:
                raise ValueError("Smart Lists entry mismatch")
            count+=len(rows)
        result["smart_list_reader"]={"verified":True,"active_lists":len(expected),"entries":count}
    # Construct the real route groups without starting a server or inventing
    # an account/session. All repository connections are database-read-only.
    from backend.core.role_policy import ROLE_PERMISSION_DEFAULTS, ROLE_PERMISSION_PAGES
    from backend.infrastructure.native_services import NativeServices
    from api.native_app import create_rehearsal_app

    class ReadOnlyMedia:
        def put_blob(self,raw):
            raise PermissionError("Rehearsal media writes are disabled")

        def read_blob(self,digest):
            import hashlib,re
            if not re.fullmatch(r"[a-f0-9]{64}",digest):
                raise ValueError("Invalid media digest")
            path=ai_directory(root)/digest
            if not path.is_file() or path.is_symlink():
                raise FileNotFoundError("Verified media object is unavailable")
            raw=path.read_bytes()
            if hashlib.sha256(raw).hexdigest()!=digest:
                raise ValueError("Media checksum mismatch")
            return raw

    compose=NativeServices.from_final_import if final_import else NativeServices.from_rehearsal
    extra={"ci":ci} if final_import else {}
    services=compose(pg,suffix,media=ReadOnlyMedia(),
        permission_defaults=ROLE_PERMISSION_DEFAULTS,pages=ROLE_PERMISSION_PAGES,**extra)
    app=create_rehearsal_app(services)
    result["native_route_composition"]={
        "registered_routes":len(list(app.url_map.iter_rules())),
        "read_only":True,
        "authenticated_requests_exercised":False,
        "application_ready":False,
    }
    return result
