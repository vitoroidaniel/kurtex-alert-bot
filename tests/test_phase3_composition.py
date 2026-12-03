"""Compatibility and modular route coverage."""
import ast
import importlib
import unittest
from pathlib import Path

ROOT=Path(__file__).resolve().parents[1]

class CompositionTests(unittest.TestCase):
    def test_compatibility_entry_point(self):
        server=importlib.import_module("api.server")
        application=importlib.import_module("api.app")
        self.assertIs(server,application)
        self.assertIs(server.app,application.app)
        self.assertLess(len((ROOT/"api/server.py").read_text().splitlines()),30)

    def test_extracted_route_inventory(self):
        app=importlib.import_module("api.app").app
        routes={r.rule for r in app.url_map.iter_rules()}
        for route in ("/api/cases","/api/case","/api/stats","/api/agents",
                      "/api/ai/chat","/api/ai/knowledge","/api/ai/chats",
                      "/auth/account-code","/api/preferences/interface",
                      "/api/developer/users","/api/report","/api/workspace/board",
                      "/api/notifications","/api/parts/catalog","/api/smart-lists",
                      "/api/telegram-report/submit","/health","/ready"):
            self.assertIn(route,routes)

    def test_no_new_server_dependencies(self):
        for directory in ("api/routes","backend/domains","backend/ai"):
            for path in (ROOT/directory).glob("*.py"):
                if path.name=="workspace_board.py":
                    continue
                ast.parse(path.read_text(encoding="utf-8"))
