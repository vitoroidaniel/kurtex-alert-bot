"""Replay an in-progress report with the real bot on synthetic PostgreSQL tables."""
import asyncio
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import tempfile
import uuid
from unittest.mock import patch

from psycopg import sql
from telegram import Update
from telegram.ext import ExtBot, PersistenceInput, PicklePersistence
from telegram.request import BaseRequest

from backend.infrastructure import case_domain_migration, core_domain_migration
from backend.infrastructure.case_domain_rehearsal import fixture
from backend.infrastructure.case_runtime_schema import prepare
from backend.infrastructure.postgres import Postgres
from backend.infrastructure.validation_probe import settings


class OfflineTelegram(BaseRequest):
    def __init__(self):
        self.sent = []

    async def initialize(self):
        pass

    async def shutdown(self):
        pass

    async def do_request(self, url, method, request_data=None, **kwargs):
        action = url.rsplit("/", 1)[-1]
        user = {"id": 123456, "is_bot": True, "first_name": "Fixture", "username": "fixture_bot"}
        result = True
        if action == "getMe":
            result = user
        elif action == "sendMessage":
            data = request_data.parameters
            self.sent.append((data["chat_id"], data["text"]))
            result = {"message_id": 42, "date": int(datetime.now(timezone.utc).timestamp()),
                      "chat": {"id": int(data["chat_id"]), "type": "supergroup"}, "from": user,
                      "text": data["text"]}
        elif action not in {"answerCallbackQuery", "editMessageText"}:
            raise AssertionError("Unexpected Telegram fixture request: " + action)
        return 200, json.dumps({"ok": True, "result": result}).encode()


async def exercise(pg, import_id, root, *, case_id='synthetic-case-1', standalone=True):
    from bot_app.handlers.report_handler import CONFIRM
    from bot_app.postgres_persistence import PostgresPersistence
    from bot_app.postgres_runtime import build_postgres_application, postgres_services
    from bot_app.storage import due_messages, get_all_admins, get_on_shift_state, issue_code, track_message

    services = postgres_services(pg, import_id)
    assert services.roster.add_user(101, "Fixture Agent", "fixture_agent", "agent")
    handler = "kurtex_telegram_report_v1"
    draft = {"report_case_id": case_id, "report": {"vehicle_type": "truck", "unit_number": "QA-100",
                                                  "driver": "Fixture Driver", "issue": "Fixture repair"}}
    snapshot = root / "telegram_report_sessions.pickle"
    old = PicklePersistence(snapshot, store_data=PersistenceInput(
        user_data=True, chat_data=False, bot_data=False, callback_data=False,
    ))
    # Match production ApplicationBuilder: bind a real bot object before serializing.
    # An unbound PicklePersistence can emit persistent references for None.
    old.set_bot(ExtBot(token="123456:FIXTURE", request=OfflineTelegram(), get_updates_request=OfflineTelegram()))
    await old.update_user_data(101, draft)
    # The production report handler is per_user=True, per_chat=False.
    await old.update_conversation(handler, (101,), CONFIRM)
    digest = hashlib.sha256(snapshot.read_bytes()).hexdigest()
    evidence = services.sessions.import_snapshot(snapshot, digest)
    assert evidence["user_count"] == evidence["conversation_count"] == 1

    transport = OfflineTelegram()
    app = build_postgres_application(services, bot_request=transport, updates_request=OfflineTelegram())
    async with app:
        assert app.user_data[101] == draft
        assert await app.persistence.get_conversations(handler) == {(101,): CONFIRM}
        update = Update.de_json({
            "update_id": 1001,
            "callback_query": {
                "id": "confirm-fixture", "chat_instance": "fixture", "data": "rpt_confirm|yes",
                "from": {"id": 101, "first_name": "Fixture", "username": "fixture_agent", "is_bot": False},
                "message": {"message_id": 20, "date": int(datetime.now(timezone.utc).timestamp()),
                            "chat": {"id": 101, "type": "private"}, "text": "Confirm fixture"},
            },
        }, app.bot)
        await app.process_update(update)
        await app.update_persistence()

    assert len(transport.sent) == 1 and int(transport.sent[0][0]) == -100
    assert services.lifecycle.get_case(case_id)["issue_text"] == "Fixture repair"
    restored = PostgresPersistence(services.sessions)
    assert await restored.get_user_data() == {101: {}}
    assert await restored.get_conversations(handler) == {}
    assert services.sessions.import_snapshot(snapshot, digest) == evidence
    assert await restored.get_user_data() == {101: {}}, "Import retried after go-live restored a stale draft"

    code = issue_code(root / "unused-path", 101)
    assert services.tokens.consume_code(code, 101) == 101
    assert services.tokens.consume_code(code, 101) is None
    track_message(root / "unused-path", 101, 42)
    assert due_messages(root / "unused-path") == []
    if standalone:
        assert get_on_shift_state()["using_fallback"] is True
        assert [admin["id"] for admin in get_all_admins()] == [101]
    assert not (root / "unused-path").exists()


def run():
    url, _, private_only = settings()
    import_id = uuid.uuid4().hex
    cases, core, aux = ("kurtex_" + group + "_" + import_id for group in ("domain", "core", "aux"))
    with tempfile.TemporaryDirectory() as folder, Postgres(url, private_only=private_only) as pg:
        root = Path(folder)
        target, manifest = fixture(root)
        try:
            case_domain_migration.copy_and_verify(pg, case_domain_migration.source_rows(target, manifest), cases)
            core_domain_migration.copy_and_verify(pg, core_domain_migration.load(target, manifest), core)
            prepare(pg, cases, target)
            with pg.transaction() as conn:
                conn.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(aux)))
                conn.execute(sql.SQL("CREATE TABLE {} (digest text PRIMARY KEY, uid bigint, expires bigint)")
                             .format(sql.Identifier(aux, "web_account_codes_web_codes")))
                conn.execute(sql.SQL("CREATE TABLE {} (chat_id bigint, message_id bigint, expires bigint, PRIMARY KEY (chat_id, message_id))")
                             .format(sql.Identifier(aux, "web_account_codes_web_code_messages")))
            # All Telegram calls use in-process fixtures and a synthetic token.
            with patch.dict(os.environ, {"KURTEX_RUNTIME": "telegram-postgres", "BOT_TOKEN": "123456:FIXTURE",
                                         "REPORTS_GROUP_ID": "-100", "DATA_DIR": str(root / "unused-path")}):
                from bot_app.postgres_runtime import polling_lock, verify_activation
                try:
                    verify_activation(pg, import_id, "a" * 64, "b" * 64)
                except RuntimeError as exc:
                    assert "requires the final Kurtex database" in str(exc)
                else:
                    raise AssertionError("The production guard accepted the validation database")
                lock_id = str(int(import_id[:12], 16) + 1)
                with polling_lock(url, lock_id, private_only=private_only):
                    try:
                        with polling_lock(url, lock_id, private_only=private_only):
                            raise AssertionError("Duplicate poller was admitted")
                    except RuntimeError as exc:
                        assert "Another Telegram poller" in str(exc)
                    asyncio.run(exercise(pg, import_id, root))
                with polling_lock(url, lock_id, private_only=private_only):
                    pass
        finally:
            with pg.transaction() as conn:
                for schema in (aux, core, cases):
                    conn.execute(sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(sql.Identifier(schema)))
    return {"drafts_migrated": 1, "conversations_migrated": 1, "report_deliveries": 1,
            "report_saved_to_postgres": True, "one_use_login_code": True,
            "duplicate_poller_rejected": True, "rehearsal_cutover_rejected": True}


if __name__ == "__main__":
    print("[TELEGRAM POSTGRES REHEARSAL] " + json.dumps(run(), sort_keys=True), flush=True)
