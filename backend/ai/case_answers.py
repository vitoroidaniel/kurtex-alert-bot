"""Case lists, counts and handovers written by code, in the person's language. Every number comes from the cases."""
from collections import Counter

from backend.ai.case_search import topic_name

_T = {
    "en": dict(latest=lambda n: f"Latest {n} fleet maintenance case{'s' * (n != 1)}", found=lambda n: f"{n} matching case{'s' * (n != 1)}", recorded=lambda n: f"{n} recorded case{'s' * (n != 1)}",
               newest="Newest first", showing=lambda n, t: f"showing the newest {n} of {t}", asked=lambda n: f"you requested {n}", excl="excluding Unit", none="No matching cases", none_unit="has no recorded cases",
               other_unit=lambda n: f"This unit has {n} other recorded case{'s' * (n != 1)}.", other_fleet=lambda n, u: f"{n} case{'s' * (n != 1)} of this kind on other units. Ask without the unit number to see them.",
               open="open", done="done", mine="assigned to you", fix="Fix", by="Closed by", to="Assigned", notes="Notes", units="Most affected", latest_one="Newest", count_open="open", count_done="done",
               truck="trucks", trailer="trailers", reefer="reefers", unclear=lambda w: f"I don't know what “{w}” means here, and no case uses that word. Try naming the part or the problem, for example “air line” or “flat tire”.",
               handover="Shift handover", no_mine="No open cases are assigned to you.", board=lambda n: f"The whole team has {n} open case{'s' * (n != 1)}. Ask for “open cases” to see them.", missing="Missing", m_shop="shop", m_cost="cost", m_notes="notes", more=lambda n: f"{n} more not shown.",
               today="today", yesterday="yesterday", week="last 7 days", month="this month", last_month="last month", days=lambda n: f"last {n} days", unit="Unit", no_unit="No unit"),
    "ro": dict(latest=lambda n: "Ultimul caz" if n == 1 else f"Ultimele {n} cazuri", found=lambda n: "1 caz găsit" if n == 1 else f"{n} cazuri găsite", recorded=lambda n: "1 caz înregistrat" if n == 1 else f"{n} cazuri înregistrate",
               newest="Cele mai noi primele", showing=lambda n, t: f"le arăt pe cele mai noi {n} din {t}", asked=lambda n: f"ai cerut {n}", excl="fără Unit", none="Nu am găsit cazuri", none_unit="nu are cazuri înregistrate",
               other_unit=lambda n: "Unitatea mai are 1 alt caz înregistrat." if n == 1 else f"Unitatea are alte {n} cazuri înregistrate.", other_fleet=lambda n, u: f"Pe alte unități există {n} {'caz' if n == 1 else 'cazuri'} de acest fel. Întreabă fără numărul unității ca să le vezi.",
               open="deschise", done="închise", mine="ale tale", fix="Reparație", by="Închis de", to="Responsabil", notes="Note", units="Cele mai afectate", latest_one="Cele mai noi", count_open="deschise", count_done="închise",
               truck="camioane", trailer="remorci", reefer="reefere", unclear=lambda w: f"Nu știu ce înseamnă „{w}” aici și niciun caz nu folosește cuvântul. Scrie piesa sau problema, de exemplu „furtun de aer” sau „anvelopă”.",
               handover="Predare de tură", no_mine="Nu ai cazuri deschise.", board=lambda n: f"Echipa are în total {n} {'caz deschis' if n == 1 else 'cazuri deschise'}. Scrie „cazuri deschise” ca să le vezi.", missing="Lipsește", m_shop="service-ul", m_cost="costul", m_notes="notele", more=lambda n: f"Încă {n} neafișate.",
               today="azi", yesterday="ieri", week="ultimele 7 zile", month="luna aceasta", last_month="luna trecută", days=lambda n: f"ultimele {n} zile", unit="Unit", no_unit="Fără unitate"),
    "ru": dict(latest=lambda n: "Последний кейс" if n == 1 else f"Последние кейсы: {n}", found=lambda n: f"Найдено кейсов: {n}", recorded=lambda n: f"Кейсов в базе: {n}",
               newest="Сначала новые", showing=lambda n, t: f"показаны новые: {n} из {t}", asked=lambda n: f"вы просили {n}", excl="без Unit", none="Кейсы не найдены", none_unit="нет записанных кейсов",
               other_unit=lambda n: f"Других кейсов у этого юнита: {n}.", other_fleet=lambda n, u: f"Таких кейсов на других юнитах: {n}. Спросите без номера юнита, чтобы их увидеть.",
               open="открытые", done="закрытые", mine="ваши", fix="Ремонт", by="Закрыл", to="Назначен", notes="Заметки", units="Чаще всего", latest_one="Новые", count_open="открыто", count_done="закрыто",
               truck="грузовики", trailer="прицепы", reefer="рефрижераторы", unclear=lambda w: f"Не понимаю, что здесь значит «{w}», и ни в одном кейсе нет этого слова. Назовите деталь или проблему, например «воздушный шланг» или «шина».",
               handover="Сдача смены", no_mine="У вас нет открытых кейсов.", board=lambda n: f"Всего открытых кейсов у команды: {n}. Напишите «открытые кейсы», чтобы их увидеть.", missing="Не указано", m_shop="сервис", m_cost="стоимость", m_notes="заметки", more=lambda n: f"Не показано ещё: {n}.",
               today="сегодня", yesterday="вчера", week="последние 7 дней", month="этот месяц", last_month="прошлый месяц", days=lambda n: f"последние дни: {n}", unit="Unit", no_unit="Без юнита"),
    "es": dict(latest=lambda n: "Último caso" if n == 1 else f"Últimos {n} casos", found=lambda n: "1 caso encontrado" if n == 1 else f"{n} casos encontrados", recorded=lambda n: "1 caso registrado" if n == 1 else f"{n} casos registrados",
               newest="Los más nuevos primero", showing=lambda n, t: f"muestro los {n} más nuevos de {t}", asked=lambda n: f"pediste {n}", excl="sin Unit", none="No encontré casos", none_unit="no tiene casos registrados",
               other_unit=lambda n: "Esta unidad tiene 1 caso más." if n == 1 else f"Esta unidad tiene otros {n} casos.", other_fleet=lambda n, u: f"Hay {n} {'caso' if n == 1 else 'casos'} de este tipo en otras unidades. Pregunta sin el número de unidad para verlos.",
               open="abiertos", done="cerrados", mine="tuyos", fix="Reparación", by="Cerrado por", to="Asignado a", notes="Notas", units="Más afectadas", latest_one="Más nuevos", count_open="abiertos", count_done="cerrados",
               truck="camiones", trailer="remolques", reefer="reefers", unclear=lambda w: f"No sé qué significa «{w}» aquí y ningún caso usa esa palabra. Nombra la pieza o el problema, por ejemplo «manguera de aire» o «llanta».",
               handover="Cambio de turno", no_mine="No tienes casos abiertos.", board=lambda n: f"El equipo tiene {n} {'caso abierto' if n == 1 else 'casos abiertos'}. Escribe «casos abiertos» para verlos.", missing="Falta", m_shop="taller", m_cost="costo", m_notes="notas", more=lambda n: f"{n} más sin mostrar.",
               today="hoy", yesterday="ayer", week="últimos 7 días", month="este mes", last_month="mes pasado", days=lambda n: f"últimos {n} días", unit="Unit", no_unit="Sin unidad"),
}
_STATUS = {"en": {"open": "Open", "assigned": "Assigned", "reported": "Reported", "missed": "Missed", "done": "Done"},
           "ro": {"open": "Deschis", "assigned": "Preluat", "reported": "Raportat", "missed": "Ratat", "done": "Închis"},
           "ru": {"open": "Открыт", "assigned": "В работе", "reported": "Сообщён", "missed": "Пропущен", "done": "Закрыт"},
           "es": {"open": "Abierto", "assigned": "Asignado", "reported": "Reportado", "missed": "Perdido", "done": "Cerrado"}}


def _short(text, limit):
    text = " ".join(str(text or "").split())
    return text if len(text) <= limit else text[:limit - 1].rstrip() + "…"


def _who(record):
    driver, group = record.get("driver") or "", record.get("group") or ""
    # "GR Sergei Steblev" only repeats the driver, often spelled a little differently.
    names = {w for w in driver.casefold().split() if len(w) > 3}
    same = bool(names & set(group.casefold().replace("-", " ").replace("/", " ").split())) or group.casefold() == driver.casefold()
    return " · ".join(x for x in (driver, "" if same else group) if x and x != "—")


def _is_done(record):
    """Closed, or taken off the board."""
    return str(record.get("status") or "").lower() == "done" or bool(record.get("board_hidden"))


def _line(number, record, lang, with_unit, missing=False):
    t = _T[lang]
    status = "done" if _is_done(record) else str(record.get("status") or "open").lower()
    unit = (f"**{t['unit']} {record['unit']}** " if record.get("unit") else f"{t['no_unit']}: ") if with_unit else ""
    first = f"{number}. {unit}{_short(record.get('issue') or record.get('description'), 160)}"
    facts = [_STATUS[lang].get(status, status.capitalize()), record.get("opened") or "", _who(record)]
    person = record.get("solved_by") or record.get("agent") if status == "done" else record.get("agent") or record.get("solved_by")
    if person:
        facts.append(f"{t['by'] if status == 'done' else t['to']}: {person}")
    lines = [first, "   - " + " · ".join(f for f in facts if f)]
    if record.get("resolution"):
        lines.append(f"   - {t['fix']}: {_short(record['resolution'], 200)}")
    elif record.get("notes"):
        lines.append(f"   - {t['notes']}: {_short(record['notes'], 160)}")
    gaps = [t["m_" + key] for key, field in (("shop", "shop"), ("cost", "amount"), ("notes", "notes")) if not record.get(field)] if missing else []
    if gaps:
        lines.append(f"   - {t['missing']}: {', '.join(gaps)}")
    return "\n".join(lines)


def _filters(plan, lang):
    t = _T[lang]
    out = [topic_name(key, lang) for key in plan["topics"]] + plan["words"]
    if plan["vehicle"]:
        out.append(t[plan["vehicle"]])
    if plan["status"]:
        out.append(t[plan["status"]])
    if plan["period"]:
        kind, _, days = plan["period"].partition(":")
        out.append(t["days"](int(days)) if days else t[kind])
    if plan["mine"]:
        out.append(t["mine"])
    return out


def answer(plan, records, lang="en", unit_total=0, fleet_total=0, open_total=0):
    """Markdown for a list or a count. records: matching case records, newest first."""
    lang = lang if lang in _T else "en"
    t = _T[lang]
    total, filters = len(records), _filters(plan, lang)
    units = [u.upper() for u in plan["units"]]
    unit_name = ", ".join(f"{t['unit']} {u}" for u in units)
    subject = " · ".join(filters)
    if plan["unknown"] and not (plan["topics"] or plan["words"] or units):
        return t["unclear"](" ".join(plan["unknown"][:3]))
    if plan.get("handover"):
        if not records:
            return t["no_mine"] + (" " + t["board"](open_total) if open_total else "")
        ranked = sorted(records, key=lambda r: {"high": 0, "medium": 1}.get(r.get("priority"), 2))
        body = "\n".join(_line(i, r, lang, True, True) for i, r in enumerate(ranked[:20], 1))
        return f"**{t['handover']}: {t['found'](total)}** ({t['mine']}, {t['open']})\n\n{body}" + (f"\n\n{t['more'](total - 20)}" if total > 20 else "")
    if not records:
        if units and not filters:
            return f"**{unit_name}** {t['none_unit']}."
        text = f"**{t['none']}**: " + " · ".join(x for x in (unit_name, subject) if x) + "."
        if units and unit_total:
            text += "\n\n- " + t["other_unit"](unit_total)
        if units and fleet_total:
            text += "\n- " + t["other_fleet"](fleet_total, unit_name)
        return text
    if plan["kind"] == "count":
        done = sum(map(_is_done, records))
        text = f"**{t['found'](total)}**" + (f" · {' · '.join(x for x in (unit_name, subject) if x)}" if unit_name or subject else "")
        if not plan["status"]:
            text += f"\n\n- {total - done} {t['count_open']}, {done} {t['count_done']}"
        most = [(u, n) for u, n in Counter(r["unit"] for r in records if r.get("unit")).most_common(3) if n > 1]
        if most and len(units) != 1:
            text += f"\n- {t['units']}: " + ", ".join(f"{t['unit']} {u} ({n})" for u, n in most)
        return text + f"\n\n{t['latest_one']}:\n" + "\n".join(_line(i, r, lang, len(units) != 1) for i, r in enumerate(records[:3], 1))
    shown = records[:min(plan["count"] or (10 if units else 5), 20)]
    notes = []
    if plan["exclude"]:
        notes.append(f"{t['excl']} " + ", ".join(u.upper() for u in plan["exclude"]))
    if plan["count"] > total:
        notes.append(t["asked"](plan["count"]))
    if units:
        title = f"**{unit_name}: {t['recorded'](total)}**"
    elif filters:
        title = f"**{t['found'](total)}**"
    else:
        title = f"**{t['latest'](len(shown))}**"
    if subject:
        title += f" · {subject}"
    if len(shown) < total and (units or filters) and not plan["newest"]:
        notes.append(t["showing"](len(shown), total))
    elif not plan["newest"] and len(shown) > 1:
        notes.append(t["newest"].lower() if notes else t["newest"])
    return title + (f" ({', '.join(notes)})" if notes else "") + "\n\n" + "\n".join(_line(i, r, lang, len(units) != 1) for i, r in enumerate(shown, 1))
