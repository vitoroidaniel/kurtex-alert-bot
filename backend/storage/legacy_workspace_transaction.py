"""SQLite transaction adapter for the shared workspace transition engine."""
import json


class LegacyWorkspaceTransaction:
    def __init__(self,conn,save_case):
        self.conn=conn
        self.save_case=save_case

    def find_request(self,request_id,actor_id):
        row=self.conn.execute("SELECT data_json FROM cases WHERE workspace_request_id=? AND created_by_id=?",
                              (request_id,actor_id)).fetchone()
        return json.loads(row["data_json"]) if row else None

    def get_case(self,case_id):
        row=self.conn.execute("SELECT data_json FROM cases WHERE id=?",(case_id,)).fetchone()
        return json.loads(row["data_json"]) if row else None

    def users(self):
        return self.conn.execute("SELECT id,name,username FROM users").fetchall()

    def notify(self,ident,uid,now,notification):
        self.conn.execute("INSERT INTO notifications(id,user_key,created_at,seen,data_json) VALUES(?,?,?,?,?)",
                          (ident,uid,now,0,json.dumps(notification,ensure_ascii=False)))

    def delete_alert(self,case_id):
        self.conn.execute("DELETE FROM active_alerts WHERE alert_id=?",(case_id,))

    def save(self,case,*,create,event_type,actor_id,actor_name):
        self.save_case(self.conn,case,event_type=event_type,actor_id=actor_id,actor_name=actor_name)

    def record_version(self,case,before,actor,now):
        from backend.storage import case_versions
        return case_versions.record(self.conn,case,before,actor,now)
