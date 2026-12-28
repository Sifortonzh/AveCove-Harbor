
from __future__ import annotations

import datetime
import json
import logging
from typing import Any, Iterable

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ParseMode
from telegram.ext import ContextTypes

from src.bot.callbacks import (
    build_ai_provider_keyboard,
    build_home_keyboard,
    render_ai_provider_text,
    render_home_text,
)
from src.config import settings
from src.services.ai_agent import agent
from src.services import ai_runtime
from src.services.blacklist_manager import blacklist
from src.services.membership import manager
from src.services.private_threads import private_threads
from src.services.safety import safety_filter
from src.services.spam_events import spam_events
from src.services.state_manager import state_manager
from src.services.task_manager import task_manager
from src.services.abuse_guard import abuse_guard

log = logging.getLogger(__name__)


async def safe_reply(
    update: Update,
    text: str,
    parse_mode: str | None = ParseMode.MARKDOWN,
    **kwargs: Any,
) -> bool:
    """Reply to a command safely without allowing Telegram formatting errors to crash handlers."""
    message = update.effective_message
    if not message:
        return False

    try:
        await message.reply_text(text, parse_mode=parse_mode, **kwargs)
        return True
    except Exception as error:  # noqa: BLE001 - command replies should degrade gracefully
        log.warning("Markdown/HTML reply failed, retrying as plain text: %s", error)
        try:
            await message.reply_text(text, parse_mode=None, **kwargs)
            return True
        except Exception as fallback_error:  # noqa: BLE001
            log.error("Failed to send command reply: %s", fallback_error, exc_info=fallback_error)
            return False


def current_user_id(update: Update) -> int | None:
    return update.effective_user.id if update.effective_user else None


def is_owner(update: Update) -> bool:
    return settings.is_owner(current_user_id(update))


async def require_owner(update: Update, command_name: str) -> bool:
    """Return True for owners; otherwise send a clear permission-denied message."""
    if is_owner(update):
        return True

    uid = current_user_id(update)
    log.warning("Permission denied for command /%s from user_id=%s", command_name, uid)
    await safe_reply(
        update,
        "⛔ **Permission denied**\nThis command is reserved for Atrioly owners.",
    )
    return False


def format_bool(value: bool) -> str:
    return "ON" if value else "OFF"


def format_json(data: Any) -> str:
    try:
        return json.dumps(data, ensure_ascii=False, indent=2)
    except TypeError:
        return str(data)


def get_task_count(entry_type: str) -> int:
    try:
        return len(task_manager.get_entries(entry_type))
    except Exception as error:  # noqa: BLE001
        log.warning("Failed to read task count for %s: %s", entry_type, error)
        return 0


def split_long_message(lines: Iterable[str], limit: int = 3500) -> list[str]:
    """Split long Telegram messages by line while staying below the Telegram hard limit."""
    chunks: list[str] = []
    current: list[str] = []
    current_len = 0

    for line in lines:
        line_len = len(line) + 1
        if current and current_len + line_len > limit:
            chunks.append("\n".join(current))
            current = []
            current_len = 0
        current.append(line)
        current_len += line_len

    if current:
        chunks.append("\n".join(current))

    return chunks


def render_customer_start_text() -> str:
    return (
        "🌿 Atrioly · Wanatring\n\n"
        "你好呀，我在这里。\n\n"
        "当前模式：留言转达模式 📨\n\n"
        "你可以直接把想说的话发给我。\n"
        "无论是咨询、说明情况，还是临时留言，我都会帮你安静地递给主人。\n\n"
        "他看到后会尽快回复你。"
    )


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_owner(update):
        uid = current_user_id(update)
        if (
            settings.ENABLE_STRANGER_VERIFICATION
            and uid is not None
            and not abuse_guard.is_verified(uid)
        ):
            from src.bot.handlers import send_verification_prompt
            await send_verification_prompt(update, context)
            return
        await safe_reply(update, render_customer_start_text(), parse_mode=None)
        return

    await safe_reply(
        update,
        render_home_text(update),
        reply_markup=build_home_keyboard(True),
    )


async def cmd_help(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    owner_hint = "\n\n🔐 **Owner Console**\n" if is_owner(update) else ""
    owner_commands = (
        "`/probe <text>` - Analyze text with the AI filter\n"
        "`/ai_test <text>` - Legacy alias for /probe\n"
        "`/blacklist <uid>` - Ban a user\n"
        "`/whitelist <uid>` - Unban a user\n"
        "`/inbox` - Show open private threads\n"
        "`/spamlog` - Show recent spam blocks\n"
        "`/listall` - List all stored tasks\n"
        "`/chatid` - Show this chat's ID (group push wiring)\n"
    )

    public_commands = (
        "`/start` - Wake the agent\n"
        "`/help` - Show this manual\n"
        "`/ping` - Check bot responsiveness\n"
    )
    owner_public = (
        "`/status` - System health & task stats\n"
        "`/mode [chat|forward]` - Switch AI/Human routing\n"
        "`/membership_sharing` - View tracked memberships\n"
        "`/quarantine` - Review quarantined stranger messages\n"
        "`/guardstats` - Anti-harassment counters\n"
        "`/trust <uid>` - Mark a user verified + trusted\n"
    )
    text = (
        "📚 **Atrioly Command List**\n"
        "━━━━━━━━━━━━━━━━━━\n"
        f"{public_commands}"
        f"{owner_public if is_owner(update) else ''}"
        f"{owner_hint}{owner_commands if is_owner(update) else ''}"
    )
    await safe_reply(update, text)


async def cmd_status(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Show current user mode, model, feature flags, and task statistics."""
    if not await require_owner(update, "status"):
        return
    user_id = current_user_id(update)
    mode = state_manager.get_mode(user_id) if user_id is not None else "chat"

    todos = get_task_count("todo")
    reminders = get_task_count("reminder")
    days = get_task_count("days")
    annis = get_task_count("annis")

    now_str = datetime.datetime.now().strftime("%Y-%m-%d %H:%M")
    summary = settings.public_runtime_summary()
    runtime_summary = ai_runtime.summary()
    effective_provider = runtime_summary.get("provider")
    fallback_chain = runtime_summary.get("fallback_chain") or []
    fallback_chain_text = " -> ".join(fallback_chain) if fallback_chain else "N/A"

    text = (
        "🟢 **Atrioly System Status**\n"
        "━━━━━━━━━━━━━━━━━━\n"
        f"🤖 **Model**: `{settings.DEFAULT_MODEL}`\n"
        f"📡 **Mode**: `{mode.upper()}`\n"
        f"🧭 **Timezone**: `{settings.DEFAULT_TIMEZONE}`\n"
        f"📅 **Date**: `{now_str}`\n"
        "━━━━━━━━━━━━━━━━━━\n"
        "**Feature Flags**\n"
        f"• AI Filter: `{format_bool(settings.ENABLE_AI_FILTER)}`\n"
        f"• Heuristic Filter: `{format_bool(settings.ENABLE_HEURISTIC_FILTER)}`\n"
        f"• Auto Ban: `{format_bool(settings.ENABLE_AUTO_BAN)}`\n"
        f"• Daily Report: `{format_bool(settings.ENABLE_DAILY_REPORT)}`\n"
        f"• Sender Profile Link: `{format_bool(settings.ENABLE_SENDER_PROFILE_LINK)}`\n"
        "━━━━━━━━━━━━━━━━━━\n"
        "**Database Stats**\n"
        f"• Todos: `{todos}`\n"
        f"• Pending Reminders: `{reminders}`\n"
        f"• Special Days: `{days}`\n"
        f"• Anniversaries: `{annis}`\n"
        "━━━━━━━━━━━━━━━━━━\n"
        "**Runtime**\n"
        f"• Default Provider: `{settings.AI_PROVIDER}`\n"
        f"• Runtime Provider: `{runtime_summary.get('runtime', {}).get('provider') or 'N/A'}`\n"
        f"• Effective Provider: `{effective_provider}`\n"
        f"• Fallback Chain: `{fallback_chain_text}`\n"
        f"• Owners: `{summary['owners']}`\n"
        f"• Forward Targets: `{summary['forward_targets']}`\n"
        f"• Data Dir: `{summary['data_dir']}`\n"
        f"• Max Message Length: `{summary['max_message_length']}`"
    )
    await safe_reply(update, text)


async def cmd_membership_sharing(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await require_owner(update, "membership_sharing"):
        return
    try:
        subs = manager.get_active()
    except Exception as error:  # noqa: BLE001
        log.error("Failed to load memberships: %s", error, exc_info=error)
        await safe_reply(update, "⚠️ Failed to load membership records.")
        return

    if not subs:
        await safe_reply(update, "📡 **Membership Radar**\n\nNo active subscriptions.")
        return

    lines = ["📡 **Membership Radar**", ""]
    for item in subs:
        platform = item.get("platform", "Unknown")
        expiry = item.get("expiry", "N/A")
        status = item.get("status", "active")
        lines.append(f"- **{platform}** | Exp: `{expiry}` | Status: `{status}`")

    await safe_reply(update, "\n".join(lines))


async def cmd_blacklist(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await require_owner(update, "blacklist"):
        return

    if not context.args:
        await safe_reply(update, "Usage: `/blacklist <uid>`")
        return

    try:
        uid = int(context.args[0])
    except ValueError:
        await safe_reply(update, "Invalid UID. Usage: `/blacklist <uid>`")
        return

    try:
        blacklist.ban_user(uid)
        log.info("Owner %s added user %s to blacklist.", current_user_id(update), uid)
        await safe_reply(update, f"🚫 User `{uid}` added to blacklist.")
    except Exception as error:  # noqa: BLE001
        log.error("Failed to blacklist user %s: %s", uid, error, exc_info=error)
        await safe_reply(update, "⚠️ Failed to update blacklist.")


async def cmd_whitelist(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await require_owner(update, "whitelist"):
        return

    if not context.args:
        await safe_reply(update, "Usage: `/whitelist <uid>`")
        return

    try:
        uid = int(context.args[0])
    except ValueError:
        await safe_reply(update, "Invalid UID. Usage: `/whitelist <uid>`")
        return

    try:
        abuse_guard.mark_trusted(uid)
        if blacklist.unban_user(uid):
            log.info("Owner %s removed user %s from blacklist.", current_user_id(update), uid)
            await safe_reply(update, f"✅ User `{uid}` unbanned.")
        else:
            await safe_reply(update, f"ℹ️ User `{uid}` was not banned.")
    except Exception as error:  # noqa: BLE001
        log.error("Failed to whitelist user %s: %s", uid, error, exc_info=error)
        await safe_reply(update, "⚠️ Failed to update blacklist.")


async def cmd_ai_test(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Legacy diagnostic command. Kept for compatibility with older README/docs."""
    await cmd_probe(update, context)


async def cmd_probe(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if settings.ADMIN_ONLY_AI_TEST and not await require_owner(update, "probe"):
        return

    if not context.args:
        await safe_reply(update, "Usage: `/probe <text>`")
        return

    text = " ".join(context.args).strip()
    if not text:
        await safe_reply(update, "Usage: `/probe <text>`")
        return

    if len(text) > settings.MAX_MESSAGE_LENGTH:
        text = text[: settings.MAX_MESSAGE_LENGTH]

    spam_result = safety_filter.analyze_spam(text)
    spam_hit = bool(spam_result.get("is_spam"))
    spam_reason = spam_result.get("reason")
    if spam_hit:
        result = {
            "is_spam": True,
            "spam_reason": spam_reason,
            "spam_score": spam_result.get("score"),
            "spam_signals": spam_result.get("signals"),
            "is_membership": False,
            "intent": "spam",
            "platform": None,
            "price": None,
            "currency": None,
            "region": None,
            "risk_score": 100,
            "confidence": 1.0,
            "summary": text[:160] or "Heuristic spam hit.",
            "reason": spam_reason,
            "action": "drop",
            "_provider_used": "heuristic",
            "_provider_fallback_used": False,
            "_provider_failures": [],
        }
        await safe_reply(
            update,
            f"```json\n{format_json(result)}\n```",
            parse_mode=ParseMode.MARKDOWN,
        )
        return

    try:
        result = await agent.analyze_message(text)
        log.info("AI probe result requested by user_id=%s: %s", current_user_id(update), result)
    except Exception as error:  # noqa: BLE001
        log.error("AI probe failed: %s", error, exc_info=error)
        await safe_reply(update, "⚠️ AI probe failed. Check logs for details.")
        return

    await safe_reply(
        update,
        f"```json\n{format_json(result)}\n```",
        parse_mode=ParseMode.MARKDOWN,
    )


async def cmd_spamlog(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await require_owner(update, "spamlog"):
        return

    try:
        events = spam_events.recent(limit=10)
    except Exception as error:  # noqa: BLE001
        log.error("Failed to load spam log: %s", error, exc_info=error)
        await safe_reply(update, "⚠️ Failed to load spam log.", parse_mode=None)
        return

    if not events:
        await safe_reply(update, "🧱 暂时没有垃圾信息拦截记录。", parse_mode=None)
        return

    lines = ["🧱 Spam Log", ""]
    for index, item in enumerate(events, start=1):
        display_name = str(item.get("display_name") or "Unknown")
        username = str(item.get("username") or "")
        username_part = f" (@{username})" if username else ""
        signals = ", ".join(item.get("signals") or []) or "none"
        deleted = "yes" if item.get("deleted") else "no"
        chat = str(item.get("chat_title") or item.get("chat_id") or "Private")
        preview = str(item.get("message_preview") or "")
        lines.extend(
            [
                f"{index}. {display_name}{username_part}",
                f"Reason: {item.get('reason') or 'unknown'}",
                f"Signals: {signals}",
                f"Deleted: {deleted}",
                f"Chat: {chat}",
                f"Preview: {preview}",
                "",
            ]
        )

    await safe_reply(update, "\n".join(lines).strip(), parse_mode=None)


async def cmd_mode(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Switch between `chat` (AI) and `forward` (Human) mode."""
    if not await require_owner(update, "mode"):
        return
    if not context.args:
        await safe_reply(update, "Usage: `/mode [chat|forward]`")
        return

    new_mode = context.args[0].lower().strip()
    if new_mode not in {"chat", "forward"}:
        await safe_reply(update, "Invalid mode. Use `chat` or `forward`.")
        return

    user_id = current_user_id(update)
    if user_id is None:
        await safe_reply(update, "⚠️ Cannot identify current user.")
        return

    state_manager.set_mode(user_id, new_mode)
    log.info("User %s switched mode to %s.", user_id, new_mode)
    await safe_reply(update, f"✅ Mode switched to: **{new_mode.upper()}**")


def render_chat_id_text(chat: Any, message: Any = None) -> str:
    """Render the current chat identity for owner-only /chatid.

    When invoked inside a forum topic, also surface the message_thread_id
    so pushes can be routed into that topic.
    """
    if chat is None:
        return "拿不到当前会话信息。"
    lines = ["🧭 当前会话", f"Chat ID: {chat.id}", f"类型: {getattr(chat, 'type', '') or 'unknown'}"]
    title = getattr(chat, "title", None)
    if title:
        lines.append(f"群名: {title}")
    username = getattr(chat, "username", None)
    if username:
        lines.append(f"公开名: @{username}")
    thread_id = getattr(message, "message_thread_id", None) if message is not None else None
    if thread_id:
        lines.append(f"话题 ID (message_thread_id): {thread_id}")
        lines.append(
            "把 Chat ID 和话题 ID 一起填进 91Porny 空间的「推送·防护」，"
            "推送就会发进这个话题。"
        )
    else:
        lines.append("把 Chat ID 填进 91Porny 空间的「推送·防护」即可推到这个群。")
        if getattr(chat, "is_forum", None):
            lines.append("这是话题群：在目标话题里发 /chatid 可拿到话题 ID，推送能指定话题。")
    return "\n".join(lines)


async def cmd_chatid(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Owner-only: reply with this chat's id (for wiring group pushes)."""
    if not await require_owner(update, "chatid"):
        return
    await safe_reply(
        update,
        render_chat_id_text(update.effective_chat, update.effective_message),
        parse_mode=None,
    )


async def cmd_ping(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if await safe_reply(update, "🏓 Pong! System operational."):
        log.info("Health reply delivered update_id=%s user_id=%s", update.update_id, current_user_id(update))


async def cmd_ai_provider(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await require_owner(update, "ai_provider"):
        return

    await safe_reply(
        update,
        render_ai_provider_text(),
        reply_markup=build_ai_provider_keyboard(),
    )


async def cmd_inbox(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await require_owner(update, "inbox"):
        return

    try:
        threads = private_threads.open_threads(limit=10)
    except Exception as error:  # noqa: BLE001
        log.error("Failed to load private inbox: %s", error, exc_info=error)
        await safe_reply(update, "⚠️ Failed to load private inbox.", parse_mode=None)
        return

    if not threads:
        await safe_reply(update, "📭 暂时没有未处理的私聊。", parse_mode=None)
        return

    lines = ["📥 Private Inbox", ""]
    for index, item in enumerate(threads, start=1):
        user_name = str(item.get("user_name") or "Unknown")
        category = str(item.get("category") or "general")
        priority = str(item.get("priority") or "normal")
        summary = str(item.get("summary") or item.get("message_preview") or "No summary")
        updated = str(item.get("updated_at") or "N/A").replace("T", " ")[:16]
        user_id = item.get("user_id") or "unknown"

        lines.extend(
            [
                f"{index}. {user_name} · {category} · {priority}",
                f"Summary: {summary}",
                f"Updated: {updated}",
                f"User ID: {user_id}",
                "",
            ]
        )

    await safe_reply(update, "\n".join(lines).strip(), parse_mode=None)



def render_quarantine(limit: int = 5) -> tuple[str, InlineKeyboardMarkup | None]:
    pending = abuse_guard.quarantine_pending(limit=limit)
    stats = abuse_guard.stats()
    if not pending:
        return "🧱 隔离区是空的，没有待处理的陌生人消息。", None
    lines = [f"🧱 隔离区（待处理 {stats['quarantine_pending']} 条，显示最近 {len(pending)} 条）", ""]
    keyboard: list[list[InlineKeyboardButton]] = []
    for index, item in enumerate(pending, start=1):
        repeat = f" ×{item['repeat_count']}" if int(item.get("repeat_count") or 1) > 1 else ""
        lines.append(
            f"{index}. {item.get('user_name') or 'Unknown'} ({item.get('user_id')}){repeat}"
            f" score={item.get('score')} · {item.get('reason')}"
        )
        lines.append(f"   {str(item.get('preview') or '(media)')[:120]}")
        keyboard.append([
            InlineKeyboardButton(f"✅ 放行 {index}", callback_data=f"quar:release:{item['id']}"),
            InlineKeyboardButton(f"🚫 拉黑 {index}", callback_data=f"quar:ban:{item['id']}"),
            InlineKeyboardButton(f"忽略 {index}", callback_data=f"quar:dismiss:{item['id']}"),
        ])
    lines += ["", "放行会把原消息递给你，并把发送者标记为可信。"]
    return "\n".join(lines), InlineKeyboardMarkup(keyboard)


async def cmd_quarantine(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await require_owner(update, "quarantine"):
        return
    text, keyboard = render_quarantine()
    await safe_reply(update, text, parse_mode=None, reply_markup=keyboard)


async def cmd_guardstats(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await require_owner(update, "guardstats"):
        return
    stats = abuse_guard.stats()
    counters = stats["counters"]
    lines = [
        "🛡 Anti-Harassment Guard",
        "",
        f"未验证拦截：{counters.get('unverified_blocked', 0)}",
        f"验证通过 / 失败：{counters.get('challenges_passed', 0)} / {counters.get('challenges_failed', 0)}",
        f"隔离（待处理 {stats['quarantine_pending']}）：{counters.get('quarantined', 0)}",
        f"直接丢弃：{counters.get('dropped', 0)}",
        f"重复抑制：{counters.get('duplicates_suppressed', 0)}",
        f"限流：{counters.get('rate_limited', 0)}",
        f"正常转发：{counters.get('forwarded', 0)}",
        f"已知用户 / 已验证 / 可信：{stats['known_users']} / {stats['verified_users']} / {stats['trusted_users']}",
        f"摘要已发送：{counters.get('digests_sent', 0)}",
    ]
    await safe_reply(update, "\n".join(lines), parse_mode=None)


async def cmd_trust(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await require_owner(update, "trust"):
        return
    if not context.args:
        await safe_reply(update, "Usage: `/trust <uid>`")
        return
    try:
        uid = int(context.args[0])
    except ValueError:
        await safe_reply(update, "Invalid UID. Usage: `/trust <uid>`")
        return
    abuse_guard.mark_trusted(uid)
    blacklist.unban_user(uid)
    await safe_reply(update, f"✅ User `{uid}` marked verified + trusted.")


def _fmt_tags_hash(raw: Any) -> str:
    """Render tags as: #reminder #exam #CET_6."""
    if not raw:
        return ""

    tags = raw if isinstance(raw, list) else [str(raw)]
    normalized: list[str] = []
    seen: set[str] = set()

    for tag in tags:
        text = str(tag).strip()
        if not text:
            continue
        text = text.replace(" ", "_")
        if not text.startswith("#"):
            text = "#" + text
        key = text.lower()
        if key in seen:
            continue
        seen.add(key)
        normalized.append(text)

    if not normalized:
        return ""
    return " | Tags: " + " ".join(normalized)


def _append_entries(lines: list[str], title: str, empty_label: str, entries: list[dict[str, Any]], date_keys: tuple[str, ...] = ()) -> None:
    if not entries:
        lines.append(f"\n{title}: _none_")
        return

    lines.append(f"\n{title}")
    for item in entries:
        item_id = item.get("id", "?")
        item_title = item.get("title", "(no title)")
        note = item.get("note", "")
        date_value = ""
        for key in date_keys:
            if item.get(key):
                date_value = str(item.get(key))
                break

        line = f"- [`{item_id}`] **{item_title}**"
        if date_value:
            line += f" — {date_value}"
        if note:
            line += f" | {note}"
        line += _fmt_tags_hash(item.get("tags"))
        lines.append(line)


async def cmd_listall(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """List all Todo / Reminder / Days / Anniversary records. Owner only."""
    if not await require_owner(update, "listall"):
        return

    try:
        todos = task_manager.get_entries("todo")
        reminders = task_manager.get_entries("reminder")
        days = task_manager.get_entries("days")
        annis = task_manager.get_entries("annis")
    except Exception as error:  # noqa: BLE001
        log.error("Failed to list all tasks: %s", error, exc_info=error)
        await safe_reply(update, "⚠️ Failed to load stored tasks.")
        return

    lines = ["📋 **All Stored Tasks**"]
    _append_entries(lines, "✅ *Todos*", "Todos", todos)
    _append_entries(lines, "⏰ *Reminders*", "Reminders", reminders, ("datetime", "date"))
    _append_entries(lines, "📅 *Days*", "Days", days, ("date", "datetime"))
    _append_entries(lines, "🎉 *Anniversaries*", "Anniversaries", annis, ("date", "datetime"))

    for chunk in split_long_message(lines):
        await safe_reply(update, chunk)
