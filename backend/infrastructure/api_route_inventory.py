"""Conservative HTTP coverage inventory: literal legacy declarations versus
actual native Flask URL rules. Dynamic routes and response parity are separate gates."""
import ast
import re
from pathlib import Path

ROOT=Path(__file__).resolve().parents[2]
def canonical(path):
    return re.sub(r"<(?:(\w+):)?\w+>",lambda m:"<"+(m.group(1) or "string")+">",path.rstrip("/") or "/")

def inventory(app):
    declared=set()
    skipped=[]
    sources=[ROOT/"api/server.py",ROOT/"backend/web_sso.py",ROOT/"backend/mobile_auth.py",ROOT/"backend/ai/ai_learning_routes.py"]
    sources.extend(p for p in sorted((ROOT/"api/routes").glob("*.py")) if not p.name.startswith("native_"))
    for path in sources:
        tree=ast.parse(path.read_text(encoding="utf-8-sig"))
        for node in ast.walk(tree):
            if not isinstance(node,(ast.FunctionDef,ast.AsyncFunctionDef)):continue
            for deco in node.decorator_list:
                if not isinstance(deco,ast.Call) or not isinstance(deco.func,ast.Attribute) or deco.func.attr not in ("route","get","post","put","patch","delete"):continue
                if not deco.args or not isinstance(deco.args[0],ast.Constant) or not isinstance(deco.args[0].value,str):
                    skipped.append(str(path.relative_to(ROOT))+":"+str(node.lineno));continue
                url=deco.args[0].value
                # Relative blueprint paths need separately resolved registration prefixes.
                if not url.startswith(("/api/","/auth/")) and url not in ("/login","/logout","/","/telegram/report","/mobile/login"):continue
                try:
                    methods=next((ast.literal_eval(k.value) for k in deco.keywords if k.arg=="methods"),["GET" if deco.func.attr=="route" else deco.func.attr.upper()])
                except (ValueError,TypeError):
                    skipped.append(str(path.relative_to(ROOT))+":"+str(node.lineno));continue
                for method in methods:
                    if method not in ("HEAD","OPTIONS"):declared.add((method,canonical(url)))
    native={(method,canonical(rule.rule)) for rule in app.url_map.iter_rules() for method in rule.methods if method not in ("HEAD","OPTIONS")}
    missing=sorted(declared-native)
    return {"legacy_literal_http_routes":len(declared),"native_http_routes":len(native),"matched_literal_routes":len(declared&native),
            "missing":[method+" "+path for method,path in missing],"dynamic_declarations_skipped":skipped,
            "scope":"literal declarations only; no WebSocket, dynamic blueprint or behavior parity claim"}
