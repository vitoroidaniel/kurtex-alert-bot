"""PostgreSQL-backed Live Board ordering and configuration reads.

Uses the migrated core kv_state and case tables. All order changes are
versioned, validate lane membership, and commit with the board watermark.
No SQLite fallback.
"""
import json
import re
from psycopg import sql
from backend.core.app_time import utc_now
from backend.infrastructure.postgres_case_persistence import CasePersistence
from backend.core.board_lane_rules import BUILTIN_STAGES, _sanitize_custom_lanes
from backend.core.expense_options import EXPENSE_TYPES_KEY, MANAGERS, _sanitize_expense_types, change_options
from backend.core.issue_categories import DEFAULT_ISSUE_CATEGORIES, _sanitize_issue_categories

ORDER = "workspace_manual_order_v1"
CUSTOM = "workspace_custom_lanes_v1"
DELETED = "workspace_deleted_builtin_lanes_v1"
LABELS = "workspace_lane_labels_v1"
COLORS = "workspace_lane_colors_v1"
CATEGORIES = "workspace_issue_categories_v1"
KEYS = (ORDER, CUSTOM, DELETED, LABELS, COLORS, CATEGORIES, EXPENSE_TYPES_KEY)
BUILTIN_NAMES = dict(zip(BUILTIN_STAGES, ("JBS Plant", "Meijer", "Dealer / Shop", "Monitoring", "To Yard", "At Yard", "Test")))


def lock_board(conn, core, *, shared=False):
    statement = "SELECT pg_advisory_xact_lock_shared(hashtextextended(%s,0))" if shared else "SELECT pg_advisory_xact_lock(hashtextextended(%s,0))"
    conn.execute(statement, (core + ":board-order",))


def allowed_stages_in_transaction(conn, core):
    rows = conn.execute(sql.SQL("SELECT key,data_json FROM {} WHERE key=ANY(%s)").format(sql.Identifier(core,"kv_state")),
                        ([CUSTOM, DELETED],)).fetchall()
    values = {row["key"]: json.loads(row["data_json"]) for row in rows}
    deleted = values.get(DELETED, [])
    if not isinstance(deleted,list):
        raise ValueError("Invalid deleted lane configuration")
    return {""} | (set(BUILTIN_STAGES) - set(deleted)) | {item["id"] for item in _sanitize_custom_lanes(values.get(CUSTOM, []))}

AGENT = re.compile(r"agent_workflow:agent:[0-9]{1,20}")
LABEL = re.compile(r"(?:agent:[0-9]{1,20}|legacy:.{1,48}|[a-z0-9_]{1,40})")


class OrderConflict(RuntimeError):
    pass


class PostgresBoardConfiguration:
    def __init__(self, pg, domain, core):
        if not re.fullmatch(r"kurtex_domain_[a-f0-9]{32}", domain) or core != "kurtex_core_" + domain.removeprefix("kurtex_domain_"):
            raise ValueError("Matching native case and core schemas required")
        self.pg = pg
        self.cases = sql.Identifier(domain, "cases")
        self.persistence = CasePersistence(domain, core)
        self.core = core
        self.state = sql.Identifier(core, "kv_state")
        self.meta = sql.Identifier(core, "meta")
        self.lock_key = core + ":board-order"

    def _records(self, conn):
        rows = conn.execute(sql.SQL("SELECT key,version,data_json FROM {} WHERE key=ANY(%s)").format(self.state),
                            (list(KEYS),)).fetchall()
        return {row["key"]: (int(row["version"]), json.loads(row["data_json"])) for row in rows}

    @staticmethod
    def _order(records):
        version, groups = records.get(ORDER, (0, {}))
        if not isinstance(groups, dict):
            raise ValueError("Stored board order is invalid")
        return {"version": version, "groups": groups}

    def snapshot(self):
        with self.pg.transaction(read_only=True) as conn:
            records = self._records(conn)
        return self._snapshot(records)

    def _snapshot(self, records):
        def value(key, default):
            return records.get(key, (0, default))[1]
        labels, colors = value(LABELS, {}), value(COLORS, {})
        deleted = value(DELETED, [])
        if not isinstance(labels, dict) or not isinstance(colors, dict) or not isinstance(deleted, list):
            raise ValueError("Stored board configuration is invalid")
        return {
            "order": self._order(records),
            "custom_lanes": _sanitize_custom_lanes(value(CUSTOM, [])),
            "deleted_builtin_lanes": list(dict.fromkeys(x for x in deleted if isinstance(x, str) and x in BUILTIN_STAGES)),
            "lane_labels": {k: " ".join(str(v or "").split())[:40] for k,v in labels.items()
                            if LABEL.fullmatch(k) and " ".join(str(v or "").split())},
            "lane_colors": {k: str(v).strip() for k,v in colors.items()
                            if LABEL.fullmatch(k) and re.fullmatch(r"#[0-9a-fA-F]{6}", str(v or "").strip())},
            "expense_types": _sanitize_expense_types(value(EXPENSE_TYPES_KEY, None)),
            "issue_categories": _sanitize_issue_categories(value(CATEGORIES, list(DEFAULT_ISSUE_CATEGORIES))),
        }

    def _store(self, conn, key, version, value):
        conn.execute(sql.SQL("INSERT INTO {} (key,version,data_json) VALUES(%s,%s,%s) "
                             "ON CONFLICT(key) DO UPDATE SET version=excluded.version,data_json=excluded.data_json").format(self.state),
                     (key, version, json.dumps(value, ensure_ascii=False, separators=(",", ":"))))

    def _bump(self, conn):
        conn.execute(sql.SQL("INSERT INTO {} AS current_meta (key,value) VALUES('cases_version','1') "
                             "ON CONFLICT(key) DO UPDATE SET value=(current_meta.value::bigint+1)::text").format(self.meta))

    def _persist(self, conn, version, groups):
        self._store(conn, ORDER, version, groups)
        self._bump(conn)
        return {"version": version, "groups": groups}

    def allowed_stages(self):
        with self.pg.transaction(read_only=True) as conn:
            return allowed_stages_in_transaction(conn, self.core)

    def change_lane(self, method, data, *, actor):
        if actor.get("role") not in ("super_admin","developer"):
            raise PermissionError("Only managers and developers can edit board lanes.")
        if not isinstance(data,dict):
            raise ValueError("Invalid lane payload.")
        raw_id = str(data.get("lane_id") or "").strip()
        lane_id = raw_id.removeprefix("stage:")
        name = " ".join(str(data.get("name") or "").split())[:40]
        color = str(data.get("color") or "").strip()
        valid_color = color if re.fullmatch(r"#[0-9a-fA-F]{6}",color) else ""
        reset = bool(data.get("reset"))
        with self.pg.transaction() as conn:
            lock_board(conn,self.core)
            records = self._records(conn)
            board = self._snapshot(records)
            lanes, deleted = board["custom_lanes"], board["deleted_builtin_lanes"]
            labels, colors = board["lane_labels"], board["lane_colors"]
            def store(key,value):
                version = records.get(key,(0,None))[0]+1
                self._store(conn,key,version,value)
                records[key] = (version,value)
            def rename_builtin(key):
                if reset:
                    labels.pop(key,None)
                else:
                    labels[key] = name
                store(LABELS,labels)
                if reset or data.get("color") is not None:
                    if valid_color and not reset:
                        colors[key] = valid_color
                    else:
                        colors.pop(key,None)
                    store(COLORS,colors)
            if method == "POST":
                if not name:
                    raise ValueError("Enter a lane name.")
                slug = re.sub(r"[^a-z0-9]+","_",name.lower()).strip("_")[:28] or "lane"
                restored = next((key for key in deleted if key == slug or BUILTIN_NAMES[key].casefold() == name.casefold()),None)
                if restored:
                    deleted.remove(restored)
                    store(DELETED,deleted)
                    labels[restored] = name
                    colors[restored] = valid_color or "#7c3aed"
                    store(LABELS,labels)
                    store(COLORS,colors)
                    entry = {"id":restored,"name":name,"color":colors[restored]}
                else:
                    if len(lanes)>=25:
                        raise ValueError("Custom lane limit reached (25). Delete an unused lane first.")
                    base = ("custom_"+slug)[:36]
                    used = set(BUILTIN_STAGES) | {item["id"] for item in lanes}
                    candidate, suffix = base,2
                    while candidate in used:
                        candidate = f"{base[:32]}_{suffix}"
                        suffix += 1
                    entry = {"id":candidate,"name":name,"color":valid_color or "#7c3aed",
                             "created_by":str(actor["id"]),"created_at":utc_now().isoformat(timespec="seconds")}
                    lanes.append(entry)
                    store(CUSTOM,lanes)
                result = {"lane":entry}
            elif method == "PATCH":
                if not reset and not name:
                    raise ValueError("Enter a lane name.")
                custom = next((item for item in lanes if item["id"]==lane_id),None)
                if custom:
                    if reset:
                        raise ValueError("Enter a new name for this custom lane.")
                    custom["name"] = name
                    if data.get("color") is not None:
                        custom["color"] = valid_color or "#7c3aed"
                    store(CUSTOM,lanes)
                    result = {"lane_id":raw_id,"name":name,"color":custom["color"]}
                else:
                    if not LABEL.fullmatch(lane_id):
                        raise LookupError("Lane not found or cannot be renamed.")
                    rename_builtin(lane_id)
                    result = {"lane_id":raw_id,"name":"" if reset else name,"color":colors.get(lane_id,"")}
            elif method == "RESTORE":
                deleted = [item for item in deleted if lane_id and item != lane_id]
                store(DELETED,deleted)
                result = {}
            elif method == "DELETE":
                if not lane_id:
                    raise ValueError("Choose a valid workflow lane to delete.")
                if lane_id in BUILTIN_STAGES:
                    if lane_id not in deleted:
                        deleted.append(lane_id)
                    store(DELETED,deleted)
                else:
                    remaining = [item for item in lanes if item["id"] != lane_id]
                    if len(remaining)==len(lanes):
                        raise LookupError("Lane not found.")
                    lanes = remaining
                    store(CUSTOM,lanes)
                # Lock affected cases in a deterministic order and update only
                # their stage and history. Preserve financial/child projections.
                rows = conn.execute(sql.SQL("SELECT id,data_json FROM {} WHERE board_stage=%s ORDER BY id FOR UPDATE").format(self.cases),(lane_id,)).fetchall()
                stamp = utc_now().isoformat()
                for row in rows:
                    case = json.loads(row["data_json"])
                    if str(case.get("id")) != row["id"] or str(case.get("board_stage") or "") != lane_id:
                        raise ValueError("Case projection mismatch; lane deletion aborted.")
                    case["board_stage"] = ""
                    case["updated_at"] = stamp
                    case.pop("_board_move_undo",None)
                    case.setdefault("workspace_history",[]).append({"action":"stage","from":lane_id,"to":"",
                        "author":str(actor.get("name") or ""),"author_id":str(actor["id"]),"created_at":stamp})
                    conn.execute(sql.SQL("UPDATE {} SET board_stage='',updated_at=%s,data_json=%s WHERE id=%s").format(self.cases),
                                 (stamp,json.dumps(case,ensure_ascii=False,allow_nan=False,separators=(",",":")),row["id"]))
                    self.persistence.append_event(conn,case,"lane_deleted",actor["id"],actor.get("name",""))
                order = self._order(records)
                key = "agent_workflow:stage:"+lane_id
                if key in order["groups"]:
                    order["groups"].pop(key)
                    store(ORDER,order["groups"])
                result = {"moved_cases":len(rows)}
            else:
                raise ValueError("Invalid lane update.")
            self._bump(conn)
            return {**result,"custom_lanes":lanes,"deleted_builtin_lanes":deleted,"lane_labels":labels,"lane_colors":colors}

    def expense_types(self):
        with self.pg.transaction(read_only=True) as conn:
            row=conn.execute(sql.SQL("SELECT data_json FROM {} WHERE key=%s").format(self.state),
                             (EXPENSE_TYPES_KEY,)).fetchone()
            return _sanitize_expense_types(json.loads(row["data_json"]) if row else None)

    def change_expense_types(self, method, data, actor):
        if actor.get("role") not in MANAGERS:
            raise PermissionError("Manager or developer access required.")
        if not isinstance(data,dict):
            raise ValueError("Invalid expense options.")
        with self.pg.transaction() as conn:
            lock_board(conn,self.core)
            version,raw=self._records(conn).get(EXPENSE_TYPES_KEY,(0,None))
            result=change_options(_sanitize_expense_types(raw),method,data)
            self._store(conn,EXPENSE_TYPES_KEY,version+1,result)
            self._bump(conn)
            return result

    def change_categories(self, method, data, *, actor):
        if actor.get("role") not in ("super_admin", "developer"):
            raise PermissionError("Only managers and developers can customize issue categories.")
        if not isinstance(data, dict):
            raise ValueError("Invalid category payload.")
        def name(value):
            return " ".join(str(value or "").split()).strip()[:64]
        with self.pg.transaction() as conn:
            conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))", (self.lock_key,))
            version, raw = self._records(conn).get(CATEGORIES, (0, list(DEFAULT_ISSUE_CATEGORIES)))
            current = _sanitize_issue_categories(raw)
            if method == "PUT" and isinstance(data.get("categories"), list):
                current = _sanitize_issue_categories(data["categories"])
            elif method == "POST":
                value = name(data.get("name"))
                if not value:
                    raise ValueError("Enter a category name.")
                if any(c.casefold() == value.casefold() for c in current):
                    raise ValueError("That category already exists.")
                if len(current) >= 40:
                    raise ValueError("Category limit reached (40).")
                index = len(current) - 1 if current and current[-1].lower() in ("other / general", "other", "general") else len(current)
                current.insert(index, value)
            elif method == "PATCH":
                old, new = name(data.get("old_name")), name(data.get("new_name") or data.get("name"))
                if not old or not new:
                    raise ValueError("Enter a valid category name.")
                current = [new if c.casefold() == old.casefold() else c for c in current]
            elif method == "DELETE":
                target = name(data.get("name"))
                if not target:
                    raise ValueError("Choose a category to delete.")
                current = [c for c in current if c.casefold() != target.casefold()]
                if not current:
                    raise ValueError("At least one category must remain in the list.")
            else:
                raise ValueError("Invalid category update.")
            cleaned = _sanitize_issue_categories(current)
            self._store(conn, CATEGORIES, version+1, cleaned)
            self._bump(conn)
            return cleaned

    def save_order(self, group, ids, expected_version, *, actor):
        if actor.get("role") not in ("agent", "super_admin", "developer"):
            raise PermissionError("Access denied.")
        if not isinstance(group, str) or len(group)>100:
            raise ValueError("Invalid board column.")
        if not isinstance(ids, list) or len(ids)>500 or any(not isinstance(i,str) or not 1<=len(i)<=100 for i in ids):
            raise ValueError("Choose up to 500 valid case IDs.")
        if len(set(ids)) != len(ids):
            raise ValueError("The card order has repeated case IDs.")
        if type(expected_version) is not int or expected_version<0:
            raise ValueError("Invalid order version.")
        with self.pg.transaction() as conn:
            conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))", (self.lock_key,))
            records = self._records(conn)
            stages = allowed_stages_in_transaction(conn,self.core) - {""}
            stage = group.removeprefix("agent_workflow:stage:") if group.startswith("agent_workflow:stage:") else None
            agent = group.removeprefix("agent_workflow:agent:") if AGENT.fullmatch(group) else None
            if agent is None and stage not in stages:
                raise ValueError("Invalid board column.")
            order = self._order(records)
            if order["version"] != expected_version:
                raise OrderConflict("Another agent changed the board order. Refresh and retry.")
            if ids:
                rows = conn.execute(sql.SQL("SELECT id,status,agent_id,closed_at,data_json FROM {} "
                                             "WHERE id=ANY(%s) ORDER BY id FOR UPDATE").format(self.cases),(ids,)).fetchall()
                if len(rows)!=len(ids):
                    raise ValueError("A case was removed or is no longer available. Refresh the board.")
                for row in rows:
                    case = json.loads(row["data_json"])
                    if row["status"]!="reported" or row["closed_at"] or case.get("closed_at") or case.get("board_hidden"):
                        raise ValueError("The board contains a closed or inactive case. Refresh and retry.")
                    if (case.get("is_test") or case.get("is_testing")) and actor["role"]!="developer":
                        raise PermissionError("Access denied.")
                    actual_stage = str(case.get("board_stage") or "")
                    if (stage is not None and actual_stage!=stage) or (agent is not None and (actual_stage or str(row["agent_id"])!=agent)):
                        raise ValueError("A case moved to another column. Refresh and retry.")
            order["groups"][group] = ids
            return self._persist(conn, expected_version+1, order["groups"])

    def reset_order(self, *, actor):
        if actor.get("role") not in ("super_admin", "developer"):
            raise PermissionError("Only managers and developers can reset board card ordering.")
        with self.pg.transaction() as conn:
            conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))", (self.lock_key,))
            version = self._order(self._records(conn))["version"]
            return self._persist(conn, version+1, {})
