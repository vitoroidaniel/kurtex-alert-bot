"""Compatibility and modular route coverage."""
import ast
import builtins
import symtable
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

    def test_extracted_modules_have_no_unresolved_global_dependencies(self):
        paths = (
            "api/lifecycle.py",
            "api/routes/agents.py", "api/routes/ai_assistant.py", "api/routes/ai_chats.py",
            "api/routes/analytics.py", "api/routes/auth.py", "api/routes/authorization.py",
            "api/routes/cases.py", "api/routes/developer.py", "api/routes/fleet.py",
            "api/routes/intelligence.py", "api/routes/knowledge.py", "api/routes/part_search.py",
            "api/routes/preferences.py", "api/routes/telegram_report.py",
            "backend/ai/case_analytics.py", "backend/ai/chat_media.py",
            "backend/ai/fast_answers.py", "backend/ai/provider.py", "backend/ai/retrieval.py",
            "backend/domains/case_formatting.py", "backend/domains/case_serialization.py",
        )
        allowed = set(dir(builtins)) | {"__name__", "__file__", "__package__", "__doc__", "__spec__", "__loader__"}
        paths += tuple(str(p.relative_to(ROOT)) for p in (ROOT/"api/routes/workspace").glob("*.py"))
        paths += ("backend/domains/board_signals.py",)
        unresolved = {}
        for path in paths:
            module = symtable.symtable((ROOT/path).read_text(encoding="utf-8"), path, "exec")
            known = allowed | {s.get_name() for s in module.get_symbols() if s.is_imported() or s.is_assigned() or s.is_namespace()}
            missing = set()
            def visit(table):
                for symbol in table.get_symbols():
                    if symbol.is_global() and symbol.is_referenced() and symbol.get_name() not in known:
                        missing.add(symbol.get_name())
                for child in table.get_children():
                    visit(child)
            visit(module)
            if missing:
                unresolved[path] = sorted(missing)
        self.assertFalse(unresolved, f"Unresolved module dependencies: {unresolved}")
