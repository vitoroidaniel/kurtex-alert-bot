"""Explicit release freeze. No remote toggle, automatic expiry or auth bypass.

The environment is pinned at process startup. Railway must stop old writers
and drain requests before the operator records freeze evidence.
"""
import json
import os

def active():
    mode=os.getenv("KURTEX_MAINTENANCE_MODE","off")
    if mode not in ("on","off"):raise RuntimeError("Invalid KURTEX_MAINTENANCE_MODE")
    return mode=="on"

def require_writers_enabled():
    if active():raise RuntimeError("Maintenance freeze: writer startup refused")

def status(frozen):
    return {"active":frozen,"code":"maintenance" if frozen else "available"}

def register_api_gate(app):
    from flask import jsonify,request
    frozen=active()
    def response(data,code):
        r=jsonify(data);r.status_code=code
        r.headers["Cache-Control"]="private, no-store"
        if code==503:r.headers["Retry-After"]="30"
        return r
    def maintenance_status():return response(status(frozen),200)
    app.add_url_rule("/health/maintenance","kurtex_maintenance_status",maintenance_status,methods=["GET"])
    @app.before_request
    def gate():
        if request.path=="/health/maintenance" and request.method in ("GET","HEAD"):return maintenance_status()
        if not frozen:return None
        if request.path=="/health/live" and request.method in ("GET","HEAD"):return response({"alive":True,"active":True},200)
        # GET handlers may mutate auth, presence and application state too.
        return response({"error":"Scheduled maintenance","active":True,"code":"maintenance"},503)
    return frozen

def serve_frozen(data_dir):
    """Start only a status process on the legacy volume; never import bot or API."""
    from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
    from bot_app.instance_lock import acquire
    lease=acquire(data_dir,required=True)
    if lease is None:raise RuntimeError("Legacy writer lock still held; freeze not established")
    class Handler(BaseHTTPRequestHandler):
        def reply(self):
            live=self.path in ("/health/live","/health/maintenance") and self.command in ("GET","HEAD")
            body=json.dumps(status(True) if self.path=="/health/maintenance" else {"active":True,"code":"maintenance"}).encode()
            self.send_response(200 if live else 503)
            self.send_header("Content-Type","application/json")
            self.send_header("Cache-Control","private, no-store")
            self.send_header("Content-Length",str(len(body)))
            if not live:self.send_header("Retry-After","30")
            self.end_headers()
            if self.command!="HEAD":self.wfile.write(body)
        do_GET=do_HEAD=do_POST=do_PUT=do_PATCH=do_DELETE=do_OPTIONS=reply
        def log_message(self,*args):pass
    port=int(os.environ.get("PORT",os.environ.get("DASHBOARD_PORT","8080")))
    print("[MAINTENANCE] legacy writer lock acquired; bot, API, periodic backup and business writers not started",flush=True)
    try:
        with ThreadingHTTPServer(("0.0.0.0",port),Handler) as server:server.serve_forever()
    finally:lease.close()
