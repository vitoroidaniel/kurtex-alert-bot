"""Compare edits with the stored values while the transaction holds the case lock."""

# Raw comparison values are deliberately separate from display defaults,
# inferred categories and legacy driver aliases returned by serializers.
_AUTOSAVE_FIELDS = ("unit_equipment", "unit_number", "vehicle_type", "report_driver", "group_name",
                    "issue_text", "issue_category", "issue_category_source", "location",
                    "shop_info", "amount", "expenses", "load_type", "pickup", "delivery",
                    "setpoint", "current_temp", "temp_recorder")

def workspace_edit_base(case):
    from backend.ai.fleet_expenses import normalize_expenses
    return {key: normalize_expenses(case.get(key), strict=False) if key == "expenses"
            else str(case.get(key) if case.get(key) is not None else "").strip()
            for key in _AUTOSAVE_FIELDS}

def autosave_base_matches(case, fields, base_fields):
    if not isinstance(base_fields, dict) or not fields or not set(fields).issubset(base_fields):
        return False
    actual = workspace_edit_base(case)
    def matches(key):
        if key not in actual:
            return False
        if key == "expenses":
            # Historical rows may lack stable IDs; compare their substantive values.
            from backend.ai.fleet_expenses import normalize_expenses
            def signature(rows):
                return [(row["type"], row["shop"], row["amount"])
                        for row in normalize_expenses(rows, strict=False)]
            return signature(actual[key]) == signature(base_fields[key])
        return actual[key] == base_fields[key]
    return all(matches(key) for key in fields)
