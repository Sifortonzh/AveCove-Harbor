"""Owner-only /chatid rendering tests.

Named test_z_* so test_recovery (which pins DATA_DIR at import time)
loads first; this module then reuses that environment via setdefault.
"""
import os
import tempfile
from types import SimpleNamespace

_data = tempfile.TemporaryDirectory()
os.environ.setdefault("DATA_DIR", _data.name)
os.environ.setdefault("OWNER_IDS", "[100]")
os.environ.setdefault("FORWARD_TO", "[100]")
os.environ.setdefault("TELEGRAM_BOT_TOKEN", "dummy")

from src.bot.commands import render_chat_id_text  # noqa: E402


def test_render_chat_id_text_for_group():
    chat = SimpleNamespace(
        id=-1001234567890,
        type="supergroup",
        title="珍藏小群",
        username=None,
    )
    text = render_chat_id_text(chat)
    assert "Chat ID: -1001234567890" in text
    assert "supergroup" in text
    assert "珍藏小群" in text


def test_render_chat_id_text_without_chat():
    assert "拿不到" in render_chat_id_text(None)


def test_render_chat_id_text_inside_topic():
    chat = SimpleNamespace(
        id=-1001234567890,
        type="supergroup",
        title="珍藏小群",
        username=None,
        is_forum=True,
    )
    message = SimpleNamespace(message_thread_id=42)
    text = render_chat_id_text(chat, message)
    assert "Chat ID: -1001234567890" in text
    assert "话题 ID (message_thread_id): 42" in text


def test_render_chat_id_text_forum_without_topic():
    chat = SimpleNamespace(
        id=-1001234567890,
        type="supergroup",
        title="珍藏小群",
        username=None,
        is_forum=True,
    )
    text = render_chat_id_text(chat, SimpleNamespace(message_thread_id=None))
    assert "话题 ID (message_thread_id)" not in text
    assert "目标话题里发 /chatid" in text
