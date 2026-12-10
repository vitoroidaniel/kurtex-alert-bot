"""Independent native API preview on the retained reconciled database.

This private process registers the real application endpoints but accepts no
user sessions, mutates no records and does not advertise application readiness.
It replaces the infrastructure-only API standby with a native application
startup and read check. Never use this entry point for production traffic.
"""
import json
import logging
import os
import re
from urllib.parse import urlsplit

from flask import jsonify
from werkzeug.serving import make_server
from backend.infrastructure.postgres import Postgres
from backend.infrastructure.cache import Cache
from backend.core.role_policy import ROLE_PERMISSION_DEFAULTS,ROLE_PERMISSION_PAGES
from backend.infrastructure.native_services import NativeServices
from api.native_app import create_rehearsal_app

class UnavailableMedia:
    def read_blob(self,digest):
        raise FileNotFoundError("External media is not enabled in preview")
    def put_blob(self,raw):
        raise PermissionError("Preview is read-only")

def main():
    if os.environ.get("RAILWAY_SERVICE_NAME")!="kurtex-api" or os.environ.get("KURTEX_RUNTIME")!="native-api-preview":
        raise RuntimeError("Explicit private API preview role required")
    if any(os.getenv(k) for k in ("BOT_TOKEN","DATABASE_URL","RAILWAY_PUBLIC_DOMAIN","KURTEX_SESSION_SECRET")):
        raise RuntimeError("Preview must not accept public traffic or bot credentials")
    database=os.environ["KURTEX_CANDIDATE_DATABASE"]
    import_id=os.environ["KURTEX_NATIVE_IMPORT_ID"]
    manifest=os.environ["KURTEX_CANDIDATE_MANIFEST"]
    if not re.fullmatch(r"kurtex_rehearsal_[a-f0-9]{32}",database) or not re.fullmatch(r"[a-f0-9]{32}",import_id) or not re.fullmatch(r"[a-f0-9]{64}",manifest):
        raise ValueError("Expected verified candidate identity")
    url=urlsplit(os.environ["KURTEX_DATABASE_URL"])._replace(path="/"+database).geturl()
    cache=Cache(os.environ["KURTEX_REDIS_URL"],"kurtex-preview-"+import_id,private_only=True)
    try:
        with Postgres(url,private_only=True,min_size=1,max_size=4) as pg:
            with pg.transaction(read_only=True) as conn:
                row=conn.execute("SELECT report FROM public.kurtex_candidate_evidence WHERE id=1").fetchone()
                report=row["report"] if row else {}
                if (report.get("database")!=database or report.get("import_id")!=import_id or
                    report.get("manifest_sha256")!=manifest or not report.get("exact_rows_verified") or
                    not report.get("financial_cents_match") or report.get("application_ready") is not False):
                    raise RuntimeError("Candidate evidence does not match")
                mode=conn.execute("SHOW default_transaction_read_only").fetchone()
                if mode["default_transaction_read_only"]!="on":
                    raise RuntimeError("Retained candidate must default to read-only")
            services=NativeServices.from_rehearsal(pg,import_id,media=UnavailableMedia(),
                permission_defaults=ROLE_PERMISSION_DEFAULTS,pages=ROLE_PERMISSION_PAGES,presence=cache)
            app=create_rehearsal_app(services)
            # Reuse the actual board read repository, with no account impersonation.
            board=services.cases.board_snapshot("startup","read-only")
            roster=services.roster.get_all_user_dicts()
            redis_ok=bool(cache.client.ping())
            if not redis_ok:
                raise RuntimeError("Redis private connection failed")
            def infrastructure():
                try:
                    with pg.transaction(read_only=True) as conn:
                        conn.execute("SELECT 1")
                    if not cache.client.ping():
                        raise RuntimeError("Redis unavailable")
                    return jsonify(role="native-api-preview",postgres=True,redis=True,
                                   registered_routes=len(list(app.url_map.iter_rules())),
                                   application_ready=False)
                except Exception:
                    return jsonify(role="native-api-preview",application_ready=False),503
            app.add_url_rule("/health/infrastructure","preview_infrastructure",infrastructure,methods=["GET"])
            app.add_url_rule("/health/ready","preview_not_ready",lambda:(jsonify(application_ready=False),503),methods=["GET"])
            # The original before_request rejects every route except health
            # without a signing key. Exempt only these non-sensitive probes.
            checks=app.before_request_funcs[None]
            original=checks[0]
            from flask import request
            def validate():
                if request.endpoint in ("preview_infrastructure","preview_not_ready"):
                    return None
                return original()
            checks[0]=validate
            print("[NATIVE API PREVIEW] "+json.dumps({"database":database,"import_id":import_id,
                "cases_in_backup":report["cases"],"active_board_cases":board["total"],"users":len(roster),
                "registered_routes":len(list(app.url_map.iter_rules())),
                "postgres":True,"redis":True,"application_ready":False},sort_keys=True),flush=True)
            server=make_server("0.0.0.0",int(os.getenv("PORT","8080")),app,threaded=True)
            server.serve_forever()
    finally:
        cache.close()

if __name__=="__main__":
    main()
