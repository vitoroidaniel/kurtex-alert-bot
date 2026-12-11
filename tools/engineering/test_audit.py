import json
from pathlib import Path
import subprocess
import tempfile
import unittest

from audit import inspect, python_metrics


class AuditTests(unittest.TestCase):
    def test_complexity_excludes_nested_scope(self):
        source = "def outer(x):\n    if x and x > 1:\n        return 1\n    def inner(y):\n        if y:\n            return 2\n"
        functions, error = python_metrics(source, "example.py")
        self.assertIsNone(error)
        self.assertEqual({f["name"]: f["decision_score"] for f in functions},
                         {"outer": 3, "inner": 2})
        self.assertIsNotNone(python_metrics("def broken(", "broken.py")[1])

    def test_repository_inventory_and_growth(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            def git(*args):
                return subprocess.check_output(["git", "-C", tmp, *args])
            def write(name, value):
                path = root / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(value, encoding="utf-8")
            git("init", "-q")
            git("config", "user.email", "test@example.invalid")
            git("config", "user.name", "Audit Test")
            write("assets/manifest.json", json.dumps({"outputs": {"static/generated.js": []}}))
            write("static/generated.js", "x" * 10000)
            write("templates/index.html", "{{ url_for('static', filename='missing.css') }}")
            write("app.py", "x = 1\n")
            git("add", ".")
            git("commit", "-qm", "baseline")
            base = git("rev-parse", "HEAD").decode().strip()
            write("app.py", "x = 1\n" * 501)
            result = inspect(root, base)
            self.assertEqual(result["source_files"], 2)
            self.assertEqual(result["oversized_growth"][0]["after"], 501)
            self.assertEqual(result["missing_literal_static_references"][0]["asset"], "static/missing.css")
            self.assertEqual(result["generated_assets"][0]["path"], "static/generated.js")
            self.assertFalse(result["source_issues"])


if __name__ == "__main__":
    unittest.main()
