"""Parts Manual catalog routes; explicit dependencies preserve the server contract."""
import json
import os
import re
import time
import urllib.request
from flask import Response, jsonify, request, session


def register(app, logger, _current_viewer_role, _cf_ai, ai_configured, *, catalog=None, photos=None, visuals=None, intelligence=None):
    supplied=(catalog,photos,visuals,intelligence)
    if any(x is not None for x in supplied) and any(x is None for x in supplied):
        raise ValueError('All Parts Manual repositories must be supplied together')
    if catalog is None:
        from backend.storage import parts_manual_store as catalog, parts_manual_photos as photos, parts_visual_store as visuals, parts_intelligence_store as intelligence
    def deletion_actor(user):
        return {"actor_id":user["id"]} if hasattr(catalog,"restore_batch") else {}

    pm_store=store=catalog
    present,present_many=visuals.present,visuals.present_many
    def _is_parts_manager(user):
        return _current_viewer_role(user) in ("developer", "super_admin", "manager", "admin")


    def _parts_manual_ai_call(messages, max_tokens=1400, temperature=0.15):
        return _cf_ai(messages, max_tokens=max_tokens, temperature=temperature)


    @app.route("/api/parts-manual/visual-assets/<digest>", methods=["GET"])
    def api_parts_visual_asset(digest):
        if not session.get("user"):
            return jsonify({"ok":False,"error":"unauthorized"}),401

        data = visuals.read_asset(digest)
        if data is None:
            return jsonify({"ok":False,"error":"Image unavailable"}),404
        response = Response(data,mimetype="image/jpeg")
        response.headers["Cache-Control"] = "private, max-age=3600"
        response.headers["X-Content-Type-Options"] = "nosniff"
        return response


    @app.route("/api/parts-manual/manual-photos/<photo_id>", methods=["GET"])
    def api_parts_manual_photo_bytes(photo_id):
        if not session.get("user"):
            return jsonify(ok=False,error="unauthorized"),401

        if not re.fullmatch(r"[a-f0-9]{32}",photo_id):
            return jsonify(ok=False,error="Photo not found"),404
        data=photos.read(photo_id)
        if data is None:
            return jsonify(ok=False,error="Photo not found"),404
        response=Response(data,mimetype="image/jpeg")
        response.headers["Cache-Control"]="private, max-age=3600"
        response.headers["X-Content-Type-Options"]="nosniff"
        return response


    @app.route("/api/parts-manual/<part_id>/manual-photos", methods=["POST"])
    def api_parts_manual_photos(part_id):
        user=session.get("user")
        if not user:
            return jsonify(ok=False,error="unauthorized"),401

        if not store.get_part(part_id):
            return jsonify(ok=False,error="Part not found"),404
        try:
            added=None
            uploaded=request.files.get("image")
            if uploaded is not None:
                added=photos.add(part_id,str(user.get("id") or ""),raw=uploaded.stream.read(photos.MAX_UPLOAD+1))
            else:
                body=request.get_json(silent=True) or {}
                action=body.get("action","add")
                if action=="add":
                    added=photos.add(part_id,str(user.get("id") or ""),url=body.get("url"))
                    item=store.get_part(part_id)
                    if item and _is_parts_manager(user):
                        try:
                            intelligence.feedback(item["part_number"],item["name"],item["manufacturer"],str(body.get("url") or "").strip(),"approved",str(user.get("id") or ""))
                        except Exception:
                            logger.warning("Photo saved but feedback registry unavailable")
                else:
                    photos.change(part_id,str(body.get("photo_id") or ""),action,**deletion_actor(user))
            return jsonify(ok=True,added=added,item=present(store.get_part(part_id)))
        except ValueError as exc:
            return jsonify(ok=False,error=str(exc)),400


    @app.route("/api/parts-manual", methods=["GET", "POST"])
    def api_parts_manual():
        user = session.get("user")
        if not user:
            return jsonify({"ok": False, "error": "unauthorized"}), 401

        if request.method == "GET":
            q = (request.args.get("q") or "").strip()
            category = (request.args.get("category") or "all").strip().lower()
            items = pm_store.list_parts(q=q, category=category)
            return jsonify({
                "ok": True,
                "items": present_many(items),
                "total": len(items),
                "can_manage": _is_parts_manager(user),
                "can_maintain": _current_viewer_role(user) == "developer",
                "active_import": pm_store.get_import_lock(),
                "serper_configured": bool(os.getenv("SERPER_API_KEY", "").strip()),
                "ai_configured": bool(ai_configured()),
            })
        body = request.get_json(silent=True) or {}
        actor_id = str(user.get("id") or "")
        actor_name = str(user.get("name") or user.get("first_name") or user.get("username") or "Agent").strip()
        try:
            item = pm_store.create_part(body, actor_id=actor_id, actor_name=actor_name)
            return jsonify({"ok": True, "item": present(item)}), 201
        except ValueError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 400


    @app.route("/api/parts-manual/ai-enrich", methods=["POST"])
    def api_parts_manual_ai_enrich():
        user = session.get("user")
        if not user:
            return jsonify({"ok": False, "error": "unauthorized"}), 401
        body = request.get_json(silent=True)
        if not isinstance(body,dict):return jsonify(ok=False,error="Invalid part request"),400
        if any(not isinstance(body.get(k,""),str) or len(body.get(k,""))>12000 for k in ("part_number","name","manufacturer","category","equipment_type","related_context","notes")):return jsonify(ok=False,error="Invalid part fields"),400
        from backend.ai.parts_ai_lookup import enrich_part_with_ai
        ai_callable = _parts_manual_ai_call if (ai_configured()) else None
        try:
            result = enrich_part_with_ai(
                part_number=body.get("part_number") or "",
                name=body.get("name") or "",
                manufacturer=body.get("manufacturer") or "",
                category=body.get("category") or "",
                equipment_type=body.get("equipment_type") or "",
                related_context=body.get("related_context") or "",
                notes=body.get("notes") or "",
                source_urls=body.get("source_urls") or "",
                ai_fn=ai_callable, visual_registry=visuals,
                identity_lookup=getattr(catalog, "get_verified_identity", None),
            )
            return jsonify({"ok": True, **result})
        except ValueError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 400
        except Exception as exc:
            logger.warning("Parts AI enrich failed: %s",type(exc).__name__)
            return jsonify({"ok": False, "error": "AI enrichment temporarily unavailable"}), 500


    @app.route("/api/parts-manual/<part_id>", methods=["GET", "PUT", "DELETE"])
    def api_parts_manual_item(part_id):
        user = session.get("user")
        if not user:
            return jsonify({"ok": False, "error": "unauthorized"}), 401

        existing = pm_store.get_part(part_id)
        if not existing:
            return jsonify({"ok": False, "error": "Part not found"}), 404
        if request.method == "GET":
            return jsonify({"ok": True, "item": present(existing)})
        if request.method == "DELETE":
            if not (_is_parts_manager(user) or str(existing.get("created_by") or "") == str(user.get("id") or "")):
                return jsonify({"ok": False, "error": "Only managers or the creator can delete this part."}), 403
            pm_store.delete_part(part_id,**deletion_actor(user))
            return jsonify({"ok": True})
        body = request.get_json(silent=True) or {}
        try:
            updated = pm_store.update_part(part_id, body)
            if updated:
                intelligence.record_correction(existing,updated,str(user.get("id") or ""))
            return jsonify({"ok": True, "item": present(updated)})
        except ValueError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 400


    @app.route("/api/parts-manual/<part_id>/refresh-ai", methods=["POST"])
    def api_parts_manual_refresh_ai(part_id):
        user = session.get("user")
        if not user:
            return jsonify({"ok": False, "error": "unauthorized"}), 401

        from backend.ai import parts_ai_lookup as lookup, parts_visual_search as visual
        existing = pm_store.get_part(part_id)
        if not existing:
            return jsonify(ok=False,error="Part not found"),404
        mode=(request.get_json(silent=True) or {}).get("mode","photos")
        if mode not in ("photos","prices","identity"):
            return jsonify(ok=False,error="Invalid refresh mode"),400
        pn,name,mfg=existing["part_number"],existing["name"],existing["manufacturer"]
        if mode == "identity":
            if not (_is_parts_manager(user) or str(existing.get("created_by") or "") == str(user.get("id") or "")):
                return jsonify(ok=False,error="Only managers or the creator can re-identify this part."),403
            if not pn:
                return jsonify(ok=False,error="An exact part number is required."),400
            try:
                ai_callable = _parts_manual_ai_call if ai_configured() else None
                result = lookup.enrich_part_with_ai(part_number=pn, equipment_type=existing.get("equipment_type",""),
                          related_context=existing.get("related_context",""),ai_fn=ai_callable,identity_only=True,
                          visual_registry=visuals,identity_lookup=getattr(catalog,"get_verified_identity",None))
                if not result.get("identity_resolved") or not result.get("web_hits"):
                    return jsonify(ok=False,error="No reliable exact-part evidence. Existing information was preserved."),422
                updated = pm_store.reidentify_part(part_id, existing, result["draft"])
                if updated is None:
                    return jsonify(ok=False,error="Part changed during lookup. Retry."),409
                return jsonify(ok=True,item=present(updated),mode=mode,changed=True,
                               message="Identity updated from exact-part evidence. Previous information archived.")
            except Exception:
                logger.exception("Parts identity revalidation failed")
                return jsonify(ok=False,error="Identity lookup failed. Existing information was preserved."),500
        known = lookup.confirmed_identity(pn,name)
        if known:
            name = known[0]
        urls=[s["url"] for s in existing.get("sources",[]) if s.get("url")]
        try:
            changes={}
            web, provider=lookup.search_part_web(pn,name,mfg)
            from backend.ai import parts_engine_v3
            if not parts_engine_v3.enabled():
                web=lookup.exact_identity_evidence(pn,web,name)
            image_provider = None
            review_candidates = []
            if mode=="photos":
                if visual.enabled():
                    found=visual.search(pn,name,mfg,existing.get("photos",[]),web,urls,force=True,cross_refs=existing.get("oem_numbers",[]),review=review_candidates,registry=visuals)
                else:
                    found,image_provider=lookup.search_part_images(pn,name,mfg,existing.get("category",""),8)
                incoming=lookup.filter_product_photos(found,pn,name,mfg)
                if incoming:
                    changes["photos"]=incoming if visual.enabled() else lookup.filter_product_photos(existing.get("photos",[])+incoming,pn,name,mfg)
            else:
                if parts_engine_v3.enabled():
                    from backend.ai import parts_intelligence
                    products=parts_intelligence.collect(pn,name,mfg,web,urls)
                    quotes=parts_intelligence.offers(products)
                    refs=parts_intelligence.cross_references(pn,products)
                    intelligence.record_evidence(pn,name,mfg,quotes,refs)
                else:
                    quotes=visual.exact_supplier_quotes(pn,name,mfg,web,urls)
                if quotes:
                    changes["price_quotes"]=quotes
                    changes["estimated_price"]=lookup._summarize_prices([q["price_num"] for q in quotes])
            updated=pm_store.refresh_dynamic_fields(part_id,existing,changes)
            if updated is None:
                return jsonify(ok=False,error="Part was changed or deleted during refresh. Retry."),409
            updated=present(updated)
            count=len(updated.get("photos",[]))
            message=("Product images refreshed." if changes else "No new matching product images were found. Saved prices were not changed.") if mode=="photos" else ("Supplier prices refreshed." if changes else "No exact supplier prices were confirmed. Saved prices were not changed.")
            provider_problem = next((p for p in (image_provider, provider) if p and (p.startswith("provider_") or p == "serper_not_configured")), None)
            if not changes and provider_problem:
                message = "Online search provider is unavailable. Saved information was preserved. Contact an administrator or retry later."
                if provider_problem == "provider_quota":
                    message = "Online search credits are exhausted. Contact an administrator. Saved information was preserved."
                elif provider_problem in ("provider_credentials", "serper_not_configured"):
                    message = "Online search credentials need administrator attention. Saved information was preserved."
            if mode == "photos" and not count and review_candidates:
                message = "Online images found. Review and confirm a matching product photo."
            return jsonify(ok=True,item=updated,mode=mode,changed=bool(changes),message=message,review_candidates=review_candidates if not count else [],search_status=provider_problem if not changes and not review_candidates else None,ai_used=False,photo_count=count,web_hits=len(web),links_parsed=0)
        except Exception:
            logger.exception("Parts %s refresh failed",mode)
            return jsonify(ok=False,error="Refresh failed. Saved information was not overwritten."),500


    @app.route("/api/parts-manual/maintenance", methods=["GET","POST"])
    def api_parts_manual_maintenance():
        user = session.get("user")
        if not user:
            return jsonify(ok=False,error="unauthorized"),401
        if _current_viewer_role(user) != "developer":
            return jsonify(ok=False,error="Developer access required"),403

        if request.method == "GET":
            if request.args.get("recovery")=="1" and hasattr(pm_store,"recovery_batches"):
                offset=request.args.get("offset",0,type=int)
                if not 0<=offset<=2147483647:
                    return jsonify(ok=False,error="Invalid offset"),400
                batches=pm_store.recovery_batches(limit=51,offset=offset)
                response=jsonify(ok=True,batches=batches[:50],next_offset=offset+50 if len(batches)>50 else None)
                response.headers["Cache-Control"]="no-store"
                return response
            items=present_many(pm_store.list_parts())
            from backend.ai import parts_ai_lookup as lookup
            audit=[]
            for i in items:
                issues=[]
                pn=i.get("part_number","")
                if not pn: issues.append("missing_part_number")
                if not i.get("photos"): issues.append("missing_images")
                if not lookup.exact_identity_evidence(pn,i.get("sources",[]),i.get("name","")): issues.append("missing_exact_source")
                if not i.get("summary"): issues.append("missing_description")
                if issues: audit.append({"id":i["id"],"part_number":pn,"name":i["name"],"issues":issues})
            return jsonify(ok=True,total=len(items),ids=[i["id"] for i in items],missing_ids=[i["id"] for i in items if not i["photos"]],audit=audit,engine=intelligence.diagnostics(),daily_limit=os.getenv("PARTS_CF_DAILY_LIMIT","100"))
        body=request.get_json(silent=True) or {}
        if not isinstance(body,dict):
            return jsonify(ok=False,error="Invalid catalog request"),400
        if body.get("action")=="restore" and hasattr(pm_store,"restore_batch"):
            batch=body.get("batch_id")
            if not isinstance(batch,str) or not re.fullmatch(r"[a-f0-9]{32}",batch) or body.get("confirmation")!="RESTORE PARTS":
                return jsonify(ok=False,error="Explicit restoration confirmation required"),400
            try:
                restored=pm_store.restore_batch(batch,user["id"])
            except ValueError as exc:
                return jsonify(ok=False,error=str(exc)),409
            return jsonify(ok=True,restored=restored)
        if body.get("action") != "delete_all" or body.get("confirmation") != "DELETE ALL PARTS" or type(body.get("expected_count")) is not int:
            return jsonify(ok=False,error="Explicit deletion confirmation required"),400
        try:
            count=pm_store.delete_all_parts(body["expected_count"],**deletion_actor(user))
        except ValueError as exc:
            return jsonify(ok=False,error=str(exc)),409
        logger.warning("Parts catalog cleared by developer %s; count=%d",user.get("id"),count)
        return jsonify(ok=True,deleted=count)


    @app.route("/api/parts-manual/maintenance/refresh/<part_id>",methods=["POST"])
    def api_parts_manual_maintenance_refresh(part_id):
        user=session.get("user")
        if not user:
            return jsonify(ok=False,error="unauthorized"),401
        if _current_viewer_role(user)!="developer":
            return jsonify(ok=False,error="Developer access required"),403
        return api_parts_manual_refresh_ai(part_id)

    return (_is_parts_manager, _parts_manual_ai_call, api_parts_visual_asset, api_parts_manual_photo_bytes, api_parts_manual_photos, api_parts_manual, api_parts_manual_ai_enrich, api_parts_manual_item, api_parts_manual_refresh_ai, api_parts_manual_maintenance, api_parts_manual_maintenance_refresh,)
