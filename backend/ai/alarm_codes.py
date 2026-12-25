"""Reefer alarm codes from Thermo King's published list (TK 40933 and the SR-2/SR-3 driver guide), so the assistant never guesses one."""
import re

THERMO_KING = {
    0: "No alarms exist", 6: "Check coolant temperature sensor", 7: "Check engine RPM sensor", 9: "High evaporator temperature", 10: "High discharge pressure",
    11: "Unit controlling on alternate sensor", 12: "Sensor or digital input shutdown", 13: "Check sensor calibration", 15: "Check glow plugs or intake air heater",
    17: "Engine failed to crank", 18: "High engine coolant temperature", 19: "Low engine oil pressure", 20: "Engine failed to start", 21: "Cooling cycle check",
    22: "Heating cycle check", 23: "Cooling cycle fault", 24: "Heating cycle fault", 25: "Alternator check", 28: "Pretrip abort", 29: "Defrost damper circuit",
    30: "Defrost damper stuck", 31: "Oil pressure switch", 32: "Refrigeration capacity low", 33: "Check engine RPM", 35: "Check run relay circuit",
    36: "Electric motor failed to run", 37: "Check engine coolant level", 38: "Electric phase reversed", 39: "Check water valve circuit", 40: "Check high speed circuit",
    41: "Check engine coolant temperature", 42: "Unit forced to low speed", 44: "Check fuel system", 45: "Check hot gas or hot gas bypass circuit", 46: "Check air flow",
    48: "Check belts or clutch", 52: "Check heat circuit", 54: "Test mode timeout", 61: "Low battery voltage", 62: "Ammeter out of calibration",
    63: "Engine stopped", 64: "Pretrip reminder", 65: "Abnormal temperature differential", 66: "Low engine oil level", 82: "High compressor temperature shutdown",
    83: "Low engine coolant temperature", 84: "Restart null", 86: "Check discharge pressure sensor", 96: "Low fuel level", 98: "Check fuel level sensor",
}
_ASKED = re.compile(r"(?:alarm\w*|alert\w*|cod(?:e|es|ul|uri)?|код\w*|ошибк\w*|c[oó]digo\w*|тревог\w*)\D{0,12}(\d{1,3})\b", re.I)
_REEFER = re.compile(r"reefer|thermo|\btk\b|carrier|alarm|frigider|frigorific|рефрижератор|рефк|тревог", re.I)


def facts(message):
    """What the published list says about the reefer alarm in this message; '' when there is none."""
    text = str(message or "")
    if not _REEFER.search(text) or re.search(r"\bspn\b|\bfmi\b", text, re.I):
        return ""
    codes = list(dict.fromkeys(int(n) for n in _ASKED.findall(text)))[:4]
    if not codes:
        return ""
    lines = [f"- Alarm {n}: " + (f"on a Thermo King unit this is \"{THERMO_KING[n]}\"." if n in THERMO_KING else "not in the Thermo King list here.") for n in codes]
    lines.append("- Carrier units use other codes: when the brand is unknown, say this is the Thermo King meaning and ask for the brand. Thermo King's advice for most of these: if the unit shut down, repair it "
                 "immediately, otherwise report it at the end of the day. Give no other meaning for the number.")
    return "\n".join(lines)
