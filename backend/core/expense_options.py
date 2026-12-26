EXPENSE_TYPES_KEY = "workspace_expense_types_v1"
DEFAULT_EXPENSE_TYPE = "Shop repair"
DEFAULT_EXPENSE_TYPES = (
    "Shop repair",
    "Road service",
    "Towing",
    "Parts",
    "Tires",
    "Diagnostics",
    "Other",
)
def _sanitize_expense_types(raw) -> list[str]:
    if not isinstance(raw, list):
        return list(DEFAULT_EXPENSE_TYPES)
    out = [DEFAULT_EXPENSE_TYPE]
    seen = {DEFAULT_EXPENSE_TYPE.casefold()}
    for item in raw:
        name = " ".join(str(item or "").split()).strip()[:64]
        key = name.casefold()
        if not name or key in seen:
            continue
        seen.add(key)
        out.append(name)
        if len(out) >= 40:
            break
    return out


MANAGERS = ("developer", "super_admin", "admin", "manager")


def _label(value):
    return " ".join(str(value or "").split()).strip()


def change_options(current, method, data):
    """The option list after one change. ValueError explains what is wrong with it."""
    labels = [label.casefold() for label in current]
    if method == "PUT":
        if data.get("reset") is True:
            return list(DEFAULT_EXPENSE_TYPES)
        if isinstance(data.get("expense_types"), list):
            return _sanitize_expense_types(data["expense_types"])
        raise ValueError("Provide an expense_types list or reset=true.")
    if method == "POST":
        name = _label(data.get("name"))[:64]
        if not name:
            raise ValueError("Enter an option name.")
        if name.casefold() in labels:
            raise ValueError("That option already exists.")
        if len(current) >= 40:
            raise ValueError("Up to 40 options are allowed.")
        place = len(current) - 1 if labels[-1:] == ["other"] else len(current)
        return _sanitize_expense_types([*current[:place], name, *current[place:]])
    default = DEFAULT_EXPENSE_TYPE.casefold()
    if method == "PATCH":
        old, new = _label(data.get("old_name")), _label(data.get("new_name") or data.get("name"))[:64]
        if not old or not new:
            raise ValueError("Enter a valid option name.")
        if old.casefold() == default:
            raise ValueError("Shop repair is the default option and cannot be renamed.")
        if old.casefold() not in labels:
            raise ValueError("Option not found.")
        if new.casefold() != old.casefold() and new.casefold() in labels:
            raise ValueError("That option already exists.")
        return _sanitize_expense_types([new if label == old.casefold() else item for label, item in zip(labels, current)])
    if method == "DELETE":
        target = _label(data.get("name"))
        if not target:
            raise ValueError("Choose an option to delete.")
        if target.casefold() == default:
            raise ValueError("Shop repair is the default option and cannot be deleted.")
        if target.casefold() not in labels:
            raise ValueError("Option not found.")
        return _sanitize_expense_types([item for label, item in zip(labels, current) if label != target.casefold()])
    raise ValueError("Choose an action for the options.")
