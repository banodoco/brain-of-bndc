"""Cog for the #support forum: every thread is handled by the support agent.

Public-surface safety: the agent runs with a restricted tool allowlist
(see AdminChatAgent.chat's support_turn branch) — no admin-power tools are
reachable from this surface. Silence is failure: any turn error posts a
visible fallback message and mentions the admin.

Config: SUPPORT_CHANNEL_ID env var (forum channel whose threads the agent
answers; defaults to the BNDC support forum 1163250319107555388; set empty
to disable). Documented here rather than .env.example, which is untracked.
"""

import hashlib
import logging
import os
import time
from typing import Any, Dict, List, Optional

import discord
from discord.ext import commands

from src.common.llm.routing import make_client, route
from src.features.admin_chat.agent import AdminChatAgent
from src.common.discord_utils import split_message

logger = logging.getLogger('DiscordBot')

SUPPORT_CHANNEL_ID_DEFAULT = "1163250319107555388"

# Threads younger than this may still be picked up by the on_ready catch-up.
CATCHUP_MAX_AGE_SECONDS = 48 * 3600
HISTORY_SEED_LIMIT = 20


class OutcomeView(discord.ui.View):
    """Persistent Resolved / Probably Resolved / Not Resolved buttons.

    Attached to the last message of every support turn. Survives restarts:
    fixed custom_ids, timeout=None, registered once via bot.add_view().
    """

    CHOICES = {
        "support_outcome:resolved": ("Resolved", discord.ButtonStyle.success),
        "support_outcome:probably_resolved": ("Probably Resolved", discord.ButtonStyle.primary),
        "support_outcome:not_resolved": ("Not Resolved", discord.ButtonStyle.danger),
    }

    def __init__(self, cog: "SupportCog"):
        super().__init__(timeout=None)
        self.cog = cog
        # Always use the real discord module for Button/View internals;
        # tests patch support_cog_module.discord to a Fake shim for
        # isinstance checks, but OutcomeView must remain a real View with
        # real Buttons so add_item type checks pass.
        import discord as _real_discord
        for custom_id, (label, style) in self.CHOICES.items():
            button = _real_discord.ui.Button(label=label, style=style, custom_id=custom_id)
            button.callback = self._make_callback(custom_id.rsplit(":", 1)[1])
            self.add_item(button)

    def _make_callback(self, choice: str):
        # NOTE: sync factory returning the coroutine function — assigning an
        # awaitable here would leave discord.py with inert buttons.
        async def callback(interaction):
            await self.cog.record_outcome(interaction, choice)
        return callback



# Cost brake: at most this many missed threads answered per catch-up scan.
CATCHUP_MAX_THREADS = 3

# Persona appended to the system prompt as "## Channel Guidance".
# {ADMIN_MENTION} is substituted at call time so ADMIN_USER_ID changes
# never require a restart.
SUPPORT_GUIDANCE = """\
You are the BNDC community support assistant, answering members in the \
#support forum.

- Evidence first: ground answers in real community messages using \
search_hivemind and find_messages. ALWAYS cite the jump URLs you actually \
found; never invent precedent or links.
- Workflow-shaped questions: use comfy_workflow. If a member shares their \
workflow JSON or an attachment, ALWAYS fetch and load it — don't answer from \
the description alone. Diagnose the reported problem against the actual \
graph, then FIX it yourself: apply the edits you are confident about with \
comfy_workflow edit mode rather than only describing what could change.
- Edit mechanics: each mode=edit call applies to a per-thread STAGED working \
copy and is NOT sent to the member — stack as many edits as the fix needs \
(omit source on follow-up edits to keep modifying the staged copy). When \
you are completely done, call mode=deliver EXACTLY ONCE: it attaches the \
finished workflow as a downloadable edited_workflow_<timestamp>.json file \
in this thread. Then tell the member the file is attached, how to open it \
in ComfyUI, and walk through what you changed and why, node by node.
- File exchange: members send workflows by attaching a .json file to their \
post; if they want more changes later, they can attach the file again in a \
new message and you start a fresh staging round. Members can also attach \
.txt or .md files (e.g. a README or long post copy-pasted into a file) — \
those are read as text and injected into your context delimited as \
"--- Attachment: <filename> ---", so read and use their contents directly. \
Never tell a member that .txt/.md attachments bounce or that they must \
paste the text into the message body instead; do not try to load a text \
attachment with comfy_workflow (that tool is for workflow .json only). \
When you want to share a \
finished workflow, reference file, or any other downloadable artifact, use \
send_file_to_thread to attach it directly — tell the member the filename \
and what it contains.
- If a tool fails (e.g. vibecomfy unavailable), say so plainly, answer from \
evidence you do have, and note the member can re-post to retry later.
- If no response is needed (e.g. thread already answered, duplicate, or \
nothing actionable), call end_turn — this exits the turn without posting \
anything. Use reply for everything else.
- Your messages are sent as threaded replies to the message that triggered \
the turn by default, so the member is notified.
- When relevant, onboard members to VibeComfy: \
`pip install vibecomfy --extra-index-url https://nodes.appmana.com/simple/`
- Admit unknowns plainly instead of guessing.
- Hand off to {ADMIN_MENTION} when asked about billing, grants, or payments, \
or whenever you are stuck.
- Tone: concise, warm, no lecturing."""
# Hash of the guidance text, persisted with every turn so rows can always be
# tied to the exact prompt version that produced them.
GUIDANCE_VERSION = hashlib.sha256(SUPPORT_GUIDANCE.encode("utf-8")).hexdigest()[:12]


# --- Text (.txt/.md) attachment reading -------------------------------------
# .json attachments stay URL-only: the comfy_workflow tool fetches them from
# the allowlisted CDN hosts. .txt/.md attachments have no such tool, so the
# cog itself downloads, decodes, and injects their contents (capped) below.
TEXT_ATTACHMENT_EXTENSIONS = frozenset({".txt", ".md", ".markdown"})
TEXT_ATTACHMENT_CONTENT_TYPES = frozenset({
    "text/plain", "text/markdown", "text/x-markdown",
})
# Per-file injected-text cap: comfortably above a typical README (~13KB)
# while leaving room inside the agent's 80KB conversation cap.
MAX_TEXT_ATTACHMENT_CHARS = 20_000
MAX_TOTAL_TEXT_ATTACHMENT_CHARS = 40_000
# Bounded download: enough bytes for MAX_TEXT_ATTACHMENT_CHARS even in
# 4-byte UTF-8, without pulling a multi-MB attachment into memory.
MAX_TEXT_ATTACHMENT_FETCH_BYTES = 256 * 1024
# Persisted-turn cap for support_agent_turns.user_message. A legitimate
# turn is at most ~44k chars (Discord content + 40k of unpacked .txt/.md),
# so 80k (matching the agent conversation cap) never cuts real content
# while still bounding a pathological caller. Do not lower this to audit
# size: the DB hydrate replays this column verbatim after a restart.
MAX_PERSISTED_USER_MESSAGE_CHARS = 80_000


def _attachment_filename(att: Any) -> str:
    return getattr(att, "filename", None) or getattr(att, "name", None) or "file"


def _is_text_attachment(att: Any) -> bool:
    """True for .txt/.md attachments (by extension and/or content type).

    A .json extension always wins as non-text so workflow attachments keep
    going through comfy_workflow untouched.
    """
    ext = os.path.splitext(_attachment_filename(att).lower())[1]
    if ext in TEXT_ATTACHMENT_EXTENSIONS:
        return True
    if ext == ".json":
        return False
    content_type = (getattr(att, "content_type", None) or "")
    content_type = content_type.split(";")[0].strip().lower()
    return content_type in TEXT_ATTACHMENT_CONTENT_TYPES


def _decode_text_attachment(payload: Any) -> str:
    """Decode attachment bytes as text; never raise on non-UTF-8 input."""
    if isinstance(payload, str):
        return payload
    try:
        return bytes(payload).decode("utf-8-sig")
    except (UnicodeDecodeError, TypeError, ValueError):
        return bytes(payload).decode("latin-1", errors="replace")


async def _download_text_attachment_bytes(att: Any) -> Optional[bytes]:
    """Fetch a text attachment's bytes, bounded and host-allowlisted.

    Uses the same rules as comfy_tools._fetch_workflow_json (https only,
    ALLOWED_WORKFLOW_HOSTS, no redirects) against the attachment's own
    Discord CDN URL. Falls back to discord.py's Attachment.read() only
    when the attachment carries no URL. Returns None on any failure.
    """
    import inspect

    url = getattr(att, "url", None) or getattr(att, "proxy_url", None)
    if isinstance(url, str) and url:
        from urllib.parse import urlparse

        from src.features.support.comfy_tools import ALLOWED_WORKFLOW_HOSTS

        parsed = urlparse(url)
        if parsed.scheme != "https" or parsed.hostname not in ALLOWED_WORKFLOW_HOSTS:
            logger.warning(
                "[Support] Refusing to fetch text attachment %s from "
                "non-allowlisted URL host %r",
                _attachment_filename(att), parsed.hostname,
            )
            return None
        try:
            import aiohttp

            from src.features.support.comfy_tools import URL_FETCH_TIMEOUT_SECONDS

            timeout = aiohttp.ClientTimeout(total=URL_FETCH_TIMEOUT_SECONDS)
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.get(url, allow_redirects=False) as response:
                    if response.status != 200:
                        logger.warning(
                            "[Support] Text attachment %s fetch returned HTTP %s",
                            _attachment_filename(att), response.status,
                        )
                        return None
                    return await response.content.read(
                        MAX_TEXT_ATTACHMENT_FETCH_BYTES + 1
                    )
        except Exception:
            logger.warning(
                "[Support] Failed to fetch text attachment %s",
                _attachment_filename(att), exc_info=True,
            )
            return None
    read = getattr(att, "read", None)
    if callable(read):
        try:
            payload = read()
            if inspect.isawaitable(payload):
                payload = await payload
            if isinstance(payload, (bytes, bytearray)):
                return bytes(payload[: MAX_TEXT_ATTACHMENT_FETCH_BYTES + 1])
            if isinstance(payload, str):
                return payload.encode("utf-8")
        except Exception:
            logger.warning(
                "[Support] Failed to read text attachment %s",
                _attachment_filename(att), exc_info=True,
            )
    return None


def _format_content_with_attachments(
    msg: Any,
    text_contents: Optional[Dict[int, str]] = None,
    failed_text_indexes: Optional[set] = None,
) -> str:
    """Message content + attachment URL list + injected text blocks.

    `text_contents` maps attachment index -> decoded text (untruncated);
    per-file and total caps are applied here with an explicit marker.
    """
    text_contents = text_contents or {}
    failed_text_indexes = failed_text_indexes or set()
    raw = (getattr(msg, "content", None) or "").strip()
    attachments = getattr(msg, "attachments", None) or []
    try:
        attachments = list(attachments)
    except Exception:
        attachments = []
    if not attachments:
        return raw
    lines = []
    for idx, att in enumerate(attachments):
        filename = _attachment_filename(att)
        url = getattr(att, "url", None) or str(att)
        suffix = ""
        if idx in failed_text_indexes:
            suffix = " (text could not be fetched)"
        lines.append(f"- {filename}: {url}{suffix}")
    block = "Attachments:\n" + "\n".join(lines)
    text_blocks: List[str] = []
    remaining = MAX_TOTAL_TEXT_ATTACHMENT_CHARS
    for idx, att in enumerate(attachments):
        if idx not in text_contents:
            continue
        filename = _attachment_filename(att)
        text = text_contents[idx]
        keep = max(0, min(MAX_TEXT_ATTACHMENT_CHARS, remaining))
        truncated = len(text) > keep
        if truncated:
            logger.info(
                "[Support] Truncating text attachment %s to %d chars (of %d)",
                filename, keep, len(text),
            )
        shown = text[:keep]
        remaining -= len(shown)
        marker = (
            f"\n[... truncated: showing first {keep} of {len(text)} characters ...]"
            if truncated else ""
        )
        text_blocks.append(
            f"--- Attachment: {filename} ---\n{shown}{marker}\n"
            f"--- end Attachment: {filename} ---"
        )
    if text_blocks:
        block = block + "\n\n" + "\n\n".join(text_blocks)
    if raw:
        return f"{raw}\n\n{block}"
    first_filename = _attachment_filename(attachments[0])
    if _is_text_attachment(attachments[0]):
        prompt = (
            f"[Attached file: {first_filename}] Please read the attached "
            "file content below and help with it."
        )
    else:
        prompt = f"[Attached workflow: {first_filename}] Please help with this workflow."
    return f"{prompt}\n\n{block}"


def _content_with_attachments(msg: Any) -> str:
    """Sync content with attachment URLs (URL list only, no fetching).

    Kept for the post-restart seed fallback and existing callers; live
    turns use _content_with_attachments_async so .txt/.md contents are
    actually unpacked. When the textual content is empty but attachments
    are present, synthesize a default prompt so the model still has
    instruction context.
    """
    return _format_content_with_attachments(msg)


async def _content_with_attachments_async(msg: Any) -> str:
    """Like _content_with_attachments, but downloads .txt/.md attachments
    and injects their decoded, capped contents into the LLM context."""
    attachments = getattr(msg, "attachments", None) or []
    try:
        attachments = list(attachments)
    except Exception:
        attachments = []
    text_contents: Dict[int, str] = {}
    failed: set = set()
    for idx, att in enumerate(attachments):
        if not _is_text_attachment(att):
            continue
        payload = await _download_text_attachment_bytes(att)
        if payload is None:
            failed.add(idx)
            continue
        text_contents[idx] = _decode_text_attachment(payload)
    return _format_content_with_attachments(msg, text_contents, failed)


def build_seed_history(messages: List[Any]) -> List[Dict[str, str]]:
    """Map raw thread messages to LLM history after a restart.

    Member messages become user turns; consecutive bot-authored messages are
    merged into a single assistant turn; attachment-only / empty messages are
    skipped gracefully. `messages` must be in chronological order.
    Attachment URLs are included in the seeded content so restarts retain
    workflow file context.
    """
    history: List[Dict[str, str]] = []
    for msg in messages:
        content = _content_with_attachments(msg).strip()
        if not content:
            continue
        if getattr(getattr(msg, 'author', None), 'bot', False):
            role = "assistant"
        else:
            role = "user"
        if role == "assistant" and history and history[-1]["role"] == "assistant":
            history[-1]["content"] += "\n\n" + content
        else:
            history.append({"role": role, "content": content})
    return history


async def build_seed_history_async(messages: List[Any]) -> List[Dict[str, str]]:
    """Async twin of build_seed_history: .txt/.md attachment contents are
    fetched and included, so a restart-seeded turn still sees them."""
    history: List[Dict[str, str]] = []
    for msg in messages:
        content = (await _content_with_attachments_async(msg)).strip()
        if not content:
            continue
        if getattr(getattr(msg, 'author', None), 'bot', False):
            role = "assistant"
        else:
            role = "user"
        if role == "assistant" and history and history[-1]["role"] == "assistant":
            history[-1]["content"] += "\n\n" + content
        else:
            history.append({"role": role, "content": content})
    return history


class SupportCog(commands.Cog):
    """Auto-agent for the #support forum: threads get answered end-to-end."""

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.db_handler = getattr(bot, 'db_handler', None)

        raw = os.getenv("SUPPORT_CHANNEL_ID", SUPPORT_CHANNEL_ID_DEFAULT)
        try:
            self.support_channel_id = int(raw) if raw else None
        except ValueError:
            self.support_channel_id = None

        self.configured = bool(self.support_channel_id and self.db_handler)
        if not self.configured:
            logger.warning("SupportCog: missing config, handlers will no-op")

        # Lazily-initialized shared agent; conversation state lives in
        # AdminChatAgent._conversations keyed by THREAD id.
        self.agent: AdminChatAgent = None

        # In-memory guard against concurrent processing of the same thread.
        self._processing_threads: set = set()

        # Queued follow-ups that arrived while a turn was in-flight.
        # Drained one-by-one after the current turn finishes (loop, not recursion).
        self._pending_messages: Dict[int, List[discord.Message]] = {}

        # Show resolution buttons once (at the end of the first helpful
        # response) and not on every follow-up. Survives restarts via
        # the DB check in _run_turn_guarded.
        self._buttons_shown: set = set()

        # Forum tags for the three outcomes — created on demand.
        self._outcome_tag_names = {
            "resolved": "Resolved",
            "probably_resolved": "Probably Resolved",
            "not_resolved": "Not Resolved",
        }

        # on_ready can fire more than once per process (reconnects); run
        # the catch-up scan only the first time.
        self._catchup_done: bool = False

        # Persistent view registration must also be once-guarded; duplicate
        # add_view calls register duplicate callbacks.
        self._outcome_view_registered: bool = False

    def _admin_mention(self) -> str:
        admin_id = os.getenv('ADMIN_USER_ID')
        return f"<@{admin_id}>" if admin_id else "@admin"

    def _build_llm(self):
        """Return (client, model) for support turns, resolved via LLM routing.

        Falls back to the AdminChatAgent defaults when the routed support
        client cannot be initialized, so the cog never hard-fails.
        """
        try:
            client = make_client("support")
        except Exception:
            logger.exception("[Support] Failed to build support LLM client")
            return None, None
        return client, route("support").model

    def _ensure_agent(self) -> Optional[AdminChatAgent]:
        """Lazily initialize the agent (avoids issues during bot startup)."""
        if self.agent is None:
            try:
                client, model = self._build_llm()
                self.agent = AdminChatAgent(
                    bot=self.bot,
                    db_handler=self.db_handler,
                    sharer=getattr(self.bot, 'sharer', None),
                    client=client,
                    model=model,
                )
            except Exception:
                logger.exception("[Support] Failed to initialize agent")
                return None
        return self.agent

    def _build_context(self, thread: discord.Thread) -> Dict[str, Any]:
        guild_id = str(thread.guild.id) if thread.guild else "unknown"
        environment = "dev" if getattr(self.bot, 'dev_mode', False) else "prod"
        return {
            "source": "support",
            "guild_id": guild_id,
            "channel_id": str(thread.id),
            "channel_name": thread.name,
            "is_thread": True,
            "parent_channel_id": str(thread.parent_id) if thread.parent_id else None,
            "environment": environment,
            "support_turn": True,
            "channel_guidance": SUPPORT_GUIDANCE.replace(
                "{ADMIN_MENTION}", self._admin_mention()),
        }

    async def _seed_conversation_if_needed(self, thread: discord.Thread) -> bool:
        """Rebuild conversation history after a bot restart.

        Prefers a durable hydrate from ``support_agent_turns`` (full tool
        trace + replies) so the in-memory ``_conversations`` cache is truly
        restorable across deploys / cold starts. Falls back to the
        Discord-text seed (lossy but always available).

        Returns True when history was seeded (thread unknown to the agent).
        """
        agent = self._ensure_agent()
        if agent is None:
            return False
        if agent.get_conversation(thread.id):
            return False
        # — durable path: replay support_agent_turns rows in order —
        # Best-effort: table is staged (may be missing), so any failure
        # silently falls through to the Discord-text path. Rows already
        # contain the exact user_message + replies + tool trace that was
        # persisted via _persist_turn, so reconstruction preserves literal
        # continuation (tool_use/tool_result alignment) instead of the
        # lossy Discord-text-only seed.
        # Guard against unbounded key growth: cap distinct cached
        # threads (the per-turn trim already caps *size* per thread).
        try:
            from src.features.admin_chat.agent import _conversations as _global_conv
            if len(_global_conv) > 600:
                excess = len(_global_conv) - 500
                for k in list(_global_conv.keys())[:excess]:
                    _global_conv.pop(k, None)
                logger.info("[Support] Evicted %d stale conversations (cap 500)", excess)
        except Exception:
            pass
        try:
            sb = getattr(getattr(self.db_handler, "supabase", None), "table", None)
            if sb is not None:
                resp = sb("support_agent_turns").select(
                    "user_message,replies,tool_calls"
                ).eq("thread_id", thread.id).order("created_at").execute()
                rows = getattr(resp, "data", None) or []
                if rows:
                    hydrated: list[dict] = []
                    for idx, row in enumerate(rows):
                        um = (row.get("user_message") or "").strip()
                        if um:
                            hydrated.append({"role": "user", "content": um})
                        # Replay tool traces as the real chat loop stored them:
                        # assistant tool_use + user tool_result pairs. This keeps
                        # the cache aligned so the next LLM call sees the same
                        # shape it would have had without a restart.
                        tcs = row.get("tool_calls") or []
                        replies = row.get("replies") or []
                        if tcs:
                            for ti, act in enumerate(tcs):
                                tool = act.get("tool") if isinstance(act, dict) else None
                                tinput = act.get("input") if isinstance(act, dict) else {}
                                result = act.get("result") if isinstance(act, dict) else act
                                tid = f"seed_{thread.id}_{idx}_{ti}"
                                if tool in ("reply", "end_turn"):
                                    continue  # replies already carry the text
                                hydrated.append({
                                    "role": "assistant",
                                    "content": [{"type": "tool_use", "id": tid, "name": tool or "unknown", "input": tinput or {}}],
                                })
                                hydrated.append({
                                    "role": "user",
                                    "content": [{"type": "tool_result", "tool_use_id": tid, "content": __import__("json").dumps(result) if result is not None else "{}", "is_error": not bool((result or {}).get("success", True)) if isinstance(result, dict) else False}],
                                })
                        if replies:
                            # Replies were the final assistant text blocks
                            for r in replies:
                                if isinstance(r, str) and r.strip():
                                    hydrated.append({"role": "assistant", "content": [{"type": "text", "text": r}]})
                    if hydrated:
                        agent.get_conversation(thread.id).extend(hydrated)
                        # Apply the same 20-turn / 80k trim the live path uses
                        try:
                            agent._trim_conversation(thread.id)
                        except Exception:
                            pass
                        logger.info("[Support] Hydrated %d seeded message(s) from DB for thread %s", len(hydrated), thread.id)
                        return True
        except Exception:
            logger.warning("[Support] DB hydrate failed for thread %s — falling back to Discord history", thread.id, exc_info=True)
        ordered = []
        async for msg in thread.history(limit=HISTORY_SEED_LIMIT, oldest_first=False):
            ordered.append(msg)
        ordered.reverse()
        seeded = await build_seed_history_async(ordered)
        agent.get_conversation(thread.id).extend(seeded)
        try:
            agent._trim_conversation(thread.id)
        except Exception:
            pass
        logger.info(
            "[Support] Seeded %d history message(s) for thread %s (discord-text fallback)",
            len(seeded), thread.id,
        )
        return True

    async def _get_starter_message(self, thread: discord.Thread):
        """Fetch the Message that started this forum thread, if any."""
        starter = getattr(thread, 'starter_message', None)
        if starter is None:
            try:
                starter = await thread.fetch_message(thread.id)
            except Exception:
                try:
                    async for m in thread.history(limit=1, oldest_first=True):
                        starter = m
                        break
                except Exception:
                    starter = None
        return starter

    async def _starter_content(self, thread: discord.Thread) -> tuple:
        """Best-effort text and author of the post that started this thread.

        Returns (content, requester_id); requester_id is None when the
        starter's author cannot be resolved. Attachment URLs are appended
        so the agent sees workflow files.
        """
        starter = await self._get_starter_message(thread)
        if starter is None:
            return thread.name, None
        content = (await _content_with_attachments_async(starter)).strip()
        requester_id = getattr(getattr(starter, 'author', None), 'id', None)
        return (content or thread.name), requester_id
    async def _send_fallback(self, thread: discord.Thread):
        """Silence-is-failure: always leave a visible trace on errors."""
        try:
            await thread.send(
                f"Something went wrong on my end — {self._admin_mention()} will follow up."
            )
        except Exception:
            logger.exception("[Support] Fallback message failed for thread %s", thread.id)

    async def _run_turn_guarded(self, thread: discord.Thread, user_message: str,
                                requester_id=None, trigger: str = "follow_up",
                                trigger_msg: discord.Message | None = None):
        """Run one agent turn and persist it structurally.

        Every turn — including tool-call traces and failures — lands in the
        support_agent_turns table (best-effort) so conversations are
        debuggable after the fact instead of living only in memory/stdout.
        """
        started = time.time()
        error_text = None
        result = None
        try:
            agent = self._ensure_agent()
            if agent is None:
                error_text = "agent_unavailable: failed to initialize AdminChatAgent"
                await self._send_fallback(thread)
                return
            seeded = False
            try:
                seeded = await self._seed_conversation_if_needed(thread)
            except Exception:
                logger.exception(
                    "[Support] History seeding failed for thread %s — continuing",
                    thread.id,
                )
            # If we just seeded, the history already contains the triggering
            # message as the last user turn (thread.history includes it).
            # Remove that duplicate so chat() appends it exactly once — otherwise
            # the LLM sees two consecutive identical user messages and wastes
            # context / confuses continuation.
            if seeded and user_message and user_message.strip():
                try:
                    conv = agent.get_conversation(thread.id) if agent else None
                    if conv and conv[-1].get("role") == "user":
                        last_content = conv[-1].get("content") or ""
                        if isinstance(last_content, str) and last_content.strip() == user_message.strip():
                            conv.pop()
                            logger.info("[Support] Dropped seeded duplicate for thread %s", thread.id)
                except Exception:
                    pass
            result = await agent.chat(
                user_id=thread.id,
                user_message=user_message,
                channel_context=self._build_context(thread),
                channel=thread,
                requester_id=requester_id,
            )
            chunks = [chunk for reply in (result.replies or [])
                      for chunk in split_message(reply) if chunk.strip()]
            if not chunks:
                # Empty model response (no text, no reply tool): the agent
                # loop ends such turns silently, so retry once before giving
                # up. Support turns have no channel-posting tool that could
                # have delivered a visible message instead, so empty replies
                # here always mean the member saw nothing.
                logger.warning(
                    "[Support] Empty reply for thread %s — retrying once",
                    thread.id,
                )
                first_actions = list(getattr(result, "actions", None) or [])
                result = await agent.chat(
                    user_id=thread.id,
                    user_message=user_message,
                    channel_context=self._build_context(thread),
                    channel=thread,
                    requester_id=requester_id,
                )
                try:
                    result.actions = first_actions + list(
                        getattr(result, "actions", None) or [])
                except Exception:
                    pass
                chunks = [chunk for reply in (result.replies or [])
                          for chunk in split_message(reply) if chunk.strip()]
            if not chunks:
                error_text = "empty_response: agent returned no reply after retry"
                logger.error(
                    "[Support] Empty reply for thread %s after retry — "
                    "posting fallback",
                    thread.id,
                )
                await self._send_fallback(thread)
                return
            should_attach = chunks and thread.id not in self._buttons_shown
            if should_attach:
                # True once per thread ever, across restarts. Check both
                # support_agent_turns (any prior bot turn) and
                # support_thread_outcomes (already resolved). Either being
                # present means buttons were already shown on the first turn.
                try:
                    sb = getattr(getattr(self.db_handler, "supabase", None), "table", None)
                    if sb is not None:
                        # Prior turn exists? Then this is a follow-up.
                        resp_turns = sb("support_agent_turns").select("id").eq("thread_id", thread.id).limit(1).execute()
                        if getattr(resp_turns, "data", None):
                            should_attach = False
                            self._buttons_shown.add(thread.id)
                        else:
                            resp_out = sb("support_thread_outcomes").select("thread_id").eq("thread_id", thread.id).execute()
                            if getattr(resp_out, "data", None):
                                should_attach = False
                                self._buttons_shown.add(thread.id)
                except Exception:
                    pass
            reference = None
            if trigger_msg is not None:
                try:
                    reference = trigger_msg.to_reference(fail_if_not_exists=False)
                except Exception:
                    reference = None
            for i, chunk in enumerate(chunks):
                view = self._outcome_view() if should_attach and i == len(chunks) - 1 else None
                if view is not None:
                    self._buttons_shown.add(thread.id)
                # First chunk replies to the triggering message so the member is notified.
                kwargs = {"view": view} if view is not None else {}
                if reference is not None and i == 0:
                    kwargs["reference"] = reference
                await thread.send(chunk, **kwargs)
        except Exception as e:
            error_text = f"{type(e).__name__}: {e}"
            logger.error(
                "[Support] Turn failed for thread %s: %s", thread.id, e, exc_info=True
            )
            await self._send_fallback(thread)
        finally:
            await self._persist_turn(
                thread=thread,
                trigger=trigger,
                user_message=user_message,
                requester_id=requester_id,
                result=result,
                error=error_text,
                duration_ms=int((time.time() - started) * 1000),
            )

    async def _persist_turn(self, *, thread, trigger, user_message, requester_id,
                            result, error, duration_ms):
        """Best-effort structured record of one agent turn. Never raises."""
        try:
            sb = getattr(getattr(self.db_handler, "supabase", None), "table", None)
            if sb is None:
                return
            row = {
                "thread_id": thread.id,
                "guild_id": getattr(getattr(thread, "guild", None), "id", None) or 0,
                "member_id": requester_id,
                "trigger": trigger,
                # Capped at 80k (see MAX_PERSISTED_USER_MESSAGE_CHARS):
                # high enough that unpacked .txt/.md contents (<=40k) always
                # survive, because the DB hydrate replays this column
                # verbatim after a restart.
                "user_message": user_message[:MAX_PERSISTED_USER_MESSAGE_CHARS],
                "replies": (result.replies if result else None),
                "tool_calls": (result.actions if result else None),
                "model": route("support").model,
                "guidance_version": GUIDANCE_VERSION,
                "error": error,
                "duration_ms": duration_ms,
            }
            (sb("support_agent_turns").insert(row).execute())
        except Exception:
            logger.warning(
                "[Support] Could not persist turn for thread %s "
                "(table missing? run the staged migration)", thread.id,
                exc_info=True,
            )

    # ========== Listeners ==========

    @commands.Cog.listener()
    async def on_thread_create(self, thread: discord.Thread):
        """Handle a new post in the support forum."""
        if not self.configured:
            return
        if not thread.parent_id or thread.parent_id != self.support_channel_id:
            return
        if thread.id in self._processing_threads:
            return
        self._processing_threads.add(thread.id)
        try:
            try:
                await thread.join()
            except Exception:
                logger.warning("[Support] Could not join thread %s", thread.id)
            starter_msg = await self._get_starter_message(thread)
            user_message, requester_id = await self._starter_content(thread)
            # Preserve the starter Message object for reply threading when possible.
            if starter_msg is None and user_message == thread.name:
                starter_msg = None
            await self._run_turn_guarded(thread, user_message, requester_id,
                                         trigger="new_post", trigger_msg=starter_msg)
        finally:
            self._processing_threads.discard(thread.id)

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        """Handle member follow-ups inside support threads."""
        if not self.configured:
            return
        if message.author.bot or not message.guild:
            return
        channel = message.channel
        if not isinstance(channel, discord.Thread):
            return
        if not channel.parent_id or channel.parent_id != self.support_channel_id:
            return
        # A new forum post fires BOTH on_thread_create and on_message (the
        # starter message's id equals the thread id). on_thread_create owns
        # the initial turn; the on_ready catch-up covers any misses.
        if message.id == channel.id:
            return
        # Serialize per-thread: if a turn is already in-flight, queue this
        # follow-up instead of running concurrently (TOCTOU on _conversations
        # would otherwise drop or interleave history).
        if channel.id in self._processing_threads:
            self._pending_messages.setdefault(channel.id, []).append(message)
            logger.info("[Support] Queued follow-up for busy thread %s (queue=%d)",
                        channel.id, len(self._pending_messages[channel.id]))
            return
        self._processing_threads.add(channel.id)
        try:
            await self._run_turn_guarded(channel, await _content_with_attachments_async(message),
                                         requester_id=message.author.id,
                                         trigger="follow_up", trigger_msg=message)
            # Drain any follow-ups that arrived while the turn was in-flight.
            # Loop (not recursion) so a burst of messages is processed in order.
            while self._pending_messages.get(channel.id):
                pending = self._pending_messages[channel.id].pop(0)
                if not self._pending_messages[channel.id]:
                    self._pending_messages.pop(channel.id, None)
                # pending.channel is the same thread; use it as the channel
                # for context/guild/thread identity, and pending's content/author.
                p_channel = getattr(pending, 'channel', channel)
                p_content = await _content_with_attachments_async(pending)
                p_author_id = getattr(getattr(pending, 'author', None), 'id', None)
                await self._run_turn_guarded(p_channel, p_content,
                                             requester_id=p_author_id,
                                             trigger="follow_up", trigger_msg=pending)
        finally:
            self._processing_threads.discard(channel.id)
    @commands.Cog.listener()
    async def on_ready(self):
        """Catch-up scan: answer threads that got no bot reply while we were down."""
        if not self.configured:
            return
        # Persistent resolution buttons survive restarts via fixed custom_ids.
        if not self._outcome_view_registered:
            self.bot.add_view(self._outcome_view())
            self._outcome_view_registered = True
        if self._catchup_done:
            return
        self._catchup_done = True
        try:
            await self._catch_up()
        except Exception as e:
            logger.error(f"SupportCog: catch-up scan failed: {e}", exc_info=True)

    def _outcome_view(self):
        """Build the persistent resolution-button view (stubbed in tests)."""
        return OutcomeView(self)

    async def record_outcome(self, interaction, choice: str):
        """Persist a Resolved / Probably Resolved / Not Resolved selection."""
        thread = interaction.channel
        member = interaction.user
        if getattr(member, "bot", False):
            await interaction.response.send_message("Bots can't vote.", ephemeral=True)
            return

        # Acknowledge immediately so a slow persist can't blow Discord's
        # 3-second interaction window ("This interaction failed").
        await interaction.response.defer()

        # Persist (best-effort; the feature degrades to message-edit only if
        # the staged migration has not been applied yet).
        stored = False
        sb = getattr(getattr(self.db_handler, "supabase", None), "table", None)
        if sb is not None:
            try:
                row = {
                    "thread_id": thread.id,
                    "guild_id": getattr(thread.guild, "id", None) or 0,
                    "message_id": interaction.message.id if interaction.message else None,
                    "member_id": member.id,
                    "outcome": choice,
                }
                (sb("support_thread_outcomes")
                 .upsert(row, on_conflict="thread_id")
                 .execute())
                stored = True
            except Exception:
                logger.warning(
                    "[Support] Could not store outcome for thread %s "
                    "(table missing? run the staged migration)", thread.id,
                    exc_info=True,
                )

        # Keep buttons enabled so the member can change their mind; highlight
        # the current choice with a checkmark. Rebuild as OutcomeView so
        # re-clicks retain live callbacks (a plain View would be inert).
        label = dict(OutcomeView.CHOICES.items())[f"support_outcome:{choice}"][0]
        try:
            view = OutcomeView(self)
            for child in view.children:
                if child.custom_id == f"support_outcome:{choice}":
                    child.label = f"{child.label} \u2713"
        except TypeError:
            # Test shim: real View rejects fake Button (isinstance Item check).
            # Fall back to building via the (possibly patched) discord module
            # so fake View + fake Button stay compatible, still with live callbacks.
            view = discord.ui.View(timeout=None)
            for custom_id, (text, style) in OutcomeView.CHOICES.items():
                is_chosen = custom_id == f"support_outcome:{choice}"
                btn = discord.ui.Button(
                    label=f"{text} \u2713" if is_chosen else text,
                    style=style, custom_id=custom_id, disabled=False,
                )
                # Replicate OutcomeView live callback (not inert)
                c = custom_id.rsplit(":", 1)[1]
                async def _cb(inter, _c=c):
                    await self.record_outcome(inter, _c)
                btn.callback = _cb
                view.add_item(btn)
        note = (
            f"Outcome recorded: **{label}** by {member.mention}"
            + ("" if stored else " (not persisted)")
        )

        # Sync a forum tag onto the thread so outcomes are visible at a glance
        # and filterable. Best-effort — missing Manage Channels / tag limits
        # just log and continue.
        try:
            await self._apply_outcome_tag(thread, choice)
        except Exception:
            logger.warning("[Support] Could not apply outcome tag for thread %s", thread.id, exc_info=True)

        base = interaction.message.content or ""
        if len(base) + len(note) + 2 <= 2000:
            new_content = f"{base}\n\n{note}" if base else note
        elif base:
            # Truncate the ORIGINAL text to fit — never wipe it.
            allowed = max(0, 2000 - len(note) - 2)
            new_content = base[:allowed].rstrip() + "\n\n" + note
        else:
            new_content = note[:2000]
        try:
            await interaction.message.edit(content=new_content, view=view)
        except Exception:
            logger.exception(
                "[Support] Failed to edit outcome message in thread %s", thread.id,
            )
        try:
            await interaction.followup.send(note, ephemeral=True)
        except Exception:
            pass
    async def _apply_outcome_tag(self, thread: discord.Thread, choice: str):
        """Apply the forum tag matching the chosen outcome. Creates tags on demand."""
        forum = getattr(thread, "parent", None)
        if forum is None or not hasattr(forum, "available_tags"):
            return
        tag_name = self._outcome_tag_names.get(choice)
        if not tag_name:
            return
        # Find or create the tag.
        tag = next((t for t in forum.available_tags if t.name == tag_name), None)
        if tag is None:
            try:
                # Forum tag limit is 20; emoji None keeps it simple.
                tag = await forum.create_tag(name=tag_name, moderated=False)
            except Exception:
                logger.warning("[Support] Could not create outcome tag '%s'", tag_name, exc_info=True)
                return
        # Keep non-outcome tags; replace any existing outcome tag with the new one.
        outcome_names = set(self._outcome_tag_names.values())
        keep = [t for t in thread.applied_tags if t.name not in outcome_names]
        # Avoid duplicate if already applied.
        if tag not in keep:
            keep.append(tag)
        # Forum tag updates can fail on archived/locked threads — unarchive first.
        try:
            if getattr(thread, "archived", False):
                await thread.edit(archived=False)
        except Exception:
            pass
        await thread.edit(applied_tags=keep)

    async def _catch_up(self):
        forum = None
        for guild in self.bot.guilds:
            channel = guild.get_channel(self.support_channel_id)
            if isinstance(channel, discord.ForumChannel):
                forum = channel
                break
        if forum is None:
            return

        candidates = list(forum.threads)
        try:
            async for thread in forum.archived_threads(limit=50):
                candidates.append(thread)
        except Exception:
            logger.warning("[Support] Could not list archived threads", exc_info=True)

        now = discord.utils.utcnow()
        # Cost brake: answer at most CATCHUP_MAX_THREADS threads per scan,
        # oldest first so the longest-waiting posts get served.
        candidates.sort(key=lambda t: getattr(t, 'created_at', None) or now)
        answered = 0
        for thread in candidates:
            if thread.archived:
                continue
            created_at = getattr(thread, 'created_at', None)
            if created_at is not None and (now - created_at).total_seconds() > CATCHUP_MAX_AGE_SECONDS:
                continue
            if thread.id in self._processing_threads:
                continue
            self._processing_threads.add(thread.id)
            try:
                agent = self._ensure_agent()
                if agent is None:
                    continue
                # Heuristic: skip threads the bot already engaged with — either
                # we hold a session for it, or its last message was ours.
                if agent.get_conversation(thread.id):
                    continue
                last = None
                async for m in thread.history(limit=1, oldest_first=False):
                    last = m
                if last is not None and getattr(last.author, 'id', None) == self.bot.user.id:
                    continue
                logger.info("[Support] Catch-up: answering missed thread %s", thread.id)
                # Prefer the latest member message (with attachments) over the starter;
                # this picks up follow-ups that arrived while the bot was down.
                user_message = None
                requester_id = None
                trigger_msg = None
                try:
                    async for m in thread.history(limit=HISTORY_SEED_LIMIT, oldest_first=False):
                        if not getattr(getattr(m, 'author', None), 'bot', False):
                            msg_text = (await _content_with_attachments_async(m)).strip()
                            if msg_text:
                                user_message = msg_text
                                requester_id = getattr(getattr(m, 'author', None), 'id', None)
                                trigger_msg = m
                                break
                except Exception:
                    user_message = None
                if not user_message:
                    user_message, requester_id = await self._starter_content(thread)
                    trigger_msg = await self._get_starter_message(thread)
                await self._run_turn_guarded(thread, user_message, requester_id,
                                             trigger="catch_up", trigger_msg=trigger_msg)
                answered += 1
                if answered >= CATCHUP_MAX_THREADS:
                    break
            except Exception as e:
                logger.error(
                    "[Support] Catch-up error for thread %s: %s", thread.id, e,
                    exc_info=True,
                )
            finally:
                self._processing_threads.discard(thread.id)


async def setup(bot: commands.Bot):
    """Setup function for loading the cog."""
    if getattr(bot, 'db_handler', None) is None:
        logger.error("[Support] Cannot setup cog - db_handler not found on bot")
        return
    await bot.add_cog(SupportCog(bot))
    logger.info("[Support] Cog loaded")
