"""Read-only engineering inventory. No application imports, data or network access."""
from __future__ import annotations

import argparse
import ast
from collections import Counter, defaultdict
import hashlib
import json
from pathlib import Path
import re
import subprocess

EXTENSIONS = {".py", ".js", ".mjs", ".cjs", ".css", ".html"}
LIMITS = {".py": 500, ".js": 500, ".mjs": 500, ".cjs": 500, ".css": 400, ".html": 300}
LEGACY_GENERATED = {
    "static/css/features/crm-redesign.css",
}
REFERENCE = re.compile(r"""filename\s*=\s*['"]([^'"]+)['"]""")


def git(root, *args):
    return subprocess.check_output(["git", "-C", str(root), *args])


def generated_paths(root):
    paths = set()
    manifest = root / "assets/manifest.json"
    if manifest.is_file():
        paths.update(json.loads(manifest.read_text(encoding="utf-8"))["outputs"])
    if (root / "scripts/build_crm_css.py").is_file():
        paths.update(LEGACY_GENERATED)
    return paths


def eligible(path, generated):
    parts = Path(path).parts
    return (
        Path(path).suffix in EXTENSIONS
        and path not in generated
        and not {"vendor", "node_modules", "dist", "tests", "__pycache__"}.intersection(parts)
        and not path.startswith("tools/engineering/")
    )


class Decisions(ast.NodeVisitor):
    """Approximate McCabe-style decision count, excluding nested scopes."""
    def __init__(self):
        self.score = 1

    def visit_FunctionDef(self, node):
        pass

    visit_AsyncFunctionDef = visit_FunctionDef
    visit_Lambda = visit_FunctionDef
    visit_ClassDef = visit_FunctionDef

    def generic_visit(self, node):
        if isinstance(node, (ast.If, ast.IfExp, ast.For, ast.AsyncFor, ast.While,
                             ast.ExceptHandler, ast.Assert)):
            self.score += 1
        elif isinstance(node, ast.BoolOp):
            self.score += len(node.values) - 1
        elif isinstance(node, ast.comprehension):
            self.score += 1 + len(node.ifs)
        elif isinstance(node, ast.Match):
            self.score += max(0, len(node.cases) - 1)
        super().generic_visit(node)


def python_metrics(source, path):
    try:
        tree = ast.parse(source, filename=path)
    except SyntaxError as exc:
        return [], {"path": path, "line": exc.lineno, "kind": "syntax_error"}
    functions = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            visitor = Decisions()
            for statement in node.body:
                visitor.visit(statement)
            functions.append({
                "name": node.name, "line": node.lineno,
                "lines": node.end_lineno - node.lineno + 1,
                "decision_score": visitor.score,
            })
    return functions, None


def duplicate_windows(source, width=6):
    """Lexical candidate detection only; hashes, never source text, are reported."""
    lines = [line.strip() for line in source.splitlines()
             if len(line.strip()) >= 15 and not line.lstrip().startswith(("//", "/*", "*"))]
    return {
        hashlib.sha256("\n".join(lines[i:i + width]).encode()).hexdigest()
        for i in range(len(lines) - width + 1)
    }


def previous_lines(root, base, path):
    proc = subprocess.run(["git", "-C", str(root), "show", f"{base}:{path}"],
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    if proc.returncode:
        return None
    return len(proc.stdout.decode("utf-8").splitlines())


def inspect(root, base=None):
    tracked = set(git(root, "ls-files", "-z").decode().split("\0")) - {""}
    if base:
        git(root, "rev-parse", "--verify", base + "^{commit}")
    generated = generated_paths(root)
    rows, issues, functions, missing, growth = [], [], [], [], []
    windows = defaultdict(set)
    for path in sorted(tracked):
        if not eligible(path, generated):
            continue
        file = root / path
        if file.is_symlink() or not file.is_file():
            issues.append({"path": path, "kind": "unavailable_source"})
            continue
        raw = file.read_bytes()
        try:
            source = raw.decode("utf-8")
        except UnicodeDecodeError:
            issues.append({"path": path, "kind": "non_utf8_source"})
            continue
        ext = file.suffix
        lines = len(source.splitlines())
        row = {"path": path, "bytes": len(raw), "lines": lines, "limit": LIMITS[ext]}
        if ext == ".py":
            metrics, error = python_metrics(source, path)
            if error:
                issues.append(error)
            functions.extend(dict(m, path=path) for m in metrics)
            row["functions"] = len(metrics)
        if ext == ".css":
            row["important"] = source.count("!important")
        if ext in {".js", ".css", ".mjs", ".cjs"}:
            for digest in duplicate_windows(source):
                windows[digest].add(path)
        if ext == ".html":
            for asset in sorted(set(REFERENCE.findall(source))):
                if "static/" + asset not in tracked:
                    missing.append({"template": path, "asset": "static/" + asset})
        if base and lines > LIMITS[ext]:
            before = previous_lines(root, base, path)
            if before is None or lines > max(LIMITS[ext], before):
                growth.append({"path": path, "before": before, "after": lines})
        rows.append(row)
    pairs = Counter()
    for paths in windows.values():
        ordered = sorted(paths)
        for i, first in enumerate(ordered):
            for second in ordered[i + 1:]:
                if Path(first).suffix == Path(second).suffix:
                    pairs[(first, second)] += 1
    return {
        "schema": 1, "tracked_files": len(tracked),
        "source_files": len(rows),
        "largest": sorted(rows, key=lambda r: (-r["bytes"], r["path"]))[:30],
        "oversized": sorted((r for r in rows if r["lines"] > r["limit"]),
                            key=lambda r: (-r["lines"], r["path"])),
        "complex_python_functions": sorted(
            (f for f in functions if f["decision_score"] > 10),
            key=lambda f: (-f["decision_score"], f["path"], f["line"])),
        "duplicate_candidates": [{"paths": list(pair), "shared_windows": count}
                                 for pair, count in pairs.most_common(100)],
        "missing_literal_static_references": missing,
        "generated_assets": [{"path": path, "bytes": (root / path).stat().st_size}
                             for path in sorted(generated)
                             if (root / path).is_file()],
        "source_issues": issues, "oversized_growth": growth,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path.cwd())
    parser.add_argument("--base", help="Existing Git commit to compare against")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--enforce", action="store_true",
                        help="Opt in to blocking oversized-file growth and source errors")
    args = parser.parse_args()
    result = inspect(args.root.resolve(), args.base)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    print(f"Inspected {result['source_files']} source files; "
          f"{len(result['oversized'])} oversized; "
          f"{len(result['oversized_growth'])} growing oversized files; "
          f"{len(result['source_issues'])} source issues.")
    return int(args.enforce and bool(result["oversized_growth"] or result["source_issues"]))


if __name__ == "__main__":
    raise SystemExit(main())
