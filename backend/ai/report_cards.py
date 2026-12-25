"""Cards that go with an answer: numbers with their change, small bars and case rows. Every figure is counted by code.

A card is plain data; the dashboard and the Live Board draw it. The text of the answer always says the same in short,
so an app that can't draw cards still shows a complete answer.
"""
import re

from backend.ai.case_answers import _STATUS, _is_done, _short, _who
from backend.ai.case_search import fold

_T = {
    "en": dict(title="Fleet expenses", total="Recorded costs", repairs="Repairs with a cost", average="Average repair", highest="Most expensive", week="Last 7 days", before="than before", of="of {n} cases",
               where="Where the money went", units="Units that cost the most", shops="Shops", sizes="By size", under="Under $500", over="$500 and more", types="Expense types", repairs_n=lambda n: f"{n} repair{'s' * (n != 1)}",
               none="No costs are recorded for this period.", lead="Recorded repairs cost **{total}** {when}, in {n}.", biggest="**{name}** took the biggest part: {share}%.", up="That is **{p}% more** than in the period before ({prev}).",
               down="That is **{p}% less** than in the period before ({prev}).", weekup="The last 7 days cost **{p}% more** than the 7 days before.", weekdown="The last 7 days cost **{p}% less** than the 7 days before.",
               nocompare="No comparison with the period before: costs are recorded since {day}.", partial="Only {n} of {all} cases have a recorded cost, so the real spending can be higher.", receipts="{n} repairs have no receipt ({sum}).",
               today="today", yesterday="yesterday", last7="in the last 7 days", month="this month", last_month="last month", days="in the last {n} days", year="this year", all="since recording started", range="from {a} to {b}",
               breakdowns="Units with the most breakdowns", cases_n=lambda n: f"{n} case{'s' * (n != 1)}", active_n=lambda n: f"{n} open", unit="Unit", no_unit="No unit", to="Assigned", by="Closed by", fix="Fix",
               opened="Opened today", done="Done", open="Still open", active="Active", high="High priority", shop="In a shop", waiting="Not assigned", other="Other open cases", uncategorized="No category"),
    "ro": dict(title="Cheltuielile flotei", total="Costuri înregistrate", repairs="Reparații cu cost", average="Media pe reparație", highest="Cea mai scumpă", week="Ultimele 7 zile", before="față de înainte", of="din {n} cazuri",
               where="Unde s-au dus banii", units="Unitățile cele mai costisitoare", shops="Service-uri", sizes="După mărime", under="Sub 500 $", over="500 $ și peste", types="Tipuri de cheltuieli", repairs_n=lambda n: "1 reparație" if n == 1 else f"{n} reparații",
               none="Nu sunt costuri înregistrate pentru această perioadă.", lead="Reparațiile înregistrate au costat **{total}** {when}, pentru {n}.", biggest="Cea mai mare parte a mers pe **{name}**: {share}%.", up="Este cu **{p}% mai mult** decât în perioada anterioară ({prev}).",
               down="Este cu **{p}% mai puțin** decât în perioada anterioară ({prev}).", weekup="Ultimele 7 zile au costat cu **{p}% mai mult** decât cele 7 zile dinainte.", weekdown="Ultimele 7 zile au costat cu **{p}% mai puțin** decât cele 7 zile dinainte.",
               nocompare="Fără comparație cu perioada anterioară: costurile se înregistrează din {day}.", partial="Doar {n} din {all} cazuri au costul înregistrat, deci cheltuiala reală poate fi mai mare.", receipts="{n} reparații nu au chitanță ({sum}).",
               today="azi", yesterday="ieri", last7="în ultimele 7 zile", month="luna aceasta", last_month="luna trecută", days="în ultimele {n} zile", year="anul acesta", all="de când se înregistrează", range="între {a} și {b}",
               breakdowns="Unitățile cu cele mai multe defecțiuni", cases_n=lambda n: "1 caz" if n == 1 else f"{n} cazuri", active_n=lambda n: "1 deschis" if n == 1 else f"{n} deschise", unit="Unit", no_unit="Fără unitate", to="Responsabil", by="Închis de", fix="Reparație",
               opened="Deschise azi", done="Închise", open="Încă deschise", active="Active", high="Prioritate mare", shop="În service", waiting="Fără responsabil", other="Alte cazuri deschise", uncategorized="Fără categorie"),
    "ru": dict(title="Расходы автопарка", total="Записанные расходы", repairs="Ремонты с ценой", average="Средний ремонт", highest="Самый дорогой", week="Последние 7 дней", before="чем раньше", of="из {n} кейсов",
               where="Куда ушли деньги", units="Самые дорогие юниты", shops="Сервисы", sizes="По размеру", under="До $500", over="От $500", types="Виды расходов", repairs_n=lambda n: f"ремонтов: {n}",
               none="За этот период расходы не записаны.", lead="Записанные ремонты стоили **{total}** {when} ({n}).", biggest="Больше всего ушло на **{name}**: {share}%.", up="Это на **{p}% больше**, чем за предыдущий период ({prev}).",
               down="Это на **{p}% меньше**, чем за предыдущий период ({prev}).", weekup="Последние 7 дней стоили на **{p}% больше**, чем предыдущие 7.", weekdown="Последние 7 дней стоили на **{p}% меньше**, чем предыдущие 7.",
               nocompare="Сравнения с прошлым периодом нет: расходы записываются с {day}.", partial="Цена записана только в {n} из {all} кейсов, реальные расходы могут быть выше.", receipts="Без чека: {n} ({sum}).",
               today="сегодня", yesterday="вчера", last7="за последние 7 дней", month="в этом месяце", last_month="в прошлом месяце", days="за последние дни: {n}", year="в этом году", all="с начала записей", range="с {a} по {b}",
               breakdowns="Юниты, которые ломаются чаще всего", cases_n=lambda n: f"кейсов: {n}", active_n=lambda n: f"открыто: {n}", unit="Unit", no_unit="Без юнита", to="Назначен", by="Закрыл", fix="Ремонт",
               opened="Открыто сегодня", done="Закрыто", open="Ещё открыто", active="Активные", high="Высокий приоритет", shop="В сервисе", waiting="Не назначено", other="Другие открытые", uncategorized="Без категории"),
    "es": dict(title="Gastos de la flota", total="Costos registrados", repairs="Reparaciones con costo", average="Promedio", highest="La más cara", week="Últimos 7 días", before="que antes", of="de {n} casos",
               where="En qué se gastó", units="Unidades más costosas", shops="Talleres", sizes="Por tamaño", under="Menos de $500", over="$500 o más", types="Tipos de gasto", repairs_n=lambda n: "1 reparación" if n == 1 else f"{n} reparaciones",
               none="No hay costos registrados en este período.", lead="Las reparaciones registradas costaron **{total}** {when}, en {n}.", biggest="**{name}** se llevó la mayor parte: {share}%.", up="Es **{p}% más** que en el período anterior ({prev}).",
               down="Es **{p}% menos** que en el período anterior ({prev}).", weekup="Los últimos 7 días costaron **{p}% más** que los 7 anteriores.", weekdown="Los últimos 7 días costaron **{p}% menos** que los 7 anteriores.",
               nocompare="Sin comparación con el período anterior: los costos se registran desde {day}.", partial="Solo {n} de {all} casos tienen costo registrado; el gasto real puede ser mayor.", receipts="{n} reparaciones sin recibo ({sum}).",
               today="hoy", yesterday="ayer", last7="en los últimos 7 días", month="este mes", last_month="el mes pasado", days="en los últimos {n} días", year="este año", all="desde que se registran", range="del {a} al {b}",
               breakdowns="Unidades con más averías", cases_n=lambda n: "1 caso" if n == 1 else f"{n} casos", active_n=lambda n: "1 abierto" if n == 1 else f"{n} abiertos", unit="Unit", no_unit="Sin unidad", to="Asignado a", by="Cerrado por", fix="Reparación",
               opened="Abiertos hoy", done="Cerrados", open="Aún abiertos", active="Activos", high="Prioridad alta", shop="En taller", waiting="Sin asignar", other="Otros abiertos", uncategorized="Sin categoría"),
}
_MONEY = re.compile(r"\b(?:expens\w*|spen[dt]\w*|costs?|costly|costliest|money|cheltui\w*|costuri\w*|a costat|au costat|bani|gast\w*|costos?|dinero)\b|расход\w*|затрат\w*|потрат\w*|стоил\w*|деньг\w*")
_PRICE = re.compile(r"\bhow much (?:does|do|would|is|are|for)\b|\bprice of\b|\bcat (?:costa|face)\b|\bсколько стоит\b|\bcuanto (?:cuesta|vale)\b")
_DEEP = re.compile(r"\bwhy\b|\breduc\w*|\bsave\b|\brecommend\w*|\badvi[sc]e\b|\bhow (?:can|do|should)\b|\bde ce\b|\breduce\w*|\bcum (?:pot|putem|sa)\b|\brecomand\w*|\bпочему\b|\bкак\b|\bсэконом\w*|\bpor que\b|\bcomo\b")
_YEAR = re.compile(r"\b(?:this year|yearly|year|anul|an ul acesta|este ano|ano)\b|\bгод\w*")
_ALL = re.compile(r"\ball[ -]?time\b|\bever\b|\bso far\b|\boverall\b|de la inceput|in total de cand|всё время|все время|desde siempre|todo el tiempo")
_FOCUS = (("shops", re.compile(r"\bshops?\b|\bservice-?uri\w*|\batelier\w*|сервис\w*|\btalleres?\b")), ("units", re.compile(r"\bunits?\b|\btrucks?\b|\btrailers?\b|\bunitati\w*|\bcamioan\w*|юнит\w*|\bunidades?\b")),
          ("types", re.compile(r"\bexpense types?\b|\btipuri\b|виды расход\w*|\btipos de gasto\b")), ("sizes", re.compile(r"\b(?:under|over|below|above|sub|peste|до|свыше|menos de|mas de)\s*\$?\s*\d{3,}")))


def about_money(message):
    """A question about what repairs cost the fleet, not about the price of one part."""
    text = fold(message)
    return bool(_MONEY.search(text)) and not _PRICE.search(text)


def needs_advice(message):
    return bool(_DEEP.search(fold(message)))


def span(message, plan, today):
    """(start, end, wording key, extra) for the question; this month when it names no time."""
    text = fold(message)
    if plan["since"]:
        kind, _, days = plan["period"].partition(":")
        return plan["since"], plan["until"] or today.isoformat(), {"week": "last7"}.get(kind, kind) if not days else ("last7" if days == "7" else "days"), days
    if _ALL.search(text):
        return "", today.isoformat(), "all", ""
    if _YEAR.search(text):
        return today.replace(month=1, day=1).isoformat(), today.isoformat(), "year", ""
    return today.replace(day=1).isoformat(), today.isoformat(), "month", ""


def usd(cents, short=False):
    return f"${cents / 100:,.0f}" if short else f"${cents / 100:,.2f}"


def shop_name(value):
    """The name without the street, the phone and the state."""
    name = re.split(r"\s*(?:\(\d{3}\)|\+?\d{3}[-. ]\d{3}|\s\d{2,}\s+\w|,)", " ".join(str(value or "").split()))[0].strip(" -–·")
    return _short(name or value, 46)


def _change(now, before):
    return round((now - before) / before * 100) if before else None


def _fair(report):
    """A change means something only when both periods were recorded and hold a few repairs."""
    before = report.get("previous") or {}
    return bool(before.get("comparable") and before.get("total_cents") and before.get("priced", 0) >= 3 and report["priced"] >= 3)


def _day(iso):
    months = "Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split()
    return f"{months[int(iso[5:7]) - 1]} {int(iso[8:10])}, {iso[:4]}" if iso else ""


def expenses(report, week, lang, when, days="", message="", about=""):
    """(text, card) for a fleet_expenses.report(). about names the unit or problem asked about; week is the same report for the last 7 days, for a fair change."""
    t = _T.get(lang, _T["en"])
    total, priced = report["total_cents"], report["priced"]
    period = report["period"]
    wording = t["range"].format(a=_day(period["start"]), b=_day(period["end"])) if when == "range" else t.get(when, t["month"]).format(n=days)
    if not total:
        return (f"**{about}**: " if about else "") + t["none"], None
    share = lambda cents: round(cents / total * 100)
    before = report.get("previous") or {}
    fair = _fair(report)
    change = _change(total, before["total_cents"]) if fair else None
    stats = [dict(label=t["total"], value=usd(total), change=change, down_is_good=True, note=usd(before["total_cents"]) if fair else wording),
             dict(label=t["repairs"], value=str(priced), change=_change(priced, before["priced"]) if fair and before.get("priced") else None, note=str(before["priced"]) if fair else t["of"].format(n=report["cases_total"])),
             dict(label=t["average"], value=usd(report["average_cents"]), change=_change(report["average_cents"], before["average_cents"]) if fair and before.get("average_cents") else None, down_is_good=True, note=usd(before["average_cents"]) if fair and before.get("average_cents") else "")]
    week_change = None
    if not fair and week and _fair(week):
        week_change = _change(week["total_cents"], week["previous"]["total_cents"])
        stats.append(dict(label=t["week"], value=usd(week["total_cents"]), change=week_change, down_is_good=True, note=usd(week["previous"]["total_cents"])))
    else:
        top = report["signals"]["highest_repair"] or {}
        stats.append(dict(label=t["highest"], value=usd(top.get("cents") or 0), change=None, note=f"{t['unit']} {top.get('unit')}" if top.get("unit") not in (None, "Unknown") else ""))

    def rows(items, name=lambda x: x, unit=False, limit=5):
        return [dict(label=name(x["label"]), sub=t["repairs_n"](x["count"]), value=usd(x["cents"]), share=share(x["cents"]), **({"unit": x["label"]} if unit else {})) for x in items[:limit] if x["cents"] > 0]
    category = lambda name: t["uncategorized"] if name == "No issue category" else name
    known_units = [u for u in report["units"] if u["label"] not in ("Unknown", "")]
    known_shops = [s for s in report["shops"] if s["label"].strip().casefold() not in ("unknown", "")]
    small = [r for r in report["rows"] if r["cents"] < 50000]
    big = [r for r in report["rows"] if r["cents"] >= 50000]
    groups = {"where": dict(title=t["where"], rows=rows(report["categories"], category)), "units": dict(title=t["units"], rows=rows(known_units, lambda x: f"{t['unit']} {x}", True)),
              "shops": dict(title=t["shops"], rows=rows(known_shops, shop_name)), "types": dict(title=t["types"], rows=rows([dict(x, count=x["cases"]) for x in report["expense_types"] if not x["unitemized"]])),
              "sizes": dict(title=t["sizes"], rows=[dict(label=name, sub=t["repairs_n"](len(items)), value=usd(sum(r["cents"] for r in items)), share=share(sum(r["cents"] for r in items))) for name, items in ((t["under"], small), (t["over"], big)) if items])}
    asked = [key for key, rx in _FOCUS if rx.search(fold(message))]
    order = ["sizes"] * ("sizes" in asked) + [k for k in asked if k != "sizes"] or ["where", "units"]
    if len(order) < 2 and "where" not in order:
        order.append("where")
    notes = []
    if not before.get("comparable") and report.get("recording_since") and when != "all":
        notes.append(t["nocompare"].format(day=_day(report["recording_since"])))
    if report["cases_total"] > priced:
        notes.append(t["partial"].format(n=priced, all=report["cases_total"]))
    bare = [r for r in report["rows"] if not r["invoices"]]
    if bare:
        notes.append(t["receipts"].format(n=len(bare), sum=usd(sum(r["cents"] for r in bare))))
    lead = [t["lead"].format(total=usd(total), when=wording, n=t["repairs_n"](priced))]
    if change:
        lead.append(t["up" if change > 0 else "down"].format(p=abs(change), prev=usd(before["total_cents"])))
    elif week_change:
        lead.append(t["weekup" if week_change > 0 else "weekdown"].format(p=abs(week_change)))
    named = [c for c in report["categories"] if c["label"] != "No issue category"]
    if named and "where" in order and share(named[0]["cents"]) < 100:
        lead.append(t["biggest"].format(name=named[0]["label"], share=share(named[0]["cents"])))
    points = [dict(label=_day(p["label"])[:-6] if len(p["label"]) == 10 else p["label"], value=p["cents"], text=usd(p["cents"])) for p in report["trend"]]
    card = dict(title=" · ".join(filter(None, [t["title"], about, wording])), lead=" ".join(lead), stats=stats, chart=dict(points=points) if len(points) > 2 else None, groups=[groups[k] for k in order if len(groups[k]["rows"]) > 1], notes=notes)
    text = [card["lead"]]
    for group in card["groups"]:
        text.append(f"\n**{group['title']}**\n" + "\n".join(f"- {r['label']}: {r['value']} ({r['share']}%, {r['sub']})" for r in group["rows"]))
    return "\n".join(text + ["\n" + " ".join(notes)] * bool(notes)), card


def case_item(record, lang):
    t = _T.get(lang, _T["en"])
    done = _is_done(record)
    status = "done" if done else str(record.get("status") or "open").lower()
    person = (record.get("solved_by") or record.get("agent")) if done else (record.get("agent") or record.get("solved_by"))
    return {k: v for k, v in dict(id=record.get("id"), unit=record.get("unit"), type=record.get("type"), title=_short(record.get("issue") or record.get("description"), 160), status=status,
                                  status_text=_STATUS.get(lang, _STATUS["en"]).get(status, status.capitalize()), date=record.get("opened"), driver=_who(record), priority="high" if record.get("priority") == "high" else "",
                                  person=f"{t['by'] if done else t['to']}: {person}" if person else "", fix=f"{t['fix']}: {_short(record['resolution'], 200)}" if record.get("resolution") else "").items() if v}


def cases(answer, records, plan, lang):
    """The rows of a case list. The heading of the text answer becomes the lead."""
    if not records or plan.get("handover") and len(records) > 20:
        return None
    limit = 3 if plan["kind"] == "count" else 20 if plan.get("handover") else min(plan["count"] or (10 if plan["units"] else 5), 20)
    head = answer.split("\n\n1. ")[0] if "\n\n1. " in answer else re.split(r"\n1\. ", answer)[0]
    return dict(lead=head.strip(), lists=[dict(title="", items=[case_item(r, lang) for r in records[:limit]])])


def breakdowns(units, lang, kind=""):
    t = _T.get(lang, _T["en"])
    top = max((u["count"] for u in units), default=0)
    return dict(title=t["breakdowns"].replace("Units", kind) if kind and lang == "en" else t["breakdowns"], stats=[], groups=[dict(title="", rows=[dict(label=f"{t['unit']} {u['unit']}", unit=u["unit"], sub=" · ".join(x for x in (t["active_n"](u["active_count"]) if u["active_count"] else "", u["latest_issue"]) if x),
                value=t["cases_n"](u["count"]), share=round(u["count"] / top * 100)) for u in units])]) if units else None


def priced(items, count, total, label, scope):
    """Repairs under or over a price limit."""
    return dict(title=label, lead="", stats=[dict(label="Repairs", value=str(count), change=None, note=scope), dict(label="Together", value=f"${total:,.2f}", change=None, note="")],
                groups=[dict(title=f"{len(items)} of {count}" if count > len(items) else "", rows=[dict(label=f"Unit {p['unit']}", unit=p["unit"], sub=" · ".join(x for x in (p["issue"], shop_name(p["shop"]) if p["shop"] else "") if x), value=f"${p['cost']:,.2f}") for p in items])])


def board(records, today, lang):
    """Today's cases, or everything still open on the board. A case is in one list only."""
    t = _T.get(lang, _T["en"])
    done = [r for r in records if _is_done(r)]
    left = [r for r in records if not _is_done(r)]
    in_shop = [r for r in left if r["board_stage"] == "dealer_shop" or r["shop"]]
    high = [r for r in left if r["priority"] == "high"]
    nobody = [r for r in left if not r["agent"] and not r["board_stage"]]
    counts = [("opened", len(records)), ("done", len(done)), ("open", len(left)), ("high", len(high))] if today else [("active", len(left)), ("high", len(high)), ("shop", len(in_shop)), ("waiting", len(nobody))]
    lists, used = [], set()
    for key, group in (("high", high), ("waiting", nobody), ("shop", in_shop), ("other", left), ("done", done if today else [])):
        group = [r for r in group if id(r) not in used]
        used |= {id(r) for r in group}
        if group:
            lists.append(dict(title=t[key], total=len(group), items=[case_item(r, lang) for r in group[:5]]))
    return dict(title="", lead="", stats=[dict(label=t[key], value=str(value), change=None, note="") for key, value in counts], lists=lists)
