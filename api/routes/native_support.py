"""Native support HTTP routes; external media and AI deliberately not activated."""
from flask import g,jsonify,request
from backend.infrastructure.postgres_support import PostgresSupport,STATUSES


def register(app,services):
    store=PostgresSupport(services.roster)
    def manager():
        return g.native_actor["role"]=="developer" or (g.native_actor["role"]=="super_admin" and "bot_issues" in g.native_pages)
    def run(fn,status=200):
        try:return jsonify(fn()),status
        except LookupError as exc:return jsonify(error=str(exc)),404
        except PermissionError as exc:return jsonify(error=str(exc)),403
        except OverflowError as exc:return jsonify(error=str(exc)),429
        except RuntimeError as exc:return jsonify(error=str(exc)),409
        except ValueError as exc:return jsonify(error=str(exc)),400
    def payload():
        data=request.get_json(silent=True)
        if not isinstance(data,dict):raise ValueError("Invalid request.")
        return data

    @app.route("/api/bot/feedback",methods=["GET","POST"])
    def api_native_support_list():
        if request.method=="GET":
            if not manager():return jsonify(error="Access denied."),403
            status=request.args.get("status")
            return run(lambda:store.list(g.native_actor,True,status if status in STATUSES else None))
        if "report_issue" not in g.native_pages and not manager():return jsonify(error="Access denied."),403
        return run(lambda:dict(ok=True,item=store.create(g.native_actor,payload())),201)

    @app.get("/api/bot/feedback/mine")
    def api_native_support_mine():
        return run(lambda:store.list(g.native_actor,False))

    @app.route("/api/bot/feedback/<ident>",methods=["PATCH","POST","DELETE"])
    def api_native_support_item(ident):
        if not manager():return jsonify(error="Access denied."),403
        def change():
            if request.method=="DELETE":
                store.delete(g.native_actor,ident)
                return dict(ok=True,**store.list(g.native_actor,True))
            item=store.update(g.native_actor,ident,payload())
            return dict(ok=True,item=item,notified=False,**store.list(g.native_actor,True))
        return run(change)

    @app.route("/api/bot/feedback/<ident>/messages",methods=["GET","POST"])
    def api_native_support_messages(ident):
        if request.method=="GET":return run(lambda:store.messages(g.native_actor,ident,manager()))
        if request.mimetype=="multipart/form-data":
            return jsonify(error="Support media migration is not yet enabled."),503
        return run(lambda:store.messages(g.native_actor,ident,manager(),str(payload().get("message") or "").strip()))

    @app.route("/api/dashboard/support/<ident>/private-notes",methods=["GET","POST"])
    def api_native_support_private_notes(ident):
        if not manager():return jsonify(error="Access denied."),403
        if request.method=="GET":return run(lambda:store.private_notes(g.native_actor,ident))
        if request.mimetype=="multipart/form-data":return jsonify(error="Support media migration is not yet enabled."),503
        return run(lambda:store.private_notes(g.native_actor,ident,payload()),201)

    @app.patch("/api/dashboard/support/<ident>/private-notes/<int:note_id>")
    def api_native_support_private_note_item(ident,note_id):
        if not manager():return jsonify(error="Access denied."),403
        return run(lambda:store.private_notes(g.native_actor,ident,payload(),note_id))

    @app.route("/api/dashboard/releases",methods=["GET","POST"])
    def api_native_support_releases():
        return run(lambda:store.releases(g.native_actor,payload() if request.method=="POST" else None),201 if request.method=="POST" else 200)
