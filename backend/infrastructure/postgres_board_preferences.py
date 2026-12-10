"""Native Live Board preference and shared-view transactions.

Personal settings and shared views commit together, with a consistent lock
order. Never reinitialize a corrupt stored document or overwrite another owner.
"""
import json
from datetime import datetime,timezone
from psycopg import sql
from backend.infrastructure.postgres_account_state import PostgresAccountState
from backend.core.workspace_preference_rules import (
    _sanitize_workspace_board_prefs,_sanitize_saved_view_item,
    _WORKSPACE_BOARD_BOOL_FIELDS,_WORKSPACE_TOOLBAR_KEYS,
)
SHARED_KEY="workspace_shared_views"

class PostgresBoardPreferences(PostgresAccountState):
    def __init__(self,pg,schema):
        super().__init__(pg,schema)
        self.shared=sql.Identifier(schema,"kv_state")
        self.lock_key=schema+":shared-workspace-views"

    def _shared(self,conn):
        row=conn.execute(sql.SQL("SELECT data_json FROM {} WHERE key=%s").format(self.shared),(SHARED_KEY,)).fetchone()
        if not row:
            return []
        raw=json.loads(row["data_json"])
        if not isinstance(raw,list):
            raise ValueError("Malformed shared views")
        out=[]
        seen=set()
        for item in raw:
            clean=_sanitize_saved_view_item(item)
            if clean and clean["id"] not in seen and clean["filters"].get("shared"):
                out.append(clean)
                seen.add(clean["id"])
        return out[:40]

    def _save_shared(self,conn,views):
        conn.execute(sql.SQL("INSERT INTO {} AS current_state (key,version,data_json) VALUES(%s,1,%s) "
                             "ON CONFLICT(key) DO UPDATE SET version=current_state.version+1,data_json=excluded.data_json")
                     .format(self.shared),(SHARED_KEY,json.dumps(views,ensure_ascii=False,separators=(",",":"))))

    def _lock_user(self,conn,uid):
        stamp=datetime.now(timezone.utc).isoformat()
        conn.execute(sql.SQL("INSERT INTO {} (user_id,data_json,updated_at) VALUES(%s,'{{}}',%s) ON CONFLICT(user_id) DO NOTHING")
                     .format(self.preferences),(uid,stamp))
        return self._decode(conn.execute(sql.SQL("SELECT data_json FROM {} WHERE user_id=%s FOR UPDATE")
                                          .format(self.preferences),(uid,)).fetchone()["data_json"])

    def _save_user(self,conn,uid,data):
        conn.execute(sql.SQL("UPDATE {} SET data_json=%s,updated_at=%s WHERE user_id=%s")
                     .format(self.preferences),(json.dumps(data,ensure_ascii=False,separators=(",",":")),
                                                datetime.now(timezone.utc).isoformat(),uid))

    def get_shared_workspace_views(self,data_dir=None):
        with self.pg.transaction(read_only=True) as conn:
            return self._shared(conn)

    def get_workspace_board_prefs(self,user_id,data_dir=None):
        uid=self._uid(user_id)
        with self.pg.transaction(read_only=True) as conn:
            conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
            row=conn.execute(sql.SQL("SELECT data_json FROM {} WHERE user_id=%s").format(self.preferences),(uid,)).fetchone()
            data=self._decode(row["data_json"]) if row else {}
            return dict(_sanitize_workspace_board_prefs(data.get("workspace_board")),shared_views=self._shared(conn))

    def save_workspace_board_prefs(self,user_id,payload,data_dir=None,*,owner_name=""):
        uid=self._uid(user_id)
        if not isinstance(payload,dict):
            raise ValueError("Invalid preferences")
        with self.pg.transaction() as conn:
            conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))",(self.lock_key,))
            data=self._lock_user(conn,uid)
            prefs=_sanitize_workspace_board_prefs(data.get("workspace_board"))
            if payload.get("reset") is True:
                prefs=_sanitize_workspace_board_prefs({})
            else:
                for key in (*_WORKSPACE_BOARD_BOOL_FIELDS,"board_view","board_zoom","collapsed_lanes",
                            "expanded_lanes","lane_order","watchlist_ids","saved_views","active_view_id"):
                    if key in payload:
                        prefs[key]=payload[key]
                patch=payload.get("toolbar_visibility")
                if isinstance(patch,dict):
                    for key in _WORKSPACE_TOOLBAR_KEYS:
                        if key in patch:
                            prefs["toolbar_visibility"][key]=bool(patch[key])
                prefs=_sanitize_workspace_board_prefs(prefs)
            views=self._shared(conn)
            if "saved_views" in payload or payload.get("reset") is True:
                others=[v for v in views if str(v.get("owner_id") or "")!=uid]
                reserved={v["id"] for v in others}
                own=[]
                for item in prefs["saved_views"]:
                    clean=_sanitize_saved_view_item(item,owner_id=uid,owner_name=owner_name)
                    if clean and clean["filters"].get("shared"):
                        if clean["id"] in reserved:
                            raise ValueError("Shared view ID belongs to another owner")
                        own.append(clean)
                if len(own)+len(others)>40:
                    raise ValueError("Shared view capacity reached")
                views=own+others
                self._save_shared(conn,views)
            data["workspace_board"]=prefs
            self._save_user(conn,uid,data)
            return dict(prefs,shared_views=views)

    def manage_shared_workspace_view(self,view_id,*,actor_id,is_manager=False,delete=False,updates=None,data_dir=None):
        uid=self._uid(actor_id)
        with self.pg.transaction() as conn:
            conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))",(self.lock_key,))
            views=self._shared(conn)
            target=next((v for v in views if v["id"]==view_id),None)
            if target is None:
                return "not_found",views
            owner=str(target.get("owner_id") or "")
            if owner!=uid and not is_manager:
                return "forbidden",views
            if not owner:
                raise ValueError("Shared view has no owner")
            clean=None
            if not delete:
                patch=updates if isinstance(updates,dict) else {}
                candidate={**target,**{k:patch[k] for k in ("name","filters","pin_to_toolbar") if k in patch}}
                clean=_sanitize_saved_view_item(candidate,owner_id=owner,owner_name=target.get("owner_name",""))
                if not clean:
                    return "invalid",views
            next_views=[v for v in views if v["id"]!=view_id] if delete or not clean["filters"].get("shared") else [
                clean if v["id"]==view_id else v for v in views]
            data=self._lock_user(conn,owner)
            prefs=_sanitize_workspace_board_prefs(data.get("workspace_board"))
            if delete:
                prefs["saved_views"]=[v for v in prefs["saved_views"] if v["id"]!=view_id]
                if prefs["active_view_id"]==view_id:
                    prefs["active_view_id"]=""
            else:
                copy={k:v for k,v in clean.items() if k not in ("owner_id","owner_name")}
                prefs["saved_views"]=[copy if v["id"]==view_id else v for v in prefs["saved_views"]]
            data["workspace_board"]=prefs
            self._save_user(conn,owner,data)
            self._save_shared(conn,next_views)
            return "ok",next_views
