"""CI-only real gateway processes on loopback TLS, with the native fixture API.

Private frontend repositories run this from their own checkout. No production
secrets, Railway services or real Telegram deliveries are required.
"""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
import gzip
import json
import os
from pathlib import Path
import re
import secrets
import socket
import subprocess
import sys
import threading
import time
from urllib.parse import urlsplit
from unittest.mock import patch

import requests
from werkzeug.serving import make_server
from backend.infrastructure.validation_probe import settings
from backend.infrastructure.workspace_http_rehearsal import run

ASSETS={
    "desktop":"/static/css/dist/app.css",
    "live-board":"/static/js/features/live-board.js",
    "mobile":"/m-static/js/mobile-v2.js",
}

def port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1",0))
        return sock.getsockname()[1]

def stop(process):
    process.terminate()
    try:process.wait(timeout=8)
    except subprocess.TimeoutExpired:process.kill();process.wait(timeout=5)

def wait_ready(process,origin,cert):
    for _ in range(100):
        if process.poll() is not None:raise RuntimeError("Gateway exited before readiness")
        try:
            if requests.get(origin+"/health",verify=cert,timeout=1).status_code==200:return
        except requests.RequestException:pass
        time.sleep(.15)
    raise RuntimeError("Gateway did not become ready")

def read(client,url,**kwargs):
    r=client.get(url,timeout=20,allow_redirects=False,**kwargs)
    return r

def sign_in(browser, auth, origin, api, services, *, expected_id, query="", use_code=True):
    start = read(browser, origin + "/login" + query)
    assert start.status_code == 302
    location = start.headers["Location"]
    assert location.startswith(api + "/auth/web/start?")
    done = read(auth, location)
    assert done.status_code == 302
    if use_code:
        csrf = read(auth, api + "/login").json()["csrf"]
        done = auth.post(api + "/auth/account-code",
                         data={"code": services.tokens.issue_code(expected_id), "csrf": csrf},
                         timeout=20, allow_redirects=False)
    assert done.status_code == 302 and done.headers["Location"].startswith(origin + "/auth/complete?")
    response = read(browser, done.headers["Location"])
    assert response.status_code == 302 and browser.cookies.get("session")
    assert read(browser, origin + "/api/frontend/bootstrap").json()["user"]["id"] == expected_id


def verify_account_switch(origins, cert, api, services):
    # Requests scopes cookies to hosts, not ports. Model each production host
    # with a separate cookie jar while sharing the central sign-in session.
    desktop, board = origins["desktop"], origins["live-board"]
    with requests.Session() as auth, requests.Session() as dashboard, requests.Session() as live:
        auth.verify = dashboard.verify = live.verify = cert
        sign_in(dashboard, auth, desktop, api, services, expected_id=101)
        sign_in(live, auth, board, api, services, expected_id=101, use_code=False)
        previous = dashboard.cookies.get("session")
        sign_in(dashboard, auth, desktop, api, services, expected_id=102, query="?force=1")
        with requests.Session() as stale:
            stale.verify = cert
            stale.cookies.set("session", previous)
            for client, origin in ((stale, desktop), (live, board)):
                for path in ("/api/frontend/bootstrap", "/api/workspace/board"):
                    rejected = read(client, origin + path)
                    assert rejected.status_code == 401, (path, rejected.status_code)
        sign_in(live, auth, board, api, services, query="?sync=1", expected_id=102, use_code=False)
        assert read(live, board + "/api/workspace/board").status_code == 200


def verify(app,services,root,desktop,mobile,browser_checks=False,load_seconds=0,load_clients=50):
    if os.getenv("GITHUB_ACTIONS")!="true" or os.getenv("KURTEX_VALIDATION_MODE")!="ci":
        raise RuntimeError("Deployment rehearsal requires isolated GitHub CI")
    cert=str(root/"gateway-cert.pem");key=str(root/"gateway-key.pem")
    subprocess.run(["openssl","req","-x509","-newkey","rsa:2048","-nodes","-days","1","-keyout",key,"-out",cert,
                    "-subj","/CN=localhost","-addext","subjectAltName=DNS:localhost,IP:127.0.0.1"],check=True,capture_output=True)
    targets={}
    if desktop:targets.update({"desktop":desktop,"live-board":desktop})
    if mobile:targets["mobile"]=mobile
    if not targets:raise ValueError("At least one frontend checkout required")
    origins={kind:"https://localhost:"+str(port()) for kind in targets}
    env_keys={"desktop":"DESKTOP_PUBLIC_URL","live-board":"LIVE_BOARD_PUBLIC_URL","mobile":"MOBILE_PUBLIC_URL"}
    config={env_keys[k]:v for k,v in origins.items()}
    # The actual native fixture API is served over TLS, not a response mock.
    server=make_server("127.0.0.1",0,app,threaded=True,ssl_context=(cert,key))
    api="https://localhost:"+str(server.server_port)
    thread=threading.Thread(target=server.serve_forever,daemon=True)
    with ExitStack() as stack,patch.dict(os.environ,config):
        thread.start()
        stack.callback(server.server_close);stack.callback(thread.join,5);stack.callback(server.shutdown)
        clients={};results={}
        for kind,checkout in targets.items():
            env={**os.environ,"FRONTEND_SECRET":secrets.token_urlsafe(48),"BOT_API_URL":api,"BOT_PUBLIC_URL":api,
                "KURTEX_APP_MODE":kind if kind!="mobile" else "desktop","REQUESTS_CA_BUNDLE":cert,
                "PUSH_WORKER_DISABLED":"1","PUSH_DB_PATH":str(root/"push-fixture.sqlite3"),
                "LIVE_BOARD_PUBLIC_URL":origins.get("live-board","https://live-board.example.test"),
                "DESKTOP_PUBLIC_URL":origins.get("desktop","https://desktop.example.test")}
            logfile=stack.enter_context(open(root/(kind+".log"),"w+"))
            proc=subprocess.Popen([sys.executable,"-m","gunicorn","web:app","--bind","127.0.0.1:"+str(urlsplit(origins[kind]).port),
                    "--workers","2","--threads","4","--timeout","45","--certfile",cert,"--keyfile",key],
                    cwd=checkout,env=env,stdout=logfile,stderr=logfile)
            stack.callback(stop,proc)
            try:wait_ready(proc,origins[kind],cert)
            except Exception:
                logfile.seek(0);print(logfile.read()[-4000:],flush=True);raise
            anonymous=requests.get(origins[kind]+"/api/workspace/board",verify=cert,timeout=10)
            assert anonymous.status_code==401
            client = stack.enter_context(requests.Session())
            client.verify = cert
            with requests.Session() as auth:
                auth.verify = cert
                sign_in(client, auth, origins[kind], api, services, expected_id=101)
            html=read(client,origins[kind]+"/",headers={"User-Agent":"Kurtex CI Desktop"})
            assert html.status_code==200,(kind,html.status_code)
            assert "workspace-csrf" in html.text or kind=="mobile",(kind,"missing csrf")
            assert "no-store" in html.headers.get("Cache-Control",""),kind
            board=read(client,origins[kind]+"/api/workspace/board")
            assert board.status_code==200 and any(c.get("full_id")=="cross-service-report" for c in board.json()["cases"]),kind
            assert "no-store" in board.headers.get("Cache-Control","")
            bootstrap=read(client,origins[kind]+"/api/frontend/bootstrap").json()
            csrf=bootstrap["workspace_csrf"]
            path="/api/preferences/interface"
            denied=client.put(origins[kind]+path,json={"interface":{"theme":"dark"}},timeout=10)
            assert denied.status_code==403,(kind,denied.status_code)
            changed=client.put(origins[kind]+path,json={"interface":{"theme":"dark"}},headers={"X-Workspace-CSRF":csrf},timeout=10)
            assert changed.status_code==200,(kind,changed.status_code)
            with client.get(origins[kind]+ASSETS[kind],headers={"Accept-Encoding":"gzip"},stream=True,timeout=15) as asset:
                assert asset.status_code==200
                encoded=asset.raw.read()
                decoded=gzip.decompress(encoded) if asset.headers.get("Content-Encoding")=="gzip" else encoded
                assert len(decoded)>1000
                results[kind]={"html_bytes":len(html.content),"asset_bytes":len(decoded),"asset_wire_bytes":len(encoded),
                    "asset_encoding":asset.headers.get("Content-Encoding","identity")}
            clients[kind]=client
        if "desktop" in targets:
            verify_account_switch(origins, cert, api, services)
            results["live-board"]["account_switch_verified"] = True
        # Each thread uses a separate requests session and a copy of a real SSO cookie.
        tasks=[kind for _ in range(30) for kind in targets]
        def probe(kind):
            started=time.perf_counter()
            with requests.Session() as c:
                c.verify=cert;c.cookies.set("session",clients[kind].cookies.get("session"))
                r=read(c,origins[kind]+"/api/workspace/board")
                assert r.status_code==200 and any(x.get("full_id")=="cross-service-report" for x in r.json()["cases"])
            return round((time.perf_counter()-started)*1000,2)
        with ThreadPoolExecutor(max_workers=15) as pool:latencies=sorted(pool.map(probe,tasks))
        if load_seconds:
            from backend.infrastructure.gateway_load_rehearsal import sustained_reads
            load=sustained_reads(origins,clients,cert,seconds=load_seconds,concurrency=load_clients)
            print('[SUSTAINED GATEWAY LOAD] '+json.dumps(load,sort_keys=True),flush=True)
        if browser_checks:
            from playwright.sync_api import sync_playwright
            with sync_playwright() as pw:
                browser=pw.chromium.launch(args=["--no-sandbox"])
                try:
                    for kind,client in clients.items():
                        context=browser.new_context(ignore_https_errors=True,viewport={"width":390 if kind=="mobile" else 1440,"height":844 if kind=="mobile" else 900})
                        origin=origins[kind]
                        context.add_cookies([{"name":"session","value":client.cookies.get("session"),"url":origin,"secure":True,"httpOnly":True}])
                        # Block third-party fonts/images and any production URL in fixture HTML.
                        context.route("**/*",lambda route:route.continue_() if urlsplit(route.request.url).hostname=="localhost" else route.abort())
                        page=context.new_page();errors=[]
                        page.on("pageerror",lambda exc:errors.append(str(exc)[:160]))
                        response=page.goto(origin+"/",wait_until="domcontentloaded",timeout=30000)
                        assert response.status==200
                        assert page.locator("body").count()==1
                        assert page.evaluate("""async () => {
                            const bootstrap = await fetch('/api/frontend/bootstrap');
                            const board = await fetch('/api/workspace/board');
                            return bootstrap.ok && board.ok && (await bootstrap.json()).user.id === 101 &&
                                (await board.json()).cases.some(c => c.full_id === 'cross-service-report');
                        }"""), kind
                        page.wait_for_timeout(300)
                        assert not errors, (kind, errors)
                        results[kind]["browser_page_errors"]=errors
                        results[kind]["dom_nodes"]=page.locator("*").count()
                        if load_seconds:
                            from backend.infrastructure.gateway_load_rehearsal import browser_heap
                            results[kind]["browser_memory"]=browser_heap(context,page,origin)
                            assert not errors,(kind,errors)
                        context.close()
                finally:browser.close()
        print("[GATEWAY DEPLOYMENT REHEARSAL] "+json.dumps({"clients":results,"requests":len(tasks),"concurrent_clients":15,
            "p95_ms":latencies[max(0,int(.95*len(latencies)+.999)-1)],"max_ms":latencies[-1],
            "scope":"actual Gunicorn gateways + native fixture API over localhost TLS; synthetic database, offline Telegram"},sort_keys=True),flush=True)

def main():
    settings()
    if os.getenv("GITHUB_ACTIONS")!="true" or os.getenv("KURTEX_VALIDATION_MODE")!="ci":raise RuntimeError("CI only")
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--desktop",type=Path)
    parser.add_argument("--mobile",type=Path)
    parser.add_argument("--browser",action="store_true")
    parser.add_argument("--load-seconds",type=int,default=0)
    parser.add_argument("--load-clients",type=int,default=50)
    args=parser.parse_args()
    run(lambda app,services,root:verify(app,services,root,args.desktop.resolve() if args.desktop else None,args.mobile.resolve() if args.mobile else None,args.browser,args.load_seconds,args.load_clients))

if __name__=="__main__":main()
