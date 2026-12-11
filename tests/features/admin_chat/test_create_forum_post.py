"""Tests for creating forum posts from admin chat.

Forum channels (e.g. #admin) cannot accept plain messages, so chat needs a
dedicated path: the create_forum_post tool, and send_message routing forum
targets there instead of failing on channel.send().
"""

from __future__ import annotations

from types import SimpleNamespace

import discord
import pytest

from src.features.admin_chat import agent as admin_agent
from src.features.admin_chat.tools import (
    TOOLS,
    execute_create_forum_post,
    execute_send_message,
    execute_tool,
)


class FakeTag:
    def __init__(self, name):
        self.name = name


class FakeForumChannel:
    id = 999
    type = discord.ChannelType.forum

    def __init__(self, available_tags=()):
        self.available_tags = list(available_tags)
        self.created = []

    async def create_thread(self, **kwargs):
        self.created.append(kwargs)
        thread = SimpleNamespace(
            id=111,
            jump_url="https://discord.com/channels/1/999/111",
        )
        message = SimpleNamespace(
            id=222,
            jump_url="https://discord.com/channels/1/999/222",
        )
        return SimpleNamespace(thread=thread, message=message)

    async def send(self, *args, **kwargs):  # pragma: no cover - must not be called
        raise AssertionError("plain send must not be used on a forum channel")


class FakeTextChannel:
    id = 888
    type = discord.ChannelType.text

    def __init__(self):
        self.sent = []

    async def send(self, content, **kwargs):
        self.sent.append((content, kwargs))
        return SimpleNamespace(
            id=333,
            jump_url="https://discord.com/channels/1/888/333",
        )


class FakeBot:
    def __init__(self, channels):
        self._channels = channels

    def get_channel(self, channel_id):
        return self._channels.get(channel_id)

    async def fetch_channel(self, channel_id):
        return self._channels[channel_id]


@pytest.mark.asyncio
async def test_create_forum_post_creates_thread_with_title_and_content():
    forum = FakeForumChannel()
    result = await execute_create_forum_post(
        FakeBot({999: forum}),
        {"channel_id": "999", "title": "Warning about AK", "content": "Please stop."},
    )

    assert result["success"] is True
    assert result["thread_id"] == "111"
    assert result["message_id"] == "222"
    assert result["jump_url"] == "https://discord.com/channels/1/999/222"
    assert forum.created == [{"name": "Warning about AK", "content": "Please stop."}]


@pytest.mark.asyncio
async def test_create_forum_post_resolves_tags_case_insensitively():
    tag = FakeTag("Alert")
    forum = FakeForumChannel(available_tags=[tag])
    result = await execute_create_forum_post(
        FakeBot({999: forum}),
        {
            "channel_id": "999",
            "title": "Hi",
            "content": "Body",
            "tag_names": ["alert"],
        },
    )

    assert result["success"] is True
    assert forum.created[0]["applied_tags"] == [tag]


@pytest.mark.asyncio
async def test_create_forum_post_rejects_unknown_tag_without_posting():
    forum = FakeForumChannel(available_tags=[FakeTag("Alert")])
    result = await execute_create_forum_post(
        FakeBot({999: forum}),
        {
            "channel_id": "999",
            "title": "Hi",
            "content": "Body",
            "tag_names": ["Nope"],
        },
    )

    assert result["success"] is False
    assert "Unknown forum tag" in result["error"]
    assert forum.created == []


@pytest.mark.asyncio
async def test_create_forum_post_rejects_text_channel():
    text = FakeTextChannel()
    result = await execute_create_forum_post(
        FakeBot({888: text}),
        {"channel_id": "888", "title": "Hi", "content": "Body"},
    )

    assert result["success"] is False
    assert "not a forum channel" in result["error"]
    assert "send_message" in result["error"]


@pytest.mark.asyncio
async def test_create_forum_post_requires_title_content_and_short_title():
    forum = FakeForumChannel()
    bot = FakeBot({999: forum})

    missing_title = await execute_create_forum_post(
        bot, {"channel_id": "999", "title": "", "content": "Body"}
    )
    missing_content = await execute_create_forum_post(
        bot, {"channel_id": "999", "title": "Hi", "content": ""}
    )
    long_title = await execute_create_forum_post(
        bot, {"channel_id": "999", "title": "x" * 101, "content": "Body"}
    )

    assert missing_title["success"] is False
    assert missing_content["success"] is False
    assert long_title["success"] is False
    assert "100" in long_title["error"]
    assert forum.created == []


@pytest.mark.asyncio
async def test_send_message_to_forum_without_title_points_at_create_forum_post():
    forum = FakeForumChannel()
    result = await execute_send_message(
        FakeBot({999: forum}),
        {"channel_id": "999", "content": "Please stop."},
    )

    assert result["success"] is False
    assert "forum channel" in result["error"]
    assert "create_forum_post" in result["error"]
    assert forum.created == []


@pytest.mark.asyncio
async def test_send_message_with_title_creates_forum_post():
    forum = FakeForumChannel()
    result = await execute_send_message(
        FakeBot({999: forum}),
        {"channel_id": "999", "title": "Warning", "content": "Please stop."},
    )

    assert result["success"] is True
    assert result["thread_id"] == "111"
    assert forum.created == [{"name": "Warning", "content": "Please stop."}]


@pytest.mark.asyncio
async def test_send_message_to_text_channel_still_sends_plain_message():
    text = FakeTextChannel()
    result = await execute_send_message(
        FakeBot({888: text}),
        {"channel_id": "888", "content": "Hello"},
    )

    assert result["success"] is True
    assert result["message_id"] == "333"
    assert text.sent == [("Hello", {})]


@pytest.mark.asyncio
async def test_execute_tool_dispatches_create_forum_post():
    forum = FakeForumChannel()
    result = await execute_tool(
        "create_forum_post",
        {"channel_id": "999", "title": "Hi", "content": "Body"},
        FakeBot({999: forum}),
        db_handler=None,
        sharer=None,
    )

    assert result["success"] is True
    assert forum.created == [{"name": "Hi", "content": "Body"}]


def test_create_forum_post_tool_schema_is_registered():
    tool = next(t for t in TOOLS if t["name"] == "create_forum_post")
    assert tool["input_schema"]["required"] == ["channel_id", "title", "content"]


def test_agent_knows_about_create_forum_post():
    assert "create_forum_post" in admin_agent._CHANNEL_POSTING_TOOLS
    assert "create_forum_post(channel_id, title, content" in admin_agent.SYSTEM_PROMPT
