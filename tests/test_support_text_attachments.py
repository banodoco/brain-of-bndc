"""Tests for .txt/.md attachment reading in the support cog.

A member attaching a long post as message.txt / README.md must have its
contents unpacked into the LLM context (delimited, capped), while .json
workflow attachments keep their URL-only comfy_workflow behaviour.
The HTTP layer is faked offline, mirroring test_support_workflow.py.
"""
import sys
import types
from types import SimpleNamespace

import pytest

import src.features.support.support_cog as support_cog_module
from src.features.support.support_cog import (
    MAX_TEXT_ATTACHMENT_CHARS,
    _content_with_attachments,
    _content_with_attachments_async,
    _is_text_attachment,
)

pytestmark = pytest.mark.anyio

CDN = "https://cdn.discordapp.com/attachments/1/2"


def _attachment(filename, *, content_type=None, body=b""):
    """Fake discord.Attachment; body is served via its async read() if set,
    otherwise via the fake aiohttp layer keyed by URL."""
    att = SimpleNamespace(
        filename=filename,
        url=f"{CDN}/{filename}",
        content_type=content_type,
    )
    return att


def _msg(content="", attachments=()):
    return SimpleNamespace(
        content=content,
        attachments=list(attachments),
        author=SimpleNamespace(bot=False, id=42),
    )


def _install_fake_aiohttp(monkeypatch, bodies, status=200):
    """Swap aiohttp for an offline fake serving `bodies` by URL suffix."""
    class FakeContent:
        def __init__(self, payload):
            self._payload = payload

        async def read(self, n):
            return self._payload[:n]

    class FakeGet:
        def __init__(self, response):
            self._response = response

        async def __aenter__(self):
            return self._response

        async def __aexit__(self, *exc):
            return False

    calls = {}

    class FakeSession:
        def __init__(self, timeout=None):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        def get(self, url, allow_redirects=True):
            calls["url"] = url
            calls["allow_redirects"] = allow_redirects
            payload = bodies.get(url.rsplit("/", 1)[-1], b"")
            response = SimpleNamespace(status=status)
            response.content = FakeContent(payload)
            return FakeGet(response)

    fake = types.ModuleType("aiohttp")
    fake.ClientTimeout = lambda **kwargs: kwargs
    fake.ClientSession = FakeSession
    fake.ClientError = Exception
    monkeypatch.setitem(sys.modules, "aiohttp", fake)
    return calls


class TestIsTextAttachment:
    def test_txt_and_md_extensions(self):
        assert _is_text_attachment(_attachment("message.txt"))
        assert _is_text_attachment(_attachment("README.md"))
        assert _is_text_attachment(_attachment("notes.markdown"))
        assert _is_text_attachment(_attachment("README.MD"))

    def test_content_type_fallback(self):
        assert _is_text_attachment(
            _attachment("download", content_type="text/plain; charset=utf-8"))
        assert _is_text_attachment(
            _attachment("download", content_type="text/x-markdown"))

    def test_json_is_never_text(self):
        assert not _is_text_attachment(
            _attachment("workflow.json", content_type="text/plain"))
        assert not _is_text_attachment(_attachment("image.png"))


async def test_txt_attachment_content_is_unpacked(monkeypatch):
    body = b"# RAMP\nReference Attention Mass Partitioning notes."
    _install_fake_aiohttp(monkeypatch, {"message.txt": body})
    msg = _msg("what do you think of this?", [_attachment("message.txt")])

    content = await _content_with_attachments_async(msg)

    assert "what do you think of this?" in content
    assert "--- Attachment: message.txt ---" in content
    assert "Reference Attention Mass Partitioning notes." in content
    assert "--- end Attachment: message.txt ---" in content


async def test_md_attachment_content_is_unpacked(monkeypatch):
    _install_fake_aiohttp(
        monkeypatch, {"README.md": b"# RAMP\nper-reference strength for H3"})
    msg = _msg("", [_attachment("README.md", content_type="text/markdown")])

    content = await _content_with_attachments_async(msg)

    assert "[Attached file: README.md]" in content
    assert "per-reference strength for H3" in content


async def test_oversized_txt_is_truncated_with_marker(monkeypatch):
    oversized = b"x" * (MAX_TEXT_ATTACHMENT_CHARS + 5000)
    _install_fake_aiohttp(monkeypatch, {"big.txt": oversized})
    msg = _msg("read this", [_attachment("big.txt")])

    content = await _content_with_attachments_async(msg)

    assert "[... truncated: showing first %d of %d characters ...]" % (
        MAX_TEXT_ATTACHMENT_CHARS, MAX_TEXT_ATTACHMENT_CHARS + 5000) in content
    # Injected body stays within the per-file cap (plus delimiters/marker).
    body = content.split("--- Attachment: big.txt ---\n", 1)[1].split("\n[... truncated:", 1)[0]
    assert len(body) == MAX_TEXT_ATTACHMENT_CHARS


async def test_non_utf8_bytes_do_not_crash(monkeypatch):
    _install_fake_aiohttp(monkeypatch, {"latin.txt": b"caf\xe9 \xff\xfe text"})
    msg = _msg("read", [_attachment("latin.txt")])

    content = await _content_with_attachments_async(msg)

    assert "--- Attachment: latin.txt ---" in content
    assert "text" in content


async def test_bom_prefixed_utf8_decodes_cleanly(monkeypatch):
    _install_fake_aiohttp(monkeypatch, {"bom.txt": b"\xef\xbb\xbfhello"})
    msg = _msg("read", [_attachment("bom.txt")])

    content = await _content_with_attachments_async(msg)

    assert "\ufeffhello" not in content
    assert "hello" in content


async def test_json_attachment_unchanged_url_only(monkeypatch):
    calls = _install_fake_aiohttp(monkeypatch, {"workflow.json": b"{}"})
    msg = _msg("", [_attachment("workflow.json", content_type="application/json")])

    content = await _content_with_attachments_async(msg)

    # Still just the URL for comfy_workflow; no download, no text block.
    assert "workflow.json: %s/workflow.json" % CDN in content
    assert "[Attached workflow: workflow.json]" in content
    assert "--- Attachment:" not in content
    assert "url" not in calls  # never fetched


async def test_message_without_attachments_unchanged(monkeypatch):
    _install_fake_aiohttp(monkeypatch, {})
    msg = _msg("just a question", [])

    assert await _content_with_attachments_async(msg) == "just a question"
    assert _content_with_attachments(msg) == "just a question"


async def test_disallowed_host_is_refused(monkeypatch):
    _install_fake_aiohttp(monkeypatch, {"message.txt": b"secret"})
    att = _attachment("message.txt")
    att.url = "https://internal.service.local/message.txt"
    msg = _msg("read", [att])

    content = await _content_with_attachments_async(msg)

    assert "secret" not in content
    assert "(text could not be fetched)" in content


async def test_fetch_uses_allowlisted_cdn_without_redirects(monkeypatch):
    calls = _install_fake_aiohttp(monkeypatch, {"a.txt": b"hi"})
    msg = _msg("read", [_attachment("a.txt")])

    await _content_with_attachments_async(msg)

    assert calls["url"].startswith("https://cdn.discordapp.com/")
    assert calls["allow_redirects"] is False


async def test_failed_fetch_degrades_to_url_note(monkeypatch):
    _install_fake_aiohttp(monkeypatch, {}, status=404)
    msg = _msg("read", [_attachment("message.txt")])

    content = await _content_with_attachments_async(msg)

    assert "(text could not be fetched)" in content
    assert "--- Attachment:" not in content


def test_guidance_says_text_attachments_are_read():
    guidance = support_cog_module.SUPPORT_GUIDANCE
    assert ".txt or .md files" in guidance
    assert "Never tell a member that .txt/.md attachments bounce" in guidance
