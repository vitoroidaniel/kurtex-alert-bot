"""Small, JSON-compatible policy for persisted Telegram alert deliveries."""

from __future__ import annotations

import re
import uuid
from datetime import datetime, timedelta

COOLDOWN_SECONDS = 5 * 60
NUDGE_COOLDOWN_SECONDS = 2 * 60
RETRY_MAX_SECONDS = 5 * 60
PARTIAL_ESCALATION_MAX_ATTEMPTS = 3


def source_alert_id(chat_id: int, message_id: int) -> str:
    """Stable idempotency key for Telegram's chat-local message ID."""
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"kurtex:telegram:{chat_id}:{message_id}"))


def issue_key(chat_id, thread_id, text, reply_id=None, photo_id=None):
    """Coalesce only the same identifiable issue in the same group/topic.

    A stand-alone hashtag does not identify an issue; suppressing it could lose
    a new request, so it is never coalesced without a reply or photo.
    """
    normalized = " ".join(text.casefold().split())
    details = re.sub(r"#(?:maintenance|repairs|repair)\b", "", normalized).strip()
    if not (details or reply_id or photo_id):
        return None
    return [chat_id, thread_id or 0, normalized, reply_id or 0, photo_id or ""]


def same_recent_issue(record, key, now, parse_timestamp):
    if key is None or record.get("issue_key") != key or record.get("taken_by") is not None:
        return False
    created = parse_timestamp(record.get("created_at"))
    return created is not None and 0 <= (now - created).total_seconds() < COOLDOWN_SECONDS


def new_delivery(now, **fields):
    return {
        "pending": None,
        "delivered": [],
        "attempts": 0,
        "next_at": now.isoformat(),
        **fields,
    }


def delivery_due(batch, now, parse_timestamp):
    if not batch:
        return False
    next_at = parse_timestamp(batch.get("next_at"))
    return next_at is None or next_at <= now


def retry_delay(attempts: int) -> int:
    return min(RETRY_MAX_SECONDS, 30 * (2 ** min(max(attempts - 1, 0), 4)))


def finish_attempt(batch, successes, now):
    """Record successes once and retry only unresolved recipients."""
    delivered = set(batch.get("delivered") or [])
    delivered.update(successes)
    batch["delivered"] = sorted(delivered)
    if batch.get("pending") is not None:
        batch["pending"] = sorted(set(batch["pending"]) - delivered)
    batch["attempts"] = int(batch.get("attempts", 0)) + 1
    batch["next_at"] = (now + timedelta(seconds=retry_delay(batch["attempts"]))).isoformat()
    return batch.get("pending") == [] and bool(delivered)
