"""Exercise authenticated workspace route inputs with isolated PostgreSQL fixtures."""
from concurrent.futures import ThreadPoolExecutor
import json
import secrets
import tempfile
from pathlib import Path
from types import SimpleNamespace
import uuid

from flask import Flask, g, jsonify, request, session
from psycopg import sql

from api.routes import native_workspace
from api.native_session import register_session_guard
from api.native_login import register_native_login
from backend.infrastructure.postgres_auth_state import PostgresAuthState
from backend.infrastructure.postgres_permissions import PostgresSecurityAudit
from backend.infrastructure.core_runtime_schema import prepare as prepare_core
from backend.core.role_policy import ROLE_PERMISSION_DEFAULTS, ROLE_PERMISSION_PAGES
from backend.infrastructure.postgres_permissions import PostgresPermissions
from backend.infrastructure.postgres_web_security import PostgresWebSecurity
from backend.infrastructure import case_domain_migration, core_domain_migration
from backend.infrastructure.case_domain_rehearsal import fixture
from backend.infrastructure.case_runtime_schema import prepare
from backend.infrastructure.postgres import Postgres
from backend.infrastructure.postgres_case_reader import PostgresCaseReader
from backend.infrastructure.postgres_board_configuration import PostgresBoardConfiguration
from backend.infrastructure.postgres_board_preferences import PostgresBoardPreferences
from backend.infrastructure.postgres_case_lifecycle import PostgresCaseLifecycle
from backend.infrastructure.postgres_documents import PostgresDocuments
from api import native_stores
from backend.infrastructure.postgres_parts_manual import PostgresPartsManual
from backend.infrastructure.postgres_roster import PostgresRoster
from backend.infrastructure.postgres_workspace import PostgresWorkspace, is_maintenance_report
from backend.infrastructure.validation_probe import settings


def fixture_app(pg, cases_schema, core_schema):
    services = SimpleNamespace(
        cases=PostgresCaseReader(pg, cases_schema),
        documents=PostgresDocuments(pg, core_schema),
        roster=PostgresRoster(pg, core_schema),
        workspace=PostgresWorkspace(pg, cases_schema, core_schema),
        board_configuration=PostgresBoardConfiguration(pg, cases_schema, core_schema),
        accounts=PostgresBoardPreferences(pg, core_schema),
    )
    services.roster.add_user(101, "Synthetic Agent", "test_agent", "agent")
    services.roster.add_user(102, "Synthetic Manager", "test_manager", "super_admin")
    app = Flask(__name__)
    app.config.update(TESTING=True, SECRET_KEY=secrets.token_urlsafe(32))

    @app.before_request
    def load_fixture_session():
        # This harness verifies the workspace gate, not the native login flow.
        uid = session.get("user_id")
        actor = services.roster.get_user(uid) if uid else None
        if actor is None:
            return jsonify(error="Sign in required"), 401
        g.native_actor = {**actor, "id": uid}
        g.native_pages = set(session.get("fixture_pages", []))

    native_workspace.register(app, services)
    return app, services.cases


def client_for(app, *, cases_access=True, uid=101):
    client = app.test_client()
    with client.session_transaction() as state:
        state["user_id"] = uid
        state["fixture_pages"] = ["cases"] if cases_access else []
        state["workspace_csrf"] = secrets.token_urlsafe(32)
        token = state["workspace_csrf"]
    return client, {"X-Workspace-CSRF": token}


def require_status(response, expected):
    if response.status_code != expected:
        raise AssertionError(f"Expected {expected}, got {response.status_code}: {response.get_json()}")
    return response.get_json()


def verify(pg, cases_schema, core_schema):
    app, reader = fixture_app(pg, cases_schema, core_schema)
    endpoint = "/api/workspace/cases"
    payload = {"request_id": "synthetic-browser-1", "unit_number": "QA-201",
               "driver": "Synthetic Driver", "issue": "Synthetic engine repair", "vehicle_type": "truck"}
    client, headers = client_for(app)
    forbidden, forbidden_headers = client_for(app, cases_access=False)
    require_status(app.test_client().post(endpoint, json=payload), 401)
    require_status(client.post(endpoint, json=payload), 403)
    require_status(forbidden.post(endpoint, json=payload, headers=forbidden_headers), 403)

    roster_url = "/api/workspace/agents"
    require_status(forbidden.get(roster_url), 403)
    roster = require_status(client.get(roster_url), 200)
    assert roster["current_user_id"] == 101 and roster["current_user_role"] == "agent"
    assert roster["can_reassign_any"] is False
    assert {a["id"] for a in roster["agents"]}.issuperset({101, 102})
    assert all("on_duty" in a and "shift_names" in a for a in roster["agents"])
    assert "workspace_prefs" in roster and "case_reads" in roster and "custom_lanes" in roster

    order_url = "/api/workspace/order"
    require_status(forbidden.get(order_url), 403)
    initial = require_status(client.get(order_url), 200)
    require_status(client.get("/api/workspace/lanes"), 200)
    require_status(client.get("/api/workspace/categories"), 200)
    payload_order = {"group": "agent_workflow:agent:101", "ids": ["synthetic-case-1"],
                     "version": initial["order"]["version"]}
    require_status(client.put(order_url, json=payload_order), 403)
    require_status(client.put(order_url, json={**payload_order, "ids":["synthetic-case-2"]}, headers=headers), 400)
    changed = require_status(client.put(order_url, json=payload_order, headers=headers), 200)
    assert changed["order"]["groups"][payload_order["group"]] == payload_order["ids"]
    require_status(client.put(order_url, json=payload_order, headers=headers), 409)
    require_status(client.post(order_url + "/reset", headers=headers), 403)
    assert require_status(client.get(order_url), 200)["order"] == changed["order"]

    category_url = "/api/workspace/categories"
    manager, manager_headers = client_for(app, uid=102)
    require_status(client.post(category_url, json={"name":"QA Category"}, headers=headers), 403)
    require_status(manager.post(category_url, json={"name":"QA Category"}), 403)
    initial_categories = require_status(manager.get(category_url), 200)["categories"]
    def add_category(i):
        browser, csrf = client_for(app, uid=102)
        return require_status(browser.post(category_url, json={"name":f"QA Category {i}"}, headers=csrf), 200)
    with ThreadPoolExecutor(max_workers=2) as executor:
        list(executor.map(add_category, range(2)))
    after = require_status(client.get(category_url), 200)["categories"]
    assert all(name in after for name in initial_categories + ["QA Category 0", "QA Category 1"])
    require_status(manager.post(category_url, json={"name":"QA Category 0"}, headers=manager_headers), 400)
    require_status(manager.patch(category_url, json={"old_name":"QA Category 0","new_name":"QA Renamed"}, headers=manager_headers), 200)
    deleted = require_status(manager.delete(category_url, json={"name":"QA Renamed"}, headers=manager_headers), 200)
    assert "QA Renamed" not in deleted["categories"] and "QA Category 1" in deleted["categories"]

    quick_url = "/api/workspace/quick-replies"
    require_status(forbidden.get(quick_url), 403)
    require_status(client.put(quick_url, json={"quick_replies":[]}), 403)
    require_status(client.put(quick_url, json={"quick_replies":[{}]}, headers=headers), 400)
    quick = require_status(client.put(quick_url, json={"quick_replies":[
        {"label":"QA Reply","text":"Test message","slash":"/qa","icon":"bad"},
        {"label":"QA Reply 2","text":"Test message 2","slash":"/qa"}]}, headers=headers), 200)["quick_replies"]
    assert [item["slash"] for item in quick] == ["qa", "qa2"]
    assert quick[0]["icon"] == "ph-lightning"
    assert require_status(client.get(quick_url), 200)["quick_replies"] == quick
    assert require_status(manager.get(quick_url), 200)["quick_replies"] is None
    assert require_status(client.put(quick_url, json={"reset":True}, headers=headers), 200)["quick_replies"] is None

    lane_url = "/api/workspace/lanes"
    require_status(client.post(lane_url,json={"name":"QA Lane"},headers=headers),403)
    require_status(manager.post(lane_url,json={"name":"QA Lane"}),403)
    created_lane = require_status(manager.post(lane_url,json={"name":"QA Lane","color":"#123456"},headers=manager_headers),201)["lane"]
    lane_id = created_lane["id"]
    renamed = require_status(manager.patch(lane_url+"/"+lane_id,json={"name":"QA Renamed","color":"#654321"},headers=manager_headers),200)
    assert renamed["name"]=="QA Renamed" and renamed["color"]=="#654321"
    seeded = "synthetic-case-1"
    original = reader.get(seeded)
    detail = require_status(client.get("/api/case",query_string={"id":seeded}),200)
    require_status(client.patch(endpoint+"/"+seeded,json={"action":"stage","stage":lane_id,"revision":detail["revision"]},headers=headers),200)
    assert reader.get(seeded)["board_stage"]==lane_id
    current_order = require_status(client.get(order_url),200)["order"]
    group = "agent_workflow:stage:"+lane_id
    require_status(client.put(order_url,json={"group":group,"ids":[seeded],"version":current_order["version"]},headers=headers),200)
    deleted = require_status(manager.delete(lane_url+"/"+lane_id,headers=manager_headers),200)
    assert deleted["moved_cases"]==1
    after = reader.get(seeded)
    assert after["board_stage"]=="" and after["amount"]==original["amount"]
    assert after["workspace_notes"]==original["workspace_notes"] and after["workspace_attachments"]==original["workspace_attachments"]
    assert group not in require_status(client.get(order_url),200)["order"]["groups"]
    detail = require_status(client.get("/api/case",query_string={"id":seeded}),200)
    require_status(client.patch(endpoint+"/"+seeded,json={"action":"stage","stage":lane_id,"revision":detail["revision"]},headers=headers),409)
    hidden = require_status(manager.delete(lane_url+"/monitoring",headers=manager_headers),200)
    assert "monitoring" in hidden["deleted_builtin_lanes"]
    restored = require_status(manager.post(lane_url+"/restore",json={"lane_id":"monitoring"},headers=manager_headers),200)
    assert "monitoring" not in restored["deleted_builtin_lanes"]

    pref_url = "/api/workspace/preferences"
    require_status(forbidden.get(pref_url), 403)
    require_status(client.put(pref_url, json={"board_view":"table"}), 403)
    prefs = require_status(client.put(pref_url, json={"board_view":"table"}, headers=headers), 200)
    assert prefs["preferences"]["board_view"] == "grid"
    assert require_status(client.get(pref_url), 200)["preferences"]["board_view"] == "grid"
    require_status(client.delete("/api/workspace/shared-views/missing", headers=headers), 404)
    read_url = "/api/workspace/read-state"
    require_status(client.post(read_url, json={}, headers=headers), 400)
    newest = "2026-12-10T18:30:00+00:00"
    require_status(client.post(read_url, json={"reads":{"synthetic-case-1":newest}}, headers=headers), 200)
    reads = require_status(client.post(read_url, json={"reads":{"synthetic-case-1":"2026-12-10T18:00:00+00:00"}}, headers=headers), 200)
    assert reads["case_reads"]["synthetic-case-1"] == newest

    report = require_status(
        client.get("/api/report", query_string={"period": "custom", "from": "2026-12-10", "to": "2026-12-10"}),
        200,
    )
    assert report["total"] == 4
    assert reader.report_candidates("2026-11-10", "2026-11-10") == []

    def submit(_):
        concurrent_client, concurrent_headers = client_for(app)
        return require_status(concurrent_client.post(endpoint, json=payload, headers=concurrent_headers), 200)

    with ThreadPoolExecutor(max_workers=4) as executor:
        results = list(executor.map(submit, range(8)))
    ids = {reply["case"]["full_id"] for reply in results}
    assert len(ids) == 1, "Concurrent retries created extra cases"
    case_id = ids.pop()
    with pg.transaction(read_only=True) as conn:
        events = sql.Identifier(cases_schema, "case_events")
        count = conn.execute(sql.SQL("SELECT count(*) AS n FROM {} WHERE case_id=%s").format(events), (case_id,)).fetchone()["n"]
        assert count == 1, "Retried create duplicated the board event"

    seeded = "synthetic-case-1"
    detail = require_status(client.get("/api/case", query_string={"id": seeded}), 200)
    assert detail["expense_resolution"]["total_cents"] == 120050
    write_url = endpoint + "/" + seeded
    edit = {"action": "edit", "revision": detail["revision"],
            "fields": {"expenses": [{"type": "Parts", "amount": "125.75"}]}}
    require_status(client.patch(write_url, json=edit, headers=headers), 200)
    require_status(client.patch(write_url, json=edit, headers=headers), 409)
    saved = require_status(client.get("/api/case", query_string={"id": seeded}), 200)
    assert saved["expense_resolution"]["total_cents"] == 12575
    assert saved["workspace_attachments"] == detail["workspace_attachments"]
    assert reader.get(seeded)["workspace_notes"], "Expense edit lost an existing note"

    lifecycle = PostgresCaseLifecycle(pg, cases_schema, core_schema, is_maintenance_report=is_maintenance_report)
    report = {"vehicle_type": "truck", "unit_number": "QA-201", "issue": "Synthetic Telegram report"}
    first = lifecycle.save_maintenance_report(case_id, report, "Synthetic report", [], delivery_receipt="-100:24")
    retry = lifecycle.save_maintenance_report(case_id, report, "Synthetic report", [], delivery_receipt="-100:24")
    assert first == retry == reader.get(case_id)
    with pg.transaction(read_only=True) as conn:
        count = conn.execute(sql.SQL("SELECT count(*) AS n FROM {} WHERE case_id=%s AND event_type='bot_report'")
                             .format(events), (case_id,)).fetchone()["n"]
    assert count == 1, "Replaying a Telegram receipt duplicated its case event"


def verify_native_sessions(pg, cases_schema, core_schema, security_schema):
    # Real security rows and signed Flask cookies, not the fixture actor shortcut.
    with pg.transaction() as conn:
        conn.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(security_schema)))
        conn.execute(sql.SQL("CREATE TABLE {} (child_id text PRIMARY KEY, parent_id text NOT NULL)")
                     .format(sql.Identifier(security_schema,"session_parents")))
        conn.execute(sql.SQL("CREATE TABLE {} (id text PRIMARY KEY, uid bigint NOT NULL, client text NOT NULL, "
                             "created bigint NOT NULL, seen bigint NOT NULL, expires bigint NOT NULL, revoked bigint NOT NULL)")
                     .format(sql.Identifier(security_schema, "sessions")))
    services = SimpleNamespace(
        cases=PostgresCaseReader(pg, cases_schema),
        documents=PostgresDocuments(pg, core_schema),
        roster=PostgresRoster(pg, core_schema),
        workspace=PostgresWorkspace(pg, cases_schema, core_schema),
        board_configuration=PostgresBoardConfiguration(pg, cases_schema, core_schema),
        accounts=PostgresBoardPreferences(pg, core_schema),
        permissions=PostgresPermissions(pg, core_schema, ROLE_PERMISSION_DEFAULTS, ROLE_PERMISSION_PAGES),
        security=PostgresWebSecurity(pg, security_schema),
    )
    def make_app(writes=()):
        app = Flask(__name__)
        app.config.update(TESTING=True, SECRET_KEY=secrets.token_urlsafe(32))
        register_session_guard(app, services, test_writes=writes)
        native_workspace.register(app, services)
        return app

    app = make_app((("PUT", "api_native_workspace_preferences"),))
    preview = make_app()
    url = "/api/workspace/preferences"
    require_status(app.test_client().get(url), 401)
    from backend.storage.web_security import digest as browser_digest
    parent = services.security.issue(101, "backend")
    child = services.security.issue(101, "live-board", parent_id=browser_digest(parent))
    assert services.security.active_session(101, child)
    assert services.security.revoke(101, browser_digest(parent))
    assert not services.security.active_session(101, child)
    assert not services.security.registered(101, child)
    token = services.security.issue(101, "synthetic-browser")
    csrf = secrets.token_urlsafe(32)
    def signed(browser, uid=101, bearer=token):
        with browser.session_transaction() as state:
            state["user"] = {"id": uid, "role": "developer"}
            state["web_session_id"] = bearer
            state["workspace_csrf"] = csrf
        return browser
    browser = signed(app.test_client())
    roster = require_status(browser.get("/api/workspace/agents"), 200)
    assert roster["current_user_role"] == "agent", "Cookie role must not override database role"
    require_status(browser.put(url, json={"board_view":"board"}), 403)
    require_status(browser.put(url, json={"board_view":"board"}, headers={"X-Workspace-CSRF":"wrong"}), 403)
    require_status(browser.put(url, json={"board_view":"board"}, headers={"X-Workspace-CSRF":csrf}), 200)
    require_status(browser.post("/api/workspace/order/reset", headers={"X-Workspace-CSRF":csrf}), 503)
    require_status(signed(preview.test_client()).put(url, json={"board_view":"grid"}, headers={"X-Workspace-CSRF":csrf}), 503)
    require_status(signed(app.test_client(), uid=102).get(url), 401)
    require_status(signed(app.test_client(), bearer="unknown-token").get(url), 401)
    require_status(signed(app.test_client(), bearer="").get(url), 401)

    before = services.permissions.load()
    services.permissions.save({"agent":["overview"]}, editable_roles=("agent",))
    try:
        require_status(browser.get(url), 403)
    finally:
        services.permissions.save(before, editable_roles=("agent",))

    from hashlib import sha256
    assert services.security.revoke(101, sha256(token.encode()).hexdigest())
    require_status(browser.get(url), 401)
    expired = services.security.issue(101, "synthetic-browser")
    with pg.transaction() as conn:
        conn.execute(sql.SQL("UPDATE {} SET expires=0 WHERE id=%s").format(services.security.sessions),
                     (sha256(expired.encode()).hexdigest(),))
    require_status(signed(app.test_client(), bearer=expired).get(url), 401)


def verify_native_login(pg, cases_schema, core_schema, security_schema, aux_schema):
    import hashlib
    import hmac
    import time
    import os
    from urllib.parse import urlsplit, parse_qs
    from unittest.mock import patch
    from backend.web_sso import _challenge
    with pg.transaction() as conn:
        conn.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(aux_schema)))
        for name, columns in (
            ("web_remember_grants_grants", "digest text PRIMARY KEY, uid bigint NOT NULL, expires bigint NOT NULL"),
            ("web_account_codes_web_codes", "digest text PRIMARY KEY, uid bigint NOT NULL, expires bigint NOT NULL"),
            ("web_sso_codes_codes", "digest text PRIMARY KEY, expires bigint NOT NULL"),
            ("mobile_auth_mobile_tokens", "hash text PRIMARY KEY, user_id bigint NOT NULL, expires bigint NOT NULL"),
            ("mobile_auth_mobile_codes", "jti text PRIMARY KEY, expires bigint NOT NULL"),
        ):
            conn.execute(sql.SQL("CREATE TABLE {} ({})").format(sql.Identifier(aux_schema,name),sql.SQL(columns)))
        conn.execute(sql.SQL('CREATE TABLE {} (key text PRIMARY KEY, "window" bigint NOT NULL, count bigint NOT NULL)')
                     .format(sql.Identifier(security_schema,"limits")))
    with pg.transaction() as conn:
        conn.execute(sql.SQL("CREATE TABLE {} (uid bigint PRIMARY KEY,nonce text NOT NULL,enabled bigint NOT NULL,last_step bigint NOT NULL,created bigint NOT NULL)").format(sql.Identifier(security_schema,"totp")))
    services = SimpleNamespace(
        roster=PostgresRoster(pg,core_schema),
        permissions=PostgresPermissions(pg,core_schema,ROLE_PERMISSION_DEFAULTS,ROLE_PERMISSION_PAGES),
        security=PostgresWebSecurity(pg,security_schema),
        tokens=PostgresAuthState(pg,aux_schema),
        audit=PostgresSecurityAudit(pg,core_schema),
    )
    app = Flask(__name__)
    app.config.update(TESTING=True, SECRET_KEY=secrets.token_urlsafe(32), SESSION_COOKIE_SECURE=True,
                      SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Lax")
    token = "123456:OFFLINE_FIXTURE"
    register_session_guard(app,services,test_auth=True)
    register_native_login(app,services,bot_token=token,render_login=lambda **data:jsonify(data))
    browser = app.test_client()
    def login_csrf(client):
        return require_status(client.get("/login"),200)["csrf"]
    csrf = login_csrf(browser)
    code = services.tokens.issue_code(101)
    require_status(browser.post("/auth/account-code",data={"code":code}),302)
    # Failed CSRF does not consume the code.
    require_status(browser.post("/auth/account-code",data={"code":code,"csrf":csrf,"remember":"1"}),302)
    bootstrap = require_status(browser.get("/api/frontend/bootstrap"),200)
    assert bootstrap["user"]["id"] == 101
    assert services.tokens.consume_code(code) is None
    remembered = browser.get_cookie("kurtex_remember").value
    account_cookie = browser.get_cookie("kurtex_accounts").value
    saved = require_status(browser.get("/login"),200)
    assert saved["accounts"][0]["trusted"] is True
    require_status(browser.get("/logout"),302)
    require_status(browser.get("/api/frontend/bootstrap"),401)
    require_status(browser.post("/auth/remembered",data={"account":"101","csrf":login_csrf(browser)}),302)
    assert require_status(browser.get("/api/frontend/bootstrap"),200)["user"]["id"] == 101
    assert browser.get_cookie("kurtex_remember").value != remembered
    replay = app.test_client()
    replay.set_cookie("kurtex_remember",remembered)
    replay.set_cookie("kurtex_accounts",account_cookie)
    require_status(replay.post("/auth/remembered",data={"account":"101","csrf":login_csrf(replay)}),302)
    require_status(replay.get("/api/frontend/bootstrap"),401)
    # Switching accounts issues a fresh session and preserves remembered choices.
    old_session = browser.get_cookie("session").value
    manager_code = services.tokens.issue_code(102)
    require_status(browser.post("/auth/account-code",data={"code":manager_code,"csrf":login_csrf(browser),"remember":"1"}),302)
    assert require_status(browser.get("/api/frontend/bootstrap"),200)["user"]["id"] == 102
    stale = app.test_client()
    stale.set_cookie("session",old_session)
    require_status(stale.get("/api/frontend/bootstrap"),401)
    require_status(browser.post("/auth/forget-account",data={"account":"101","csrf":login_csrf(browser)}),302)
    assert [a["id"] for a in require_status(browser.get("/login"),200)["accounts"]] == [102]
    # Real Telegram signature verification and a full PKCE frontend exchange.
    verifier = secrets.token_urlsafe(48)
    state = secrets.token_urlsafe(24)
    with patch.dict(os.environ,{"DESKTOP_PUBLIC_URL":"https://desktop.example.test"}):
        sso = app.test_client()
        require_status(sso.get("/auth/web/start",query_string={"client":"desktop","state":state,"challenge":_challenge(verifier)}),302)
        data = {"id":101,"first_name":"Synthetic Agent","auth_date":int(time.time())}
        message = "\n".join(f"{key}={value}" for key,value in sorted(data.items()))
        data["hash"] = hmac.new(hashlib.sha256(token.encode()).digest(),message.encode(),hashlib.sha256).hexdigest()
        csrf = login_csrf(sso)
        bad = dict(data,hash="0"*64)
        require_status(sso.post("/auth/telegram",data={"payload":json.dumps(bad),"csrf":csrf}),302)
        require_status(sso.get("/api/frontend/bootstrap"),401)
        result = sso.post("/auth/telegram",data={"payload":json.dumps(data),"csrf":csrf})
        assert result.status_code == 302
        location = urlsplit(result.headers["Location"])
        assert location.netloc == "desktop.example.test"
        params = parse_qs(location.query)
        exchange = {"client":"desktop","state":state,"verifier":verifier,"code":params["code"][0]}
        require_status(sso.post("/api/web/exchange",json={**exchange,"verifier":"a"*43}),403)
        exchanged = require_status(sso.post("/api/web/exchange",json=exchange),200)
        frontend = app.test_client()
        frontend.set_cookie("session",exchanged["session_cookie"])
        assert require_status(frontend.get("/api/frontend/bootstrap"),200)["user"]["id"] == 101
        require_status(sso.post("/api/web/exchange",json=exchange),401)
        with patch.dict(os.environ,{"LIVE_BOARD_PUBLIC_URL":"https://board.example.test"}):
            start=sso.get("/auth/web/start",query_string={"client":"live-board","state":state,"challenge":_challenge(verifier)})
            board_url=urlsplit(start.headers["Location"])
            assert board_url.netloc=="board.example.test"
            board_code=parse_qs(board_url.query)["code"][0]
            board_cookie=require_status(sso.post("/api/web/exchange",json={
                **exchange,"client":"live-board","code":board_code}),200)["session_cookie"]
            board=app.test_client()
            board.set_cookie("session",board_cookie)
            assert require_status(board.get("/api/frontend/bootstrap"),200)["user"]["id"]==101
            with sso.session_transaction() as state_data:
                parent=hashlib.sha256(state_data["web_session_id"].encode()).hexdigest()
            assert services.security.revoke(101,parent)
            require_status(board.get("/api/frontend/bootstrap"),401)
            require_status(frontend.get("/api/frontend/bootstrap"),401)
        replay_widget=app.test_client()
        require_status(replay_widget.get("/auth/telegram",query_string=data),405)
        require_status(replay_widget.post("/auth/telegram",data={"payload":json.dumps(data),"csrf":login_csrf(replay_widget)}),302)
        require_status(replay_widget.get("/api/frontend/bootstrap"),401)
        assert any(x["action"]=="telegram assertion replay" and x["outcome"]=="denied" for x in services.audit.recent())
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=8) as pool:
            outcomes=list(pool.map(lambda _:services.security.attempt("synthetic-shared-quota",limit=5,seconds=60),range(20)))
        assert sum(outcomes)==5
    services.board_configuration = PostgresBoardConfiguration(pg,cases_schema,core_schema)
    verify_team(pg,services,cases_schema)


def verify_team(pg,services,cases_schema):
    from api.routes import native_team, shifts
    from backend.core.shift_presentation import shifts_payload
    from backend.core.app_time import chicago_now
    services.cases=PostgresCaseReader(pg,cases_schema)
    services.roster.add_user(104,"Synthetic Developer","qa_dev","developer")
    services.parts=SimpleNamespace(catalog=PostgresPartsManual(pg,"kurtex_aux_"+cases_schema.removeprefix("kurtex_domain_")))
    app=Flask(__name__)
    app.config.update(TESTING=True,SECRET_KEY=secrets.token_urlsafe(32))
    allow=(("POST","api_team_schedule_create_block"),("PUT","api_team_schedule_modify_block"),
           ("DELETE","api_team_schedule_modify_block"),("POST","api_native_team_users"),("PATCH","api_native_team_user"),("DELETE","api_native_team_user"),
           ("PUT","api_native_team_permissions"),("POST","api_shifts"),("PATCH","api_shift_item"),
           ("DELETE","api_shift_item"),("PUT","api_shift_user_assignments"))
    register_session_guard(app,services,test_writes=allow)
    native_team.register(app,services)
    native_stores.bind(app,services)
    def shift_actor(write=False):
        actor=g.native_actor
        if write and actor["role"] not in ("developer","super_admin"):
            return None,(jsonify(error="Manager required"),403)
        return actor,None
    shifts.register(app,shift_actor,lambda a:shifts_payload(a,services.roster,shift_name=lambda s:"Fixture"),chicago_now,repository=services.roster)
    def signed(uid):
        client=app.test_client()
        token=services.security.issue(uid,"fixture")
        csrf=secrets.token_urlsafe(32)
        with client.session_transaction() as state:
            state.update(user={"id":uid},web_session_id=token,workspace_csrf=csrf)
        return client,{"X-Workspace-CSRF":csrf},token
    agent,ah,_=signed(101)
    manager,mh,_=signed(102)
    dev,dh,_=signed(104)
    schedule="/api/team-schedule"
    require_status(agent.get(schedule),403)
    require_status(manager.get(schedule+"?month=2026-12"),200)
    require_status(manager.post(schedule+"/blocks",json={}),403)
    block=require_status(manager.post(schedule+"/blocks",headers=mh,
        json={"user_name":"Synthetic","start_date":"2026-12-16"}),201)["block"]
    require_status(manager.delete(schedule+"/blocks/"+block["id"],headers=mh),200)
    users="/api/developer/users"
    require_status(agent.get(users),403)
    require_status(manager.get(users),200)
    require_status(manager.post(users,json={"id":105,"name":"QA"}),403)
    require_status(manager.post(users,json={"id":104,"name":"QA","role":"agent"},headers=mh),400)
    require_status(manager.post(users,json={"id":105,"name":"QA","role":"developer"},headers=mh),403)
    require_status(manager.post(users,json={"id":105,"name":"QA","role":"agent"},headers=mh),200)
    require_status(manager.patch(users+"/105",json={"name":"QA New"},headers=mh),403)
    require_status(dev.patch(users+"/105",json={"name":"QA New","phone":"123"},headers=dh),200)
    assert services.roster.get_user(105)["phone"]=="123"
    prior=services.cases.get("synthetic-case-1")
    synced=require_status(dev.patch(users+"/101",json={"name":"QA Renamed Agent","username":"qa_renamed","sync_case_names":True},headers=dh),200)
    assert synced["synced_cases"]>=1
    after=services.cases.get("synthetic-case-1")
    assert after["agent_name"]=="QA Renamed Agent" and after["amount"]==prior["amount"]
    assert next(n for n in after["workspace_notes"] if n["id"]=="note-1")["author"]=="QA Renamed Agent"
    require_status(dev.patch(users+"/105",json={"new_id":106},headers=dh),400)
    require_status(dev.patch(users+"/104",json={"role":"agent"},headers=dh),400)
    require_status(manager.delete(users+"/104",headers=mh),403)
    before=services.permissions.load()
    perm="/api/developer/permissions"
    require_status(manager.put(perm,json={"permissions":{"agent":["overview","cases"],"super_admin":["overview"]}},headers=mh),200)
    assert set(services.permissions.load()["super_admin"])==set(before["super_admin"])
    services.permissions.save(before)
    url="/api/shifts"
    payload={"name":"QA Overnight","start_time":"22:00","end_time":"06:00","days":[0,1,2,3,4,5,6],
             "timezone":"America/Chicago","user_ids":[105]}
    require_status(agent.post(url,json=payload,headers=ah),403)
    require_status(manager.post(url,json={**payload,"user_ids":[999999]},headers=mh),400)
    shift=require_status(manager.post(url,json=payload,headers=mh),201)["shift"]
    sid=shift["id"]
    require_status(manager.patch(url+"/"+sid,json={"name":"QA Updated"},headers=mh),200)
    require_status(manager.put(url+"/users/105",json={"shift_ids":[sid]},headers=mh),200)
    assert 105 in services.roster.get_shift(sid)["user_ids"]
    from datetime import datetime, timezone
    assert 105 in services.roster.get_on_shift_state(datetime(2026,12,11,8,0,tzinfo=timezone.utc))["on_duty_user_ids"]
    target,_,bearer=signed(105)
    grant=services.tokens.issue_grant(105)
    code=services.tokens.issue_code(105)
    with pg.transaction() as conn:
        conn.execute(sql.SQL("INSERT INTO {} (hash,user_id,expires) VALUES(%s,105,%s)").format(services.tokens.mobile_tokens),("qa-token",9999999999))
    require_status(dev.patch(users+"/105",json={"role":"super_admin"},headers=dh),200)
    assert not services.security.active_session(105,bearer)
    assert not services.tokens.active_grant(105,grant) and services.tokens.consume_code(code) is None
    assert services.tokens.mobile_uid("qa-token") is None
    target,_,bearer=signed(105)
    require_status(dev.delete(users+"/105",headers=dh),200)
    assert not services.security.active_session(105,bearer) and services.roster.get_user(105) is None
    assert 105 not in services.roster.get_shift(sid)["user_ids"]
    require_status(manager.delete(url+"/"+sid,headers=mh),200)
    require_status(manager.delete(users+"/102",headers=mh),400)


def verify_native_attachments(pg,cases_schema,core_schema):
    import io
    import hashlib
    from api.routes import native_attachments
    from backend.infrastructure.postgres_case_attachments import PostgresCaseAttachments
    reader=PostgresCaseReader(pg,cases_schema)
    repo=PostgresCaseAttachments(pg,cases_schema,core_schema,is_maintenance_report=is_maintenance_report)
    class MemoryBucket:
        def __init__(self):
            self.objects={}
            self.staged={}
            self.fail=False
        def direct_enabled(self):return True
        def signed_upload(self,ident,size):return "https://bucket.example.test/staging/"+ident
        def staged_bytes(self,ident,size,checksum):return self.staged[ident]
        def put_verified(self,case,filename,raw):
            if self.fail:raise IOError("fixture failure")
            self.objects[case,filename]=raw
        def signed_read(self,case,filename,mime,name,**kwargs):
            if kwargs.get("thumbnail") or kwargs.get("preview"):return None
            return "https://bucket.example.test/"+filename if (case,filename) in self.objects else None
    storage=MemoryBucket()
    app=Flask(__name__)
    app.config.update(TESTING=True,SECRET_KEY=secrets.token_urlsafe(32))
    @app.before_request
    def actor_session():
        uid=session.get("user_id")
        if not uid:return jsonify(error="Sign in required"),401
        g.native_actor={"id":uid,"name":str(uid),"role":"super_admin" if uid==102 else "agent"}
    def actor(write=False):
        if "cases" not in session.get("fixture_pages",[]):return None,(jsonify(error="Access denied"),403)
        if write and request.headers.get("X-Workspace-CSRF")!=session.get("workspace_csrf"):return None,(jsonify(error="CSRF"),403)
        return g.native_actor,None
    native_attachments.register(app,cases=reader,attachments=repo,storage=storage,actor_read=actor,actor_write=lambda:actor(True))
    browser,headers=client_for(app)
    forbidden,forbidden_headers=client_for(app,cases_access=False)
    manager,manager_headers=client_for(app,uid=102)
    cid="synthetic-case-1"
    url="/api/workspace/cases/"+cid+"/attachments"
    old=reader.get(cid)
    def upload(client,csrf,raw=b"original invoice"):
        return client.post(url,data={"file":(io.BytesIO(raw),"invoice.pdf"),"category":"proof","proof_type":"invoice"},headers=csrf)
    require_status(upload(forbidden,forbidden_headers),403)
    require_status(upload(browser,{}),403)
    storage.fail=True
    require_status(upload(browser,headers),503)
    assert reader.get(cid)["workspace_attachments"]==old["workspace_attachments"]
    storage.fail=False
    ident=require_status(upload(browser,headers),200)["id"]
    assert storage.objects[cid,ident+".pdf"]==b"original invoice"
    require_status(forbidden.get(url+"/"+ident),403)
    assert require_status(browser.get(url+"/"+ident,query_string={"storage":"original"}),200)["available"]
    require_status(browser.patch(url+"/"+ident,json={"description":"Reconciled invoice"},headers=headers),200)
    version=require_status(browser.post(url+"/"+ident+"/versions",data={"file":(io.BytesIO(b"second invoice"),"invoice.pdf")},headers=headers),200)["attachment"]
    assert version["version_num"]==2
    assert storage.objects[cid,ident+".pdf"]==b"original invoice"
    assert require_status(browser.get(url+"/"+ident+"/versions/"+ident,query_string={"storage":"original"}),200)["available"]
    bulk=require_status(browser.post(url+"/bulk",json={"ids":[ident],"action":"convert_to_attachment"},headers=headers),200)
    assert bulk["processed"]==[ident]
    require_status(manager.delete(url+"/"+ident,headers=manager_headers),200)
    assert storage.objects[cid,ident+".pdf"]==b"original invoice"
    require_status(browser.get(url+"/"+ident),404)
    raw=b"direct invoice"
    start=require_status(browser.post(url+"/direct/start",json={"name":"direct.pdf","size":len(raw),"sha256":hashlib.sha256(raw).hexdigest(),"category":"proof"},headers=headers),200)
    staged_id=start["url"].rsplit("/",1)[-1]
    storage.staged[staged_id]=b"wrong"
    require_status(browser.post(url+"/direct/finish",json={"token":start["token"]},headers=headers),400)
    storage.staged[staged_id]=raw
    require_status(manager.post(url+"/direct/finish",json={"token":start["token"]},headers=manager_headers),403)
    require_status(browser.post(url+"/direct/finish",json={"token":start["token"]},headers=headers),200)
    assert require_status(browser.post(url+"/direct/finish",json={"token":start["token"]},headers=headers),200)["duplicate"]
    assert sum(a["id"]==staged_id for a in reader.get(cid)["workspace_attachments"])==1
    assert reader.get(cid)["amount"]==old["amount"] and reader.get(cid)["workspace_notes"]==old["workspace_notes"]


def verify_support(pg,core_schema,security_schema):
    from api.routes import native_support,notifications
    import io
    class FixtureFiles:
        def __init__(self):self.items={}
        def put(self,raw,mime):
            key=secrets.token_hex(20)+'.pdf';self.items[key]=raw;return key
        def read(self,key,limit):
            raw=self.items[key]
            if len(raw)>limit:raise OverflowError()
            return raw
    files=FixtureFiles()
    services=SimpleNamespace(roster=PostgresRoster(pg,core_schema),
        accounts=PostgresBoardPreferences(pg,core_schema),
        security=PostgresWebSecurity(pg,security_schema),
        permissions=PostgresPermissions(pg,core_schema,ROLE_PERMISSION_DEFAULTS,ROLE_PERMISSION_PAGES),
        parts=SimpleNamespace(catalog=PostgresPartsManual(pg,core_schema.replace("kurtex_core_","kurtex_aux_",1))))
    services.roster.add_user(106,"Support QA","support_qa","agent")
    app=Flask(__name__)
    app.config.update(TESTING=True,SECRET_KEY=secrets.token_urlsafe(32))
    register_session_guard(app,services,test_writes=(
        ("POST","api_bot_feedback_list"),("PATCH","api_bot_feedback_item"),
        ("DELETE","api_bot_feedback_item"),("POST","api_bot_feedback_messages"),
        ("POST","api_dashboard_release_notes"),("POST","api_notification_seen"),("POST","api_notifications_seen_all"),
        ("POST","api_support_private_notes"),("PATCH","api_support_private_note_update")))
    native_stores.bind(app,services)
    native_support.register(app,services,support_files=files)
    notifications.register(app,None,lambda:str(g.native_actor["id"]),lambda:g.native_actor["role"]=="developer",repository=services.accounts)
    def signed(uid):
        client=app.test_client()
        csrf=secrets.token_urlsafe(32)
        with client.session_transaction() as state:
            state.update(user={"id":uid},web_session_id=services.security.issue(uid,"fixture"),workspace_csrf=csrf)
        return client,{"X-Workspace-CSRF":csrf}
    agent,ah=signed(101)
    manager,mh=signed(102)
    developer,dh=signed(104)
    other,oh=signed(106)
    base="/api/bot/feedback"
    require_status(agent.get(base),403)
    data={"category":"bug","message":"Synthetic support ticket"}
    require_status(agent.post(base,json=data),403)
    item=require_status(agent.post(base,json=data,headers=ah),201)["item"]
    fid=item["id"]
    url=base+"/"+fid
    assert any(x["id"]==fid for x in require_status(agent.get(base+"/mine"),200)["items"])
    require_status(other.get(url+"/messages"),404)
    require_status(other.post(url+"/messages",json={"message":"Intrusion"},headers=oh),404)
    require_status(manager.post(url+"/messages",json={"message":"Checking the issue"},headers=mh),200)
    require_status(agent.post(url+"/messages",json={"message":"More details"},headers=ah),200)
    assert len(require_status(agent.get(url+"/messages"),200)["items"])==2
    pdf=b"%PDF-1.7\nfixture"
    require_status(other.post(url+"/messages",data={"file":(io.BytesIO(pdf),"fixture.pdf")},headers=oh),404)
    assert not files.items
    require_status(agent.post(url+"/messages",data={"file":(io.BytesIO(b"invalid"),"fixture.pdf")},headers=ah),415)
    attachment=require_status(agent.post(url+"/messages",data={"file":(io.BytesIO(pdf),"fixture.pdf")},headers=ah),200)["item"]
    media=url+"/media/"+str(attachment["id"])
    assert agent.get(media).data==pdf
    require_status(other.get(media),404)
    notes="/api/dashboard/support/"+fid+"/private-notes"
    require_status(agent.get(notes),403)
    nid=require_status(developer.post(notes,json={"body":"Private diagnostic note"},headers=dh),201)["id"]
    require_status(manager.patch(notes+"/"+str(nid),json={"body":"Not the author"},headers=mh),403)
    updated=require_status(manager.patch(notes+"/"+str(nid),json={"pinned":True,"vote":1},headers=mh),200)["items"][0]
    assert updated["pinned"]==1 and updated["likes"]==1 and updated["my_vote"]==1
    assert require_status(developer.patch(notes+"/"+str(nid),json={"body":"Updated diagnostic note"},headers=dh),200)["items"][0]["body"]=="Updated diagnostic note"
    note_file=require_status(developer.post(notes,data={"file":(io.BytesIO(pdf),"private.pdf")},headers=dh),201)["id"]
    assert developer.get(notes+"/"+str(note_file)+"/file").data==pdf
    require_status(agent.get(notes+"/"+str(note_file)+"/file"),403)
    require_status(agent.get(notes),403)
    assert all("Private diagnostic" not in x["message"] for x in require_status(agent.get(url+"/messages"),200)["items"])
    require_status(manager.patch(url,json={"status":"resolved"},headers=mh),400)
    require_status(manager.patch(url,json={"status":"resolved","resolution_reason":"Fixed","internal_note":"Private QA"},headers=mh),200)
    mine=next(x for x in require_status(agent.get(base+"/mine"),200)["items"] if x["id"]==fid)
    assert "internal_note" not in mine and mine["status"]=="resolved"
    require_status(agent.post(url+"/messages",json={"message":"Locked"},headers=ah),409)
    require_status(manager.delete(url,headers=mh),409)
    require_status(manager.patch(url,json={"status":"open"},headers=mh),200)
    releases="/api/dashboard/releases"
    release={"title":"Synthetic release","body":"QA release details","version":"QA"}
    require_status(manager.post(releases,json=release,headers=mh),403)
    require_status(developer.post(releases,json=release,headers=dh),201)
    assert require_status(agent.get(releases),200)["items"][0]["title"]==release["title"]
    alerts=require_status(agent.get("/api/notifications"),200)
    notification=next(x for x in alerts["items"] if x.get("type")=="release_update")
    assert not notification["seen"]
    require_status(other.post("/api/notifications/"+notification["id"]+"/seen",headers=oh),200)
    assert not next(x for x in require_status(agent.get("/api/notifications"),200)["items"] if x["id"]==notification["id"])["seen"]
    require_status(agent.post("/api/notifications/seen-all",headers=ah),200)
    assert require_status(agent.get("/api/notifications"),200)["unseen"]==0
    require_status(manager.delete(url,headers=mh),200)
    require_status(agent.get(url+"/messages"),404)


def verify_realtime(pg,cases_schema,core_schema,security_schema,redis_url,private):
    from api.routes import native_realtime
    from backend.infrastructure.redis_presence import RedisPresence
    from unittest.mock import patch
    from redis.exceptions import ConnectionError
    namespace="qa-realtime-"+uuid.uuid4().hex
    first=RedisPresence(redis_url,namespace,private_only=private)
    second=RedisPresence(redis_url,namespace,private_only=private)
    services=SimpleNamespace(cases=PostgresCaseReader(pg,cases_schema),roster=PostgresRoster(pg,core_schema),
        security=PostgresWebSecurity(pg,security_schema),
        permissions=PostgresPermissions(pg,core_schema,ROLE_PERMISSION_DEFAULTS,ROLE_PERMISSION_PAGES))
    def browser(presence,uid):
        app=Flask(__name__)
        app.config.update(TESTING=True,SECRET_KEY=secrets.token_urlsafe(32),NATIVE_REALTIME_ORIGINS=["https://desktop.example.test"])
        register_session_guard(app,services,test_writes=(("POST","api_native_workspace_presence"),("POST","api_native_workspace_realtime_ticket")))
        native_realtime.register(app,services,presence)
        client=app.test_client()
        csrf=secrets.token_urlsafe(32)
        bearer=services.security.issue(uid,"fixture")
        with client.session_transaction() as state:
            state.update(user={"id":uid},web_session_id=bearer,workspace_csrf=csrf)
        return client,{"X-Workspace-CSRF":csrf},bearer
    try:
        a,ah,bearer=browser(first,101)
        b,bh,_=browser(second,102)
        url="/api/workspace/presence"
        sid=str(uuid.uuid4())
        data=dict(session_id=sid,action="editing",case_id="synthetic-case-1",field="issue",draft="Private draft")
        require_status(a.post(url,json=data),403)
        member=require_status(a.post(url,json=data,headers=ah),200)["members"][0]
        assert member["draft"]=="" and member["action"]=="idle"
        manager=require_status(b.get(url),200)
        assert manager["members"][0]["draft"]=="Private draft" and manager["editing"]==1
        require_status(b.post(url,json=data,headers=bh),409)
        require_status(b.post(url,json={**data,"action":"left"},headers=bh),200)
        assert require_status(b.get(url),200)["online"]==1
        assert first.client.ttl(first.cache.key("presence:"+sid)) in range(1,51)
        assert 0<first.client.ttl(first.sequence)<=120
        assert require_status(b.get(url+"?workspace=dashboard"),200)["online"]==0
        with patch.object(second.client,"eval",side_effect=ConnectionError("fixture")):
            assert require_status(b.get(url),200)["degraded"]
            assert services.cases.board_watermark(102,"super_admin")["cursor"]>=0
        # A new connection gets authoritative state, even after all Redis keys disappear.
        first.client.delete(first.cache.key("presence:"+sid),first.index,first.sequence)
        response=b.get("/api/workspace/stream?max_seconds=1",buffered=True)
        assert response.status_code==200 and b"event: ready" in response.data and b"cursor" in response.data
        assert require_status(b.get(url),200)["online"]==0
        before=services.cases.board_watermark(101,"agent")
        with pg.transaction() as conn:
            services.roster._bump(conn,"cases_version")
        after=services.cases.board_watermark(101,"agent")
        assert before["version"]!=after["version"] and before["cursor"]==after["cursor"]
        assert not services.cases.board_snapshot(101,"agent",since=before["version"],cursor=before["cursor"])["unchanged"]
        from hashlib import sha256
        from api.routes.native_websocket import serve
        from threading import BoundedSemaphore
        origin="https://desktop.example.test"
        ticket_url="/api/workspace/realtime-ticket"
        require_status(a.post(ticket_url,json={"origin":origin}),403)
        require_status(a.post(ticket_url,json={"origin":"https://foreign.example.test"},headers=ah),400)
        require_status(a.post(ticket_url,json={"origin":origin},headers={**ah,"Origin":"https://foreign.example.test"}),400)
        def issue():return require_status(a.post(ticket_url,json={"origin":origin},headers=ah),200)["ticket"]
        class FakeSocket:
            def __init__(self,ticket,after=None):
                self.ticket=ticket;self.after=after;self.sent=[];self.closed=False;self.n=0;self.time=0
            def receive(self,timeout):
                self.n+=1;self.time+=1
                if self.n==1:return json.dumps({"type":"auth","ticket":self.ticket})
                if self.n==2:
                    if self.after:self.after()
                    return json.dumps({"type":"presence","action":"viewing","case_id":"synthetic-case-1"})
                return None
            def send(self,raw):self.sent.append(json.loads(raw))
            def close(self):self.closed=True
        def run_socket(ticket,after=None,source=origin):
            ws=FakeSocket(ticket,after)
            serve(ws,services,second,source,{origin},BoundedSemaphore(1),clock=lambda:ws.time,max_seconds=4)
            assert ws.closed
            return ws.sent
        ticket=issue()
        assert 0<first.client.ttl(first.cache.key("ws-ticket:"+ticket))<=45
        def bump():
            with pg.transaction() as conn:services.roster._bump(conn,"cases_version")
        events=run_socket(ticket,bump)
        assert events[0]["type"]=="ready" and any(x["type"]=="changed" for x in events)
        assert run_socket(ticket)==[]
        assert require_status(b.get(url),200)["online"]==0
        ticket=issue()
        assert run_socket(ticket,source="https://foreign.example.test")==[]
        assert run_socket(ticket)[0]["type"]=="ready"
        ticket=issue()
        def revoke():services.security.revoke(101,sha256(bearer.encode()).hexdigest())
        events=run_socket(ticket,revoke)
        assert [x["type"] for x in events]==["ready"]
        require_status(a.get(url),401)
    finally:
        for key in first.client.scan_iter(match=namespace+":*"):
            first.client.delete(key)
        first.cache.close()
        second.cache.close()


def verify_knowledge_worker(pg,cases_schema,core_schema):
    from backend.infrastructure.fleet_knowledge_worker import FleetKnowledgeWorker,CHECKPOINT,verify_worker_activation
    from backend.infrastructure.postgres_case_persistence import CasePersistence
    from unittest.mock import patch
    ident=core_schema.removeprefix("kurtex_core_")
    ai="kurtex_ai_"+ident
    with pg.transaction() as conn:
        conn.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(ai)))
        conn.execute(sql.SQL("CREATE TABLE {} (case_id text PRIMARY KEY,fingerprint text,status text,searchable text,payload text,quality text,updated_at text)").format(sql.Identifier(ai,"fleet_cases")))
        conn.execute(sql.SQL("CREATE TABLE {} (case_id text PRIMARY KEY)").format(sql.Identifier(ai,"deleted_case_ids")))
        conn.execute(sql.SQL("INSERT INTO {} VALUES('synthetic-case-3')").format(sql.Identifier(ai,"deleted_case_ids")))
    worker=FleetKnowledgeWorker(pg,ident)
    try:
        verify_worker_activation(pg,ident,"a"*64)
    except RuntimeError:pass
    else:raise AssertionError("Business worker activated on a non-live database")
    def checkpoint():
        with pg.transaction(read_only=True) as conn:
            row=conn.execute(sql.SQL("SELECT value FROM {} WHERE key=%s").format(worker.meta),(CHECKPOINT,)).fetchone()
            return int(row["value"]) if row else 0
    def records():
        with pg.transaction(read_only=True) as conn:
            return {r["case_id"]:json.loads(r["payload"]) for r in conn.execute(sql.SQL("SELECT case_id,payload FROM {}").format(sql.Identifier(ai,"fleet_cases")))}
    with patch.object(worker.index,"ingest_transaction",side_effect=RuntimeError("fixture")):
        try:worker.run_once()
        except RuntimeError:pass
        else:raise AssertionError("Expected rollback")
    assert checkpoint()==0 and records()=={}
    with ThreadPoolExecutor(max_workers=2) as executor:
        counts=list(executor.map(lambda _:FleetKnowledgeWorker(pg,ident).run_once(200),range(2)))
    assert sum(n>0 for n in counts)==1
    assert checkpoint()>0 and "synthetic-case-1" in records() and "synthetic-case-3" not in records()
    assert worker.run_once()==0
    persistence=CasePersistence(cases_schema,core_schema)
    reader=PostgresCaseReader(pg,cases_schema)
    case=reader.get("synthetic-case-1")
    original=case["amount"]
    with pg.transaction() as conn:
        case["issue_text"]="Verified worker update"
        persistence.save(conn,case,event="updated")
    assert worker.run_once()>0
    assert records()[case["id"]]["issue_text"]=="Verified worker update"
    assert reader.get(case["id"])["amount"]==original
    with pg.transaction() as conn:
        case["is_test"]=True
        persistence.save(conn,case,event="updated")
    assert worker.run_once()>0 and case["id"] not in records()
    with pg.transaction() as conn:
        case["is_test"]=False
        persistence.save(conn,case,event="updated")
    assert worker.run_once()>0 and case["id"] in records()
    worker.index.delete_case(case["id"])
    with pg.transaction() as conn:
        case["issue_text"]="Manually deleted knowledge remains deleted"
        persistence.save(conn,case,event="updated")
    assert worker.run_once()>0 and case["id"] not in records()


def verify_composed_api(pg,cases_schema,core_schema,security_schema,aux_schema):
    from api.native_app import create_validation_app,create_rehearsal_app
    from backend.infrastructure.native_services import NativeServices
    from backend.infrastructure.auxiliary_domain_migration import PARTS
    from backend.infrastructure.api_route_inventory import inventory
    from hashlib import sha256
    ident=core_schema.removeprefix("kurtex_core_")
    # The other domain rehearsals test their exact table layouts separately.
    # These minimal synthetic tables let the actual composition root register
    # every group and exercise the core authentication/case/account contracts.
    with pg.transaction() as conn:
        conn.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier("kurtex_sheets_"+ident)))
        for table in PARTS:
            conn.execute(sql.SQL("CREATE TABLE {} (fixture_id text PRIMARY KEY)").format(sql.Identifier(aux_schema,table)))
        conn.execute(sql.SQL("CREATE TABLE {} (id text PRIMARY KEY,chats text NOT NULL)").format(sql.Identifier("kurtex_ai_"+ident,"chat_users")))
    class Media:
        def __init__(self):self.data={}
        def put_blob(self,raw):
            key=sha256(raw).hexdigest();self.data[key]=raw;return key
        def read_blob(self,key):return self.data[key]
    services=NativeServices.from_validation(pg,ident,media=Media(),permission_defaults=ROLE_PERMISSION_DEFAULTS,pages=ROLE_PERMISSION_PAGES)
    if services.documents.get("document:intelligence-state") is None:services.documents.create("document:intelligence-state",{})
    try:create_rehearsal_app(services)
    except RuntimeError:pass
    else:raise AssertionError("Writable provider accepted by preview")
    app=create_validation_app(services,session_secret=secrets.token_urlsafe(32),bot_token="123456:OFFLINE_FIXTURE",
        render_login=lambda **data:jsonify(data),test_writes=(("PUT","api_interface_preferences"),("POST","api_ai_chats"),("POST","api_native_developer_security"),("PUT","api_native_workspace_preferences"),("POST","api_report_ai_draft"),("POST","api_report_pdf"),("POST","api_native_intelligence_state"),("POST","api_native_team_cases_write"),("POST","api_native_developer_test_telegram"),("POST","api_ai_related_cases"),("POST","api_dashboard_support_insights")))
    # Never publish an application-ready health result from a test fixture.
    client=app.test_client()
    assert require_status(client.get("/health/live"),200)["application_ready"] is False
    require_status(client.get("/api/cases"),401)
    csrf=require_status(client.get("/login"),200)["csrf"]
    code=services.tokens.issue_code(101)
    require_status(client.post("/auth/account-code",data={"code":code,"csrf":csrf}),302)
    bootstrap=require_status(client.get("/api/frontend/bootstrap"),200)
    assert bootstrap["user"]["id"]==101
    with client.session_transaction() as state:
        headers={"X-Workspace-CSRF":state["workspace_csrf"]}
    require_status(client.put("/api/preferences/interface",json={"interface":{"theme":"dark"}}),403)
    require_status(client.put("/api/preferences/interface",json={"interface":{"theme":"dark"}},headers=headers),200)
    assert require_status(client.get("/api/preferences/interface"),200)["interface"]["theme"]=="dark"
    require_status(client.post("/api/workspace/order/reset",headers=headers),503)
    result=require_status(client.get("/api/cases?filter=all&limit=2"),200)
    assert len(result["cases"])==2 and result["total"]>=4
    # Force the original filtering path with a no-op equipment/source option,
    # and compare full response shapes and order, including out-of-range pages.
    for kind in ("all","active","missed","workspace_closed","testing"):
        for offset in (0,1,100000):
            url=f"/api/cases?filter={kind}&include_test=1&limit=2&offset={offset}"
            fast=require_status(client.get(url),200)
            slow=require_status(client.get(url+"&source=any"),200)
            assert fast==slow,(kind,offset,fast,slow)
    require_status(client.get("/api/agents/101/cases?limit=1"),200)
    require_status(client.get("/api/agents/102/cases"),403)
    require_status(client.get("/api/developer/users/101/cases"),403)
    require_status(client.post("/api/developer/users/101/cases",json={"case_ids":["synthetic-case-1"],"priority":"high"},headers=headers),403)
    require_status(client.get("/api/bot/health"),200)
    require_status(client.get("/api/developer/status"),403)
    require_status(client.get("/api/part_search"),400)
    require_status(client.get("/api/part_image"),400)
    require_status(client.post("/api/ai/related_cases",json={},headers=headers),400)
    require_status(client.post("/api/developer/test/telegram",headers=headers),403)
    require_status(client.post("/api/dashboard/support-insights",headers=headers),403)
    for url in ("/api/recurring_problems","/api/similar_cases?q=brake","/api/part_cases?q=brake"):
        assert isinstance(require_status(client.get(url),200)["items"],list)
    assert require_status(client.get("/api/cases?filter=all&search=QA-100"),200)["total"]>=1
    expenses=require_status(client.get("/api/fleet_expenses?start=2026-12-10&end=2026-12-10"),200)
    assert isinstance(expenses,dict)
    require_status(client.get("/api/home/briefing"),200)
    require_status(client.get("/api/home/agent-dashboard"),200)
    require_status(client.get("/api/fleet"),200)
    assert require_status(client.get("/api/stats"),200)["all_time"]["total"]>=4
    require_status(client.get("/api/fleet_intelligence"),200)
    require_status(client.get("/api/trends"),403)
    require_status(client.get("/api/export"),403)
    require_status(client.get("/api/agents"),403)
    require_status(client.get("/api/kurtex_intelligence"),200)
    report=require_status(client.get("/api/report?period=all"),200)
    assert report["total"]==len(services.cases.export_cases())
    draft=require_status(client.post("/api/report/ai-draft",json={"period":"all"},headers=headers),200)
    assert draft["data"]["total"]==report["total"] and draft["narrative"]["headline"]
    pdf=client.get("/api/report/pdf?period=all")
    assert pdf.status_code==200 and pdf.data.startswith(b"%PDF-")
    require_status(client.get("/api/report/pdf?period=custom&from=bad"),400)
    require_status(client.get("/api/workspace/board"),200)
    require_status(client.get("/api/workspace/proofs"),200)
    require_status(client.get("/api/workspace/history"),403)
    require_status(client.get("/api/ai/chats"),200)
    require_status(client.post("/api/ai/chats",json={"title":"Composed QA"},headers=headers),201)
    # Native mobile PKCE uses real persisted codes and bearer tokens.
    from urllib.parse import urlsplit,parse_qs
    from backend.mobile_auth import _challenge
    from backend.storage.web_security import code_at
    from concurrent.futures import ThreadPoolExecutor
    import time
    verifier=secrets.token_urlsafe(48)
    state=secrets.token_urlsafe(24)
    flow=app.test_client()
    require_status(flow.get("/mobile/login",query_string={"state":state,"challenge":_challenge(verifier)}),302)
    csrf=require_status(flow.get("/login"),200)["csrf"]
    callback=flow.post("/auth/account-code",data={"code":services.tokens.issue_code(101),"csrf":csrf})
    assert callback.status_code==302 and callback.headers["Location"].startswith("kurtex://auth?")
    payload={"code":parse_qs(urlsplit(callback.headers["Location"]).query)["code"][0],"state":state,"verifier":verifier}
    native=app.test_client()
    require_status(native.post("/api/mobile/token",json=[]),400)
    require_status(native.post("/api/mobile/token",json={**payload,"verifier":"a"*43}),403)
    def exchange(_):
        return app.test_client().post("/api/mobile/token",json=payload)
    with ThreadPoolExecutor(max_workers=2) as pool:
        exchanges=list(pool.map(exchange,range(2)))
    assert sorted(r.status_code for r in exchanges)==[200,401]
    access=next(r.get_json()["access_token"] for r in exchanges if r.status_code==200)
    bearer={"Authorization":"Bearer "+access}
    response=native.get("/api/mobile/session",headers=bearer)
    assert require_status(response,200)["user"]["id"]==101 and not response.headers.getlist("Set-Cookie")
    require_status(native.get("/api/cases",headers=bearer),200)
    require_status(native.get("/api/cases"),401)
    require_status(native.put("/api/workspace/preferences",json={"board_view":"grid"},headers=bearer),200)
    require_status(native.post("/api/workspace/order/reset",headers=bearer),503)
    require_status(client.get("/api/cases",headers={"Authorization":"Bearer "+"x"*64}),401)
    require_status(native.post("/api/developer/security",json={"command":"status"},headers=bearer),403)
    require_status(native.post("/api/mobile/logout",headers=bearer),200)
    require_status(native.get("/api/mobile/session",headers=bearer),401)
    # Starting a web flow replaces an abandoned mobile flow, not its callback.
    from unittest.mock import patch
    mixed=app.test_client()
    require_status(mixed.get("/mobile/login",query_string={"state":state,"challenge":_challenge(verifier)}),302)
    with patch.dict("os.environ",{"DESKTOP_PUBLIC_URL":"https://desktop.example.test"}):
        require_status(mixed.get("/auth/web/start",query_string={"client":"desktop","state":state,"challenge":_challenge(verifier)}),302)
        csrf=require_status(mixed.get("/login"),200)["csrf"]
        result=mixed.post("/auth/account-code",data={"code":services.tokens.issue_code(101),"csrf":csrf})
        assert result.status_code==302 and result.headers["Location"].startswith("https://desktop.example.test/auth/complete?")
    # Browser developer security: fresh Telegram code, enrollment, TOTP
    # replay prevention, elevated session binding and owned session revocation.
    developer=app.test_client()
    csrf=require_status(developer.get("/login"),200)["csrf"]
    require_status(developer.post("/auth/account-code",data={"code":services.tokens.issue_code(104),"csrf":csrf}),302)
    with developer.session_transaction() as state:
        dh={"X-Workspace-CSRF":state["workspace_csrf"]}
    url="/api/developer/security"
    def security(command,status=200,**data):
        return require_status(developer.post(url,json={"command":command,**data},headers=dh),status)
    require_status(client.post(url,json={"command":"status"},headers=headers),403)
    assert security("status")["totp_enabled"] is False
    security("enroll",403,telegram_code="invalid")
    enrollment=security("enroll",telegram_code=services.tokens.issue_code(104))
    assert enrollment["qr_png"].startswith("iVBOR")
    step=int(time.time())//30
    otp=code_at(enrollment["secret"],step)
    security("confirm enrollment",code=otp)
    security("verify",403,code=otp)
    assert security("status")["elevated"] is True
    target=services.security.issue(104,"other-browser")
    security("revoke",session_id=sha256(target.encode()).hexdigest())
    assert not services.security.active_session(104,target)
    foreign=services.security.issue(101,"other-browser")
    security("revoke",404,session_id=sha256(foreign.encode()).hexdigest())
    assert services.security.active_session(101,foreign)
    history=require_status(developer.get("/api/workspace/history?days=all&limit=2"),200)
    assert history["total"]>=1 and len(history["events"])<=2
    require_status(developer.get("/api/workspace/agents/101/recent-actions"),200)
    import csv,io
    trends=require_status(developer.get("/api/trends?period=30"),200)
    assert "metrics" in trends
    require_status(developer.get("/api/comparison?period=30"),200)
    require_status(developer.get("/api/agents"),200)
    require_status(developer.get("/api/agent?name=QA&id=101"),200)
    exported=developer.get("/api/export")
    assert exported.status_code==200 and exported.mimetype=="text/csv"
    rows=list(csv.DictReader(io.StringIO(exported.data.decode("utf-8"))))
    canonical={c["id"]:c for c in services.cases.export_cases()}
    assert len(rows)==len(canonical)
    for row in rows:
        original=canonical[row["id"]]
        assert row.get("amount","")==str(original.get("amount") or "")
        if original.get("workspace_notes"):assert json.loads(row["workspace_notes"])==original["workspace_notes"]
    profile=require_status(client.get("/api/my_profile"),200)
    assert profile["id"]==101 and len(profile["recent"])<=10
    require_status(client.get("/api/case-summary?id=missing-fixture"),404)
    require_status(client.get("/api/case-summary"),400)
    summary=require_status(developer.get("/api/case-summary?id=synthetic-case-1"),200)
    assert summary["ai"] is False and isinstance(summary["summary"],str)
    require_status(developer.get("/api/parts-manual/similar-cases?part_number=NOT-A-REAL-PART"),200)
    from unittest.mock import patch
    expected=[c for c in services.cases.report_candidates() if str(c.get("agent_id") or "")=="101"]
    assert services.cases.team_case_candidates(101)==expected
    with patch.object(services.cases,"report_candidates",side_effect=AssertionError("Unexpected full history scan")):
        team=require_status(developer.get("/api/developer/users/101/cases"),200)
    assert team["ok"] and isinstance(team["active_cases"],list)
    assert require_status(client.get("/"),200)["application_ready"] is False
    shops=require_status(client.get("/api/workspace/shops"),200)
    assert shops["ok"] and isinstance(shops["shops"],list)
    require_status(client.get("/api/workspace/cases/missing-fixture/ai-insights"),404)
    insights=require_status(developer.get("/api/workspace/cases/synthetic-case-1/ai-insights"),200)
    assert insights["ok"] and isinstance(insights["triage"],dict)
    report=inventory(app)
    assert report["native_http_routes"]>50 and not report["missing"],report
    print("[NATIVE API ROUTE INVENTORY] "+json.dumps(report,sort_keys=True))
    require_status(client.get("/logout"),302)
    require_status(client.get("/api/cases"),401)
    return app,services


def verify_board_management(pg,cases_schema,core_schema):
    from backend.infrastructure.postgres_board_management import BoardManagement
    from backend.infrastructure.postgres_case_persistence import CasePersistence
    from backend.infrastructure.postgres_workspace import workspace_revision
    reader=PostgresCaseReader(pg,cases_schema)
    workspace=PostgresWorkspace(pg,cases_schema,core_schema)
    persistence=CasePersistence(cases_schema,core_schema)
    manager=BoardManagement(workspace)
    a={"id":101,"name":"QA agent","role":"agent"}
    m={"id":102,"name":"QA manager","role":"super_admin"}
    d={"id":104,"name":"QA developer","role":"developer"}
    original=reader.get("synthetic-case-1")
    # Test with dedicated rows, leaving the existing fixture records unchanged.
    import copy
    ids=["qa-bulk-a","qa-bulk-b"]
    for cid in ids:
        case=copy.deepcopy(original)
        case.update(id=cid,status="reported",closed_at=None,board_hidden=False,is_test=False,is_testing=False,board_stage="",
                    reported_at="2026-12-10T15:00:00+00:00",agent_id=101,workspace_request_id=None)
        case["workspace_notes"]=[];case["workspace_attachments"]=[]
        with pg.transaction() as conn:persistence.save(conn,case,create=True,event="create")
    before=reader.get(ids[0])
    result=workspace.bulk(a,ids+["missing"],"update",priority="high")
    assert result["updated_count"]==2 and len(result["skipped"])==1
    current=reader.get(ids[0])
    assert current["priority"]=="high" and current["amount"]==before["amount"]
    try:manager.remove(a,ids[0],workspace_revision(before))
    except ValueError:pass
    else:raise AssertionError("Stale deletion accepted")
    watermark=reader.board_watermark(101,"agent")
    manager.remove(a,ids[0],workspace_revision(current))
    hidden=reader.get(ids[0])
    assert hidden["board_hidden"] and hidden["status"]=="done" and hidden["amount"]==before["amount"]
    delta=reader.board_snapshot(101,"agent",since=watermark["version"],cursor=watermark["cursor"])
    assert ids[0] in delta.get("removed_ids",[])
    try:manager.all(m,hide=True,scope="test_only")
    except PermissionError:pass
    else:raise AssertionError("Manager cleared board")
    case=reader.get(ids[1])
    with pg.transaction() as conn:
        case.update(is_test=True,board_stage="test")
        persistence.save(conn,case,event="updated")
    assert ids[1] not in manager.all(m,hide=False,scope="test_only")["closed_ids"]
    assert ids[1] in manager.all(d,hide=True,scope="test_only")["deleted_ids"]
    assert reader.get(ids[1])["amount"]==before["amount"]
    assert manager.all(d,hide=True,scope="test_only")["deleted_count"]==0


def verify_native_telegram(pg,cases_schema,core_schema,security_schema):
    from api.routes import native_telegram
    from backend.infrastructure.postgres_case_persistence import CasePersistence
    from backend.infrastructure.postgres_workspace import workspace_revision
    import copy
    services=SimpleNamespace(cases=PostgresCaseReader(pg,cases_schema),roster=PostgresRoster(pg,core_schema),
        permissions=PostgresPermissions(pg,core_schema,ROLE_PERMISSION_DEFAULTS,ROLE_PERMISSION_PAGES),
        lifecycle=PostgresCaseLifecycle(pg,cases_schema,core_schema,is_maintenance_report=is_maintenance_report),
        security=PostgresWebSecurity(pg,security_schema))
    cid="qa-telegram-media"
    case=copy.deepcopy(services.cases.get("synthetic-case-1"))
    case.update(id=cid,status="assigned",closed_at=None,board_hidden=False,is_test=False,is_testing=False,agent_id=101,
        workspace_request_id=None,media=[["photo","synthetic_file"]])
    case["workspace_attachments"]=[];case["workspace_notes"]=[]
    with pg.transaction() as conn:CasePersistence(cases_schema,core_schema).save(conn,case,create=True,event="create")
    class Provider:
        def download(self,fid):
            assert fid=="synthetic_file"
            return b"original bytes","image/jpeg","fixture.jpg"
        def avatar(self,uid):return b"avatar","image/jpeg","avatar.jpg"
    app=Flask(__name__)
    app.config.update(TESTING=True,SECRET_KEY=secrets.token_urlsafe(32))
    register_session_guard(app,services,test_auth=True,test_writes=(("DELETE","api_native_telegram_remove"),))
    native_telegram.register(app,services,provider=Provider())
    routes={rule.rule for rule in app.url_map.iter_rules()}
    assert not routes.intersection({"/telegram/report","/api/telegram-report/case","/api/telegram-report/submit"})
    client=app.test_client()
    before=services.cases.get(cid)
    browser=app.test_client();csrf=secrets.token_urlsafe(32)
    with browser.session_transaction() as state:
        state.update(user={"id":101},web_session_id=services.security.issue(101,"fixture"),workspace_csrf=csrf)
    media="/api/cases/"+cid+"/media/0"
    assert client.get(media).status_code==401
    assert browser.get(media).data==b"original bytes"
    assert browser.get("/api/avatar/101").data==b"avatar"
    # Preserve historical nonstandard media kinds without inline rendering.
    with pg.transaction() as conn:
        legacy=services.cases.get(cid)
        legacy["media"]=[["legacy_file","synthetic_file"]]
        CasePersistence(cases_schema,core_schema).save(conn,legacy,event="update")
    generic=browser.get(media)
    assert generic.status_code==200 and generic.data==b"original bytes"
    assert "attachment" in generic.headers["Content-Disposition"]
    before=services.cases.get(cid)
    remove="/api/workspace/cases/"+cid+"/telegram-media/0"
    headers={"X-Workspace-CSRF":csrf}
    require_status(browser.delete(remove,json={"revision":"stale-revision"},headers=headers),409)
    require_status(browser.delete(remove,json={"revision":workspace_revision(before)},headers=headers),200)
    assert services.cases.get(cid)["media"]==[]
    require_status(browser.get(media),404)


def verify_recovery(pg,cases_schema,core_schema):
    from backend.infrastructure.postgres_recovery import Recovery
    from backend.infrastructure.postgres_workspace import workspace_revision
    from backend.ai.fleet_expenses import case_total_cents
    reader=PostgresCaseReader(pg,cases_schema)
    recovery=Recovery(PostgresWorkspace(pg,cases_schema,core_schema))
    dev={"id":104,"role":"developer","name":"QA Developer"}
    agent={"id":101,"role":"agent","name":"QA Agent"}
    cid="synthetic-case-1"
    case=reader.get(cid);children=reader.related(cid)
    before=recovery.diagnostics(True)
    assert before["cases"]>0
    try:recovery.archive(agent,cid,workspace_revision(case))
    except PermissionError:pass
    else:raise AssertionError("Agent archived a case")
    try:recovery.archive(dev,cid,"stale")
    except ValueError:pass
    else:raise AssertionError("Stale archive accepted")
    result=recovery.archive(dev,cid,workspace_revision(case))
    assert result["recoverable"] and reader.get(cid) is None
    assert any(r["case_id"]==cid and r["recoverable"] for r in recovery.list_deleted())
    preview=recovery.preview(dev,cid)
    assert preview["financial_cents"]==case_total_cents(case)
    try:recovery.restore(dev,cid,preview["archive_id"],"wrong",preview["child_checksum"])
    except ValueError:pass
    else:raise AssertionError("Bad checksum accepted")
    assert reader.get(cid) is None
    restored=recovery.restore(dev,cid,preview["archive_id"],preview["checksum"],preview["child_checksum"])
    current=reader.get(cid);after=reader.related(cid)
    assert restored["changed"] and case_total_cents(current)==case_total_cents(case)
    assert current["workspace_notes"]==case["workspace_notes"] and current["workspace_attachments"]==case["workspace_attachments"]
    assert after["notes"]==children["notes"] and after["attachments"]==children["attachments"]
    assert not any(r["case_id"]==cid for r in recovery.list_deleted())
    try:recovery.restore(dev,cid,preview["archive_id"],preview["checksum"],preview["child_checksum"])
    except ValueError:pass
    else:raise AssertionError("Restore overwrote active case")
    assert recovery.diagnostics(True)["financial_cents"]==before["financial_cents"]


def run(deployment_hook=None):
    url, redis_url, private_only = settings()
    suffix = uuid.uuid4().hex
    cases_schema, core_schema = "kurtex_domain_" + suffix, "kurtex_core_" + suffix
    security_schema = "kurtex_security_" + suffix
    aux_schema = "kurtex_aux_" + suffix
    with tempfile.TemporaryDirectory() as directory, Postgres(url, private_only=private_only) as pg:
        target, manifest = fixture(Path(directory))
        try:
            case_domain_migration.copy_and_verify(pg, case_domain_migration.source_rows(target, manifest), cases_schema)
            core_domain_migration.copy_and_verify(pg, core_domain_migration.load(target, manifest), core_schema)
            prepare(pg, cases_schema, target)
            prepare_core(pg, core_schema, target)
            verify(pg, cases_schema, core_schema)
            verify_native_sessions(pg, cases_schema, core_schema, security_schema)
            verify_native_login(pg, cases_schema, core_schema, security_schema, aux_schema)
            verify_native_attachments(pg,cases_schema,core_schema)
            verify_support(pg,core_schema,security_schema)
            verify_realtime(pg,cases_schema,core_schema,security_schema,redis_url,private_only)
            verify_knowledge_worker(pg,cases_schema,core_schema)
            app,services=verify_composed_api(pg,cases_schema,core_schema,security_schema,aux_schema)
            verify_board_management(pg,cases_schema,core_schema)
            verify_native_telegram(pg,cases_schema,core_schema,security_schema)
            verify_recovery(pg,cases_schema,core_schema)
            from backend.infrastructure.cross_service_rehearsal import verify as verify_cross_service
            verify_cross_service(pg,services,app,Path(directory),redis_url,private_only)
            if deployment_hook is not None:
                deployment_hook(app,services,Path(directory))
        finally:
            with pg.transaction() as conn:
                for schema in ("kurtex_sheets_"+suffix,"kurtex_ai_"+suffix,aux_schema, security_schema, cases_schema, core_schema):
                    conn.execute(sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(sql.Identifier(schema)))
    return {"case_create_retries": 8, "committed_cases": 1, "case_events": 1,
            "stale_revision_rejected": True, "expense_cents": 12575, "telegram_replay_events": 1,
            "existing_notes_and_attachments_preserved": True, "report_rows": 4,
            "native_session_revocation": True, "native_session_expiry": True, "native_session_csrf": True,
            "native_session_role_and_page_permissions": True, "preview_write_rejected": True,
            "native_login_account_codes": True, "remember_grant_rotation": True,
            "account_switch": True, "telegram_signed_login": True, "pkce_exchange_one_use": True,
            "native_attachment_versions":True,"native_direct_upload_idempotent":True,"native_original_retention":True}


if __name__ == "__main__":
    print("[WORKSPACE HTTP REHEARSAL] " + json.dumps(run(), sort_keys=True))
