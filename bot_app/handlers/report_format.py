"""Texts and keyboards of the maintenance report in Telegram."""
from __future__ import annotations

from telegram import InlineKeyboardButton, InlineKeyboardMarkup

from bot_app.telegram_utils import esc_html


SKIP_KB = InlineKeyboardMarkup([[InlineKeyboardButton("Skip", callback_data="rpt_skip")]])
LOAD_TYPE_KB = InlineKeyboardMarkup([
    [
        InlineKeyboardButton("JBS Load", callback_data="rpt_loadtype|jbs"),
        InlineKeyboardButton("Broker Load", callback_data="rpt_loadtype|broker"),
    ],
    [
        InlineKeyboardButton("Meijer Load", callback_data="rpt_loadtype|meijer"),
        InlineKeyboardButton("OpenDeck", callback_data="rpt_loadtype|opendeck"),
    ],
    [InlineKeyboardButton("Empty", callback_data="rpt_loadtype|empty")],
])
VTYPE_LABELS = {
    "truck":   "Truck",
    "trailer": "Trailer",
    "reefer":  "Reefer",
}
PRIORITY_META = {
    "low":    {"icon": "🟢", "level": "Low"},
    "medium": {"icon": "🟡", "level": "Medium"},
    "high":   {"icon": "🔴", "level": "High"},
}


def _needs_reefer_temps(report: dict) -> bool:
    """Empty reefer loads do not require temperature/recorder questions."""
    return (
        report.get("vehicle_type") == "reefer"
        and str(report.get("load", "")).strip().casefold() != "empty"
    )


def _save_load_choice(report: dict, label: str) -> None:
    """Keep the selected load and its dependent report fields consistent."""
    report["load"] = label
    if label.strip().casefold() == "empty":
        report["pickup"] = "—"
        report["delivery"] = "—"
        for key in ("setpoint", "current_temp", "temp_recorder"):
            report.pop(key, None)


def _priority_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[
        InlineKeyboardButton("🟢 Low",    callback_data="rpt_priority|low"),
        InlineKeyboardButton("🟡 Medium", callback_data="rpt_priority|medium"),
        InlineKeyboardButton("🔴 High",   callback_data="rpt_priority|high"),
    ]])


def _confirm_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("✅ Send Report", callback_data="rpt_confirm|yes"),
            InlineKeyboardButton("❌ Cancel",      callback_data="rpt_confirm|no"),
        ],
        [InlineKeyboardButton("✏️ Edit", callback_data="rpt_edit")],
    ])


def _esc(text) -> str:
    return esc_html(text, fallback="—")


def _build_report(d: dict) -> str:
    vtype = d.get("vehicle_type", "truck")
    priority_key = d.get("priority", "low")
    p = PRIORITY_META.get(priority_key, PRIORITY_META["low"])
    unit = d.get("unit_number", "")
    load = d.get("load", "")

    if vtype == "truck":
        unit_line = f"<b>Truck:</b> {_esc(unit)}" if unit else "<b>Truck:</b> —"
    else:
        unit_line = f"<b>Trailer:</b> {_esc(unit)}" if unit else "<b>Trailer:</b> —"

    lines = [
        f"{p['icon']} <b>Case Report — {esc_html(VTYPE_LABELS.get(vtype, vtype.title()))}</b>",
        f"Priority: <b>{esc_html(p['level'])}</b>",
        "",
        unit_line,
        f"<b>Driver:</b> {_esc(d.get('driver', '—'))}",
        "",
        f"<b>Issue:</b> {_esc(d.get('issue', '—'))}",
        "",
    ]

    if load and load != "—":
        lines.append(f"<b>{_esc(load)}</b>")
        if load.lower() != "empty":
            lines.append(f"Pick up Location/Time: {_esc(d.get('pickup', '—'))}")
            lines.append(f"Delivery Location/Time: {_esc(d.get('delivery', '—'))}")
        lines.append(f"Current Location: {_esc(d.get('location', '—'))}")
    else:
        lines.append(f"Current Location: {_esc(d.get('location', '—'))}")

    if _needs_reefer_temps(d):
        lines += [
            "",
            f"<b>Setpoint:</b> {_esc(d.get('setpoint', '—'))}",
            f"<b>Current temp:</b> {_esc(d.get('current_temp', '—'))}",
            f"<b>Temp recorder:</b> {_esc(d.get('temp_recorder', '—'))}",
        ]

    if d.get("comments"):
        lines += ["", f"<b>Comments:</b> {_esc(d.get('comments'))}"]

    lines += ["", f"<b>Reported by:</b> {_esc(d.get('handler', '—'))}"]
    return "\n".join(lines)


def _edit_fields_kb(vtype: str, report: dict | None = None) -> InlineKeyboardMarkup:
    fields = [
        ("Unit number",   "rpt_editfield|unit"),
        ("Driver name",   "rpt_editfield|driver"),
        ("Issue",         "rpt_editfield|issue"),
        ("Load type",     "rpt_editfield|load"),
        ("Pick up",       "rpt_editfield|pickup"),
        ("Delivery",      "rpt_editfield|delivery"),
        ("Location",      "rpt_editfield|location"),
        ("Comments",      "rpt_editfield|comments"),
        ("Priority",      "rpt_editfield|priority"),
    ]
    if vtype == "reefer" and _needs_reefer_temps(report or {"vehicle_type": vtype}):
        fields[7:7] = [
            ("Setpoint",      "rpt_editfield|setpoint"),
            ("Current temp",  "rpt_editfield|current_temp"),
            ("Temp recorder", "rpt_editfield|temp_recorder"),
        ]
    rows = [[InlineKeyboardButton(label, callback_data=cb)] for label, cb in fields]
    rows.append([InlineKeyboardButton("↩️ Back to preview", callback_data="rpt_edit_back")])
    return InlineKeyboardMarkup(rows)
