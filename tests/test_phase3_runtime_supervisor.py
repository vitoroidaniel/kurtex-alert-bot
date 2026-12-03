import os
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

from api.runtime import RuntimeSettings
from scripts.runtime_supervisor import children


class RuntimeSupervisorTests(TestCase):
    def test_children_have_separate_entry_points(self):
        settings = RuntimeSettings(Path("/tmp"), 8080, 16, 120, 25, False)
        plan = children(settings)
        self.assertEqual([child.name for child in plan], ["api", "telegram", "learning"])
        self.assertIn("api.app:app", plan[0].command)
        self.assertEqual(plan[1].command[-2:], ["-m", "bot"])
        self.assertEqual(plan[2].command[-2:], ["-m", "backend.ai.sync_worker"])

    def test_external_bot_does_not_import_api_application(self):
        import ast
        source = Path("bot.py").read_text()
        tree = ast.parse(source)
        branches = [node for node in tree.body if isinstance(node, ast.If)
                    and "KURTEX_API_EXTERNAL" in ast.unparse(node.test)]
        self.assertEqual(len(branches), 1)
        self.assertNotIn("from api.server", "\n".join(ast.unparse(n) for n in branches[0].body))
