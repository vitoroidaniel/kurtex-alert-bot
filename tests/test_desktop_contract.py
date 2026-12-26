"""The shapes of the server responses that the desktop reads.

contracts/server.d.ts and contracts/routes.json are the agreement between the two projects. This test creates typical
data in the complete PostgreSQL application, reads it like the desktop does, and compares the shapes with the files.
After an intended change run this file with UPDATE_CONTRACT=1, then copy both files to frontend/contract in kurtex-desktop.
"""
import json
import os
from pathlib import Path
import re
import unittest

from tests.native_app_fixture import AGENT, DEVELOPER, MANAGER, native_app

FOLDER = Path(__file__).resolve().parents[1] / "contracts"
# Objects whose keys are data (an id, a status, a color key), not field names.
MAPS = {"counts", "case_counts", "lane_colors", "lane_labels", "values", "rates", "payouts", "styles", "status_counts", "option_colors",
        "row_styles", "stored_values", "summary_fields", "lane_order_map", "members_by_id", "field_labels", "unread_counts", "reads"}
MONTH = "2026-12"


def shape(value, key=""):
    if value is None:
        return {"null"}
    if isinstance(value, bool):
        return {"boolean"}
    if isinstance(value, (int, float)):
        return {"number"}
    if isinstance(value, str):
        return {"string"}
    if isinstance(value, list):
        return {("list", frozenset(merge([shape(item) for item in value])))}
    if key in MAPS:
        return {("map", frozenset(merge([shape(item) for item in value.values()])))}
    return {("object", tuple(sorted((name, frozenset(shape(item, name)), True) for name, item in value.items())))}


def merge(shapes):
    """One shape for several examples: a field that one of them lacks is optional."""
    plain, objects, lists, maps = set(), [], [], []
    for one in shapes:
        for part in one:
            if isinstance(part, str):
                plain.add(part)
            else:
                {"object": objects, "list": lists, "map": maps}[part[0]].append(part[1])
    if objects:
        fields = {}
        for example in objects:
            for name, kind, always in example:
                fields.setdefault(name, []).append((kind, always))
        plain.add(("object", tuple(sorted((name, frozenset(merge([kind for kind, _ in seen])),
                                           len(seen) == len(objects) and all(always for _, always in seen))
                                          for name, seen in fields.items()))))
    if lists:
        plain.add(("list", frozenset(merge(lists))))
    if maps:
        plain.add(("map", frozenset(merge(maps))))
    return plain


def text(kinds, depth=0):
    """TypeScript for a shape. Nothing is known about a value that was null or empty in every example."""
    pad = "  " * (depth + 1)
    out = []
    for kind in sorted(kinds, key=str):
        if kind == "null":
            continue
        if isinstance(kind, str):
            out.append(kind)
        elif kind[0] == "object":
            fields = "".join(f"{pad}{name if re.fullmatch(r'[A-Za-z_]\w*', name) else json.dumps(name)}{'' if always else '?'}: "
                             f"{text(inner, depth + 1)};\n" for name, inner, always in kind[1])
            out.append("{\n" + fields + "  " * depth + "}" if fields else "Record<string, any>")
        else:
            inner = text(kind[1], depth)
            out.append(f"Array<{inner}>" if kind[0] == "list" else f"Record<string, {inner}>")
    if not out:
        return "any"
    return " | ".join(out + (["null"] if "null" in kinds else []))


def responses(sign_in):
    dev, manager, agent = sign_in(DEVELOPER), sign_in(MANAGER), sign_in(AGENT)
    seen = {}

    def keep(name, value):
        seen.setdefault(name, []).append(shape(value))
        return value

    board = keep("BoardResponse", manager("GET", "/api/workspace/board"))
    first = board["cases"][0]["full_id"]
    detail = manager("GET", "/api/case?id=" + first)
    manager("PATCH", "/api/workspace/cases/" + first, json={"action": "note", "revision": detail["revision"], "text": "Contract note"})
    detail = manager("GET", "/api/case?id=" + first)
    row = {"id": "contract-1", "type": "Towing", "shop": "Contract Shop", "amount": "10.00"}
    manager("PATCH", "/api/workspace/cases/" + first, json={"action": "edit", "revision": detail["revision"], "fields": {"expenses": [row]},
            "base_fields": {"expenses": detail["edit_base_fields"]["expenses"]}})
    manager("POST", "/api/workspace/lanes", 201, json={"name": "Contract lane", "color": "#123456"})
    for reader in (dev, manager, agent):
        body = keep("BoardResponse", reader("GET", "/api/workspace/board"))
        for case in body["cases"]:
            keep("CaseDetail", reader("GET", "/api/case?id=" + case["full_id"]))
        keep("WorkspacePreferencesResponse", reader("GET", "/api/workspace/preferences"))
        keep("AgentsResponse", reader("GET", "/api/workspace/agents"))
        keep("NotificationsResponse", reader("GET", "/api/notifications"))
    keep("CaseListResponse", manager("GET", "/api/cases?filter=all&include_test=1&limit=50"))
    last = board["cases"][-1]["full_id"]
    manager("PATCH", "/api/workspace/cases/" + last, json={"action": "close", "revision": manager("GET", "/api/case?id=" + last)["revision"]})
    keep("CaseDetail", manager("GET", "/api/case?id=" + last))
    keep("CaseListResponse", manager("GET", "/api/cases?filter=workspace_closed&lite=1&include_test=1&limit=50"))
    keep("LanesResponse", manager("GET", "/api/workspace/lanes"))
    keep("OrderResponse", manager("GET", "/api/workspace/order"))
    keep("CategoriesResponse", manager("GET", "/api/workspace/categories"))
    keep("ExpenseTypesResponse", manager("GET", "/api/workspace/expense-types"))
    keep("ShopsResponse", manager("GET", "/api/workspace/shops"))
    keep("ProofsResponse", manager("GET", "/api/workspace/proofs"))
    keep("HistoryResponse", manager("GET", "/api/workspace/history"))
    keep("PresenceResponse", manager("GET", "/api/workspace/presence"))

    listing = keep("SmartListsResponse", manager("GET", "/api/smart-lists"))
    chosen = listing["lists"][0]
    field = chosen["fields"][0]["key"]
    manager("POST", f"/api/smart-lists/{chosen['id']}/entries", json={"values": {field: "4821"}})
    keep("SmartListsResponse", manager("GET", "/api/smart-lists"))
    keep("SmartListResponse", manager("GET", "/api/smart-lists/" + chosen["id"]))
    keep("SmartListHistoryResponse", manager("GET", "/api/smart-lists/history"))

    manager("PUT", f"/api/team-schedule/rates/{AGENT}", json={"user_name": "Alex Agent", "pay_mode": "hourly", "rate": 21.5})
    manager("POST", "/api/team-schedule/blocks", 201, json={"user_id": str(AGENT), "user_name": "Alex Agent", "title": "Day shift", "shift_kind": "morning",
            "start_date": MONTH + "-14", "end_date": MONTH + "-14", "start_time": "08:00", "end_time": "16:00"})
    manager("POST", "/api/team-schedule/adjustments", 201, json={"user_id": str(AGENT), "user_name": "Alex Agent", "kind": "bonus",
            "amount": 50, "effective_date": MONTH + "-14", "reason": "Contract"})
    keep("TeamScheduleResponse", manager("GET", "/api/team-schedule?month=" + MONTH))
    keep("TeamScheduleAuditResponse", manager("GET", "/api/team-schedule/audit"))

    sheet_url = "/api/fleet-sheets/" + dev("POST", "/api/fleet-sheets", 201, json={"name": "Contract sheet"})["id"]

    def change(**what):
        return dev("PATCH", sheet_url, json={**what, "revision": dev("GET", sheet_url)["sheet"]["revision"]})
    change(op="column", name="Unit", type="text")
    change(op="column", name="Status", type="select", options=["Open", "Done"])
    change(op="column", name="Ready", type="checkbox")
    change(op="column", name="Miles", type="number")
    change(op="column", name="Parts", type="multiselect", options=["Belt", "Hose"])
    values = dict(zip([column["id"] for column in dev("GET", sheet_url)["sheet"]["columns"]], ["4821", "Open", True, 1200.5, ["Belt"]]))
    change(op="row", values=values)
    sheets = keep("SheetsResponse", dev("GET", "/api/fleet-sheets"))
    for sheet in sheets["sheets"]:
        keep("SheetResponse", dev("GET", "/api/fleet-sheets/" + sheet["id"] + "?limit=50"))
    dev("POST", "/api/fleet-sheets/folders", 201, json={"name": "Contract folder"})
    keep("FoldersResponse", dev("GET", "/api/fleet-sheets/folders"))
    keep("SheetsAccessResponse", dev("GET", "/api/fleet-sheets/access"))
    return {name: merge(examples) for name, examples in seen.items()}


def contract():
    with native_app() as (app, _services, sign_in):
        found = responses(sign_in)
        routes = sorted({(re.sub(r"<[^>]+>", "*", rule.rule), method) for rule in app.url_map.iter_rules()
                         for method in rule.methods - {"HEAD", "OPTIONS"} if rule.rule.startswith("/api/")})
    types = "/* Generated by tests/test_desktop_contract.py in kurtex-alert-bot. Do not edit. */\n\n" + "\n\n".join(
        f"export interface {name} {text(kinds)}" for name, kinds in sorted(found.items())) + "\n"
    listing = {}
    for path, method in routes:
        listing.setdefault(path, []).append(method)
    return {"server.d.ts": types, "routes.json": json.dumps(listing, indent=2) + "\n"}


@unittest.skipUnless(os.environ.get("KURTEX_LOCAL_TEST_PG"), "needs a local PostgreSQL")
class DesktopContract(unittest.TestCase):
    maxDiff = 4000

    def test_the_desktop_gets_the_agreed_responses(self):
        for name, content in contract().items():
            path = FOLDER / name
            if os.environ.get("UPDATE_CONTRACT") == "1":
                path.write_text(content, encoding="utf-8")
            self.assertEqual(path.read_text(encoding="utf-8"), content,
                             name + " changed. If this is intended: UPDATE_CONTRACT=1, and copy contracts/ to the desktop.")


if __name__ == "__main__":
    unittest.main()
