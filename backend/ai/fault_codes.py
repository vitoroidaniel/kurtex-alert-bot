"""Truck fault codes: SPN and FMI meanings from the public SAE J1939 list, so the assistant neither guesses nor mixes up a code."""
import re

SPN = {
    27: "EGR valve position", 84: "Wheel-based vehicle speed", 91: "Accelerator pedal position", 94: "Fuel delivery pressure", 97: "Water in fuel",
    100: "Engine oil pressure", 101: "Crankcase pressure", 102: "Intake manifold (boost) pressure", 103: "Turbocharger speed", 105: "Intake manifold temperature",
    110: "Engine coolant temperature", 111: "Engine coolant level", 157: "Fuel rail pressure", 168: "Battery voltage", 190: "Engine speed",
    411: "EGR differential pressure", 412: "EGR temperature", 639: "J1939 data link", 651: "Injector, cylinder 1", 652: "Injector, cylinder 2",
    653: "Injector, cylinder 3", 654: "Injector, cylinder 4", 655: "Injector, cylinder 5", 656: "Injector, cylinder 6", 1569: "Engine protection derate (a result: another code is the cause)",
    1761: "DEF tank level", 2791: "EGR valve control", 3031: "DEF tank temperature", 3216: "NOx sensor before the SCR", 3226: "NOx sensor after the SCR",
    3242: "DPF inlet temperature", 3246: "DPF outlet temperature", 3251: "Diesel particulate filter (DPF) differential pressure", 3361: "DEF dosing unit",
    3364: "DEF quality", 3719: "DPF soot load", 3720: "DPF ash load", 4364: "SCR conversion efficiency", 4765: "DOC inlet temperature", 5246: "DEF/SCR inducement (derate because of an emissions fault)",
}
FMI = {
    0: "above normal, most severe level", 1: "below normal, most severe level", 2: "erratic or incorrect signal", 3: "voltage high or shorted high", 4: "voltage low or shorted low",
    5: "current low or open circuit", 6: "current high or grounded circuit", 7: "mechanical system not responding", 8: "abnormal frequency or pulse", 9: "abnormal update rate",
    10: "abnormal rate of change", 11: "cause not known", 12: "bad device or component", 13: "out of calibration", 14: "special instructions", 15: "above normal, least severe level",
    16: "above normal, moderately severe", 17: "below normal, least severe level", 18: "below normal, moderately severe", 19: "network data in error", 20: "data drifted high",
    21: "data drifted low", 31: "condition exists",
}
CHECKS = {
    3251: "The exhaust filter is restricted, or its pressure sensor reads wrong. Check for active soot or regen codes and whether a parked regen completes, then the differential pressure sensor, its connector and its two tubes "
          "(water, cracks, blockage) before anyone replaces the DPF: Cummins warns that moisture in this sensor sets the code falsely. It has nothing to do with the air dryer or brakes.",
}
_CODE = re.compile(r"\bspn\W{0,3}(\d{1,6})(?:\D{0,12}?\bfmi\W{0,3}(\d{1,2}))?\b", re.I)


def mentioned(message):
    return list(dict.fromkeys((int(s), int(f) if f else None) for s, f in _CODE.findall(str(message or ""))))[:4]


def facts(message):
    """What the public list says about the codes in this message; '' when there is none."""
    lines = []
    for spn, fmi in mentioned(message):
        name = SPN.get(spn)
        line = f"- SPN {spn}: {name}." if name else f"- SPN {spn}: not in this list, so its meaning is not confirmed."
        if fmi in FMI:
            line += f" FMI {fmi}: {FMI[fmi]}."
        lines.append(line + (" " + CHECKS[spn] if spn in CHECKS else ""))
    return "\n".join(lines)
