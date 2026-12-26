"""Transactional native document state; never opens a legacy file.

A missing document is a migration error, not permission to initialize empty data.
The cutover importer must materialize every required document before activation.
"""
from contextlib import contextmanager
from psycopg import sql
from backend.infrastructure.postgres_documents import DocumentConflict,PostgresDocuments
from backend.storage.document_state import StateImportError


class NativeDocumentState:
    def __init__(self,repository,key,kind):
        if kind not in (dict,list):
            raise ValueError("Unsupported document type")
        self.repository=repository
        self.key=repository._key("document:"+key)
        self.kind=kind

    def _value(self,row):
        decoded=self.repository._decode(row)
        if decoded is None or not isinstance(decoded["value"],self.kind):
            raise StateImportError("Missing or invalid migrated document: "+self.key)
        return decoded["value"]

    def read(self):
        record=self.repository.get(self.key)
        if record is None or not isinstance(record["value"],self.kind):
            raise StateImportError("Missing or invalid migrated document: "+self.key)
        return record["value"]

    @contextmanager
    def edit(self,*,after_change=None,force_sync=False):
        with self.repository.pg.transaction() as conn:
            row=conn.execute(sql.SQL("SELECT version,data_json FROM {} WHERE key=%s FOR UPDATE")
                             .format(self.repository.table),(self.key,)).fetchone()
            value=self._value(row)
            before=self.repository._encode(value)
            yield value
            after=self.repository._encode(value)
            if before!=after:
                conn.execute(sql.SQL("UPDATE {} SET version=version+1,data_json=%s WHERE key=%s")
                             .format(self.repository.table),(after,self.key))
            if after_change is not None and (before!=after or force_sync):
                after_change(conn,value)


class SettingsDocument(NativeDocumentState):
    """A document that only exists after somebody saved it. Until then the defaults of the application apply."""
    def read(self):
        return super().read() if self.repository.get(self.key) is not None else self.kind()

    @contextmanager
    def edit(self):
        if self.repository.get(self.key) is None:
            try:self.repository.create(self.key,self.kind())
            except DocumentConflict:pass
        with super().edit() as value:yield value
