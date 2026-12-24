"""Anti-harassment guard tests.

Named test_z_* so test_recovery (which pins DATA_DIR at import time)
loads first; this module then reuses that environment via setdefault.
"""
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

_data = tempfile.TemporaryDirectory()
os.environ.setdefault("DATA_DIR", _data.name)
os.environ.setdefault("OWNER_IDS", "[100]")
os.environ.setdefault("FORWARD_TO", "[100]")
os.environ.setdefault("TELEGRAM_BOT_TOKEN", "dummy")

from telegram import Update

from src.config import settings
from src.services.abuse_guard import AbuseGuard, content_hash
from src.services.safety import safety_filter


def make_guard(tmp: str) -> AbuseGuard:
    return AbuseGuard(path=Path(tmp) / "guard.json")


class SafetyScoringTests(unittest.TestCase):
    def test_obfuscated_gambling_spam_is_dropped(self):
        result = safety_filter.analyze_spam("博 彩 注-册-送 t . me / abc123")
        self.assertTrue(result["is_spam"])
        self.assertEqual(result["tier"], "drop")

    def test_solicitation_with_shortener_is_at_least_quarantine(self):
        result = safety_filter.analyze_spam("加我微信详聊 bit.ly/xyz")
        self.assertIn(result["tier"], {"quarantine", "drop"})
        self.assertGreaterEqual(result["score"], settings.SPAM_QUARANTINE_SCORE)

    def test_normal_membership_message_is_allowed(self):
        for text in (
            "你好，想咨询一下 Netflix 合租还有位置吗？",
            "hello, is the Disney slot still available?",
        ):
            result = safety_filter.analyze_spam(text)
            self.assertEqual(result["tier"], "allow", text)
            self.assertFalse(result["is_spam"], text)


class GuardUnitTests(unittest.TestCase):
    def test_verification_challenge_pass_and_lock(self):
        with tempfile.TemporaryDirectory() as tmp:
            guard = make_guard(tmp)
            challenge = guard.start_challenge(200)
            self.assertFalse(guard.is_verified(200))
            wrong = next(o for o in challenge["options"] if o != challenge["correct"])
            for _ in range(settings.VERIFICATION_MAX_ATTEMPTS - 1):
                self.assertEqual(guard.answer_challenge(200, wrong), "wrong")
            self.assertEqual(guard.answer_challenge(200, wrong), "locked")

            challenge = guard.start_challenge(201)
            self.assertEqual(guard.answer_challenge(201, challenge["correct"]), "verified")
            self.assertTrue(guard.is_verified(201))
            self.assertFalse(guard.is_trusted(201))

    def test_probation_decisions(self):
        with tempfile.TemporaryDirectory() as tmp:
            guard = make_guard(tmp)
            guard.mark_verified(200)
            base = dict(user_id=200, score=0, has_link=False, has_media=False,
                        is_forwarded=False, text_length=10)
            self.assertEqual(guard.decide_private(**base)[0], "allow")
            self.assertEqual(guard.decide_private(**{**base, "has_link": True})[0], "quarantine")
            self.assertEqual(guard.decide_private(**{**base, "has_media": True, "text_length": 0})[0], "quarantine")
            self.assertEqual(guard.decide_private(**{**base, "is_forwarded": True})[0], "quarantine")
            self.assertEqual(guard.decide_private(**{**base, "score": settings.SPAM_DROP_SCORE})[0], "drop")
            guard.mark_trusted(200)
            self.assertEqual(guard.decide_private(**{**base, "has_link": True})[0], "allow")

    def test_clean_messages_graduate_to_trusted(self):
        with tempfile.TemporaryDirectory() as tmp:
            guard = make_guard(tmp)
            guard.mark_verified(200)
            for _ in range(settings.PROBATION_CLEAN_MESSAGES_TO_TRUST):
                trusted = guard.note_clean_forward(200)
            self.assertTrue(trusted)
            self.assertTrue(guard.is_trusted(200))

    def test_duplicate_and_campaign_suppression(self):
        with tempfile.TemporaryDirectory() as tmp:
            guard = make_guard(tmp)
            digest = content_hash("same spam text")
            results = [guard.check_duplicate(200, digest) for _ in range(4)]
            self.assertEqual(results[: settings.DUPLICATE_MAX_REPEATS],
                             [False] * settings.DUPLICATE_MAX_REPEATS)
            self.assertTrue(results[-1])
            for uid in (301, 302, 303):
                count = guard.note_campaign(digest, uid)
            self.assertEqual(count, 3)
            self.assertEqual(guard.campaign_users(digest), 3)

    def test_quarantine_dedupe_resolve_and_digest(self):
        with tempfile.TemporaryDirectory() as tmp:
            guard = make_guard(tmp)
            kwargs = dict(user_id=200, user_name="Test", username=None, chat_id=200,
                          message_id=1, preview="hi", score=5, signals=["x"],
                          reason="test", digest="abc")
            first = guard.quarantine_add(**kwargs)
            again = guard.quarantine_add(**{**kwargs, "message_id": 2})
            self.assertEqual(first["id"], again["id"])
            self.assertEqual(again["repeat_count"], 2)
            self.assertEqual(len(guard.quarantine_pending()), 1)
            self.assertFalse(guard.digest_due())  # batched, not per-event
            guard._data["last_digest_at"] -= 7 * 3600
            self.assertTrue(guard.digest_due())  # interval elapsed
            guard.mark_digest_sent()
            self.assertFalse(guard.digest_due())
            resolved = guard.quarantine_resolve(first["id"], "released")
            self.assertEqual(resolved["status"], "released")
            self.assertEqual(guard.quarantine_pending(), [])

    def test_strikes_hit_auto_ban_threshold(self):
        with tempfile.TemporaryDirectory() as tmp:
            guard = make_guard(tmp)
            hits = [guard.add_strike(200, "test") for _ in range(settings.MAX_STRIKES)]
            self.assertEqual(hits[-1], settings.ENABLE_AUTO_BAN)
            self.assertEqual(guard.strike_count(200), settings.MAX_STRIKES)


def private_update(user_id: int, text: str = "你好，想咨询合租", *, document=False):
    message = {
        "message_id": 42,
        "date": 1700000000,
        "chat": {"id": user_id, "type": "private"},
        "from": {"id": user_id, "is_bot": False, "first_name": "Test"},
    }
    if document:
        message["document"] = {"file_id": "f", "file_unique_id": "u1"}
    else:
        message["text"] = text
    return Update.de_json({"update_id": 1, "message": message}, None)


class PrivateFlowTests(unittest.IsolatedAsyncioTestCase):
    async def test_unverified_stranger_gets_challenge_no_ai_no_forward(self):
        from src.bot import handlers

        with tempfile.TemporaryDirectory() as tmp:
            guard = make_guard(tmp)
            context = SimpleNamespace(
                bot=SimpleNamespace(send_message=AsyncMock(), forward_message=AsyncMock()),
                user_data={},
            )
            with patch.object(handlers, "abuse_guard", guard), \
                 patch.object(handlers.agent, "analyze_private_message", new_callable=AsyncMock) as ai, \
                 patch("telegram.Message.reply_text", new_callable=AsyncMock) as reply:
                await handlers.handle_private_message(private_update(9001), context)
            ai.assert_not_awaited()
            context.bot.forward_message.assert_not_awaited()
            context.bot.send_message.assert_not_awaited()
            reply.assert_awaited()  # verification prompt
            self.assertFalse(guard.is_verified(9001))

    async def test_verified_probation_link_is_quarantined_not_forwarded(self):
        from src.bot import handlers

        with tempfile.TemporaryDirectory() as tmp:
            guard = make_guard(tmp)
            guard.mark_verified(9002)
            context = SimpleNamespace(
                bot=SimpleNamespace(send_message=AsyncMock(), forward_message=AsyncMock()),
                user_data={},
            )
            with patch.object(handlers, "abuse_guard", guard), \
                 patch.object(handlers.agent, "analyze_private_message", new_callable=AsyncMock) as ai, \
                 patch("telegram.Message.reply_text", new_callable=AsyncMock):
                await handlers.handle_private_message(
                    private_update(9002, "看看这个 https://example.com/offer"), context
                )
            ai.assert_not_awaited()
            context.bot.forward_message.assert_not_awaited()
            self.assertEqual(len(guard.quarantine_pending()), 1)

    async def test_verified_clean_text_forwards(self):
        from src.bot import handlers

        with tempfile.TemporaryDirectory() as tmp:
            guard = make_guard(tmp)
            guard.mark_verified(9003)
            header = SimpleNamespace(message_id=500, edit_reply_markup=AsyncMock())
            context = SimpleNamespace(
                bot=SimpleNamespace(
                    send_message=AsyncMock(return_value=header),
                    forward_message=AsyncMock(return_value=SimpleNamespace(message_id=501)),
                ),
                user_data={},
            )
            analysis = {"is_spam": False, "category": "general", "summary": "咨询合租"}
            with patch.object(handlers, "abuse_guard", guard), \
                 patch.object(handlers.agent, "analyze_private_message",
                              new_callable=AsyncMock, return_value=analysis), \
                 patch("telegram.Message.reply_text", new_callable=AsyncMock):
                await handlers.handle_private_message(private_update(9003), context)
            context.bot.forward_message.assert_awaited()
            self.assertEqual(guard.stats()["counters"].get("forwarded"), 1)


if __name__ == "__main__":
    unittest.main()
