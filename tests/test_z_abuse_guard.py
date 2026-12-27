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


class FakeClock:
    def __init__(self, start: float = 1_700_000_000.0):
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def make_guard(tmp: str, clock=None) -> AbuseGuard:
    return AbuseGuard(path=Path(tmp) / "guard.json", clock=clock or FakeClock())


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
            "你好，我是朋友推荐来的，想问问会员共享怎么收费",
            "周末去看体育比赛吗？娱乐一下",
            "陪跑考研英语，有人一起吗",
            "我的网站是 example.com，有空看看",
        ):
            result = safety_filter.analyze_spam(text)
            self.assertEqual(result["tier"], "allow", text)
            self.assertFalse(result["is_spam"], text)

    def test_production_quarantine_samples_are_caught(self):
        # Real samples quarantined 2026-12-26/27 (owner banned all three).
        gambling = safety_filter.analyze_spam(
            "1820382.com 【182体育】东南亚顶级线上娱乐，首复存均送"
        )
        self.assertEqual(gambling["tier"], "drop")
        self.assertIn("bare_domain", gambling["signals"])

        ad_space = safety_filter.analyze_spam(
            "神马官方黄金广告位，关键词置顶轮播，全面招商"
        )
        self.assertIn(ad_space["tier"], {"quarantine", "drop"})
        self.assertGreaterEqual(ad_space["score"], settings.SPAM_QUARANTINE_SCORE)
        self.assertIn("ad_space_pitch", ad_space["signals"])

        bait = safety_filter.analyze_spam("跑马圈地，时间有限，先到先得")
        self.assertIn(bait["tier"], {"quarantine", "drop"})
        self.assertGreaterEqual(bait["score"], settings.SPAM_QUARANTINE_SCORE)
        self.assertIn("urgency_bait", bait["signals"])


class GuardUnitTests(unittest.TestCase):
    def test_verification_challenge_pass_and_lock(self):
        with tempfile.TemporaryDirectory() as tmp:
            clock = FakeClock()
            guard = make_guard(tmp, clock)
            challenge = guard.start_challenge(200)
            self.assertEqual(len(challenge["options"]), 4)
            self.assertFalse(guard.is_verified(200))
            wrong = next(o for o in challenge["options"] if o != challenge["correct"])
            for _ in range(settings.VERIFICATION_MAX_ATTEMPTS - 1):
                clock.advance(settings.VERIFICATION_MIN_ANSWER_SECONDS + 1)
                self.assertEqual(guard.answer_challenge(200, wrong), "wrong")
            clock.advance(settings.VERIFICATION_MIN_ANSWER_SECONDS + 1)
            self.assertEqual(guard.answer_challenge(200, wrong), "locked")

            challenge = guard.start_challenge(201)
            clock.advance(settings.VERIFICATION_MIN_ANSWER_SECONDS + 1)
            self.assertEqual(guard.answer_challenge(201, challenge["correct"]), "verified")
            self.assertTrue(guard.is_verified(201))
            self.assertFalse(guard.is_trusted(201))

    def test_challenge_too_fast_reissues_without_strike(self):
        with tempfile.TemporaryDirectory() as tmp:
            clock = FakeClock()
            guard = make_guard(tmp, clock)
            challenge = guard.start_challenge(200)
            clock.advance(1)  # spammers solved within seconds in production
            self.assertEqual(guard.answer_challenge(200, challenge["correct"]), "too_fast")
            self.assertFalse(guard.is_verified(200))
            self.assertEqual(guard.strike_count(200), 0)
            fresh = guard.start_challenge(200)
            self.assertEqual(len(fresh["options"]), 4)
            clock.advance(settings.VERIFICATION_MIN_ANSWER_SECONDS + 1)
            self.assertEqual(guard.answer_challenge(200, fresh["correct"]), "verified")

    def test_probation_decisions(self):
        with tempfile.TemporaryDirectory() as tmp:
            guard = make_guard(tmp)
            guard.mark_grandfathered(200)  # known contact: no first-contact hold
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
            clock = FakeClock()
            guard = make_guard(tmp, clock)
            guard.mark_verified(200)
            # Bait pattern from production: burst of clean messages, then
            # pitch. Count alone must not confer trust before the age gate.
            for _ in range(settings.PROBATION_CLEAN_MESSAGES_TO_TRUST):
                trusted = guard.note_clean_forward(200)
            self.assertFalse(trusted)
            self.assertFalse(guard.is_trusted(200))
            clock.advance(settings.PROBATION_MIN_TRUST_AGE_HOURS * 3600 + 60)
            self.assertTrue(guard.note_clean_forward(200))
            self.assertTrue(guard.is_trusted(200))

    def test_first_contact_quarantine_and_release_path(self):
        # Intent verification off: these pin the quarantine-only path.
        with patch.object(settings, "ENABLE_INTENT_VERIFICATION", False), \
                tempfile.TemporaryDirectory() as tmp:
            guard = make_guard(tmp)
            guard.mark_verified(200)
            base = dict(user_id=200, score=0, has_link=False, has_media=False,
                        is_forwarded=False, text_length=10)
            decision, reason = guard.decide_private(**base)
            self.assertEqual(decision, "quarantine")
            self.assertTrue(reason.startswith("first_contact"))
            item = guard.quarantine_add(
                user_id=200, user_name="Test", username=None, chat_id=200,
                message_id=1, preview="你好", score=0, signals=[],
                reason=reason, digest="fc1",
            )
            # Bait-then-pitch: while the first item pends, later clean
            # text is held too.
            self.assertEqual(guard.decide_private(**base)[0], "quarantine")
            # Owner release path (callbacks): resolve + mark trusted.
            guard.quarantine_resolve(item["id"], "released")
            guard.mark_trusted(200)
            self.assertEqual(guard.decide_private(**base)[0], "allow")
            self.assertEqual(
                guard.decide_private(**{**base, "has_link": True})[0], "allow"
            )

    def test_first_contact_dismiss_resumes_probation(self):
        # Intent verification off: these pin the quarantine-only path.
        with patch.object(settings, "ENABLE_INTENT_VERIFICATION", False), \
                tempfile.TemporaryDirectory() as tmp:
            guard = make_guard(tmp)
            guard.mark_verified(200)
            base = dict(user_id=200, score=0, has_link=False, has_media=False,
                        is_forwarded=False, text_length=10)
            _decision, reason = guard.decide_private(**base)
            item = guard.quarantine_add(
                user_id=200, user_name="Test", username=None, chat_id=200,
                message_id=1, preview="你好", score=0, signals=[],
                reason=reason, digest="fc2",
            )
            guard.quarantine_resolve(item["id"], "dismissed")
            self.assertEqual(guard.decide_private(**base)[0], "allow")
            # Probation still applies to links until trusted.
            self.assertEqual(
                guard.decide_private(**{**base, "has_link": True})[0], "quarantine"
            )

    def test_first_contact_exempts_grandfathered_and_forwarded(self):
        with tempfile.TemporaryDirectory() as tmp:
            guard = make_guard(tmp)
            base = dict(score=0, has_link=False, has_media=False,
                        is_forwarded=False, text_length=10)
            guard.mark_grandfathered(201)
            self.assertEqual(
                guard.decide_private(user_id=201, **base)[0], "allow"
            )
            # Already forwarded before this layer existed (clean_count>0).
            guard.mark_verified(202)
            guard.note_clean_forward(202)
            self.assertEqual(
                guard.decide_private(user_id=202, **base)[0], "allow"
            )

    def test_old_state_without_new_fields_loads(self):
        import json

        # Intent verification off: pins the quarantine-only path; the
        # record also lacks intent fields and must load via .get().
        with patch.object(settings, "ENABLE_INTENT_VERIFICATION", False), \
                tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "guard.json"
            path.write_text(json.dumps({
                "users": {
                    "200": {"verified": True, "trusted": False, "clean_count": 2,
                            "strikes": 1, "challenge": None, "recent_hashes": {},
                            "first_seen": 1_600_000_000},
                    "201": {"verified": True, "trusted": False, "clean_count": 0,
                            "strikes": 0, "challenge": None, "recent_hashes": {},
                            "first_seen": 1_600_000_000},
                },
                "quarantine": [], "counters": {}, "campaigns": {},
                "last_digest_at": 1_600_000_000,
            }), encoding="utf-8")
            guard = AbuseGuard(path=path, clock=FakeClock())
            base = dict(score=0, has_link=False, has_media=False,
                        is_forwarded=False, text_length=10)
            # Forwarded before: exempt. Never reached owner: held.
            self.assertEqual(guard.decide_private(user_id=200, **base)[0], "allow")
            self.assertEqual(
                guard.decide_private(user_id=201, **base)[0], "quarantine"
            )
        # With intent on, the pre-intent record simply owes a sentence.
        self.assertTrue(guard.needs_intent(201))
        self.assertFalse(guard.needs_intent(200))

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

    async def test_verification_prompt_on_fresh_monotonic_clock(self):
        # CI runners boot fresh: monotonic() < 60 must not throttle the
        # very first prompt (0 is not a safe "never prompted" sentinel).
        from src.bot import handlers

        with tempfile.TemporaryDirectory() as tmp:
            guard = make_guard(tmp)
            context = SimpleNamespace(
                bot=SimpleNamespace(send_message=AsyncMock(), forward_message=AsyncMock()),
                user_data={},
            )
            with patch.object(handlers, "abuse_guard", guard), \
                 patch.object(handlers._time, "monotonic", return_value=10.0), \
                 patch("telegram.Message.reply_text", new_callable=AsyncMock) as reply:
                await handlers.handle_private_message(private_update(9011), context)
            reply.assert_awaited()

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
                 patch.object(settings, "ENABLE_INTENT_VERIFICATION", False), \
                 patch.object(handlers.agent, "analyze_private_message", new_callable=AsyncMock) as ai, \
                 patch("telegram.Message.reply_text", new_callable=AsyncMock):
                await handlers.handle_private_message(
                    private_update(9002, "看看这个 https://example.com/offer"), context
                )
            ai.assert_not_awaited()
            context.bot.forward_message.assert_not_awaited()
            self.assertEqual(len(guard.quarantine_pending()), 1)
            # Link-only hold from an untrusted user: no strike.
            self.assertEqual(guard.strike_count(9002), 0)

    async def test_first_contact_clean_text_quarantined_not_forwarded(self):
        from src.bot import handlers

        with tempfile.TemporaryDirectory() as tmp:
            guard = make_guard(tmp)
            guard.mark_verified(9004)
            context = SimpleNamespace(
                bot=SimpleNamespace(send_message=AsyncMock(), forward_message=AsyncMock()),
                user_data={},
            )
            with patch.object(handlers, "abuse_guard", guard), \
                 patch.object(settings, "ENABLE_INTENT_VERIFICATION", False), \
                 patch.object(handlers.agent, "analyze_private_message", new_callable=AsyncMock) as ai, \
                 patch("telegram.Message.reply_text", new_callable=AsyncMock) as reply:
                await handlers.handle_private_message(private_update(9004), context)
            ai.assert_not_awaited()
            context.bot.forward_message.assert_not_awaited()
            pending = guard.quarantine_pending()
            self.assertEqual(len(pending), 1)
            self.assertTrue(pending[0]["reason"].startswith("first_contact"))
            self.assertEqual(guard.strike_count(9004), 0)
            reply.assert_awaited()  # polite "已收到，待确认" ack

    async def test_high_score_quarantine_adds_strike(self):
        from src.bot import handlers

        with tempfile.TemporaryDirectory() as tmp:
            guard = make_guard(tmp)
            guard.mark_grandfathered(9005)
            context = SimpleNamespace(
                bot=SimpleNamespace(send_message=AsyncMock(), forward_message=AsyncMock()),
                user_data={},
            )
            with patch.object(handlers, "abuse_guard", guard), \
                 patch.object(handlers.agent, "analyze_private_message", new_callable=AsyncMock) as ai, \
                 patch("telegram.Message.reply_text", new_callable=AsyncMock):
                await handlers.handle_private_message(
                    private_update(9005, "跑马圈地，时间有限，先到先得"), context
                )
            ai.assert_not_awaited()
            context.bot.forward_message.assert_not_awaited()
            self.assertEqual(len(guard.quarantine_pending()), 1)
            self.assertEqual(guard.strike_count(9005), 1)

    async def test_ai_spam_quarantined_with_strike(self):
        from src.bot import handlers

        with tempfile.TemporaryDirectory() as tmp:
            guard = make_guard(tmp)
            guard.mark_grandfathered(9006)
            context = SimpleNamespace(
                bot=SimpleNamespace(send_message=AsyncMock(), forward_message=AsyncMock()),
                user_data={},
            )
            analysis = {"is_spam": True, "category": "other", "summary": "招商引流"}
            with patch.object(handlers, "abuse_guard", guard), \
                 patch.object(handlers.agent, "analyze_private_message",
                              new_callable=AsyncMock, return_value=analysis), \
                 patch("telegram.Message.reply_text", new_callable=AsyncMock):
                await handlers.handle_private_message(
                    private_update(9006, "你好老哥，有个合作想跟你聊聊了解一下"),
                    context,
                )
            context.bot.forward_message.assert_not_awaited()
            self.assertEqual(len(guard.quarantine_pending()), 1)
            self.assertEqual(guard.strike_count(9006), 1)

    async def test_verified_clean_text_forwards(self):
        from src.bot import handlers

        with tempfile.TemporaryDirectory() as tmp:
            guard = make_guard(tmp)
            guard.mark_grandfathered(9003)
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


class IntentGuardUnitTests(unittest.TestCase):
    def test_intent_lifecycle_and_exemptions(self):
        with tempfile.TemporaryDirectory() as tmp:
            guard = make_guard(tmp)
            guard.mark_verified(300)
            self.assertTrue(guard.needs_intent(300))
            self.assertTrue(guard.begin_intent(300))
            self.assertTrue(guard.intent_awaiting(300))
            guard.record_intent_result(300, "genuine")
            self.assertTrue(guard.is_intent_verified(300))
            self.assertFalse(guard.needs_intent(300))
            # No first-contact hold after intent passes.
            decision, _ = guard.decide_private(
                user_id=300, score=0, has_link=False, has_media=False,
                is_forwarded=False, text_length=10,
            )
            self.assertEqual(decision, "allow")
            # Probation still holds links until trusted.
            decision, _ = guard.decide_private(
                user_id=300, score=0, has_link=True, has_media=False,
                is_forwarded=False, text_length=10,
            )
            self.assertEqual(decision, "quarantine")

            guard.mark_grandfathered(301)
            self.assertFalse(guard.needs_intent(301))
            guard.mark_trusted(302)
            self.assertFalse(guard.needs_intent(302))
            self.assertTrue(guard.is_intent_verified(302))

    def test_intent_failure_exhausts_and_holds(self):
        with tempfile.TemporaryDirectory() as tmp:
            guard = make_guard(tmp)
            guard.mark_verified(303)
            guard.begin_intent(303)
            guard.record_intent_result(303, "generic")
            self.assertFalse(guard.needs_intent(303))
            self.assertTrue(guard.intent_exhausted(303))
            decision, reason = guard.decide_private(
                user_id=303, score=0, has_link=False, has_media=False,
                is_forwarded=False, text_length=10,
            )
            self.assertEqual(decision, "quarantine")
            self.assertTrue(reason.startswith("first_contact"))

    def test_digest_interval_default_one_hour(self):
        self.assertEqual(settings.QUARANTINE_DIGEST_INTERVAL_HOURS, 1.0)


class IntentFlowTests(unittest.IsolatedAsyncioTestCase):
    def _context(self):
        header = SimpleNamespace(message_id=500, edit_reply_markup=AsyncMock())
        return SimpleNamespace(
            bot=SimpleNamespace(
                send_message=AsyncMock(return_value=header),
                forward_message=AsyncMock(return_value=SimpleNamespace(message_id=501)),
            ),
            user_data={},
        )

    async def _run(self, guard, user_id, text, intent_result):
        from src.bot import handlers

        context = self._context()
        with patch.object(handlers, "abuse_guard", guard), \
             patch.object(handlers.agent, "judge_intent",
                          new_callable=AsyncMock, return_value=intent_result) as judge, \
             patch.object(handlers.agent, "analyze_private_message",
                          new_callable=AsyncMock) as analyze, \
             patch("telegram.Message.reply_text", new_callable=AsyncMock) as reply:
            await handlers.handle_private_message(private_update(user_id, text), context)
        return context, judge, analyze, reply

    async def test_prompt_then_genuine_intent_forwards_immediately(self):
        with tempfile.TemporaryDirectory() as tmp:
            guard = make_guard(tmp)
            guard.mark_verified(9101)
            # First message triggers the intent prompt, nothing forwarded.
            context, judge, _, reply = await self._run(
                guard, 9101, "你好", {"verdict": "genuine"}
            )
            judge.assert_not_awaited()
            context.bot.forward_message.assert_not_awaited()
            self.assertTrue(guard.intent_awaiting(9101))
            # Specific intent answer: AI genuine -> forwarded at once,
            # no first-contact quarantine, no second AI classification.
            context, judge, analyze, _ = await self._run(
                guard, 9101, "想问一下合租还有没有位置，预算大概多少",
                {"verdict": "genuine", "category": "membership_sharing",
                 "tags": ["合租"], "summary": "咨询合租位置"},
            )
            judge.assert_awaited_once()
            analyze.assert_not_awaited()
            context.bot.forward_message.assert_awaited()
            self.assertEqual(guard.quarantine_pending(), [])
            self.assertTrue(guard.is_intent_verified(9101))

    async def test_promotional_intent_quarantined_with_strike(self):
        with tempfile.TemporaryDirectory() as tmp:
            guard = make_guard(tmp)
            guard.mark_verified(9102)
            guard.begin_intent(9102)
            context, _, _, _ = await self._run(
                guard, 9102, "老哥有个赚钱项目想跟你合作了解一下稳赚不赔",
                {"verdict": "promotional"},
            )
            context.bot.forward_message.assert_not_awaited()
            pending = guard.quarantine_pending()
            self.assertEqual(len(pending), 1)
            self.assertTrue(pending[0]["reason"].startswith("intent_promotional"))
            self.assertEqual(guard.strike_count(9102), 1)
            self.assertTrue(guard.intent_exhausted(9102))

    async def test_generic_intent_quarantined_without_strike_or_ai(self):
        with tempfile.TemporaryDirectory() as tmp:
            guard = make_guard(tmp)
            guard.mark_verified(9103)
            guard.begin_intent(9103)
            context, judge, _, _ = await self._run(
                guard, 9103, "有事商量", {"verdict": "genuine"}
            )
            judge.assert_not_awaited()  # heuristic generic check first
            context.bot.forward_message.assert_not_awaited()
            self.assertEqual(len(guard.quarantine_pending()), 1)
            self.assertEqual(guard.strike_count(9103), 0)

    async def test_ai_failure_falls_back_to_quarantine(self):
        with tempfile.TemporaryDirectory() as tmp:
            guard = make_guard(tmp)
            guard.mark_verified(9104)
            guard.begin_intent(9104)
            context, _, _, _ = await self._run(
                guard, 9104, "我是上次活动认识你的，想问下周聚会还办吗",
                {"verdict": "error", "error": "provider down"},
            )
            context.bot.forward_message.assert_not_awaited()
            pending = guard.quarantine_pending()
            self.assertEqual(len(pending), 1)
            self.assertIn("intent check unavailable", pending[0]["reason"])
            self.assertEqual(guard.strike_count(9104), 0)

    async def test_grandfathered_skips_intent(self):
        with tempfile.TemporaryDirectory() as tmp:
            guard = make_guard(tmp)
            guard.mark_grandfathered(9105)
            from src.bot import handlers

            context = self._context()
            analysis = {"is_spam": False, "category": "general", "summary": "咨询"}
            with patch.object(handlers, "abuse_guard", guard), \
                 patch.object(handlers.agent, "judge_intent",
                              new_callable=AsyncMock) as judge, \
                 patch.object(handlers.agent, "analyze_private_message",
                              new_callable=AsyncMock, return_value=analysis), \
                 patch("telegram.Message.reply_text", new_callable=AsyncMock):
                await handlers.handle_private_message(
                    private_update(9105, "你好，想咨询合租"), context
                )
            judge.assert_not_awaited()
            context.bot.forward_message.assert_awaited()


if __name__ == "__main__":
    unittest.main()
