"""PostgreSQL case-note mutations on isolated, verified migration schemas.

The caller must enforce authenticated page access and CSRF and pass the current
workspace revision and authenticated actor. This repository is not routed into
the production application. The existing shared case-event sequence must exist.
"""
import hmac
import json
import re
import uuid
from datetime import datetime, timezone

from psycopg import sql

from backend.infrastructure.postgres_case_expenses import CaseConflict, encoded


class PostgresCaseNotes:
    def __init__(self, pg, schema, core_schema, *, revision, is_maintenance_report):
        if not re.fullmatch(r"kurtex_domain_[a-f0-9]{32}", schema):
            raise ValueError("Only isolated case rehearsal schemas are supported")
        if not re.fullmatch(r"kurtex_core_[a-f0-9]{32}", core_schema):
            raise ValueError("Only isolated core rehearsal schemas are supported")
        if schema.removeprefix("kurtex_domain_") != core_schema.removeprefix("kurtex_core_"):
            raise ValueError("Case and core schemas must belong to the same import")
        self.pg = pg
        self.cases = sql.Identifier(schema, "cases")
        self.notes = sql.Identifier(schema, "case_notes")
        self.events = sql.Identifier(schema, "case_events")
        self.event_seq = sql.Identifier(schema, "case_event_write_id_seq")
        self.meta = sql.Identifier(core_schema, "meta")
        self.users = sql.Identifier(core_schema, "users")
        self.notifications = sql.Identifier(core_schema, "notifications")
        self.revision = revision
        self.is_maintenance_report = is_maintenance_report

    def _mentions(self, conn, body):
        found = {x.casefold() for x in re.findall(r"(?<!\w)@([\w.-]{2,40})", body)}
        if not found:
            return []
        users = conn.execute(sql.SQL("SELECT id,name,username FROM {}").format(self.users)).fetchall()
        result = []
        for user in users:
            name = str(user["name"] or "").strip()
            username = str(user["username"] or "").lstrip("@").strip().casefold()
            tokens = (username, name.casefold(), re.sub(r"\s+", "_", name).casefold(),
                      name.split()[0].casefold() if name else "")
            if any(t and t in found for t in tokens):
                result.append({"id": str(user["id"]), "name": user["name"]})
        return result

    def mutate(self, case_id, actor, action, *, expected_revision, text="", note_id="",
               reply_to_id="", file_ids=None, pinned=None):
        if not isinstance(case_id, str) or not 1 <= len(case_id) <= 160:
            raise ValueError("Invalid case ID")
        if not isinstance(expected_revision, str) or not re.fullmatch(r"[a-f0-9]{64}", expected_revision):
            raise ValueError("Current revision required")
        if action not in ("note", "note_edit", "note_delete", "note_pin"):
            raise ValueError("Unknown note operation")
        if not isinstance(text, str) or len(text) > 50000:
            raise ValueError("Invalid note body")
        if not isinstance(note_id, str) or not isinstance(reply_to_id, str):
            raise ValueError("Invalid note identifier")
        if file_ids is None:
            file_ids = []
        if not isinstance(file_ids, list) or any(not isinstance(x, str) or not x for x in file_ids):
            raise ValueError("Invalid attachments")
        if action == "note_pin" and type(pinned) is not bool:
            raise ValueError("Explicit pin state required")
        role = str(actor.get("role") or "").lower()
        actor_id = str(actor.get("id") or "")
        actor_name = str(actor.get("name") or "Agent")
        if not actor_id or role not in ("agent", "manager", "admin", "super_admin", "developer"):
            raise PermissionError("Not allowed to change case notes")

        with self.pg.transaction() as conn:
            row = conn.execute(sql.SQL("SELECT data_json FROM {} WHERE id=%s FOR UPDATE")
                               .format(self.cases), (case_id,)).fetchone()
            if not row:
                raise LookupError("Case not found")
            case = json.loads(row["data_json"])
            if str(case.get("id")) != case_id:
                raise ValueError("Stored case identity mismatch")
            if ((case.get("is_test") or case.get("is_testing")) and role != "developer"):
                raise PermissionError("Test case is read-only")
            if not self.is_maintenance_report(case) or case.get("closed_at") or case.get("status") not in ("open", "assigned", "reported"):
                raise ValueError("Case is not editable")
            if not hmac.compare_digest(self.revision(case), expected_revision):
                raise CaseConflict("Case changed; refresh before saving")
            stamp = datetime.now(timezone.utc).isoformat()
            notes = case.setdefault("workspace_notes", [])
            if not isinstance(notes, list):
                raise ValueError("Malformed stored notes")
            if action == "note":
                if not text.strip() and not file_ids:
                    raise ValueError("Comment must contain text or an attachment")
                available = {str(a.get("id")) for a in case.get("workspace_attachments", []) if isinstance(a, dict)}
                if not set(file_ids).issubset(available):
                    raise ValueError("Attachment no longer available")
                if reply_to_id and not any(
                    isinstance(n, dict) and n.get("id", "legacy-" + str(i)) == reply_to_id
                    and not n.get("deleted_at") for i, n in enumerate(notes)
                ):
                    raise ValueError("Replied-to comment is no longer available")
                note_id = uuid.uuid4().hex
                mentions = self._mentions(conn, text)
                note = {"id": note_id, "text": text, "author": actor_name,
                        "author_id": actor_id, "author_role": role, "created_at": stamp,
                        "reply_to_id": reply_to_id or None, "file_ids": list(file_ids),
                        "mentions": mentions, "pinned": False}
                notes.append(note)
                index = len(notes) - 1
                for mention in mentions:
                    if mention["id"] == actor_id:
                        continue
                    nid = "mention-" + uuid.uuid4().hex
                    notification = {"id": nid, "user": mention["id"], "kind": "mention",
                                    "title": actor_name + " mentioned you",
                                    "message": "In a Live Board case for unit " + str(case.get("unit_number") or "Unknown")[:70],
                                    "case_id": case_id, "seen": False, "created_at": stamp}
                    conn.execute(sql.SQL("INSERT INTO {} (id,user_key,created_at,seen,data_json) VALUES(%s,%s,%s,%s,%s)")
                                 .format(self.notifications), (nid, mention["id"], stamp, 0, encoded(notification)))
            else:
                index = next((i for i, n in enumerate(notes) if isinstance(n, dict)
                              and n.get("id", "legacy-" + str(i)) == note_id), -1)
                if index < 0:
                    raise LookupError("Comment not found")
                note = notes[index]
                if note.get("deleted_at"):
                    raise ValueError("Comment already deleted")
                privileged = role in ("developer", "super_admin")
                own = bool(note.get("author_id")) and str(note["author_id"]) == actor_id
                if action in ("note_edit", "note_delete") and not (own or privileged):
                    raise PermissionError("Only your own comments can be edited or deleted")
                if action == "note_pin" and not (privileged or str(case.get("agent_id")) == actor_id):
                    raise PermissionError("Only assigned agent or privileged actor can pin")
                if action == "note_edit":
                    if not text.strip() and not note.get("file_ids"):
                        raise ValueError("Comment must contain text or an attachment")
                    note.update(text=text, edited_at=stamp)
                elif action == "note_delete":
                    note.update(text="", file_ids=[], deleted_at=stamp, deleted_by=actor_name, pinned=False)
                else:
                    note["pinned"] = pinned

            history = {"action": action, "author": actor_name, "author_id": actor_id,
                       "note_id": note_id, "created_at": stamp,
                       "preview": str(note.get("text") or "").strip()[:140]}
            if action == "note_pin":
                history["pinned"] = pinned
            if action == "note" and file_ids:
                history["file_count"] = len(file_ids)
            case.setdefault("workspace_history", []).append(history)
            case["updated_at"] = stamp
            count = sum(1 for n in notes if isinstance(n, dict) and not n.get("deleted_at"))
            normalized_id = str(note.get("id") or f"legacy-{case_id}-{index}")
            # Do not permit an existing note ID to be reassigned to another case.
            if conn.execute(sql.SQL("INSERT INTO {} AS current_note (id,case_id,author_id,author_name,body,reply_to_id,"
                                   "file_ids_json,mentions_json,pinned,created_at,edited_at,deleted_at) "
                                   "VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) "
                                   "ON CONFLICT(id) DO UPDATE SET body=excluded.body,file_ids_json=excluded.file_ids_json,"
                                   "pinned=excluded.pinned,edited_at=excluded.edited_at,deleted_at=excluded.deleted_at "
                                   "WHERE current_note.case_id=excluded.case_id").format(self.notes),
                            (normalized_id, case_id, str(note.get("author_id") or ""), str(note.get("author") or "Agent"),
                             str(note.get("text") or ""), note.get("reply_to_id"), encoded(note.get("file_ids") or []),
                             encoded(note.get("mentions") or []), int(bool(note.get("pinned"))),
                             str(note.get("created_at") or ""), str(note.get("edited_at") or ""),
                             str(note.get("deleted_at") or ""))).rowcount != 1:
                raise ValueError("Note identity collision")
            conn.execute(sql.SQL("UPDATE {} SET data_json=%s,updated_at=%s,notes_count=%s WHERE id=%s")
                         .format(self.cases), (encoded(case), stamp, count, case_id))
            event_id = conn.execute("SELECT nextval(%s::regclass) AS id", (self.event_seq.as_string(conn),)).fetchone()["id"]
            summary = {"status": case.get("status"), "agent_id": case.get("agent_id"),
                       "board_stage": case.get("board_stage") or "", "board_rank": case.get("board_rank") or 0,
                       "priority": case.get("priority") or "normal", "unit_number": case.get("unit_number") or ""}
            conn.execute(sql.SQL("INSERT INTO {} (id,case_id,event_type,actor_id,actor_name,summary_json,created_at)"
                                 " VALUES(%s,%s,%s,%s,%s,%s,%s)").format(self.events),
                         (event_id, case_id, action, actor_id, actor_name, encoded(summary), stamp))
            conn.execute(sql.SQL("INSERT INTO {} AS current_meta (key,value) VALUES(\'cases_version\',\'1\') "
                                 "ON CONFLICT(key) DO UPDATE SET value=(current_meta.value::bigint+1)::text")
                         .format(self.meta))
            return {"case": case, "revision": self.revision(case), "note_id": note_id}
