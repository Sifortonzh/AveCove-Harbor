import asyncio
import os
from pathlib import Path
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

_data = tempfile.TemporaryDirectory()
os.environ.update(DATA_DIR=_data.name, OWNER_IDS="[100]", FORWARD_TO="[100]",
                  TELEGRAM_BOT_TOKEN="123456:testing-only-not-a-real-token")

from telegram import Update, User
from src.config import settings
from src.main import build_application, mask_secret, on_startup, global_error_handler
from src.bot.handlers import handle_admin_reply, handle_private_message
from src.services.rate_limit import WindowLimiter
from src.services.state_manager import StateManager
from src.services.scheduler import SchedulerService
from src.services.ai_agent import AIAgent
from src.services.task_manager import DB_FILE
from src.services.blacklist_manager import DB_FILE as BLACKLIST_FILE
from src.services.membership import DB_FILE as MEMBERSHIP_FILE


def update(user_id, *, reply=False, document=False):
    message = {"message_id": 88, "date": 1700000000,
               "chat": {"id": user_id, "type": "private"},
               "from": {"id": user_id, "is_bot": False, "first_name": "Test"}}
    if document:
        message["document"] = {"file_id": "file", "file_unique_id": "unique"}
    else:
        message["text"] = "hello"
    if reply:
        message["reply_to_message"] = {"message_id": 77, "date": 1700000000,
                                      "chat": message["chat"], "text": "original"}
    return Update.de_json({"update_id": 1, "message": message}, None)


class RecoveryTests(unittest.TestCase):
    def test_public_reply_is_not_swallowed_and_documents_are_routed(self):
        app = build_application()
        for incoming in (update(200, reply=True), update(200, document=True)):
            handler = next(h for h in app.handlers[0] if h.check_update(incoming))
            self.assertIs(handler.callback, handle_private_message)
        owner = next(h for h in app.handlers[0] if h.check_update(update(100, reply=True, document=True)))
        self.assertIs(owner.callback, handle_admin_reply)

    def test_reply_mapping_survives_reload_and_is_chat_scoped(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(settings, "DATA_DIR", directory):
            original = StateManager()
            original.register_forward(77, 200, admin_chat_id=100)
            original.register_forward(77, 300, admin_chat_id=101)
            restored = StateManager()
            self.assertEqual(restored.get_original_sender(77, admin_chat_id=100), 200)
            self.assertEqual(restored.get_original_sender(77, admin_chat_id=101), 300)
            self.assertIsNone(restored.get_original_sender(77, admin_chat_id=102))

    def test_limiter_expires_without_resetting_active_users_at_capacity(self):
        now = [0.0]
        limiter = WindowLimiter(2, 60, max_keys=1, clock=lambda: now[0])
        self.assertTrue(limiter.allow(1))
        self.assertTrue(limiter.allow(1))
        self.assertFalse(limiter.allow(1))
        self.assertFalse(limiter.allow(2))
        now[0] = 60
        self.assertTrue(limiter.allow(2))

    def test_secrets_are_never_partially_logged(self):
        self.assertEqual(mask_secret("sensitive-secret"), "configured")
        self.assertEqual(mask_secret(None), "missing")

    def test_task_storage_respects_data_dir(self):
        for filename in (DB_FILE, BLACKLIST_FILE, MEMBERSHIP_FILE):
            self.assertEqual(Path(filename).parent, Path(_data.name))

    def test_proxy_configures_send_and_polling_requests(self):
        with patch.object(settings, "TELEGRAM_PROXY_URL", "http://127.0.0.1:7890"):
            self.assertIsNotNone(build_application())


class AsyncRecoveryTests(unittest.IsolatedAsyncioTestCase):
    async def test_owner_media_reply_uses_correct_chat_mapping(self):
        incoming = update(100, reply=True, document=True)
        context = SimpleNamespace(bot=SimpleNamespace(copy_message=AsyncMock()))
        with patch("src.bot.handlers.state_manager.get_original_sender", return_value=200) as lookup, \
             patch("telegram.Message.reply_text", new_callable=AsyncMock):
            await handle_admin_reply(incoming, context)
        lookup.assert_called_once_with(77, admin_chat_id=100)
        context.bot.copy_message.assert_awaited_once_with(chat_id=200, from_chat_id=100, message_id=88)

    async def test_non_owner_cannot_use_reply_bridge(self):
        context = SimpleNamespace(bot=SimpleNamespace(copy_message=AsyncMock()))
        await handle_admin_reply(update(200, reply=True), context)
        context.bot.copy_message.assert_not_awaited()

    async def test_startup_reschedules_persisted_reminders(self):
        with patch("src.main.start_scheduler") as start, \
             patch("src.services.task_manager.task_manager._reschedule_reminders") as reschedule:
            app = object()
            await on_startup(app)
        start.assert_called_once_with(app)
        reschedule.assert_called_once()

    async def test_scheduler_handles_naive_dates_in_local_zone(self):
        service = SchedulerService()
        service.start(SimpleNamespace())
        try:
            service.schedule_reminder({"id": 123, "datetime": "2099-01-01T12:00:00"})
            job = service.scheduler.get_job("123")
            self.assertIsNotNone(job)
            self.assertEqual(job.next_run_time.hour, 11)
            self.assertEqual(job.next_run_time.minute, 45)
            self.assertIs(service.loop, asyncio.get_running_loop())
        finally:
            service.stop()

    async def test_ai_budget_blocks_next_request_and_sdk_uses_worker_thread(self):
        import threading
        ai = AIAgent()
        ai._request_budget = WindowLimiter(1, 3600)
        main_thread = threading.get_ident()
        self.assertNotEqual(await ai._request(threading.get_ident), main_thread)
        with self.assertRaisesRegex(RuntimeError, "Hourly AI"):
            await ai._request(lambda: "must not run")

    async def test_error_notification_excludes_raw_secret_and_user_html(self):
        bot = SimpleNamespace(send_message=AsyncMock())
        await global_error_handler(update(100), SimpleNamespace(bot=bot, error=ValueError("SECRET <bad>")))
        text = bot.send_message.call_args.kwargs["text"]
        self.assertNotIn("SECRET", text)
        self.assertNotIn("<bad>", text)


if __name__ == "__main__":
    unittest.main()
