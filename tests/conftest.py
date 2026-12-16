from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from telegram import Update
from telegram.ext import Application
from telegram.request import BaseRequest, RequestData

from company_assistant.app import (
    _post_init,
    _post_shutdown,
    _post_stop,
    build_application,
    create_services,
)
from company_assistant.auth import AuthorizedActor
from company_assistant.config import Settings, load_settings
from company_assistant.db import Database
from company_assistant.handlers import AppServices

FAKE_TOKEN = "123456789:TEST_TOKEN_SECRET_VALUE_ABCDEF"
ALLOWED_CHAT_ID = -1001234567890
OTHER_CHAT_ID = -1009999999999
ADMIN_ID = 1001
BOSS_ID = 1001
ALICE_ID = 2002
BOB_ID = 3003
BOT_USER_ID = 9012112425
BOT_USERNAME = "CompanyAssistantTestBot"


class FakeClock:
    def __init__(self, initial: datetime | None = None) -> None:
        self._now = initial or datetime(2026, 12, 15, 10, 0, 0, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self._now

    def set(self, dt: datetime) -> None:
        self._now = dt.astimezone(UTC)

    def advance(self, **kwargs: float) -> datetime:
        self._now = self._now + timedelta(**kwargs)
        return self._now


@dataclass
class RecordedCall:
    method: str
    params: dict[str, Any]


class FakeTelegramRequest(BaseRequest):
    """Offline Telegram Bot API request adapter — zero real network calls."""

    def __init__(self) -> None:
        self._msg_seq = 100
        self.calls: list[RecordedCall] = []
        self.webhook_url: str = ""
        self.default_commands: list[dict[str, str]] = []
        self.member_statuses: dict[tuple[int, int], str] = {}
        self.member_lookup_forbidden: bool = False
        self.next_errors: dict[str, list[tuple[int, dict[str, Any]]]] = {}

    @property
    def read_timeout(self) -> float | None:
        return 5.0

    async def initialize(self) -> None:
        return None

    async def shutdown(self) -> None:
        return None

    def queue_error(self, method: str, status_code: int, description: str, **extra: Any) -> None:
        payload: dict[str, Any] = {
            "ok": False,
            "error_code": status_code,
            "description": description,
        }
        if extra:
            payload["parameters"] = extra
        self.next_errors.setdefault(method, []).append((status_code, payload))

    def calls_for(self, method: str) -> list[RecordedCall]:
        return [c for c in self.calls if c.method == method]

    def last_message(self) -> dict[str, Any]:
        sent = self.calls_for("sendMessage")
        assert sent, "Expected at least one sendMessage call"
        return sent[-1].params

    def last_edit(self) -> dict[str, Any]:
        edits = self.calls_for("editMessageText")
        assert edits, "Expected at least one editMessageText call"
        return edits[-1].params

    def last_callback_answer(self) -> dict[str, Any]:
        answers = self.calls_for("answerCallbackQuery")
        assert answers, "Expected at least one answerCallbackQuery call"
        return answers[-1].params

    async def do_request(
        self,
        url: str,
        method: str,
        request_data: RequestData | None = None,
        read_timeout=None,
        write_timeout=None,
        connect_timeout=None,
        pool_timeout=None,
    ) -> tuple[int, bytes]:
        api_method = url.rsplit("/", 1)[-1]
        params = dict(request_data.json_parameters) if request_data is not None else {}
        # Decode JSON-encoded values (objects, arrays, booleans, numbers) for easy test assertions.
        parsed_params: dict[str, Any] = {}
        for k, v in params.items():
            if isinstance(v, str):
                try:
                    parsed_params[k] = json.loads(v)
                except json.JSONDecodeError:
                    parsed_params[k] = v
            else:
                parsed_params[k] = v

        self.calls.append(RecordedCall(method=api_method, params=parsed_params))

        if api_method in self.next_errors and self.next_errors[api_method]:
            code, err_payload = self.next_errors[api_method].pop(0)
            return code, json.dumps(err_payload).encode("utf-8")

        if api_method == "getMe":
            return 200, json.dumps(
                {
                    "ok": True,
                    "result": {
                        "id": BOT_USER_ID,
                        "is_bot": True,
                        "first_name": "Company Assistant",
                        "username": BOT_USERNAME,
                        "can_join_groups": True,
                        "can_read_all_group_messages": False,
                        "supports_inline_queries": False,
                    },
                }
            ).encode("utf-8")

        if api_method == "getWebhookInfo":
            return 200, json.dumps(
                {
                    "ok": True,
                    "result": {
                        "url": self.webhook_url,
                        "has_custom_certificate": False,
                        "pending_update_count": 0,
                    },
                }
            ).encode("utf-8")

        if api_method == "getMyCommands":
            return 200, json.dumps({"ok": True, "result": self.default_commands}).encode("utf-8")

        if api_method in ("setMyCommands", "answerCallbackQuery"):
            return 200, json.dumps({"ok": True, "result": True}).encode("utf-8")

        if api_method == "getChatMember":
            if self.member_lookup_forbidden:
                return 403, json.dumps(
                    {
                        "ok": False,
                        "error_code": 403,
                        "description": "Forbidden: bot is not an admin",
                    }
                ).encode("utf-8")
            cid = int(parsed_params["chat_id"])
            uid = int(parsed_params["user_id"])
            status = self.member_statuses.get((cid, uid), "member")
            return 200, json.dumps(
                {
                    "ok": True,
                    "result": {
                        "status": status,
                        "user": {"id": uid, "is_bot": False, "first_name": f"User{uid}"},
                    },
                }
            ).encode("utf-8")

        if api_method in ("sendMessage", "editMessageText"):
            self._msg_seq += 1
            chat_id = int(parsed_params.get("chat_id", ALLOWED_CHAT_ID))
            msg_id = int(parsed_params.get("message_id", self._msg_seq))
            result: dict[str, Any] = {
                "message_id": msg_id,
                "date": 1797328800,
                "chat": {"id": chat_id, "type": "supergroup", "title": "Company Group"},
                "from": {
                    "id": BOT_USER_ID,
                    "is_bot": True,
                    "first_name": "Company Assistant",
                    "username": BOT_USERNAME,
                },
                "text": str(parsed_params.get("text", "")),
            }
            if parsed_params.get("message_thread_id") is not None:
                result["message_thread_id"] = int(parsed_params["message_thread_id"])
            return 200, json.dumps({"ok": True, "result": result}).encode("utf-8")

        return 200, json.dumps({"ok": True, "result": True}).encode("utf-8")


@dataclass
class BotHarness:
    app: Application
    request: FakeTelegramRequest
    services: AppServices
    clock: FakeClock
    _update_seq: int = field(default=1)
    _msg_seq: int = field(default=1000)

    def next_update_id(self) -> int:
        val = self._update_seq
        self._update_seq += 1
        return val

    def next_msg_id(self) -> int:
        val = self._msg_seq
        self._msg_seq += 1
        return val

    async def send_command(
        self,
        text: str,
        *,
        user_id: int = BOSS_ID,
        first_name: str = "Boss",
        username: str | None = "boss",
        is_bot: bool = False,
        chat_id: int = ALLOWED_CHAT_ID,
        chat_type: str = "supergroup",
        reply_to: dict[str, Any] | None = None,
        entities: list[dict[str, Any]] | None = None,
        thread_id: int | None = None,
        sender_chat_id: int | None = None,
        update_id: int | None = None,
        auto_command_entity: bool = True,
    ) -> Update:
        uid = update_id if update_id is not None else self.next_update_id()
        mid = self.next_msg_id()
        built_entities = list(entities or [])
        if (
            auto_command_entity
            and text.startswith("/")
            and not any(e.get("type") == "bot_command" for e in built_entities)
        ):
            cmd_len = len(text.split(maxsplit=1)[0])
            built_entities.insert(0, {"type": "bot_command", "offset": 0, "length": cmd_len})

        user_obj: dict[str, Any] = {"id": user_id, "is_bot": is_bot, "first_name": first_name}
        if username:
            user_obj["username"] = username

        msg: dict[str, Any] = {
            "message_id": mid,
            "date": int(self.clock().timestamp()),
            "chat": {"id": chat_id, "type": chat_type},
            "from": user_obj,
            "text": text,
        }
        if built_entities:
            msg["entities"] = built_entities
        if reply_to is not None:
            msg["reply_to_message"] = reply_to
        if thread_id is not None:
            msg["message_thread_id"] = thread_id
            msg["is_topic_message"] = True
        if sender_chat_id is not None:
            msg["sender_chat"] = {"id": sender_chat_id, "type": "supergroup"}

        update = Update.de_json({"update_id": uid, "message": msg}, self.app.bot)
        assert update is not None
        await self.app.process_update(update)
        return update

    async def press_button(
        self,
        data: str,
        *,
        user_id: int = BOSS_ID,
        first_name: str = "Boss",
        username: str | None = "boss",
        chat_id: int = ALLOWED_CHAT_ID,
        chat_type: str = "supergroup",
        message_id: int = 500,
        thread_id: int | None = None,
    ) -> Update:
        uid = self.next_update_id()
        user_obj: dict[str, Any] = {"id": user_id, "is_bot": False, "first_name": first_name}
        if username:
            user_obj["username"] = username
        cb_msg: dict[str, Any] = {
            "message_id": message_id,
            "date": int(self.clock().timestamp()),
            "chat": {"id": chat_id, "type": chat_type},
            "from": {
                "id": BOT_USER_ID,
                "is_bot": True,
                "first_name": "Bot",
                "username": BOT_USERNAME,
            },
            "text": "Bot card",
        }
        if thread_id is not None:
            cb_msg["message_thread_id"] = thread_id
        payload = {
            "update_id": uid,
            "callback_query": {
                "id": f"cb-{uid}",
                "from": user_obj,
                "chat_instance": "test-instance",
                "message": cb_msg,
                "data": data,
            },
        }
        update = Update.de_json(payload, self.app.bot)
        assert update is not None
        await self.app.process_update(update)
        return update


def make_settings(tmp_path: Path, **overrides: str) -> Settings:
    env = {
        "BOT_TOKEN": FAKE_TOKEN,
        "ALLOWED_CHAT_ID": str(ALLOWED_CHAT_ID),
        "ADMIN_USER_IDS": str(ADMIN_ID),
        "BOT_TIMEZONE": "Asia/Dhaka",
        "DATABASE_PATH": str(tmp_path / "test.sqlite3"),
        "PAGE_SIZE": "4",
        "REMINDER_POLL_SECONDS": "30",
        "ENABLE_DAILY_DIGEST": "false",
        "DAILY_DIGEST_TIME": "09:00",
        "LOG_LEVEL": "WARNING",
    }
    env.update(overrides)
    return load_settings(env)


def make_actor(
    user_id: int = ALICE_ID,
    *,
    display_name: str = "Alice",
    username: str | None = "alice",
    is_admin: bool = False,
    chat_id: int = ALLOWED_CHAT_ID,
    thread_id: int | None = None,
) -> AuthorizedActor:
    return AuthorizedActor(
        chat_id=chat_id,
        user_id=user_id,
        username=username,
        display_name=display_name,
        is_admin=is_admin,
        thread_id=thread_id,
    )


@pytest.fixture
def fake_clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
async def services(tmp_path: Path, fake_clock: FakeClock) -> AppServices:
    settings = make_settings(tmp_path)
    db = Database(settings.database_path)
    await db.connect()
    await db.migrate()
    svc = create_services(settings, db=db, clock=fake_clock)
    yield svc
    await db.close()


@pytest.fixture
async def harness(tmp_path: Path, fake_clock: FakeClock) -> BotHarness:
    settings = make_settings(tmp_path)
    fake_req = FakeTelegramRequest()
    app = build_application(
        settings,
        clock=fake_clock,
        request=fake_req,
        get_updates_request=fake_req,
        start_worker=False,
    )
    await app.initialize()
    await _post_init(app)
    h = BotHarness(
        app=app,
        request=fake_req,
        services=app.bot_data["services"],
        clock=fake_clock,
    )
    yield h
    await _post_stop(app)
    await app.shutdown()
    await _post_shutdown(app)
