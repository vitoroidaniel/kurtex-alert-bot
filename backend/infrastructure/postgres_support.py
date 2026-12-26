"""Native support and release persistence. No local storage fallback."""
import json
import secrets
from contextlib import contextmanager
from datetime import timedelta
from psycopg import sql
from backend.core.app_time import utc_now

STATUSES=("open","in_progress","resolved")
CATEGORIES=("bug","help","suggestion","ui","performance")


class PostgresSupport:
    def __init__(self,roster):
        self.roster=roster
        self.pg=roster.pg
        self.schema=roster.schema

    @contextmanager
    def tx(self,write=False):
        with self.pg.transaction(read_only=not write) as conn:
            conn.execute(sql.SQL("SET LOCAL search_path TO {}, pg_catalog").format(sql.Identifier(self.schema)))
            if write:
                conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))",(self.schema+":support",))
            yield conn

    def bump(self,conn):
        self.roster._bump(conn,"feedback_version")

    def notify(self,conn,users,title,message,kind,report=""):
        now=utc_now().isoformat()
        for uid in sorted(set(str(x) for x in users)):
            ident="notification-issue-"+secrets.token_hex(12)
            item=dict(id=ident,user=uid,kind="issue",type=kind,title=title[:120],
                      message=message[:180],report_id=report,seen=False,created_at=now)
            conn.execute("INSERT INTO notifications(id,user_key,created_at,seen,data_json) VALUES(%s,%s,%s,0,%s)",
                         (ident,uid,now,json.dumps(item,ensure_ascii=False)))

    def managers(self,conn,exclude):
        return [r["id"] for r in conn.execute("SELECT id FROM users WHERE role IN ('developer','super_admin','manager','admin') AND id<>%s",(exclude,))]

    def present(self,row,manager=False):
        result=dict(row)
        result["diagnostics"]=json.loads(result.get("diagnostics") or "{}")
        if not manager:
            for key in ("internal_note","assigned_to","user_role"):
                result.pop(key,None)
        return result

    def ticket(self,conn,ident,actor,manager,lock=False):
        row=conn.execute("SELECT * FROM bot_feedback WHERE id=%s"+(" FOR UPDATE" if lock else ""),(ident,)).fetchone()
        if not row or (not manager and row["user_id"]!=int(actor["id"])):
            raise LookupError("Report not found.")
        return row

    def list(self,actor,manager,status=None):
        with self.tx() as conn:
            if not manager:
                rows=conn.execute("SELECT * FROM bot_feedback WHERE user_id=%s ORDER BY created_at DESC LIMIT 30",(actor["id"],)).fetchall()
                return {"items":[self.present(r) for r in rows]}
            counts={k:0 for k in STATUSES}
            for r in conn.execute("SELECT status,count(*) AS n FROM bot_feedback GROUP BY status"):
                if r["status"] in counts:counts[r["status"]]=r["n"]
            counts["all"]=sum(counts.values())
            rows=conn.execute("SELECT * FROM bot_feedback WHERE (%s::text IS NULL OR status=%s) ORDER BY CASE status WHEN 'open' THEN 0 WHEN 'in_progress' THEN 1 ELSE 2 END,created_at DESC LIMIT 200",
                              (status,status)).fetchall()
            ver=conn.execute("SELECT value FROM meta WHERE key='feedback_version'").fetchone()
            assignees=conn.execute("SELECT id,name FROM users WHERE role IN ('developer','super_admin','manager','admin') ORDER BY name").fetchall()
            return dict(items=[self.present(r,True) for r in rows],counts=counts,version=int(ver["value"]) if ver else 1,
                        can_manage=True,assignees=[dict(id=str(r["id"]),name=r["name"]) for r in assignees])

    def create(self,actor,data):
        category=str(data.get("category") or "bug")
        message=str(data.get("message") or "").strip()
        if category not in CATEGORIES or not 5<=len(message)<=3000:raise ValueError("Invalid report type or description.")
        diagnostics=data.get("diagnostics")
        diagnostics={k:str(v)[:300] for k,v in diagnostics.items() if k in ("page","browser","platform","screen","dashboard_version")} if isinstance(diagnostics,dict) else {}
        now=utc_now()
        ident="fb-"+secrets.token_hex(12)
        with self.tx(True) as conn:
            count=conn.execute("SELECT count(*) AS n FROM bot_feedback WHERE user_id=%s AND created_at>=%s",(actor["id"],(now-timedelta(minutes=10)).isoformat())).fetchone()["n"]
            if count>=8:raise OverflowError("Too many new reports. Try again shortly.")
            row=conn.execute("""INSERT INTO bot_feedback(id,user_id,user_name,username,user_role,category,message,status,admin_note,internal_note,resolution_reason,resolved_by,created_at,updated_at,diagnostics,assigned_to,resolved_at)
              VALUES(%s,%s,%s,%s,%s,%s,%s,'open','','','','',%s,%s,%s,'','') RETURNING *""",
              (ident,actor["id"],actor.get("name") or str(actor["id"]),actor.get("username",""),actor["role"],category,message,now.isoformat(),now.isoformat(),json.dumps(diagnostics))).fetchone()
            self.bump(conn)
            self.notify(conn,self.managers(conn,actor["id"]),"New issue report",row["user_name"]+" reported an issue.","issue_created",ident)
            return self.present(row)

    def update(self,actor,ident,data):
        with self.tx(True) as conn:
            row=self.ticket(conn,ident,actor,True,True)
            status=data.get("status",row["status"])
            if status not in STATUSES:raise ValueError("Invalid status.")
            if row["status"]=="resolved" and status=="resolved":raise RuntimeError("Closed tickets are read-only until reopened.")
            def field(key,limit):
                return str(data[key] or "").strip()[:limit] if key in data else str(row[key] or "")
            reason=field("resolution_reason",1200)
            assigned=field("assigned_to",30)
            if assigned and assigned not in {str(r["id"]) for r in conn.execute("SELECT id FROM users WHERE role IN ('developer','super_admin','manager','admin')")}:
                raise ValueError("Choose an active developer or manager.")
            if status=="resolved" and not reason:raise ValueError("A resolution reason is required.")
            now=utc_now().isoformat()
            updated=conn.execute("""UPDATE bot_feedback SET status=%s,admin_note=%s,internal_note=%s,resolution_reason=%s,assigned_to=%s,resolved_by=%s,resolved_at=%s,updated_at=%s WHERE id=%s RETURNING *""",
                (status,field("admin_note",3000),field("internal_note",3000),reason,assigned,actor.get("name","") if status=="resolved" else "",now if status=="resolved" else "",now,ident)).fetchone()
            self.bump(conn)
            self.notify(conn,[row["user_id"]],"Report status updated","Your report is now "+status.replace("_"," ")+".","issue_status",ident)
            return self.present(updated,True)

    def delete(self,actor,ident):
        with self.tx(True) as conn:
            row=self.ticket(conn,ident,actor,True,True)
            if row["status"]=="resolved":raise RuntimeError("Resolved reports cannot be deleted.")
            conn.execute("DELETE FROM feedback_note_reactions WHERE note_id IN (SELECT id FROM feedback_private_notes WHERE feedback_id=%s)",(ident,))
            conn.execute("DELETE FROM feedback_private_notes WHERE feedback_id=%s",(ident,))
            conn.execute("DELETE FROM bot_feedback_messages WHERE feedback_id=%s",(ident,))
            conn.execute("DELETE FROM bot_feedback WHERE id=%s",(ident,))
            self.bump(conn)

    def messages(self,actor,ident,manager,body=None,*,file=None):
        with self.tx(body is not None) as conn:
            row=self.ticket(conn,ident,actor,manager,body is not None)
            if body is None:
                rows=conn.execute("SELECT id,feedback_id,author_name,sender_role,message,media_type,file_name,mime_type,created_at FROM bot_feedback_messages WHERE feedback_id=%s ORDER BY id DESC LIMIT 100",(ident,)).fetchall()
                return dict(items=list(reversed(rows)),locked=row["status"]=="resolved")
            if row["status"]=="resolved":raise RuntimeError("Resolved reports are read-only.")
            if len(body)>3000 or (not body and not file):raise ValueError("Write a message up to 3000 characters or attach a file.")
            file=file or {}
            stamp=utc_now().isoformat()
            saved=conn.execute("""INSERT INTO bot_feedback_messages(feedback_id,author_id,author_name,sender_role,message,media_type,telegram_file_id,file_name,mime_type,created_at,local_file_key)
                VALUES(%s,%s,%s,%s,%s,%s,'',%s,%s,%s,%s) RETURNING id,feedback_id,author_name,sender_role,message,media_type,file_name,mime_type,created_at""",
                (ident,str(actor["id"]),actor.get("name",""),"manager" if manager else "reporter",body,file.get("kind",""),file.get("name",""),file.get("mime",""),stamp,file.get("key",""))).fetchone()
            conn.execute("UPDATE bot_feedback SET updated_at=%s WHERE id=%s",(stamp,ident))
            self.bump(conn)
            self.notify(conn,[row["user_id"]] if manager else self.managers(conn,actor["id"]),
                        "New issue conversation message",actor.get("name","Agent")+" replied to a report.","issue_reply",ident)
            return dict(ok=True,item=saved)

    def private_notes(self,actor,ident,data=None,note_id=None,*,file=None):
        # Callers must have triage permissions; this repository additionally
        # checks the actor role before accessing any private note.
        if actor["role"] not in ("developer","super_admin"):
            raise PermissionError("Manager access required.")
        with self.tx(data is not None) as conn:
            self.ticket(conn,ident,actor,True,data is not None)
            created=None
            if data is not None and note_id is None:
                body=str(data.get("body") or "").strip()
                if len(body)>3000 or (not body and not file):raise ValueError("Write a private note up to 3000 characters or attach a file.")
                file=file or {}
                row=conn.execute("""INSERT INTO feedback_private_notes(feedback_id,author_id,author_name,body,file_key,file_name,mime_type,pinned,created_at,edited_at)
                  VALUES(%s,%s,%s,%s,%s,%s,%s,0,%s,'') RETURNING id""",
                  (ident,str(actor["id"]),actor.get("name",""),body,file.get("key",""),file.get("name",""),file.get("mime",""),utc_now().isoformat())).fetchone()
                created=row["id"]
                self.bump(conn)
            elif data is not None:
                row=conn.execute("SELECT author_id FROM feedback_private_notes WHERE feedback_id=%s AND id=%s FOR UPDATE",(ident,note_id)).fetchone()
                if not row:raise LookupError("Note not found.")
                if not set(data).intersection(("body","pinned","vote")):raise ValueError("Choose a note action.")
                if "body" in data:
                    if str(row["author_id"])!=str(actor["id"]):raise PermissionError("Only the note author can edit this note.")
                    body=data["body"]
                    if not isinstance(body,str) or not 1<=len(body.strip())<=3000:raise ValueError("Invalid note text.")
                    conn.execute("UPDATE feedback_private_notes SET body=%s,edited_at=%s WHERE id=%s",(body.strip(),utc_now().isoformat(),note_id))
                if "pinned" in data:
                    if type(data["pinned"]) is not bool:raise ValueError("Invalid pinned value.")
                    conn.execute("UPDATE feedback_private_notes SET pinned=%s WHERE id=%s",(int(data["pinned"]),note_id))
                if "vote" in data:
                    vote=data["vote"]
                    if type(vote) is not int or vote not in (-1,0,1):raise ValueError("Unsupported reaction.")
                    if vote==0:conn.execute("DELETE FROM feedback_note_reactions WHERE note_id=%s AND user_id=%s",(note_id,str(actor["id"])))
                    else:conn.execute("INSERT INTO feedback_note_reactions(note_id,user_id,vote) VALUES(%s,%s,%s) ON CONFLICT(note_id,user_id) DO UPDATE SET vote=excluded.vote",(note_id,str(actor["id"]),vote))
                self.bump(conn)
            rows=conn.execute("""SELECT n.id,n.feedback_id,n.author_id,n.author_name,n.body,n.file_name,n.mime_type,n.pinned,n.created_at,n.edited_at,
                (SELECT count(*) FROM feedback_note_reactions r WHERE r.note_id=n.id AND r.vote=1) AS likes,
                (SELECT count(*) FROM feedback_note_reactions r WHERE r.note_id=n.id AND r.vote=-1) AS dislikes,
                (SELECT vote FROM feedback_note_reactions r WHERE r.note_id=n.id AND r.user_id=%s) AS my_vote
                FROM feedback_private_notes n WHERE n.feedback_id=%s ORDER BY n.pinned DESC,n.id DESC LIMIT 100""",(str(actor["id"]),ident)).fetchall()
            result={"items":rows}
            if data is not None:result["ok"]=True
            if created is not None:result["id"]=created
            return result

    def releases(self,actor,data=None):
        with self.tx(data is not None) as conn:
            if data is None:
                return dict(items=conn.execute("SELECT * FROM dashboard_release_notes ORDER BY id DESC LIMIT 30").fetchall(),can_publish=actor["role"]=="developer")
            if actor["role"]!="developer":raise PermissionError("Developer access required.")
            title,body,version=(str(data.get(k) or "").strip() for k in ("title","body","version"))
            if not (5<=len(title)<=120 and 5<=len(body)<=4000 and len(version)<=45):raise ValueError("Invalid release title, notes or version.")
            row=conn.execute("INSERT INTO dashboard_release_notes(version,title,body,created_by,created_at) VALUES(%s,%s,%s,%s,%s) RETURNING id",
                (version,title,body,actor.get("name",""),utc_now().isoformat())).fetchone()
            users=[r["id"] for r in conn.execute("SELECT id FROM users WHERE id<>%s",(actor["id"],))]
            self.notify(conn,users,"Kurtex update: "+title,body,"release_update")
            return dict(ok=True,id=row["id"])
