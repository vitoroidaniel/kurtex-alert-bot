"""Read the legacy Telegram draft snapshot as data during cutover."""
import hashlib
import io
import json
import pickle
import re
from hmac import compare_digest
from pathlib import Path


class DataOnlyUnpickler(pickle.Unpickler):
    def find_class(self, module, name):
        raise pickle.UnpicklingError("Legacy Telegram sessions may only contain plain data")

    def persistent_load(self, pid):
        raise pickle.UnpicklingError("Legacy Telegram sessions may not contain runtime references")


def session_json(value):
    """Reject values JSON would coerce, so migration cannot silently change a draft."""
    def validate(item):
        if item is None or type(item) in (str, bool, int, float):
            return
        if type(item) is list:
            for element in item:
                validate(element)
            return
        if type(item) is dict and all(type(key) is str for key in item):
            for element in item.values():
                validate(element)
            return
        raise ValueError("Unsupported value in Telegram session data")

    try:
        validate(value)
        return json.dumps(value, allow_nan=False, ensure_ascii=False)
    except (RecursionError, UnicodeError, ValueError) as exc:
        raise ValueError("Telegram session data must be finite JSON") from exc


def telegram_id(value):
    if type(value) is not int or not -(2 ** 63) <= value < 2 ** 63:
        raise ValueError("Invalid Telegram identifier")
    return value


def conversation_name(name):
    if not isinstance(name, str) or not 1 <= len(name) <= 128 or "\x00" in name:
        raise ValueError("Invalid Telegram conversation name")
    return name


def conversation_key(key):
    if not isinstance(key, (tuple, list)) or not 1 <= len(key) <= 3:
        raise ValueError("Invalid Telegram conversation key")
    return [telegram_id(part) for part in key]


def conversation_state(state):
    if state is not None and type(state) not in (str, int):
        raise ValueError("Invalid Telegram conversation state")
    return state


def read_snapshot(path, expected_sha256):
    if not isinstance(expected_sha256, str) or not re.fullmatch("[a-f0-9]{64}", expected_sha256):
        raise ValueError("The verified legacy draft checksum is required")
    with Path(path).open("rb") as source:
        raw = source.read(16 * 1024 * 1024 + 1)
    if len(raw) > 16 * 1024 * 1024:
        raise ValueError("Legacy Telegram session snapshot exceeds 16 MiB")
    if not compare_digest(hashlib.sha256(raw).hexdigest(), expected_sha256):
        raise ValueError("Legacy Telegram session checksum mismatch")
    with io.BytesIO(raw) as source:
        snapshot = DataOnlyUnpickler(source).load()
        if source.read(1):
            raise ValueError("Unexpected data after the legacy Telegram session snapshot")

    if not isinstance(snapshot, dict) or not {"user_data", "conversations"} <= set(snapshot):
        raise ValueError("Invalid legacy Telegram session snapshot")
    if set(snapshot) - {"user_data", "conversations", "chat_data", "bot_data", "callback_data"}:
        raise ValueError("Unknown data in the legacy Telegram session snapshot")
    if any(snapshot.get(key) for key in ("chat_data", "bot_data", "callback_data")):
        raise ValueError("Legacy Telegram session contains an unmapped persistence domain")
    users = snapshot["user_data"]
    conversations = snapshot["conversations"]
    if not isinstance(users, dict) or not isinstance(conversations, dict):
        raise ValueError("Invalid Telegram session collections")
    for uid, draft in users.items():
        telegram_id(uid)
        if not isinstance(draft, dict):
            raise ValueError("Invalid Telegram user data")
        session_json(draft)
    for name, items in conversations.items():
        conversation_name(name)
        if not isinstance(items, dict):
            raise ValueError("Invalid Telegram conversation collection")
        for key, state in items.items():
            conversation_key(key)
            conversation_state(state)
    return users, conversations
