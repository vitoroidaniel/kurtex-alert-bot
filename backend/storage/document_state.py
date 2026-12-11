"""Migrate selected mutable JSON documents into the existing transactional kv_state table.

Legacy files are never deleted or rewritten. Import happens only when the key
does not exist, with strict validation, in the same transaction as mutations.
A failed import never becomes an empty document.
"""
import json
from contextlib import contextmanager
from pathlib import Path
from backend.storage import db

class StateImportError(RuntimeError):
    pass

class DocumentState:
    def __init__(self,data_dir,key,legacy_path,kind,*,required_source=False):
        if kind not in (dict,list):raise ValueError("Unsupported document type")
        self.data_dir=Path(data_dir)
        self.key="document:"+key
        self.path=Path(legacy_path)
        self.kind=kind
        self.required_source=required_source

    def _decode(self,raw):
        try:
            value=json.loads(raw)
        except (ValueError,TypeError,UnicodeError) as exc:
            raise StateImportError("Stored document is invalid: "+self.key) from exc
        if not isinstance(value,self.kind):
            raise StateImportError("Stored document has invalid type: "+self.key)
        return value

    def _load(self,c):
        row=c.execute("SELECT data_json FROM kv_state WHERE key=?",(self.key,)).fetchone()
        if row is not None:return self._decode(row["data_json"])
        try:
            raw=self.path.read_text(encoding="utf-8")
        except FileNotFoundError as exc:
            if self.required_source:
                raise StateImportError("Required legacy document is missing: "+self.key) from exc
            value=self.kind()
        except (OSError,UnicodeError) as exc:
            raise StateImportError("Cannot read legacy document: "+self.key) from exc
        else:
            value=self._decode(raw)
        c.execute("INSERT INTO kv_state(key,version,data_json) VALUES(?,1,?)",
                  (self.key,json.dumps(value,ensure_ascii=False,allow_nan=False,separators=(",",":"))))
        return value

    def read(self):
        with db.read_conn(self.data_dir) as c:
            row=c.execute("SELECT data_json FROM kv_state WHERE key=?",(self.key,)).fetchone()
            if row is not None:return self._decode(row["data_json"])
        with db.write_tx(self.data_dir) as c:return self._load(c)

    @contextmanager
    def edit(self):
        with db.write_tx(self.data_dir) as c:
            value=self._load(c)
            before=json.dumps(value,ensure_ascii=False,allow_nan=False,separators=(",",":"))
            yield value
            after=json.dumps(value,ensure_ascii=False,allow_nan=False,separators=(",",":"))
            if after!=before:
                c.execute("UPDATE kv_state SET data_json=?,version=version+1 WHERE key=?",(after,self.key))
