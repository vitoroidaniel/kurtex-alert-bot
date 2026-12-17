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


def change_options(current, method, data):
    if method=="PUT":
        if data.get("reset") is True:
            return list(DEFAULT_EXPENSE_TYPES)
        if isinstance(data.get("expense_types"),list):
            return _sanitize_expense_types(data["expense_types"])
        raise ValueError("Provide expense_types or reset=true.")
    name=" ".join(str(data.get("new_name") or data.get("name") or "").split())[:64]
    labels=[label.casefold() for label in current]
    if method=="POST":
        if not name or name.casefold() in labels or len(current)>=40:
            raise ValueError("Choose a unique expense type. Up to 40 options are allowed.")
        current.insert(-1 if labels[-1]=="other" else len(current),name)
        return current
    old=str(data.get("old_name") or "").strip() if method=="PATCH" else name
    if old.casefold() not in labels[1:]:
        raise ValueError("Choose an existing non-default expense type.")
    index=labels.index(old.casefold())
    if method=="DELETE":
        current.pop(index)
    elif method=="PATCH" and name and name.casefold() not in labels[:index]+labels[index+1:]:
        current[index]=name
    else:
        raise ValueError("Choose a unique expense type.")
    return current
