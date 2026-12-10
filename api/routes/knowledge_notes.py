"""Transactional knowledge-note endpoints; storage supplied by composition."""
import secrets
from flask import jsonify, request, session
from backend.storage.document_state import DocumentState

def register(app, get_data_dir, get_knowledge_file, chicago_now, *, document_factory=None):
    def _knowledge_notes_store():
        if document_factory is not None:
            return document_factory("knowledge-notes",list)
        return DocumentState(get_data_dir(),"knowledge-notes",get_knowledge_file(),list)

    def _read_knowledge():
        return _knowledge_notes_store().read()

    @app.route("/api/knowledge_notes",methods=["GET","POST"])
    def api_knowledge_notes():
        if not session.get("user"): return jsonify({"error":"unauthorized"}),401
        if request.method=="GET":
            items=_read_knowledge()
            part=request.args.get("part","").strip().lower()
            if part: items=[x for x in items if (x.get("part") or "").lower()==part]
            return jsonify({"items":items[-50:][::-1]})
        data=request.get_json(silent=True)
        if not isinstance(data,dict):return jsonify({"error":"Invalid note."}),400
        note=str(data.get("note") or "").strip()[:1500]; part=str(data.get("part") or "").strip()[:120]
        if not note: return jsonify({"error":"Note is required"}),400
        u=session.get("user") or {}; author=(u.get("first_name") or u.get("name") or u.get("username") or "Agent") if isinstance(u,dict) else str(u); item={"id":secrets.token_hex(6),"part":part,"note":note,"author":author,"created":chicago_now().strftime("%Y-%m-%d %H:%M")}
        with _knowledge_notes_store().edit() as items:
            items.append(item)
        return jsonify(item),201

    @app.route("/api/knowledge_notes/<note_id>",methods=["PUT","DELETE"])
    def api_knowledge_note_item(note_id):
        if not session.get("user"): return jsonify({"error":"unauthorized"}),401
        note=None
        if request.method=="PUT":
            data=request.get_json(silent=True)
            if not isinstance(data,dict):return jsonify({"error":"Invalid note."}),400
            note=str(data.get("note") or "").strip()[:1500]
            if not note:return jsonify({"error":"Note is required"}),400
        with _knowledge_notes_store().edit() as items:
            idx=next((i for i,x in enumerate(items) if str(x.get("id"))==str(note_id)),None)
            if idx is None:return jsonify({"error":"not found"}),404
            if request.method=="DELETE":
                deleted=items.pop(idx);return jsonify({"ok":True,"id":deleted.get("id")})
            u=session.get("user") or {}; author=(u.get("first_name") or u.get("name") or u.get("username") or "Agent") if isinstance(u,dict) else str(u)
            items[idx]["note"]=note;items[idx]["updated"]=chicago_now().strftime("%Y-%m-%d %H:%M");items[idx]["updated_by"]=author
            return jsonify(items[idx])

    return (_knowledge_notes_store, _read_knowledge, api_knowledge_notes, api_knowledge_note_item,)
