"""Current mainline routes, registered with explicit dependencies."""
import json
from flask import jsonify, request, session
from backend.storage import db as kurtex_db

def register(app, DATA_DIR, _ai_user_key, _ai_is_trainer, repository=None):
    @app.route("/api/notifications")
    def api_notifications():
        if not session.get("user"):return jsonify({"error":"unauthorized"}),401
        key=_ai_user_key()
        if repository is not None:
            return jsonify(repository.list_notifications(key,include_restricted=_ai_is_trainer()))
        with kurtex_db.read_conn(DATA_DIR) as conn:
            rows=conn.execute("SELECT data_json FROM notifications WHERE user_key=? ORDER BY created_at DESC LIMIT 200",(key,)).fetchall()
        items=[json.loads(r["data_json"]) for r in rows]
        if not _ai_is_trainer():
            items=[n for n in items if n.get("kind") not in ("ai","system","developer")]
        return jsonify({"items":items[:100],"unseen":sum(1 for n in items if not n.get("seen"))})

    @app.route("/api/notifications/<nid>/seen",methods=["POST"])
    def api_notification_seen(nid):
        if not session.get("user"):return jsonify({"error":"unauthorized"}),401
        key=_ai_user_key()
        if repository is not None:
            return jsonify(repository.mark_seen(key,nid))
        with kurtex_db.write_tx(DATA_DIR) as conn:
            row=conn.execute("SELECT data_json FROM notifications WHERE id=? AND user_key=?",(nid,key)).fetchone()
            if row:
                n=json.loads(row["data_json"]); n["seen"]=True
                conn.execute("UPDATE notifications SET seen=1, data_json=? WHERE id=?",(json.dumps(n,ensure_ascii=False,separators=(",",":")),nid))
        return jsonify({"ok":True})

    @app.route("/api/notifications/seen-all",methods=["POST"])
    def api_notifications_seen_all():
        if not session.get("user"):return jsonify({"error":"unauthorized"}),401
        key=_ai_user_key()
        if repository is not None:
            return jsonify(repository.mark_seen(key))
        with kurtex_db.write_tx(DATA_DIR) as conn:
            rows=conn.execute("SELECT id,data_json FROM notifications WHERE user_key=? AND seen=0",(key,)).fetchall()
            for r in rows:
                n=json.loads(r["data_json"]); n["seen"]=True
                conn.execute("UPDATE notifications SET seen=1, data_json=? WHERE id=?",(json.dumps(n,ensure_ascii=False,separators=(",",":")),r["id"]))
        return jsonify({"ok":True})


    @app.route("/api/notifications/delete",methods=["POST"])
    def api_notifications_delete():
        """Remove the person's own notifications, on every device."""
        if not session.get("user"):return jsonify({"error":"unauthorized"}),401
        ids=(request.get_json(silent=True) or {}).get("ids")
        if not isinstance(ids,list) or not 1<=len(ids)<=200 or not all(isinstance(i,str) and 0<len(i)<=120 for i in ids):
            return jsonify({"error":"Choose what to delete."}),400
        with kurtex_db.write_tx(DATA_DIR) as conn:
            conn.executemany("DELETE FROM notifications WHERE id=? AND user_key=?",[(i,_ai_user_key()) for i in ids])
        return jsonify({"ok":True})

    return api_notifications, api_notification_seen, api_notifications_seen_all
