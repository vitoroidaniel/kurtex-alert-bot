"""Native PostgreSQL Fleet Sheets content operations."""
import json
import uuid
from backend.core.fleet_sheet_rules import (
    ALLOWED_COLORS, ALLOWED_FONTS, COLUMN_TYPES, MUTABLE_COLUMN_TYPES,
    SYMBOL_SETS, ACCESS_LEVELS, SHEET_FILE_LIMIT, Conflict, Missing, columns, clean_name, meta, clean_access, _access_from_settings, formula_value, display_values, clean_option_colors, validate, validated_values, rules_apply, clean_style, clean_column_format, column_dependencies, protect_locked
)


class FleetSheetContent:
    def events(self,sid,after=0):

        with self.read_conn() as db:
            self.sheet(db,sid)
            cursor=db.execute("SELECT COALESCE(MAX(id),0) FROM fleet_sheet_audit WHERE sheet_id=%s",(sid,)).fetchone()[0]
            rows=db.execute("SELECT id,actor,actor_name,action,created_at FROM fleet_sheet_audit WHERE sheet_id=%s AND id>%s ORDER BY id DESC LIMIT 100",(sid,after)).fetchall()
            return {"cursor":cursor,"events":[dict(r) for r in rows]}

    def row_exists(self,db,sid,rid):
        self.sheet(db,sid)
        if not db.execute("SELECT 1 FROM fleet_sheet_rows WHERE sheet_id=%s AND id=%s",(sid,rid)).fetchone(): raise Missing()

    def _row_meta_map(self,db,sid,cols):
        primary_id=cols[0]["id"] if cols else None
        out={}
        for idx,r in enumerate(db.execute("SELECT id,values_json FROM fleet_sheet_rows WHERE sheet_id=%s ORDER BY position,id",(sid,)),1):
            preview=""
            if primary_id:
                try:
                    v=json.loads(r["values_json"]).get(primary_id)
                    if isinstance(v,list): preview=", ".join(str(x) for x in v)
                    elif v is not None: preview=str(v)
                except Exception:
                    preview=""
            out[r["id"]]=(idx,preview[:80])
        return out

    def _used_file_bytes(self,db,sid):
        u1=db.execute("SELECT COALESCE(SUM(size),0) FROM fleet_sheet_files WHERE sheet_id=%s",(sid,)).fetchone()[0]
        u2=db.execute("SELECT COALESCE(SUM(size),0) FROM fleet_sheet_sheet_files WHERE sheet_id=%s",(sid,)).fetchone()[0]
        return u1+u2

    def row_details(self,sid,rid):

        with self.read_conn() as db:
            self.row_exists(db,sid,rid)
            comments=db.execute("SELECT id,actor,actor_name,message,created_at FROM fleet_sheet_comments WHERE sheet_id=%s AND row_id=%s ORDER BY created_at DESC LIMIT 200",(sid,rid)).fetchall()
            files=db.execute("SELECT id,actor,actor_name,name,size,created_at,kind FROM fleet_sheet_files WHERE sheet_id=%s AND row_id=%s ORDER BY created_at DESC",(sid,rid)).fetchall()
            return {"comments":[dict(r) for r in comments],"files":[dict(r) for r in files]}

    def add_comment(self,sid,rid,actor,message,actor_name=""):
        if not isinstance(message,str) or not message.strip() or len(message)>4000: raise ValueError("Comment must contain 1–4000 characters")

        with self.write_tx() as db:
            self.row_exists(db,sid,rid)
            db.execute("INSERT INTO fleet_sheet_comments(id,sheet_id,row_id,actor,actor_name,message) VALUES(%s,%s,%s,%s,%s,%s)",(uuid.uuid4().hex,sid,rid,actor,str(actor_name or "")[:100],message.strip()))
            self.audit(db,sid,actor,"comment",actor_name)

    def delete_comment(self,sid,cid,actor,manager,actor_name=""):

        with self.write_tx() as db:
            self.sheet(db,sid)
            r=db.execute("SELECT id,actor FROM fleet_sheet_comments WHERE sheet_id=%s AND id=%s",(sid,cid)).fetchone()
            if not r: raise Missing()
            if not manager and str(r["actor"])!=str(actor): raise PermissionError("Only the author or a manager can delete this comment")
            db.execute("DELETE FROM fleet_sheet_comments WHERE id=%s",(cid,))
            self.audit(db,sid,actor,"delete_comment",actor_name)

    def add_file(self,sid,rid,actor,name,data,kind="attachment",actor_name=""):
        if kind not in ("attachment","invoice"): raise ValueError("Invalid file category")
        name=clean_name(name)
        if not data or len(data)>2*1024*1024: raise ValueError("File limit is 2 MiB")

        with self.write_tx() as db:
            self.row_exists(db,sid,rid)
            if self._used_file_bytes(db,sid)+len(data)>SHEET_FILE_LIMIT: raise ValueError("Sheet attachment limit is 50 MiB")
            db.execute("INSERT INTO fleet_sheet_files(id,sheet_id,row_id,actor,actor_name,name,size,data,kind) VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s)",(uuid.uuid4().hex,sid,rid,actor,str(actor_name or "")[:100],name,len(data),data,kind))
            self.audit(db,sid,actor,kind,actor_name)

    def add_sheet_file(self,sid,actor,name,data,kind="attachment",actor_name=""):
        if kind not in ("attachment","invoice"): raise ValueError("Invalid file category")
        name=clean_name(name)
        if not data or len(data)>2*1024*1024: raise ValueError("File limit is 2 MiB")

        with self.write_tx() as db:
            self.sheet(db,sid)
            if self._used_file_bytes(db,sid)+len(data)>SHEET_FILE_LIMIT: raise ValueError("Sheet attachment limit is 50 MiB")
            fid=uuid.uuid4().hex
            db.execute("INSERT INTO fleet_sheet_sheet_files(id,sheet_id,actor,actor_name,name,size,data,kind) VALUES(%s,%s,%s,%s,%s,%s,%s,%s)",(fid,sid,actor,str(actor_name or "")[:100],name,len(data),data,kind))
            self.audit(db,sid,actor,"sheet_"+kind,actor_name)
            return fid

    def get_file(self,sid,rid,fid):

        with self.read_conn() as db:
            self.row_exists(db,sid,rid)
            r=db.execute("SELECT name,data FROM fleet_sheet_files WHERE sheet_id=%s AND row_id=%s AND id=%s",(sid,rid,fid)).fetchone()
            if not r: raise Missing()
            return r["name"],r["data"]

    def get_sheet_file(self,sid,fid):

        with self.read_conn() as db:
            self.sheet(db,sid)
            r=db.execute("SELECT name,data FROM fleet_sheet_sheet_files WHERE sheet_id=%s AND id=%s",(sid,fid)).fetchone()
            if not r: raise Missing()
            return r["name"],r["data"]

    def delete_file(self,sid,fid,actor,manager,rid=None,actor_name=""):

        with self.write_tx() as db:
            self.sheet(db,sid)
            if rid:
                r=db.execute("SELECT id,actor FROM fleet_sheet_files WHERE sheet_id=%s AND row_id=%s AND id=%s",(sid,rid,fid)).fetchone()
                if not r: raise Missing()
                if not manager and str(r["actor"])!=str(actor): raise PermissionError("Only the uploader or a manager can delete this file")
                db.execute("DELETE FROM fleet_sheet_files WHERE id=%s",(fid,))
            else:
                r=db.execute("SELECT id,actor FROM fleet_sheet_sheet_files WHERE sheet_id=%s AND id=%s",(sid,fid)).fetchone()
                if not r: raise Missing()
                if not manager and str(r["actor"])!=str(actor): raise PermissionError("Only the uploader or a manager can delete this file")
                db.execute("DELETE FROM fleet_sheet_sheet_files WHERE id=%s",(fid,))
            self.audit(db,sid,actor,"delete_file",actor_name)

    def all_files(self,sid,kind=None):

        with self.read_conn() as db:
            s=self.sheet(db,sid)
            cols=json.loads(s["columns_json"])
            row_map=self._row_meta_map(db,sid,cols)
            items=[]
            q_row="SELECT id,row_id,actor,actor_name,name,size,kind,created_at FROM fleet_sheet_files WHERE sheet_id=%s"
            q_sheet="SELECT id,actor,actor_name,name,size,kind,created_at FROM fleet_sheet_sheet_files WHERE sheet_id=%s"
            args_row=[sid]; args_sheet=[sid]
            if kind in ("attachment","invoice"):
                q_row+=" AND kind=%s"; args_row.append(kind)
                q_sheet+=" AND kind=%s"; args_sheet.append(kind)
            for r in db.execute(q_row,args_row):
                idx,preview=row_map.get(r["row_id"],(0,""))
                items.append({"id":r["id"],"scope":"row","row_id":r["row_id"],"row_index":idx,"row_preview":preview,"actor":r["actor"],"actor_name":r["actor_name"],"name":r["name"],"size":r["size"],"kind":r["kind"] or "attachment","created_at":r["created_at"]})
            for r in db.execute(q_sheet,args_sheet):
                items.append({"id":r["id"],"scope":"sheet","row_id":None,"row_index":0,"row_preview":"","actor":r["actor"],"actor_name":r["actor_name"],"name":r["name"],"size":r["size"],"kind":r["kind"] or "attachment","created_at":r["created_at"]})
            items.sort(key=lambda x:(x["created_at"],x["id"]),reverse=True)
            return {"files":items,"used_bytes":self._used_file_bytes(db,sid),"limit_bytes":SHEET_FILE_LIMIT}

    def all_conversations(self,sid):

        with self.read_conn() as db:
            s=self.sheet(db,sid)
            cols=json.loads(s["columns_json"])
            row_map=self._row_meta_map(db,sid,cols)
            items=[]
            for r in db.execute("SELECT id,row_id,actor,actor_name,message,created_at FROM fleet_sheet_comments WHERE sheet_id=%s ORDER BY created_at DESC,id DESC LIMIT 250",(sid,)):
                idx,preview=row_map.get(r["row_id"],(0,""))
                items.append({"id":r["id"],"scope":"row","row_id":r["row_id"],"row_index":idx,"row_preview":preview,"actor":r["actor"],"actor_name":r["actor_name"],"message":r["message"],"created_at":r["created_at"]})
            for r in db.execute("SELECT id,actor,actor_name,message,created_at FROM fleet_sheet_notes WHERE sheet_id=%s ORDER BY created_at DESC,id DESC LIMIT 250",(sid,)):
                items.append({"id":r["id"],"scope":"sheet","row_id":None,"row_index":0,"row_preview":"","actor":r["actor"],"actor_name":r["actor_name"],"message":r["message"],"created_at":r["created_at"]})
            items.sort(key=lambda x:(x["created_at"],x["id"]),reverse=True)
            return {"items":items[:300]}

    def part_import_sources(self):
        """Read original cell values in one repeatable-read transaction."""
        with self.read_conn() as db:
            sheets=db.execute("SELECT id,name,columns_json FROM fleet_sheets WHERE archived=0 ORDER BY name,id").fetchall()
            return [(dict(sh),[dict(row) for row in db.execute(
                "SELECT values_json FROM fleet_sheet_rows WHERE sheet_id=%s AND values_json != '{}' ORDER BY position,id",(sh["id"],))]) for sh in sheets]

    def export_rows(self,sid):

        with self.read_conn() as db:

            s=self.sheet(db,sid)
            cols=json.loads(s["columns_json"])
            rows=db.execute("SELECT values_json FROM fleet_sheet_rows WHERE sheet_id=%s ORDER BY position,id LIMIT 20001",(sid,)).fetchall()
            if len(rows)>20000: raise ValueError("Export limit is 20,000 rows")
            out=[]
            for r in rows:
                vals=display_values(cols,json.loads(r[0]))
                for k,v in list(vals.items()):
                    if isinstance(v,list): vals[k]=", ".join(str(x) for x in v)
                out.append(vals)
            return cols,out

    def sync_cursor(self,sid):

        with self.read_conn() as db:
            self.sheet(db,sid)
            return db.execute("SELECT COALESCE(MAX(id),0) FROM fleet_sheet_audit WHERE sheet_id=%s",(sid,)).fetchone()[0]

    def sheet_notes(self,sid):

        with self.read_conn() as db:
            self.sheet(db,sid)
            return [dict(r) for r in db.execute("SELECT id,actor,actor_name,message,created_at FROM fleet_sheet_notes WHERE sheet_id=%s ORDER BY created_at DESC,id DESC LIMIT 200",(sid,))]

    def add_sheet_note(self,sid,actor,message,actor_name=""):
        if not isinstance(message,str) or not message.strip() or len(message)>4000: raise ValueError("Note must contain 1–4000 characters")

        with self.write_tx() as db:
            self.sheet(db,sid)
            db.execute("INSERT INTO fleet_sheet_notes(id,sheet_id,actor,actor_name,message) VALUES(%s,%s,%s,%s,%s)",(uuid.uuid4().hex,sid,actor,str(actor_name or "")[:100],message.strip()))
            self.audit(db,sid,actor,"sheet_note",actor_name)

    def delete_sheet_note(self,sid,nid,actor,manager,actor_name=""):

        with self.write_tx() as db:
            self.sheet(db,sid)
            r=db.execute("SELECT id,actor FROM fleet_sheet_notes WHERE sheet_id=%s AND id=%s",(sid,nid)).fetchone()
            if not r: raise Missing()
            if not manager and str(r["actor"])!=str(actor): raise PermissionError("Only the author or a manager can delete this note")
            db.execute("DELETE FROM fleet_sheet_notes WHERE id=%s",(nid,))
            self.audit(db,sid,actor,"delete_sheet_note",actor_name)

    def save_summary_fields(self,sid,body,actor):

        with self.write_tx() as db:
            sh=self.sheet(db,sid)
            if type(body.get("revision")) is not int or body["revision"]!=sh["revision"]: raise Conflict()
            fields=body.get("fields")
            if not isinstance(fields,list) or len(fields)>50: raise ValueError("Summary supports up to 50 fields")
            cols={c["id"]:c for c in json.loads(sh["columns_json"])}
            clean=[]; ids=set()
            for f in fields:
                if not isinstance(f,dict): raise ValueError("Invalid summary field")
                fid=f.get("id")
                if not isinstance(fid,str) or not fid or len(fid)>64 or fid in ids: raise ValueError("Invalid summary field ID")
                ids.add(fid)
                mode=f.get("mode")
                item={"id":fid,"name":clean_name(f.get("name")),"mode":mode}
                if mode=="text":
                    val=f.get("value","")
                    if not isinstance(val,str) or len(val)>4000: raise ValueError("Invalid summary text")
                    item["value"]=val
                elif mode in ("count","sum","avg","checked"):
                    cid=f.get("column")
                    col=cols.get(cid) if isinstance(cid,str) else None
                    if not col or col["type"]=="formula": raise ValueError("Select a source column")
                    if mode in ("sum","avg") and col["type"] not in ("number","duration"): raise ValueError("Select a numeric column")
                    if mode=="checked" and col["type"]!="checkbox": raise ValueError("Select a checkbox column")
                    item["column"]=cid
                else: raise ValueError("Unknown summary field type")
                clean.append(item)
            db.execute("INSERT INTO fleet_sheet_summary_fields(sheet_id,fields_json) VALUES(%s,%s) ON CONFLICT(sheet_id) DO UPDATE SET fields_json=excluded.fields_json",(sid,json.dumps(clean)))
            db.execute("UPDATE fleet_sheets SET revision=revision+1 WHERE id=%s",(sid,))
            self.audit(db,sid,actor,"summary_fields")
