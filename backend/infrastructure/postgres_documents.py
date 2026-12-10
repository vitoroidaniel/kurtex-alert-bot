"""Transactional document repository over the verified core rehearsal schema.

This repository is intentionally not wired into the production application.
Document values retain the current SQLite JSON encoding. A caller must use
version checks to avoid silently overwriting another agent's edit.
"""
import json
import re
from psycopg import sql


class DocumentConflict(RuntimeError):
    """The caller must reload and reconcile, never overwrite a newer value."""


class PostgresDocuments:
    def __init__(self, pg, schema):
        if not re.fullmatch(r"kurtex_core_[a-f0-9]{32}", schema):
            raise ValueError("Only verified rehearsal schemas are supported")
        self.pg = pg
        self.table = sql.Identifier(schema, "kv_state")

    @staticmethod
    def _key(key):
        if not isinstance(key, str) or not re.fullmatch(r"document:[a-zA-Z0-9:_-]{1,120}", key):
            raise ValueError("Invalid document key")
        return key

    @staticmethod
    def _encode(value):
        if not isinstance(value, (dict, list)):
            raise ValueError("Expected a structured document")
        raw = json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
        if len(raw.encode("utf-8")) > 32 * 1024 * 1024:
            raise ValueError("Document exceeds the validation limit")
        return raw

    @classmethod
    def _decode(cls, row):
        if not row:
            return None
        value = json.loads(row["data_json"])
        if not isinstance(value, (dict, list)) or type(row["version"]) is not int or row["version"] < 1:
            raise ValueError("Invalid stored document")
        return {"version": row["version"], "value": value}

    def get(self, key):
        with self.pg.transaction(read_only=True) as conn:
            row = conn.execute(sql.SQL("SELECT version,data_json FROM {} WHERE key=%s")
                               .format(self.table), (self._key(key),)).fetchone()
            return self._decode(row)

    def issue_categories(self):
        # This existing board configuration predates the document: namespace.
        # Permit only this exact read, not arbitrary key access.
        with self.pg.transaction(read_only=True) as conn:
            row=conn.execute(sql.SQL("SELECT version,data_json FROM {} WHERE key=%s")
                             .format(self.table),("workspace_issue_categories_v1",)).fetchone()
            return self._decode(row)

    def custom_lanes(self):
        from backend.core.board_lane_rules import _sanitize_custom_lanes
        with self.pg.transaction(read_only=True) as conn:
            row=conn.execute(sql.SQL("SELECT version,data_json FROM {} WHERE key=%s")
                             .format(self.table),("workspace_custom_lanes_v1",)).fetchone()
            record=self._decode(row)
            return _sanitize_custom_lanes(record["value"]) if record else []

    def create(self, key, value):
        with self.pg.transaction() as conn:
            row = conn.execute(sql.SQL("INSERT INTO {} (key,version,data_json) VALUES(%s,1,%s) "
                                       "ON CONFLICT(key) DO NOTHING RETURNING version,data_json")
                               .format(self.table), (self._key(key), self._encode(value))).fetchone()
            if not row:
                raise DocumentConflict("Document already exists")
            return self._decode(row)

    def replace(self, key, value, *, expected_version):
        if type(expected_version) is not int or expected_version < 1:
            raise ValueError("A valid expected version is required")
        raw = self._encode(value)
        with self.pg.transaction() as conn:
            row = conn.execute(sql.SQL("UPDATE {} SET data_json=%s,version=version+1 "
                                       "WHERE key=%s AND version=%s RETURNING version,data_json")
                               .format(self.table), (raw, self._key(key), expected_version)).fetchone()
            if not row:
                raise DocumentConflict("Document changed or is missing")
            return self._decode(row)
