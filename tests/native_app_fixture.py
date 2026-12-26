"""The whole PostgreSQL application on a disposable import, on a local server only.

Set KURTEX_LOCAL_TEST_PG to a PostgreSQL URL on this machine to run the tests that use it.
"""
from contextlib import contextmanager
import hashlib
import os
from pathlib import Path
import secrets
import tempfile
from unittest.mock import patch
from urllib.parse import urlsplit

from flask import jsonify

DEVELOPER, MANAGER, AGENT, OTHER = 104, 102, 101, 106


class Files:
    """Private files in memory, for AI media, support uploads and knowledge originals."""

    def __init__(self):
        self.data = {}

    def put_blob(self, raw):
        key = hashlib.sha256(raw).hexdigest()
        self.data[key] = raw
        return key

    def read_blob(self, key):
        return self.data[key]

    def put(self, raw, mime):
        key = secrets.token_hex(20) + {"image/png": ".png", "image/jpeg": ".jpg", "image/webp": ".webp"}.get(mime, ".pdf")
        self.data[key] = raw
        return key

    def read(self, key, limit):
        return self.data[key]


class Browser:
    def __init__(self, app, services, uid):
        self.client = app.test_client()
        self.headers = {"X-Workspace-CSRF": secrets.token_urlsafe(32)}
        with self.client.session_transaction() as state:
            state.update(user={"id": uid}, web_session_id=services.security.issue(uid, "fixture"),
                         workspace_csrf=self.headers["X-Workspace-CSRF"])

    def __call__(self, method, url, expected=200, **options):
        if method != "GET":
            options.setdefault("headers", self.headers)
        response = self.client.open(url, method=method, **options)
        assert response.status_code == expected, (method, url, response.status_code, response.get_data(as_text=True)[:600])
        return response.get_json() if response.is_json else response


@contextmanager
def imported():
    """(pg, import id) of the complete synthetic copy, imported by the same code as the real one."""
    from psycopg import sql
    from backend.infrastructure import (
        ai_domain_migration as ai, auxiliary_domain_migration as aux, case_domain_migration as cases,
        core_domain_migration as core, security_domain_migration as security, sheets_migration as sheets)
    from backend.infrastructure.case_runtime_schema import prepare as prepare_cases
    from backend.infrastructure.core_runtime_schema import prepare as prepare_core
    from backend.infrastructure.final_bundle_rehearsal import bundle
    from backend.infrastructure.fleet_sheet_runtime_schema import prepare as prepare_sheets
    from backend.infrastructure.postgres import Postgres
    url = os.environ["KURTEX_LOCAL_TEST_PG"]
    if urlsplit(url).hostname not in ("127.0.0.1", "::1"):
        raise RuntimeError("Only a PostgreSQL server on this machine")
    ident = secrets.token_hex(16)
    names = {domain: "kurtex_" + domain + "_" + ident for domain in ("domain", "core", "sheets", "security", "aux", "ai")}
    with tempfile.TemporaryDirectory() as folder, Postgres(url, max_size=8) as pg:
        root, _ = bundle(Path(folder))
        manifest = root / "database-manifest.json"
        try:
            cases.copy_and_verify(pg, cases.source_rows(root, manifest), names["domain"])
            core.copy_and_verify(pg, core.load(root, manifest), names["core"])
            sheets.copy_and_verify(pg, root, manifest, names["sheets"])
            security.migrate(pg, root, manifest, names["security"])
            aux.migrate(pg, root, manifest, names["aux"])
            ai.migrate(pg, root, manifest, root / "ai_media", names["ai"])
            prepare_cases(pg, names["domain"], root)
            prepare_core(pg, names["core"], root)
            prepare_sheets(pg, names["sheets"])
            yield pg, ident
        finally:
            with pg.transaction() as conn:
                for name in names.values():
                    conn.execute(sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(sql.Identifier(name)))


class Restricted:
    """The same database with only the rights that a service gets in production."""

    def __init__(self, pg, role):
        self.pg, self.role = pg, role

    @contextmanager
    def transaction(self, read_only=False):
        from psycopg import sql
        with self.pg.transaction(read_only=read_only) as conn:
            conn.execute(sql.SQL("SET LOCAL ROLE {}").format(sql.Identifier(self.role)))
            yield conn


@contextmanager
def restricted(pg, ident):
    from psycopg import sql
    from backend.infrastructure.release_roles import grant, group_names
    names = group_names(ident)
    schemas = {domain: "kurtex_" + domain + "_" + ident for domain in ("domain", "core", "security", "aux", "sheets", "ai")}
    try:
        with pg.transaction() as conn:
            for name in names.values():
                conn.execute(sql.SQL("CREATE ROLE {} NOLOGIN").format(sql.Identifier(name)))
            grant(conn, names, schemas)
        yield lambda kind: Restricted(pg, names[kind])
    finally:
        with pg.transaction() as conn:
            for name in names.values():
                if conn.execute("SELECT 1 FROM pg_roles WHERE rolname=%s", (name,)).fetchone():
                    conn.execute(sql.SQL("DROP OWNED BY {}").format(sql.Identifier(name)))
                    conn.execute(sql.SQL("DROP ROLE {}").format(sql.Identifier(name)))


@contextmanager
def native_app(**providers):
    """(app, services, sign_in) with four people. No SQLite file may be opened while it runs."""
    from api import native_app as module
    from backend.core.role_policy import ROLE_PERMISSION_DEFAULTS, ROLE_PERMISSION_PAGES
    from backend.infrastructure.native_services import NativeServices
    from backend.storage import db
    files = Files()
    with imported() as (pg, ident), restricted(pg, ident) as group:
        services = NativeServices._compose(group("api"), ident, files, ROLE_PERMISSION_DEFAULTS, ROLE_PERMISSION_PAGES, None)
        for uid, name, username, role in ((AGENT, "Alex Agent", "alex", "agent"), (MANAGER, "Mary Manager", "mary", "super_admin"),
                                          (DEVELOPER, "Dan Developer", "dan", "developer"), (OTHER, "Olga Other", "olga", "agent")):
            services.roster.add_user(uid, name, username, role)
        # The real copy has these documents from the running application.
        for key, empty in (("intelligence-state", {}), ("knowledge-notes", []), ("ai-maintenance-knowledge", []), ("issue-summaries", {})):
            if services.documents.get("document:" + key) is None:
                services.documents.create("document:" + key, empty)

        def build(writes):
            return module._create_app(services, session_secret=secrets.token_urlsafe(32), test_writes=writes,
                                      login=("123456:OFFLINE_FIXTURE", lambda **data: jsonify(data)), support_files=files, **providers)
        writes = [(method, rule.endpoint) for rule in build(()).url_map.iter_rules()
                  for method in rule.methods if method in ("POST", "PUT", "PATCH", "DELETE")]
        app = build(writes)
        app.testing = True
        app.extensions["worker_database"] = group("worker")

        def no_sqlite(*_, **__):
            raise AssertionError("The PostgreSQL application opened the SQLite database")
        make_folder = Path.mkdir
        old_folder = Path(os.getenv("DATA_DIR", "/app/data"))

        def mkdir(path, *args, **options):
            if db.chosen_database() and (path == old_folder or old_folder in path.parents):
                raise AssertionError("The PostgreSQL application created the folder of the old database")
            return make_folder(path, *args, **options)
        with patch.object(db, "_ensure_ready", no_sqlite), patch.object(db, "_ensure_schema", no_sqlite), patch.object(Path, "mkdir", mkdir):
            yield app, services, lambda uid: Browser(app, services, uid)
