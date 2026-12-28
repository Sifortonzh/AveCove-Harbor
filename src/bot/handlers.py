import logging
import os
import re
import html
import datetime
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ParseMode
from telegram.ext import ContextTypes, ApplicationHandlerStop

from src.config import settings
from src.services.ai_agent import agent
from src.services.safety import safety_filter
from src.services.blacklist_manager import blacklist
from src.services.private_contacts import private_contacts
from src.services.private_threads import private_threads
from src.services.spam_events import spam_events
from src.services.state_manager import state_manager
from src.services.task_manager import task_manager  # NEW
from src.services.rate_limit import WindowLimiter
from src.services.abuse_guard import abuse_guard, content_hash
import time as _time

# Setup Logger
log = logging.getLogger(__name__)
_public_per_user = WindowLimiter(settings.PUBLIC_MESSAGES_PER_MINUTE, 60)
_public_total = WindowLimiter(settings.PUBLIC_TOTAL_PER_MINUTE, 60)


def _safe_original_message_link(msg) -> str | None:
    try:
        link = getattr(msg, "link", None)
        if link:
            return str(link)
    except Exception:
        return None
    return None


def _format_price_line(analysis: dict) -> str:
    price = analysis.get("price")
    currency = str(analysis.get("currency") or "").upper()
    if price in (None, ""):
        return "—"

    if currency == "CNY":
        currency_prefix = "¥"
    elif currency == "USD":
        currency_prefix = "$"
    else:
        currency_prefix = ""

    price_text = f"{price}" if isinstance(price, (int, float)) else str(price)
    suffix = " / month"
    return f"{currency_prefix}{html.escape(price_text)}{suffix}"


def build_membership_report_card(update: Update, analysis: dict) -> tuple[str, InlineKeyboardMarkup]:
    msg = update.effective_message
    user = update.effective_user

    platform = html.escape(str(analysis.get("platform") or "Unknown"))
    intent = html.escape(str(analysis.get("intent") or "Unknown").capitalize())
    risk = html.escape(str(analysis.get("risk_score") if analysis.get("risk_score") is not None else "—"))
    confidence_value = analysis.get("confidence")
    if isinstance(confidence_value, (int, float)):
        confidence = f"{confidence_value:.2f}"
    elif confidence_value is None:
        confidence = "—"
    else:
        confidence = str(confidence_value)
    confidence = html.escape(confidence)

    summary = html.escape(str(analysis.get("summary") or "No details"))
    price_line = _format_price_line(analysis)

    sender_name = "Unknown"
    sender_id = "unknown"
    sender_profile_url = None
    if user:
        sender_name = user.full_name or "Unknown"
        sender_id = str(user.id)
        sender_profile_url = f"https://t.me/{user.username}" if user.username else f"tg://user?id={user.id}"

    sender_html = html.escape(sender_name)
    sender_line = f"👤 Sender: {sender_html}"
    if settings.ENABLE_SENDER_PROFILE_LINK and sender_profile_url:
        sender_line = f"👤 Sender: <a href=\"{html.escape(sender_profile_url)}\">{sender_html}</a>"

    original_link = _safe_original_message_link(msg)
    if original_link:
        original_line = f"🔗 Original Message: <a href=\"{html.escape(original_link)}\">Open</a>"
    else:
        original_line = "🔗 Original Message: unavailable"

    card_text = (
        "💠 <b>Verified Opportunity</b>\n\n"
        f"🎬 Platform: {platform}\n"
        f"💰 Price: {price_line}\n"
        f"🧭 Intent: {intent}\n"
        f"⚠️ Risk: {risk} / 100\n"
        f"📊 Confidence: {confidence}\n\n"
        f"📝 Summary: {summary}\n\n"
        f"{sender_line}\n"
        f"🆔 User ID: {html.escape(sender_id)}\n"
        f"{original_line}"
    )

    callback_uid = sender_id if sender_id.isdigit() else "0"
    callback_mid = str(msg.message_id if msg else 0)
    keyboard = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("✅ Save", callback_data=f"report:save:{callback_uid}:{callback_mid}"),
                InlineKeyboardButton("🚫 Blacklist", callback_data=f"report:blacklist:{callback_uid}:{callback_mid}"),
            ],
            [
                InlineKeyboardButton("👁 View Sender", url=sender_profile_url or f"tg://user?id={callback_uid}"),
                InlineKeyboardButton("📝 Add Note", callback_data=f"report:add_note:{callback_uid}:{callback_mid}"),
            ],
        ]
    )

    return card_text, keyboard


def _normalize_private_category(raw: str | None) -> str:
    value = str(raw or "").strip().lower()
    if value in {"membership_sharing", "membership"}:
        return "membership"
    if value in {"support", "billing", "general", "general_chat", "spam"}:
        return "general" if value == "general_chat" else value
    return "general"


def _derive_private_priority(category: str, analysis: dict) -> str:
    explicit = str(analysis.get("priority") or "").strip().lower()
    if explicit in {"normal", "high", "urgent"}:
        return explicit

    risk = analysis.get("risk_score")
    try:
        risk_num = int(risk) if risk is not None else None
    except (TypeError, ValueError):
        risk_num = None

    if risk_num is not None:
        if risk_num >= 85:
            return "urgent"
        if risk_num >= 60:
            return "high"

    if bool(analysis.get("is_spam")):
        return "urgent"
    if category in {"membership", "billing"}:
        return "high"
    return "normal"


def _private_thread_values(update: Update, analysis: dict) -> dict:
    msg = update.effective_message
    user = update.effective_user
    message_text = (msg.text or "") if msg else ""

    category = _normalize_private_category(analysis.get("category"))
    priority = _derive_private_priority(category, analysis)

    summary_raw = str(analysis.get("summary") or "").strip()
    if not summary_raw:
        summary_raw = message_text[:120] if message_text else "No summary"

    return {
        "category": category,
        "priority": priority,
        "summary_raw": summary_raw,
        "message_text": message_text,
    }


def build_private_service_card(
    update: Update,
    analysis: dict,
    owner_message_id: int = 0,
) -> tuple[str, InlineKeyboardMarkup]:
    msg = update.effective_message
    user = update.effective_user
    values = _private_thread_values(update, analysis)
    message_text = values["message_text"]
    preview = html.escape(message_text[:800]) if message_text else "(empty)"

    category = values["category"]
    priority = values["priority"]
    summary_raw = values["summary_raw"]
    summary = html.escape(summary_raw)

    sender_name = user.full_name if user and user.full_name else "Unknown"
    sender_name_html = html.escape(sender_name)
    sender_id = str(user.id) if user else "0"
    sender_url = (
        f"https://t.me/{user.username}" if user and user.username else f"tg://user?id={sender_id}"
    )

    sender_line = f"👤 Sender: {sender_name_html}"
    if settings.ENABLE_SENDER_PROFILE_LINK and user:
        sender_line = f"👤 Sender: <a href=\"{html.escape(sender_url)}\">{sender_name_html}</a>"

    card_text = (
        "📨 <b>Private Message</b>\n\n"
        f"{sender_line}\n"
        f"🆔 User ID: {html.escape(sender_id)}\n"
        f"🏷 Category: {html.escape(category)}\n"
        f"🧠 Priority: {html.escape(priority)}\n"
        f"📝 Summary: {summary}\n\n"
        "💬 Message:\n"
        f"{preview}"
    )

    callback_uid = sender_id if sender_id.isdigit() else "0"
    callback_mid = str(owner_message_id or (msg.message_id if msg else 0))
    keyboard = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("↩️ Reply Guide", callback_data=f"private:reply_guide:{callback_uid}:{callback_mid}"),
                InlineKeyboardButton("👁 View Sender", url=sender_url),
            ],
            [
                InlineKeyboardButton("💬 Ask Details", callback_data=f"private:ask_details:{callback_uid}:{callback_mid}"),
                InlineKeyboardButton("💰 Send Price", callback_data=f"private:send_price:{callback_uid}:{callback_mid}"),
            ],
            [
                InlineKeyboardButton("📦 Check Availability", callback_data=f"private:check_availability:{callback_uid}:{callback_mid}"),
                InlineKeyboardButton("🙏 Polite Reject", callback_data=f"private:polite_reject:{callback_uid}:{callback_mid}"),
            ],
            [
                InlineKeyboardButton("🚫 Blacklist", callback_data=f"private:blacklist:{callback_uid}:{callback_mid}"),
                InlineKeyboardButton("✅ Mark Resolved", callback_data=f"private:resolved:{callback_uid}:{callback_mid}"),
            ],
        ]
    )

    return card_text, keyboard


def _escape_markdown_text(text: str) -> str:
    """Escape Telegram Markdown (v1) special chars for link labels."""
    value = str(text or "")
    return re.sub(r"([_\*\[\]\(\)`])", r"\\\1", value)


def _build_sender_profile_lines(user) -> str:
    if not settings.ENABLE_SENDER_PROFILE_LINK or not user:
        return ""

    profile_url = f"https://t.me/{user.username}" if user.username else f"tg://user?id={user.id}"
    display_name = _escape_markdown_text(user.full_name or "Unknown")
    return f"👤 Sender: [{display_name}]({profile_url})\n🆔 User ID: {user.id}\n"


def _message_text_or_caption(msg) -> str:
    return (getattr(msg, "text", None) or getattr(msg, "caption", None) or "").strip()


async def _try_delete_message(msg) -> bool:
    try:
        await msg.delete()
        return True
    except Exception as error:  # noqa: BLE001
        log.warning("Failed to delete spam message chat_id=%s message_id=%s: %s", msg.chat_id, msg.message_id, error)
        return False


def _spam_sender_keyboard(user) -> InlineKeyboardMarkup:
    user_id = user.id if user else 0
    sender_url = f"https://t.me/{user.username}" if user and user.username else f"tg://user?id={user_id}"
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("👁 View Sender", url=sender_url),
                InlineKeyboardButton("✅ Keep Blacklisted", callback_data=f"spam:keep:{user_id}"),
            ],
            [InlineKeyboardButton("♻️ Unblacklist", callback_data=f"spam:unblacklist:{user_id}")],
        ]
    )


async def _send_spam_owner_alert(
    context: ContextTypes.DEFAULT_TYPE,
    *,
    user,
    chat,
    spam_result: dict,
    deleted: bool,
    preview: str,
) -> None:
    sender_name = html.escape(user.full_name or "Unknown") if user else "Unknown"
    username = f" (@{html.escape(user.username)})" if user and user.username else ""
    user_id = str(user.id if user else "unknown")
    chat_title = html.escape(getattr(chat, "title", None) or getattr(chat, "full_name", None) or "Private")
    reason = html.escape(str(spam_result.get("reason") or "auto_spam_chinese_adblock"))
    signals = ", ".join(spam_result.get("signals") or []) or "none"
    preview_html = html.escape(preview[:500] or "(empty)")

    alert = (
        "🚫 <b>Spam Blocked</b>\n\n"
        "Wanatring detected a high-confidence ad/spam message and added the sender to blacklist.\n\n"
        f"👤 Sender: {sender_name}{username}\n"
        f"🆔 User ID: <code>{html.escape(user_id)}</code>\n"
        f"💬 Chat: {chat_title}\n"
        f"🧠 Reason: {reason}\n"
        f"📎 Signals: <code>{html.escape(signals)}</code>\n"
        f"🧮 Score: <code>{html.escape(str(spam_result.get('score', 0)))}</code>\n"
        f"🧹 Deleted: {'yes' if deleted else 'no'}\n"
        "📌 Action: auto-blacklisted\n\n"
        "📝 Preview:\n"
        f"{preview_html}"
    )

    for owner_id in settings.OWNER_IDS:
        try:
            await context.bot.send_message(
                chat_id=owner_id,
                text=alert,
                parse_mode=ParseMode.HTML,
                reply_markup=_spam_sender_keyboard(user),
                disable_web_page_preview=True,
            )
        except Exception as error:  # noqa: BLE001
            log.warning("Failed to send spam owner alert to %s: %s", owner_id, error)


async def _auto_block_spam_sender(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    spam_result: dict,
    text: str,
) -> None:
    msg = update.effective_message
    user = update.effective_user
    chat = update.effective_chat
    if not msg or not user:
        return

    deleted = await _try_delete_message(msg)
    abuse_guard.count("dropped")
    abuse_guard.note_campaign(content_hash(text), user.id)
    if settings.ENABLE_AUTO_BAN:
        blacklist.ban_user(user.id)
    else:
        blacklist.add_strike(user.id)
    preview = text[:300]
    try:
        records = blacklist.data.setdefault("records", {})
        key = str(user.id)
        now = datetime.datetime.now(datetime.timezone.utc).isoformat()
        existing = records.get(key) if isinstance(records.get(key), dict) else {}
        records[key] = {
            "user_id": user.id,
            "username": user.username,
            "display_name": user.full_name,
            "reason": "auto_spam_chinese_adblock",
            "first_seen": existing.get("first_seen") or now,
            "last_seen": now,
            "source_chat_id": chat.id if chat else None,
            "source_chat_title": getattr(chat, "title", None) if chat else None,
            "sample_text_preview": preview,
        }
        blacklist._save_db()
    except Exception as error:  # noqa: BLE001
        log.warning("Failed to persist spam blacklist metadata for user_id=%s: %s", user.id, error)
    spam_events.add_event(
        user_id=user.id,
        username=user.username,
        display_name=user.full_name,
        chat_id=chat.id if chat else None,
        chat_title=getattr(chat, "title", None) if chat else None,
        reason="auto_spam_chinese_adblock",
        score=int(spam_result.get("score") or 0),
        signals=list(spam_result.get("signals") or []),
        action="auto_blacklist",
        deleted=deleted,
        message_preview=preview,
    )
    # Per-event alerts turn the filter itself into a harassment channel
    # (rotate accounts -> owner gets an alert each time). Default is a
    # batched digest; immediate keeps the legacy behaviour.
    if settings.SPAM_ALERT_MODE == "immediate":
        await _send_spam_owner_alert(
            context,
            user=user,
            chat=chat,
            spam_result=spam_result,
            deleted=deleted,
            preview=preview,
        )
    elif settings.SPAM_ALERT_MODE == "digest":
        await maybe_send_quarantine_digest(context)

def _fmt_tags_hash(tags) -> str:
    """将标签列表/字符串统一转为 '#tag' 形式。"""
    if not tags:
        return "—"
    # 允许字符串或列表两种输入
    if isinstance(tags, str):
        tags = [t.strip() for t in tags.split(",") if t.strip()]
    return " ".join(
        f"#{t.strip().replace(' ', '_')}"  # 空格换成下划线，避免分裂标签
        for t in tags
        if isinstance(t, str) and t.strip()
    )



def _message_meta(msg) -> dict:
    entities = list(getattr(msg, "entities", None) or []) + list(
        getattr(msg, "caption_entities", None) or []
    )
    has_link = any(getattr(e, "type", "") in {"url", "text_link"} for e in entities)
    media_unique_id = None
    has_media = False
    for attr in ("photo", "document", "video", "audio", "voice", "animation", "video_note", "sticker"):
        value = getattr(msg, attr, None)
        if value:
            has_media = True
            item = value[-1] if isinstance(value, (list, tuple)) else value
            media_unique_id = getattr(item, "file_unique_id", None)
            break
    is_forwarded = bool(
        getattr(msg, "forward_origin", None) or getattr(msg, "forward_date", None)
    )
    return {
        "has_link": has_link,
        "has_media": has_media,
        "is_forwarded": is_forwarded,
        "media_unique_id": media_unique_id,
    }


async def send_verification_prompt(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Ask a stranger to pass a one-tap arithmetic check (throttled)."""
    user = update.effective_user
    msg = update.effective_message
    if not user or not msg:
        return
    now = _time.monotonic()
    last = context.user_data.get("verify_prompt_at")
    # None means never prompted; monotonic() can be < 60 on a fresh
    # machine (CI runners), so 0 is not a safe sentinel here.
    if last is not None and now - float(last) < 60:
        return
    context.user_data["verify_prompt_at"] = now
    challenge = abuse_guard.start_challenge(user.id)
    keyboard = InlineKeyboardMarkup(
        [[
            InlineKeyboardButton(str(option), callback_data=f"verify:{option}")
            for option in challenge["options"]
        ]]
    )
    await msg.reply_text(
        "🌿 你好，我是 Wanatring。第一次联系需要做个简单确认，"
        f"避免广告骚扰打扰主人：\n\n{challenge['question']}\n\n"
        "点对答案后，再把你想说的话发给我就好。",
        reply_markup=keyboard,
    )


INTENT_PROMPT = (
    "🌿 谢谢你。为了不让广告骚扰打扰主人，第一次留言请用一句话告诉我："
    "你找主人有什么事？\n\n"
    "比如「想问一下合租还有没有位置」这样具体一点就好，"
    "我确认后马上递过去，不用久等 📨"
)

_GENERIC_INTENT_PHRASES = {
    "你好", "您好", "在吗", "在么", "hi", "hello", "hey",
    "想认识一下", "认识一下", "交个朋友", "加个好友",
    "有事商量", "有事找你", "有事", "聊聊", "聊一下",
    "方便聊聊吗", "在不在", "有人吗", "打扰一下", "不好意思打扰了",
}


def _is_generic_intent(text: str) -> bool:
    normalized = re.sub(r"[\s，。！？、,.!?~～…·:：;；'\"]+", "", (text or "").lower())
    return (
        len(normalized) < settings.INTENT_MIN_LENGTH
        or normalized in _GENERIC_INTENT_PHRASES
    )


async def send_intent_prompt(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Ask a verified stranger for a one-sentence statement of intent."""
    user = update.effective_user
    msg = update.effective_message
    if not user or not msg:
        return
    if abuse_guard.begin_intent(user.id):
        await msg.reply_text(INTENT_PROMPT)


async def maybe_send_quarantine_digest(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Batched owner summary instead of one alert per harassment attempt."""
    if not abuse_guard.digest_due():
        return
    pending = abuse_guard.quarantine_pending(limit=5)
    stats = abuse_guard.stats()
    lines = [
        "🧱 <b>隔离区摘要</b>",
        "",
        f"待处理：{stats['quarantine_pending']} 条（已静默拦截，未即时打扰你）",
        "",
    ]
    for item in pending:
        name = html.escape(str(item.get("user_name") or "Unknown"))
        preview = html.escape(str(item.get("preview") or "(media)")[:80])
        lines.append(f"• {name}（{item.get('user_id')}）score={item.get('score')}：{preview}")
    lines += ["", "发送 /quarantine 查看并一键放行 / 拉黑，/guardstats 看拦截计数。"]
    sent = False
    for owner_id in settings.OWNER_IDS:
        try:
            await context.bot.send_message(
                chat_id=owner_id, text="\n".join(lines),
                parse_mode=ParseMode.HTML, disable_web_page_preview=True,
            )
            sent = True
        except Exception as error:  # noqa: BLE001
            log.warning("Failed to send quarantine digest to %s: %s", owner_id, error)
    if sent:
        abuse_guard.mark_digest_sent()


async def gatekeeper_middleware(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """
    PRIORITY -1: Checks if user is banned.
    """
    user = update.effective_user
    if user and blacklist.is_banned(user.id):
        log.warning(f"🛑 Blocked interaction from banned user: {user.id} ({user.full_name})")
        msg = update.effective_message
        chat = update.effective_chat
        if msg and chat and getattr(chat, "type", "") in {"group", "supergroup"}:
            await _try_delete_message(msg)
        raise ApplicationHandlerStop
    if user and not settings.is_owner(user.id):
        if not _public_per_user.allow(user.id) or not _public_total.allow():
            # Silently drop excess traffic to avoid amplifying a flood.
            raise ApplicationHandlerStop


async def handle_group_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.effective_message

    # Check if message exists (sometimes updates are just status changes)
    if not msg:
        return

    text = _message_text_or_caption(msg)
    if not text:
        return

    user = update.effective_user
    chat_title = update.effective_chat.title

    # --- DEBUG LOG: Message Receipt ---
    log.info(
        f"📩 GROUP MSG RECEIVED | Group: '{chat_title}' | "
        f"Chat ID: {update.effective_chat.id if update.effective_chat else 'unknown'} | "
        f"User: {user.full_name if user else 'unknown'} | Text: '{text[:50]}...'"
    )

    # --- 1. Zero-Cost Safety Check ---
    spam_result = (
        safety_filter.analyze_spam(text)
        if settings.ENABLE_HEURISTIC_FILTER
        else {"is_spam": False, "score": 0, "signals": []}
    )
    if spam_result.get("is_spam"):
        log.info(
            "🛡️ SPAM DETECTED (Layer 1) | user_id=%s score=%s signals=%s",
            user.id if user else "unknown",
            spam_result.get("score"),
            spam_result.get("signals"),
        )
        await _auto_block_spam_sender(update, context, spam_result, text)
        return

    # --- 2. Relevance Trigger Check ---
    triggers = [
        "车", "合租", "会员", "Netflix", "奈飞", "Disney", "迪士尼",
        "YouTube", "HBO", "Prime", "sub", "share", "Apple", "Spotify",
    ]
    is_relevant_keyword = any(t.lower() in text.lower() for t in triggers)

    if not is_relevant_keyword:
        log.info("⏭️ SKIPPED (No Keyword) | Text did not contain membership keywords.")
        return
    else:
        log.info("✅ KEYWORD MATCHED | Proceeding to AI Analysis.")

    if not settings.ENABLE_AI_FILTER:
        return
    # Same offer reposted in the same group: analyse/forward once.
    chat_id = update.effective_chat.id if update.effective_chat else 0
    if abuse_guard.check_duplicate(chat_id, content_hash(text)):
        abuse_guard.count("radar_duplicates_suppressed")
        return

    # --- 3. AI Analysis ---
    try:
        log.info("🧠 Sending to AI Agent for context analysis...")
        analysis = await agent.analyze_message(text)
        log.info(f"🧠 AI RESULT: {analysis}")
    except Exception as e:
        log.error(f"❌ AI ERROR: {e}")
        return

    # --- 4. Logic Branching ---

    # Branch A: Spam Enforcement (silent: public warnings amplify spam
    # and give harassers feedback; owner sees it in the digest instead)
    if analysis.get("is_spam"):
        reason = analysis.get("spam_reason", "Spam detected")
        log.warning("AI spam in group user_id=%s reason=%s", user.id if user else None, reason)
        await _try_delete_message(msg)
        abuse_guard.count("dropped")
        if user:
            if abuse_guard.add_strike(user.id, "group_ai_spam"):
                blacklist.ban_user(user.id)
            else:
                blacklist.add_strike(user.id)
        return

    # Branch B: Membership Opportunity
    confidence = analysis.get("confidence") or 0
    risk = analysis.get("risk_score") or 0
    if (
        analysis.get("is_membership")
        and confidence >= settings.MIN_CONFIDENCE_TO_FORWARD
        and risk < settings.HIGH_RISK_THRESHOLD
    ):
        platform = analysis.get("platform", "Unknown")

        log.info(f"💎 MEMBERSHIP FOUND | Platform: {platform} | Forwarding to admins...")
        alert_msg, alert_kb = build_membership_report_card(update, analysis)

        targets = settings.get_forward_targets()
        if not targets:
            log.warning("⚠️ No FORWARD_TO targets configured!")

        for admin in targets:
            try:
                await context.bot.send_message(
                    chat_id=admin,
                    text=alert_msg,
                    parse_mode=ParseMode.HTML,
                    reply_markup=alert_kb,
                    disable_web_page_preview=True,
                )
                log.info(f"🚀 Sent alert to Admin ID: {admin}")
            except Exception as e:
                log.error(f"❌ Failed to forward to {admin}: {e}")
    else:
        log.info("📉 AI determined message was NOT a membership offer.")


# --- Private Logic (Owner Secretary + User Support) ---
async def handle_private_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """
    私聊逻辑分两部分：
    1. Owner：进入“私人秘书模式”，由 AI 自动解析为 todo/reminder/days/annis，并写入 task_manager。
    2. 普通用户：走原有的 AI 分类 + 转发给管理员 + 回复桥接逻辑。
    """
    msg = update.effective_message
    user = update.effective_user
    if not msg or not user:
        return

    text = _message_text_or_caption(msg)

    mode = state_manager.get_mode(user.id)

    # --- 1. Owner Secretary Mode ---
    if user.id in settings.OWNER_IDS:
        log.info(f"Owner private message in mode: {mode}")

        # CHAT mode for owner: pure AI chat, no task parsing
        if mode == "chat":
            try:
                reply_text = await agent.chat_reply(text)
            except Exception as e:
                log.error(f"❌ chat_reply failed for owner {user.id}: {e}")
                reply_text = "⚠️ AI 聊天暂时不可用，请稍后再试。"
            await msg.reply_text(reply_text, parse_mode=ParseMode.MARKDOWN)
            return
        else:
            intent = await agent.analyze_owner_intent(text)
            action = intent.get("action", "none")

            if action != "none":
                # 写入任务系统（创建 todo/reminder/days/annis）
                try:
                    task_manager.add_entry(action, intent)
                except Exception as e:
                    log.error(f"❌ task_manager.add_entry failed: {e}")
                    await msg.reply_text(f"⚠️ 创建 {action} 时出错：{e}")
                    return

                raw_tags = intent.get("tags", [])
                tags_str = _fmt_tags_hash(raw_tags)

                reply = (
                    f"✅ **Created {action.upper()}**\n"
                    f"📌 {intent.get('title') or 'No title'}\n"
                    f"🕒 {intent.get('datetime') or 'N/A'}\n"
                    f"🏷 {tags_str}"
                )
                await msg.reply_text(reply, parse_mode=ParseMode.MARKDOWN)
                return

            # action == 'none'：进入“任务管理模式”（更新 / 删除 / 列出）
            try:
                todos = task_manager.get_entries("todo")
                reminders = task_manager.get_entries("reminder")
                days = task_manager.get_entries("days")
                annis = task_manager.get_entries("annis")
            except Exception as e:
                log.error(f"❌ Failed to load task lists for manage_tasks_from_chat: {e}")
                await msg.reply_text("⚠️ 读取任务列表失败，暂时无法进行管理操作。")
                return

            manage_res = await agent.manage_tasks_from_chat(
                text,
                todos=todos,
                reminders=reminders,
                days=days,
                annis=annis,
            )

            if not manage_res.get("ok"):
                # AI 未能可靠解析当前指令
                log.warning(f"manage_tasks_from_chat returned not ok: {manage_res}")
                await msg.reply_text("🤖 没有完全理解这条任务管理指令，未对现有任务做修改。")
                return

            ops = manage_res.get("operations", [])
            for op in ops:
                op_type = op.get("op")
                target = op.get("target")
                if target not in ("todo", "reminder", "days", "annis"):
                    continue

                if op_type == "create":
                    data = op.get("data") or {}
                    try:
                        task_manager.add_entry(target, data)
                    except Exception as e:
                        log.error(f"❌ add_entry failed in manage_tasks_from_chat: {e}")
                elif op_type == "update":
                    entry_id = op.get("id")
                    data = op.get("data") or {}
                    if entry_id is not None:
                        try:
                            task_manager.update_entry(target, entry_id, data)
                        except Exception as e:
                            log.error(f"❌ update_entry failed in manage_tasks_from_chat: {e}")
                elif op_type == "delete":
                    entry_id = op.get("id")
                    if entry_id is not None:
                        try:
                            task_manager.delete_entry(target, entry_id)
                        except Exception as e:
                            log.error(f"❌ delete_entry failed in manage_tasks_from_chat: {e}")
                else:
                    # 'list' 或其他无状态操作，不需要直接改数据库
                    continue

            reply_text = manage_res.get("reply_text") or "已根据你的指令更新任务。"
            await msg.reply_text(f"🤖 {reply_text}")
            return

    # --- 2. 普通用户：防骚扰守卫 -> AI 分类 -> 转发服务台 ---
    # Order matters: every cheap check runs before any AI call and before
    # the owner is notified, so harassment costs the sender effort, not
    # the owner's attention or AI budget.
    meta = _message_meta(msg)
    digest = content_hash(text, meta["media_unique_id"])

    if not abuse_guard.check_private_quota(user.id):
        abuse_guard.count("rate_limited")
        log.info("abuse_guard decision=rate_limited user_id=%s", user.id)
        if abuse_guard.add_strike(user.id, "private_flood"):
            blacklist.ban_user(user.id)
        return  # silent: replying would amplify a flood

    # Grandfather known contacts from before the guard existed. This also
    # exempts them from first-contact quarantine even if they verified
    # under the guard but never actually reached the owner.
    known = private_contacts.get(user.id) or {}
    if int(known.get("message_count") or 0) >= 1 and known.get("last_category") != "spam":
        if not abuse_guard.is_trusted(user.id) and not abuse_guard.is_grandfathered(user.id):
            abuse_guard.mark_grandfathered(user.id)

    if settings.ENABLE_STRANGER_VERIFICATION and not abuse_guard.is_verified(user.id):
        abuse_guard.count("unverified_blocked")
        await send_verification_prompt(update, context)
        return

    spam_result = (
        safety_filter.analyze_spam(text)
        if settings.ENABLE_HEURISTIC_FILTER
        else {"is_spam": False, "score": 0, "signals": [], "url_count": 0}
    )
    score = int(spam_result.get("score") or 0)
    has_link = meta["has_link"] or int(spam_result.get("url_count") or 0) > 0

    if abuse_guard.check_duplicate(user.id, digest):
        abuse_guard.count("duplicates_suppressed")
        log.info("abuse_guard decision=duplicate user_id=%s", user.id)
        # Only spammy repeats earn a strike; a legit user repeating
        # "你好" is suppressed, not punished.
        if score >= settings.SPAM_QUARANTINE_SCORE and abuse_guard.add_strike(user.id, "duplicate_flood"):
            blacklist.ban_user(user.id)
        return

    # Intent verification: a newly verified stranger states in one
    # sentence why they are here. Genuine + specific forwards right away
    # (probation still applies below); promotional/evasive intent, or
    # AI being unavailable, falls back to first-contact quarantine.
    pre_analysis = None
    if abuse_guard.needs_intent(user.id):
        if not abuse_guard.intent_awaiting(user.id):
            await send_intent_prompt(update, context)
            return
        if meta["has_media"] or meta["is_forwarded"] or has_link or not text.strip():
            # Not an intent sentence; don't consume the attempt.
            await msg.reply_text(
                "🌿 先用文字一句话告诉我你找主人有什么事就好，"
                "链接和图片可以确认后再发。"
            )
            return
        if score >= settings.SPAM_DROP_SCORE:
            abuse_guard.record_intent_result(user.id, "promotional")
            await _auto_block_spam_sender(update, context, spam_result, text)
            return

        async def _intent_quarantine(verdict: str, reason: str, *, strike: bool) -> None:
            abuse_guard.record_intent_result(user.id, verdict)
            abuse_guard.quarantine_add(
                user_id=user.id,
                user_name=user.full_name or "Unknown",
                username=user.username,
                chat_id=msg.chat_id,
                message_id=msg.message_id,
                preview=text,
                score=score,
                signals=list(spam_result.get("signals") or []),
                reason=reason,
                digest=digest,
            )
            if strike and abuse_guard.add_strike(user.id, "intent_promotional"):
                blacklist.ban_user(user.id)
            await maybe_send_quarantine_digest(context)
            await msg.reply_text(
                "✅ 已收到。第一次留言会先经主人确认，"
                "确认后我会第一时间递过去，请稍等 🌿"
            )

        if score >= settings.SPAM_QUARANTINE_SCORE:
            await _intent_quarantine(
                "promotional",
                "intent_promotional: high heuristic spam score",
                strike=True,
            )
            return
        if _is_generic_intent(text):
            await _intent_quarantine(
                "generic",
                "first_contact: intent too generic to verify",
                strike=False,
            )
            return
        if settings.ENABLE_AI_FILTER:
            intent_result = await agent.judge_intent(text)
        else:
            intent_result = {"verdict": "error", "error": "AI filter disabled"}
        verdict = str(intent_result.get("verdict") or "error")
        if verdict == "genuine":
            abuse_guard.record_intent_result(user.id, "genuine")
            pre_analysis = {
                "is_spam": False,
                "category": intent_result.get("category") or "general",
                "tags": intent_result.get("tags") or [],
                "summary": intent_result.get("summary") or text[:120],
            }
            # Fall through: probation/score/forward flow below applies,
            # but first-contact hold no longer does.
        elif verdict == "promotional":
            await _intent_quarantine(
                "promotional",
                "intent_promotional: AI judged intent promotional",
                strike=True,
            )
            return
        elif verdict == "generic":
            await _intent_quarantine(
                "generic",
                "first_contact: AI judged intent generic/evasive",
                strike=False,
            )
            return
        else:
            # AI unavailable/failed: quarantine, never auto-forward.
            await _intent_quarantine(
                "error",
                "first_contact: intent check unavailable",
                strike=False,
            )
            return

    decision, reason = abuse_guard.decide_private(
        user_id=user.id,
        score=score,
        has_link=has_link,
        has_media=meta["has_media"],
        is_forwarded=meta["is_forwarded"],
        text_length=len(text),
    )
    # Coordinated campaign: same content already dropped from >=3 accounts.
    if decision == "quarantine" and abuse_guard.campaign_users(digest) >= 3:
        decision, reason = "drop", "known spam campaign content"

    if decision == "drop":
        await _auto_block_spam_sender(update, context, spam_result, text)
        return

    if decision == "quarantine":
        abuse_guard.quarantine_add(
            user_id=user.id,
            user_name=user.full_name or "Unknown",
            username=user.username,
            chat_id=msg.chat_id,
            message_id=msg.message_id,
            preview=text or "(media / forwarded message)",
            score=score,
            signals=list(spam_result.get("signals") or []),
            reason=reason,
            digest=digest,
        )
        # High-score quarantine earns a strike; link/media/first-contact
        # holds do not (they may be legitimate).
        if score >= settings.SPAM_QUARANTINE_SCORE and abuse_guard.add_strike(
            user.id, "quarantine_spam_score"
        ):
            blacklist.ban_user(user.id)
        await maybe_send_quarantine_digest(context)
        now = _time.monotonic()
        ack_at = context.user_data.get("quarantine_ack_at")
        if ack_at is None or now - float(ack_at) >= 3600:
            context.user_data["quarantine_ack_at"] = now
            if reason.startswith(("first_contact", "intent_")):
                await msg.reply_text(
                    "✅ 已收到。第一次留言会先经主人确认，"
                    "确认后我会第一时间递过去，请稍等 🌿"
                )
            else:
                await msg.reply_text(
                    "✅ 已收到。带链接或媒体的留言会先经主人确认，"
                    "确认后我会第一时间递过去，请稍等 🌿"
                )
        return

    if not abuse_guard.check_forward_quota():
        abuse_guard.quarantine_add(
            user_id=user.id,
            user_name=user.full_name or "Unknown",
            username=user.username,
            chat_id=msg.chat_id,
            message_id=msg.message_id,
            preview=text or "(media)",
            score=score,
            signals=list(spam_result.get("signals") or []),
            reason="hourly forward quota reached",
            digest=digest,
        )
        await maybe_send_quarantine_digest(context)
        return

    # AI classification only for allowed, sufficiently long text. A
    # passed intent judgement already classified this message.
    if pre_analysis is not None:
        analysis = pre_analysis
    elif settings.ENABLE_AI_FILTER and len(text) >= settings.MIN_TEXT_LENGTH_FOR_AI:
        analysis = await agent.analyze_private_message(text)
    else:
        analysis = {
            "is_spam": False,
            "category": "general",
            "summary": text[:120] or "(media message)",
        }

    values = _private_thread_values(update, analysis)

    # AI-flagged but heuristic-clean: quarantine for owner judgement and
    # record a strike (production: AI caught a pitch from a bait account
    # that had auto-earned trust; strikes stayed 0 and it could repeat).
    # The contact is only upserted after this check, so an AI-spam sender
    # never becomes a grandfathered "known contact".
    if analysis.get("is_spam"):
        abuse_guard.quarantine_add(
            user_id=user.id,
            user_name=user.full_name or "Unknown",
            username=user.username,
            chat_id=msg.chat_id,
            message_id=msg.message_id,
            preview=text or "(media)",
            score=score,
            signals=[*list(spam_result.get("signals") or []), "ai_spam"],
            reason="AI classified as spam",
            digest=digest,
        )
        if abuse_guard.add_strike(user.id, "ai_spam"):
            blacklist.ban_user(user.id)
        await maybe_send_quarantine_digest(context)
        return

    private_contacts.upsert_from_user(
        user,
        category=values["category"],
        priority=values["priority"],
        summary=values["summary_raw"],
    )

    header, _ = build_private_service_card(update, analysis)

    targets = settings.get_forward_targets()
    delivered = False
    for admin_id in targets:
        try:
            # Header
            header_msg = await context.bot.send_message(
                chat_id=admin_id,
                text=header,
                parse_mode=ParseMode.HTML,
                disable_web_page_preview=True,
            )
            _, updated_kb = build_private_service_card(update, analysis, owner_message_id=header_msg.message_id)
            try:
                await header_msg.edit_reply_markup(reply_markup=updated_kb)
            except Exception as edit_error:  # noqa: BLE001
                log.warning("Failed to update private card callback IDs: %s", edit_error)

            # Forward 原始消息（保留上下文 / 媒体）
            fwd_msg = await context.bot.forward_message(
                chat_id=admin_id,
                from_chat_id=user.id,
                message_id=msg.message_id,
            )
            # 注册回复桥接
            state_manager.register_forward(header_msg.message_id, user.id, admin_chat_id=admin_id)
            state_manager.register_forward(fwd_msg.message_id, user.id, admin_chat_id=admin_id)
            private_threads.add_or_update(
                user_id=user.id,
                user_name=user.full_name or "Unknown",
                username=user.username,
                category=values["category"],
                priority=values["priority"],
                summary=values["summary_raw"],
                message_preview=values["message_text"],
                owner_message_id=header_msg.message_id,
                user_message_id=msg.message_id,
            )
            delivered = True

        except Exception as e:
            log.error(f"Failed to forward DM to {admin_id}: {e}")

    if delivered:
        abuse_guard.note_clean_forward(user.id)
        abuse_guard.count("forwarded")
        await msg.reply_text(
            "✅ 已收到你的消息，Wanatring 已悄悄递给主人啦 📨\n"
            "先喝口水等一等，他看到后会尽快回你～ 🌿"
        )
    else:
        await msg.reply_text(
            "⚠️ 消息刚才没能送给主人。\n"
            "可以稍后再试一次，或者换个方式联系他～ 🍃"
        )


# --- Admin Reply Logic (The Bridge) ---
async def handle_admin_reply(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """
    管理员在私聊里回复转发消息时，Bot 会把这条回复再转发回原始用户。
    """
    msg = update.effective_message
    user = update.effective_user
    if not msg or not user:
        return

    # 1. 安全：只有 OWNER 允许使用这一桥接功能
    if user.id not in settings.OWNER_IDS:
        return

    # 2. 必须是针对某条消息的回复
    if not msg.reply_to_message:
        return

    # 3. 查找原始发送者
    original_user_id = state_manager.get_original_sender(msg.reply_to_message.message_id, admin_chat_id=update.effective_chat.id)
    if not original_user_id:
        await msg.reply_text("⚠️ 这条消息没有关联到有效的私聊用户，无法转发。")
        return

    # 4. 回发给原始用户
    try:
        await context.bot.copy_message(chat_id=original_user_id, from_chat_id=msg.chat_id, message_id=msg.message_id)
        abuse_guard.mark_trusted(original_user_id)
        await msg.reply_text("✅ 回复已送达给用户。")
    except Exception as e:
        log.error("Failed to relay owner reply to user_id=%s: %s", original_user_id, e, exc_info=e)
        await msg.reply_text(
            "⚠️ 回复未能送达。\n"
            "可能原因：用户阻止了 Bot、映射已过期，或这条消息不是有效的私聊转发记录。"
        )
