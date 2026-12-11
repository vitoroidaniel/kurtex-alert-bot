"""Parts Manual search routes; explicit dependencies preserve the server contract."""
import json
import os
import re
import time
import urllib.request
from flask import Response, jsonify, request, session


def register(app, logger):
    _PART_IMAGE_CACHE = {}

    _PART_IMAGE_CONTEXT = {
        "air": "heavy duty semi truck air brake pneumatic component",
        "brakes": "heavy duty semi truck air brake component",
        "suspension": "American semi truck trailer suspension component",
        "electrical": "heavy duty diesel semi truck electrical component",
        "engine": "heavy duty diesel semi truck engine component",
        "aftertreatment": "heavy duty diesel truck DPF DEF aftertreatment component",
        "trailer": "American semi truck trailer component",
        "reefer": "Thermo King Carrier refrigerated semi trailer reefer component",
    }
    _PART_IMAGE_BAD_WORDS = {
        "shell", "seashell", "snail", "mollusc", "mollusk", "gastropod", "animal", "plant",
        "flower", "bird", "fish", "food", "toy", "artwork", "painting", "sculpture", "logo", "map",
    }
    _PART_IMAGE_GOOD_DOMAINS = (
        "bendix", "cummins", "detroit", "freightliner", "paccar", "kenworth", "peterbilt", "volvo",
        "mack", "thermoking", "carrier", "fleetpride", "finditparts", "hendrickson", "safholland",
        "meritor", "wabco", "haldex", "dorman", "dayco", "gates", "denso", "delco", "bosch",
    )

    def _part_tokens(value: str):
        words = re.findall(r"[a-z0-9]+", (value or "").lower())
        stop = {"and", "the", "system", "assembly", "unit", "truck", "semi", "heavy", "duty", "part", "component"}
        return {w for w in words if len(w) >= 3 and w not in stop}

    def _serper_part_images(part_name: str, category: str = "", keywords: str = "", limit: int = 4):
        """Find real heavy-duty component photos through Serper's Google Images endpoint.

        Results stay remote: Kurtex stores only short-lived search metadata, never the image bytes.
        The API key is read server-side from SERPER_API_KEY and is never exposed to the browser.
        """
        api_key = os.getenv("SERPER_API_KEY", "").strip()
        if not api_key:
            return [], "serper_not_configured"

        clean_name = re.sub(r"[^a-zA-Z0-9 /+&()._-]+", " ", (part_name or "")).strip()[:100]
        clean_keywords = re.sub(r"[^a-zA-Z0-9 /+&()._-]+", " ", (keywords or "")).strip()[:180]
        category = re.sub(r"[^a-zA-Z]+", "", (category or "").lower())[:30]
        if not clean_name:
            return [], "missing_query"

        cache_key = ("serper|" + clean_name + "|" + category + "|" + clean_keywords).lower()
        cached = _PART_IMAGE_CACHE.get(cache_key)
        if cached and time.time() - cached[0] < 30 * 86400:
            return cached[1], "serper_cache"

        context = _PART_IMAGE_CONTEXT.get(category, "American heavy duty diesel semi truck component")
        # Component name remains first so Google Images understands what object must be visible.
        queries = [
            f'{clean_name} {context}',
            f'{clean_name} heavy duty truck part',
        ]
        required = _part_tokens(clean_name)
        candidates = {}

        for search_query in queries:
            body = json.dumps({"q": search_query, "gl": "us", "hl": "en", "num": 20}).encode("utf-8")
            req = urllib.request.Request(
                "https://google.serper.dev/images",
                data=body,
                headers={"X-API-KEY": api_key, "Content-Type": "application/json", "User-Agent": "KurtexDashboard/1.2"},
                method="POST",
            )
            try:
                with urllib.request.urlopen(req, timeout=8) as resp:
                    data = json.loads(resp.read().decode("utf-8"))
            except Exception as exc:
                logger.info("Serper part image lookup failed for %r: %s", search_query, exc)
                continue

            for item in data.get("images") or []:
                title = str(item.get("title") or "").strip()
                source = str(item.get("source") or "").strip()
                source_url = str(item.get("link") or "").strip()
                image_url = str(item.get("imageUrl") or item.get("thumbnailUrl") or "").strip()
                thumb_url = str(item.get("thumbnailUrl") or image_url).strip()
                if not image_url or not source_url or not source_url.startswith(("http://", "https://")):
                    continue
                hay = (title + " " + source + " " + source_url).lower()
                if any(bad in hay for bad in _PART_IMAGE_BAD_WORDS):
                    continue
                tokens = _part_tokens(hay)
                component_hits = len(required & tokens)
                # Multi-word names can tolerate one omitted word; one-word parts must match exactly.
                minimum_hits = 1 if len(required) <= 2 else 2
                if required and component_hits < minimum_hits:
                    continue
                automotive = any(x in hay for x in ("truck", "diesel", "semi", "tractor", "trailer", "automotive", "engine", "brake", "suspension", "reefer"))
                trusted = any(domain in hay for domain in _PART_IMAGE_GOOD_DOMAINS)
                score = component_hits * 12 + (8 if automotive else 0) + (10 if trusted else 0)
                if clean_name.lower() in title.lower():
                    score += 12
                # Serper already searched with heavy-duty context; accept a strong exact-name result even
                # when the merchant title itself omits words such as "truck".
                if not automotive and not trusted and component_hits < max(1, len(required)):
                    continue
                key = image_url
                candidate = {
                    "image_url": image_url,
                    "thumbnail_url": thumb_url,
                    "source_url": source_url,
                    "title": title or clean_name,
                    "source": source,
                    "provider": "Serper / Google Images",
                    "score": score,
                }
                if key not in candidates or score > candidates[key]["score"]:
                    candidates[key] = candidate

            if len(candidates) >= limit:
                break

        results = sorted(candidates.values(), key=lambda x: (-x["score"], x["title"].lower()))[:max(1, min(limit, 4))]
        for item in results:
            item.pop("score", None)
        _PART_IMAGE_CACHE[cache_key] = (time.time(), results)
        return results, "serper"

    @app.route("/api/part_search")
    def api_part_search():
        """Live Parts Manual search for names, OEM numbers and manufacturer part numbers."""
        if not session.get("user"):
            return jsonify({"ok": False, "error": "unauthorized"}), 401
        q = (request.args.get("q") or "").strip()
        if not q:
            return jsonify({"ok": False, "error": "Enter a part name or part number"}), 400
        q = q[:120]
        from backend.ai.parts_ai_lookup import search_part_images
        part_number_like = bool(len(q) >= 4 and re.search(r"\d", q) and re.fullmatch(r"[A-Za-z0-9._\-/ ]+", q))
        results, provider = search_part_images(
            part_number=q if part_number_like else "",
            name="" if part_number_like else q,
            limit=8,
        )
        return jsonify({
            "ok": True,
            "query": q,
            "part_number_like": part_number_like,
            "results": results,
            "provider": provider,
            "configured": bool(os.getenv("SERPER_API_KEY", "").strip()),
        })

    @app.route("/api/part_image")
    def api_part_image():
        if not session.get("user"):
            return jsonify({"ok": False, "error": "unauthorized"}), 401
        q = (request.args.get("q") or "").strip()
        cat = (request.args.get("cat") or "").strip()
        pn = (request.args.get("part_number") or "").strip()
        mfg = (request.args.get("manufacturer") or "").strip()
        if not q and not pn:
            return jsonify({"ok": False, "error": "Missing part query"}), 400
        from backend.ai.parts_ai_lookup import search_part_images
        results, provider = search_part_images(part_number=pn, name=q, manufacturer=mfg, category=cat, limit=8)
        return jsonify({
            "ok": bool(results), "results": results, "result": results[0] if results else None,
            "provider": provider,
            "configured": bool(os.getenv("SERPER_API_KEY", "").strip()),
        })

    return (_part_tokens, _serper_part_images, api_part_search, api_part_image,)
