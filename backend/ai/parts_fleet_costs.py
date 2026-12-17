"""Read-only expense evidence; never infer a unit price from the full case bill."""
from decimal import Decimal
from backend.ai.parts_ai_lookup import _photo_code_match,normalize_part_number
from backend.ai.fleet_expenses import amount_cents,normalize_expense_type

def matched_expense_lines(cases,part_number):
    if len(normalize_part_number(part_number))<4:
        return []
    rows=[]
    for case in cases:
        for expense in (case.get("expenses") or [])[:50]:
            if not isinstance(expense,dict) or normalize_expense_type(expense.get("type"))!="Parts":
                continue
            desc=str(expense.get("shop") or expense.get("shop_info") or "")
            explicit=str(expense.get("part_number") or "")
            if explicit:
                if normalize_part_number(explicit)!=normalize_part_number(part_number):
                    continue
            elif not _photo_code_match(part_number,desc):
                continue
            cents=amount_cents(expense.get("amount"))
            if cents is None or cents<=0:
                continue
            rows.append({"case_id":str(case.get("full_id") or case.get("id") or ""),
                         "unit_number":str(case.get("unit_number") or ""),
                         "date":str(case.get("opened") or case.get("opened_at") or ""),
                         "description":desc[:500],"amount_cents":cents,
                         "amount":"$"+f"{Decimal(cents)/100:,.2f}","attribution":"explicit_part_number" if explicit else "part_number_in_expense_description",
                         "price_scope":"expense_line_total"})
    return rows[:40]
