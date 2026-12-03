"""Bounded response slices preserving existing case section ordering."""

def section_page(records, offset=0, limit=50):
    try:
        offset = int(offset)
        limit = int(limit)
    except (ValueError, TypeError):
        raise ValueError("Invalid section pagination.") from None
    if offset < 0 or limit < 1 or limit > 100:
        raise ValueError("Invalid section pagination.")
    total = len(records)
    items = records[offset:offset + limit]
    next_offset = offset + len(items)
    return {"items": items, "total": total, "offset": offset, "limit": limit,
            "has_more": next_offset < total,
            "next_offset": next_offset if next_offset < total else None}
