"""Confirmed part identities, supplier evidence and background searches for the Parts Manual."""
from flask import jsonify, request, session


def register(app, logger, viewer_role, is_manager, *, catalog=None, visuals=None, intelligence=None, suppliers=None, jobs=None):
    supplied = (catalog, visuals, intelligence, suppliers, jobs)
    if any(x is not None for x in supplied) and any(x is None for x in supplied):
        raise ValueError("All Parts Manual repositories must be supplied together")
    if catalog is None:
        from backend.storage import (parts_enrichment_jobs as jobs, parts_intelligence_store as intelligence,
                                     parts_manual_store as catalog, parts_supplier_registry as suppliers, parts_visual_store as visuals)

    @app.route("/api/parts-manual/enrichment-jobs", methods=["POST"])
    def api_parts_enrichment_jobs():
        user=session.get("user")
        if not user:
            return jsonify(ok=False,error="unauthorized"),401
        try:
            ident=jobs.create(str(user.get("id") or ""),request.get_json(silent=True) or {})
            return jsonify(ok=True,job_id=ident),202
        except ValueError as exc:
            return jsonify(ok=False,error=str(exc)),409


    @app.route("/api/parts-manual/enrichment-jobs/<job_id>", methods=["GET","DELETE"])
    def api_parts_enrichment_job(job_id):
        user=session.get("user")
        if not user:
            return jsonify(ok=False,error="unauthorized"),401
        actor=str(user.get("id") or "")
        job=jobs.cancel(actor,job_id) if request.method=="DELETE" else jobs.get(actor,job_id)
        if not job:
            return jsonify(ok=False,error="Search not found"),404
        return jsonify(ok=True,**job)


    @app.route("/api/parts-manual/<part_id>/confirm-identity", methods=["POST"])
    def api_parts_manual_confirm_identity(part_id):
        user = session.get("user")
        if not user:
            return jsonify(ok=False,error="unauthorized"),401
        if not is_manager(user):
            return jsonify(ok=False,error="Manager access required"),403
        body = request.get_json(silent=True) or {}
        if body.get("confirmed") is not True or not isinstance(body.get("name"),str):
            return jsonify(ok=False,error="Explicit identity confirmation required"),400
        try:
            if not catalog.confirm_current_identity(part_id,user.get("id"),body["name"]):
                return jsonify(ok=False,error="Part changed or not found. Reload and retry."),409
            return jsonify(ok=True,message="Identity confirmed and saved.")
        except ValueError as exc:
            return jsonify(ok=False,error=str(exc)),400


    @app.route("/api/parts-manual/suppliers",methods=["GET","PUT"])
    def api_parts_suppliers():
        user=session.get("user")
        if not user:
            return jsonify(ok=False,error="unauthorized"),401
        if viewer_role(user)!="developer":
            return jsonify(ok=False,error="Developer access required"),403
        try:
            if request.method=="PUT":
                body=request.get_json(silent=True) or {}
                rows=suppliers.configure(body.get("domain"),body.get("enabled"),body.get("priority"),user.get("id"))
            else:
                rows=suppliers.inventory()
            return jsonify(ok=True,suppliers=rows)
        except ValueError as exc:
            return jsonify(ok=False,error=str(exc)),400


    @app.route("/api/parts-manual/<part_id>/confirm-details",methods=["POST"])
    def api_parts_confirm_details(part_id):
        user=session.get("user")
        if not user:
            return jsonify(ok=False,error="unauthorized"),401
        if not is_manager(user):
            return jsonify(ok=False,error="Manager access required"),403
        item=catalog.get_part(part_id)
        if not item:
            return jsonify(ok=False,error="Part not found"),404
        body=request.get_json(silent=True) or {}
        if body.get("confirmed") is not True or body.get("expected_updated_at")!=item.get("updated_at"):
            return jsonify(ok=False,error="Reload and explicitly confirm the current technical details"),409
        try:
            intelligence.confirm_details(item,user.get("id"),body.get("fields"))
            return jsonify(ok=True)
        except ValueError as exc:
            return jsonify(ok=False,error=str(exc)),400


    @app.route("/api/parts-manual/<part_id>/intelligence", methods=["GET"])
    def api_parts_manual_intelligence(part_id):
        if not session.get("user"):
            return jsonify(ok=False,error="unauthorized"),401
        item=catalog.get_part(part_id)
        if not item:
            return jsonify(ok=False,error="Part not found"),404
        return jsonify(ok=True,**intelligence.evidence(item["part_number"],item["name"],item["manufacturer"]))


    @app.route("/api/parts-manual/<part_id>/reference-photos",methods=["POST"])
    def api_parts_reference_photos(part_id):
        if not session.get("user"):
            return jsonify(ok=False,error="unauthorized"),401
        from backend.ai.parts.image_evidence import alternate_gallery
        item=catalog.get_part(part_id)
        if not item:
            return jsonify(ok=False,error="Part not found"),404
        code=str((request.get_json(silent=True) or {}).get("part_number") or "")[:80]
        try:
            photos=alternate_gallery(item["part_number"],item["name"],item["manufacturer"],code,store=intelligence)
            return jsonify(ok=True,photos=photos)
        except ValueError as exc:
            return jsonify(ok=False,error=str(exc)),400
        except Exception:
            logger.exception("Reference photo lookup failed")
            return jsonify(ok=False,error="Reference photo lookup failed"),503


    @app.route("/api/parts-manual/<part_id>/image-feedback", methods=["POST"])
    def api_parts_manual_image_feedback(part_id):
        user=session.get("user")
        if not user:
            return jsonify(ok=False,error="unauthorized"),401
        if not is_manager(user):
            return jsonify(ok=False,error="Manager access required"),403
        item=catalog.get_part(part_id)
        if not item:
            return jsonify(ok=False,error="Part not found"),404
        body=request.get_json(silent=True) or {}
        if body.get("decision")!="rejected":
            return jsonify(ok=False,error="Use the manual photo workflow to approve a photo"),400
        try:
            image=str(body.get("image_url") or "")[:2048]
            pn,name,mfg=item["part_number"],item["name"],item["manufacturer"]
            digest=""
            if body.get("fingerprint") is True:
                try:
                    from backend.ai.parts_visual_search import prepare_image
                    _,digest,_,_=prepare_image(image)
                except (OSError,ValueError):
                    pass
            intelligence.feedback(pn,name,mfg,image,"rejected",str(user.get("id") or ""),digest=digest)
            gallery=visuals.get_gallery(pn,name,mfg) or []
            filtered=[p for p in gallery if p.get("image_url")!=image]
            if filtered:
                visuals.save_gallery(pn,name,mfg,filtered,durable=True)
            elif gallery:
                visuals.invalidate_gallery(pn,name,mfg)
            return jsonify(ok=True,item=visuals.present(item))
        except ValueError as exc:
            return jsonify(ok=False,error=str(exc)),400
