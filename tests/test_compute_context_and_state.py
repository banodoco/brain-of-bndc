"""Wave 4 polish — live state injection, surface-isolated conversation keys,
cold-start forum seeding and contextual DM replies for ArtCompute.

These tests defend the conversational seams, not the money paths:

* **Live state.** Every natural-language DM turn and every forum turn carries a
  fresh ``[ArtCompute State — live from DB]`` block, prepended to the *user*
  message (never the system prompt). It reflects a ``start``/``stop`` on the
  very next turn and never carries private-key or host-secret material.
* **Surface isolation.** A DM (``-user_id``), forum thread A (``thread_A``) and
  forum thread B (``thread_B``) write three separate ``_conversations`` keys,
  while ``requester_id`` stays the real positive Discord id on every call.
* **Cold-start seeding.** An empty ``_conversations`` injects the project brief
  plus recent thread messages exactly once; a warm turn never re-seeds.
* **Contextual replies.** A stranger gets silence; a returning applicant gets a
  crisp one-liner; an active grantee keeps the full fast-path / agent flow.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any, Dict, Iterable, List, Optional
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from src.features.compute import catalog
from src.features.compute.compute_cog import (
    AVAILABLE_GPUS_LINE,
    STATE_PREFIX_HEADER,
    STATE_PREFIX_SEPARATOR,
    ComputeCog,
)

GUILD_ID = 31
GRANTEE_ID = 700002

#: A private key must never appear in a rendered state block.
CANARY = "CANARY-PRIVATE-KEY-MATERIAL-9f3c1d"
PRIVATE_KEY_BLOCK = "-----BEGIN OPENSSH PRIVATE KEY-----"

ACTIVE_GRANT = {"id": 5, "status": "active", "gpu_type": "L40S", "thread_id": 9}
SECOND_GRANT = {"id": 6, "status": "active", "gpu_type": "A100_80GB", "thread_id": 8}


# ===========================================================================
# fakes
# ===========================================================================


class _RecordingAgent:
    """An ``AdminChatAgent`` stand-in that records turns per conversation key."""

    def __init__(self) -> None:
        self.calls: List[Any] = []
        self._conversations: Dict[int, List[Dict[str, Any]]] = {}

    async def chat(
        self,
        user_id: int,
        user_message: str,
        channel_context: Optional[dict] = None,
        channel: Any = None,
        requester_id: Optional[int] = None,
    ) -> Any:
        self.calls.append(
            SimpleNamespace(
                user_id=user_id,
                user_message=user_message,
                requester_id=requester_id,
                channel_context=channel_context,
            )
        )
        # Mirror the real agent: the exact sent string is persisted per key.
        self._conversations.setdefault(int(user_id), []).append(
            {"role": "user", "content": user_message}
        )
        return SimpleNamespace(replies=["ok"], actions=[])


class _StateStore:
    """``ComputeStore`` stand-in covering the state + grant reads a turn makes."""

    def __init__(
        self,
        *,
        grants: Iterable[dict] = (),
        latest: Optional[dict] = None,
        by_thread: Optional[Dict[int, dict]] = None,
        verified: Optional[dict] = None,
    ) -> None:
        self.grants = list(grants)
        self.latest = latest
        self.by_thread = dict(by_thread or {})
        self.verified = verified
        self.calls: List[Any] = []

    async def get_active_modal_grants_for_user(self, guild_id: int, user_id: int):
        self.calls.append(("grants", guild_id, user_id))
        return list(self.grants)

    async def get_latest_grant_for_user(self, guild_id: int, user_id: int):
        self.calls.append(("latest", guild_id, user_id))
        return self.latest

    async def get_modal_grant_by_thread(self, guild_id: int, thread_id: int):
        self.calls.append(("thread", guild_id, thread_id))
        return self.by_thread.get(int(thread_id))

    async def get_latest_verified_delivery_update(
        self, guild_id: int, thread_id: int, user_id: int
    ):
        self.calls.append(("verified", guild_id, thread_id, user_id))
        return self.verified


def _balance(
    usd: float = 12.34,
    *,
    auto_micros: int = 0,
    hours: Optional[Dict[str, float]] = None,
) -> dict:
    return {
        "ok": True,
        "remaining_usd": usd,
        "remaining_usd_micros": int(usd * 1_000_000),
        "hours_by_gpu": (
            hours if hours is not None else {"L40S": 4.7, "A100_80GB": 3.2, "H100": 2.0}
        ),
        "auto_reup_headroom_usd_micros": auto_micros,
    }


class _StateService:
    """``ComputeService`` stand-in whose machine/balance move between turns."""

    def __init__(self, store, *, machine: Optional[dict] = None, balance: Optional[dict] = None):
        self.store = store
        self.machine = machine if machine is not None else {"ok": True, "active": False}
        self.balance = balance if balance is not None else _balance()
        self.calls: List[Any] = []

    async def machine_status(self, guild_id: int, user_id: int):
        self.calls.append(("status", guild_id, user_id))
        return dict(self.machine)

    async def check_balance(self, guild_id: int, user_id: int):
        self.calls.append(("balance", guild_id, user_id))
        return dict(self.balance)


def _cog(*, agent: Any = None, store: Optional[_StateStore] = None, service: Any = None):
    store = store if store is not None else _StateStore()
    service = service if service is not None else _StateService(store)
    bot = SimpleNamespace(
        get_cog=lambda name: None,
        get_user=lambda user_id: None,
        db_handler=None,
    )
    cog = ComputeCog(bot, service, guild_id=GUILD_ID)
    cog._resolve_guild_id = lambda: GUILD_ID
    if agent is not None:
        cog._admin_chat_agent = lambda: agent
    return cog, service, store


def _dm_message(content: str, *, author_id: int = GRANTEE_ID):
    channel = MagicMock(spec=discord.DMChannel)
    channel.id = 4242
    channel.send = AsyncMock()
    author = SimpleNamespace(id=author_id, bot=False, send=AsyncMock())
    return SimpleNamespace(
        id=555, content=content, author=author, channel=channel, guild=None
    )


def _hmsg(name: str, content: str, *, bot: bool = False):
    return SimpleNamespace(
        author=SimpleNamespace(name=name, display_name=name, bot=bot), content=content
    )


def _thread(thread_id: int, *, owner_id: int = GRANTEE_ID, history=()):
    """A fake forum thread. ``history`` is newest-first, as Discord yields it."""
    thread = SimpleNamespace()
    thread.id = thread_id
    thread.owner_id = owner_id
    thread.guild = SimpleNamespace(id=GUILD_ID)
    thread.send = AsyncMock()
    items = list(history)

    def history_fn(limit: int = 10, before: Any = None):
        async def _gen():
            for item in items:
                yield item

        return _gen()

    thread.history = history_fn
    return thread


def _forum_message(content: str, *, thread: Any, author_id: int = GRANTEE_ID, message_id: int = 900):
    author = SimpleNamespace(id=author_id, bot=False)
    return SimpleNamespace(
        id=message_id,
        content=content,
        author=author,
        channel=thread,
        guild=SimpleNamespace(id=GUILD_ID),
    )


# ===========================================================================
# 1. Live state
# ===========================================================================


def test_dm_turn_prefixes_live_state_and_reflects_a_start_on_the_next_turn():
    agent = _RecordingAgent()
    store = _StateStore(grants=[ACTIVE_GRANT])
    service = _StateService(
        store, machine={"ok": True, "active": False}, balance=_balance(auto_micros=3_000_000)
    )
    cog, _, _ = _cog(agent=agent, store=store, service=service)

    assert asyncio.run(cog.handle_grantee_dm(_dm_message("how am I doing?"))) is True
    first = agent.calls[-1].user_message

    assert first.startswith(STATE_PREFIX_HEADER)
    assert "Surface: DM (private)" in first
    assert "Grant: #5 (active) — L40S" in first
    assert "Balance: $12.34 | Auto re-up left: $3.00" in first
    assert "Hours left: ~4.7h L40S / ~3.2h A100_80GB / ~2.0h H100" in first
    assert "Available GPUs: T4 $0.86/h" in first
    assert "Machine: None running" in first
    # DM turns never carry the forum-only verified-progress line.
    assert "Verified progress in thread" not in first
    # The artist's own words come last, after the separator.
    assert f"\n{STATE_PREFIX_SEPARATOR}\n" in first
    assert first.rstrip().endswith("how am I doing?")
    # Live reads actually happened.
    assert ("balance", GUILD_ID, GRANTEE_ID) in service.calls
    assert ("status", GUILD_ID, GRANTEE_ID) in service.calls

    # A start happens; the very next natural-language turn must show it.
    service.machine = {
        "ok": True,
        "active": True,
        "gpu_label": "L40S (48 GB)",
        "gpu_key": "L40S",
        "state": "running",
        "hard_deadline_at": datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc),
    }
    asyncio.run(cog.handle_grantee_dm(_dm_message("still up?")))
    second = agent.calls[-1].user_message
    assert "Machine: L40S (48 GB) — deadline 2026-01-01 12:00 UTC" in second
    assert "Machine: None running" not in second


def test_forum_turn_prefixes_live_state_including_verified_progress():
    agent = _RecordingAgent()
    store = _StateStore(
        by_thread={
            111: {
                "id": 5,
                "status": "active",
                "gpu_type": "L40S",
                "thread_id": 111,
                "title": "Wave 5 render",
            }
        },
        verified={"message_id": 1},
    )
    service = _StateService(store, machine={"ok": True, "active": False})
    cog, _, _ = _cog(agent=agent, store=store, service=service)

    asyncio.run(
        cog.run_forum_compute_turn(
            _forum_message("status?", thread=_thread(111)), grant_thread_id=111
        )
    )
    msg = agent.calls[-1].user_message

    assert msg.startswith(STATE_PREFIX_HEADER)
    assert (
        "Surface: Forum thread #111 (public — never leak DM details or keys)" in msg
    )
    assert "Grant: #5 (active) — Wave 5 render" in msg
    assert "Verified progress in thread: yes" in msg


def test_forum_turn_reports_no_verified_progress_when_absent():
    agent = _RecordingAgent()
    store = _StateStore(
        by_thread={111: {"id": 5, "status": "active", "gpu_type": "L40S", "thread_id": 111}},
        verified=None,
    )
    cog, _, _ = _cog(agent=agent, store=store, service=_StateService(store))

    asyncio.run(
        cog.run_forum_compute_turn(
            _forum_message("hi", thread=_thread(111)), grant_thread_id=111
        )
    )
    assert "Verified progress in thread: no" in agent.calls[-1].user_message


def test_state_block_never_carries_key_or_host_material():
    agent = _RecordingAgent()
    store = _StateStore(grants=[ACTIVE_GRANT])
    service = _StateService(
        store,
        machine={
            "ok": True,
            "active": True,
            "gpu_label": "L40S (48 GB)",
            "gpu_key": "L40S",
            "state": "running",
            "hard_deadline_at": None,
            # Secrets that must never be rendered, even though they sit on the
            # object the state builder is handed.
            "ssh_private_key": CANARY,
            "ephemeral_private_key": CANARY,
            "ssh_host": "ac-1.modal.run",
            "ssh_port": 31111,
        },
        balance=_balance(),
    )
    cog, _, _ = _cog(agent=agent, store=store, service=service)

    asyncio.run(cog.handle_grantee_dm(_dm_message("tell me about this box")))
    msg = agent.calls[-1].user_message

    assert CANARY not in msg
    assert PRIVATE_KEY_BLOCK not in msg
    assert "PRIVATE KEY" not in msg
    assert "ac-1.modal.run" not in msg


def test_live_state_travels_in_the_turn_message_not_the_channel_context():
    agent = _RecordingAgent()
    store = _StateStore(grants=[ACTIVE_GRANT])
    cog, _, _ = _cog(agent=agent, store=store, service=_StateService(store))

    asyncio.run(cog.handle_grantee_dm(_dm_message("hello")))

    call = agent.calls[-1]
    assert STATE_PREFIX_HEADER in call.user_message
    # The trusted context is identity only — the rendered state block is not
    # smuggled into it (nor, by construction, into the system prompt).
    assert STATE_PREFIX_HEADER not in str(call.channel_context)


def test_a_failing_state_read_omits_only_that_line():
    class _FlakyStore(_StateStore):
        async def get_latest_verified_delivery_update(self, *a, **k):
            raise RuntimeError("db down")

    class _FlakyService(_StateService):
        async def check_balance(self, *a, **k):
            raise RuntimeError("db down")

    agent = _RecordingAgent()
    store = _FlakyStore(
        by_thread={111: {"id": 5, "status": "active", "gpu_type": "L40S", "thread_id": 111}}
    )
    service = _FlakyService(
        store, machine={"ok": True, "active": True, "gpu_label": "L40S (48 GB)"}
    )
    cog, _, _ = _cog(agent=agent, store=store, service=service)

    asyncio.run(
        cog.run_forum_compute_turn(
            _forum_message("hi", thread=_thread(111)), grant_thread_id=111
        )
    )
    msg = agent.calls[-1].user_message

    assert STATE_PREFIX_HEADER in msg
    assert "Balance:" not in msg
    assert "Verified progress in thread" not in msg
    assert "Machine: L40S (48 GB)" in msg  # the healthy line still renders


def test_a_broken_prefix_builder_never_blocks_the_turn():
    async def _boom(**kwargs):
        raise RuntimeError("state exploded")

    agent = _RecordingAgent()
    store = _StateStore(grants=[ACTIVE_GRANT])
    cog, _, _ = _cog(agent=agent, store=store, service=_StateService(store))
    cog._build_live_state_prefix = _boom

    assert asyncio.run(cog.handle_grantee_dm(_dm_message("hi"))) is True
    assert agent.calls[-1].user_message.startswith(STATE_PREFIX_HEADER)


# ===========================================================================
# 2. Surface isolation
# ===========================================================================


def test_dm_and_forum_threads_write_three_separate_conversation_keys():
    agent = _RecordingAgent()
    store = _StateStore(
        grants=[ACTIVE_GRANT],
        by_thread={
            111: {"id": 5, "status": "active", "gpu_type": "L40S", "thread_id": 111},
            222: {"id": 6, "status": "active", "gpu_type": "A100_80GB", "thread_id": 222},
        },
    )
    cog, _, _ = _cog(agent=agent, store=store, service=_StateService(store))

    asyncio.run(cog.handle_grantee_dm(_dm_message("hello there", author_id=GRANTEE_ID)))
    asyncio.run(
        cog.run_forum_compute_turn(
            _forum_message("thread a talk", thread=_thread(111)), grant_thread_id=111
        )
    )
    asyncio.run(
        cog.run_forum_compute_turn(
            _forum_message("thread b talk", thread=_thread(222)), grant_thread_id=222
        )
    )

    keys = [call.user_id for call in agent.calls]
    assert keys == [-GRANTEE_ID, 111, 222]
    assert len(set(keys)) == 3
    assert set(agent._conversations) == {-GRANTEE_ID, 111, 222}

    # The positive Discord id travels as requester_id on every surface.
    assert all(call.requester_id == GRANTEE_ID for call in agent.calls)

    # The histories are genuinely separate, not shared aliases.
    assert (
        agent._conversations[-GRANTEE_ID][0]["content"]
        != agent._conversations[111][0]["content"]
    )
    assert set(agent._conversations[-GRANTEE_ID][0]["content"]) != set(
        agent._conversations[222][0]["content"]
    )


# ===========================================================================
# 3. Cold-start forum seeding
# ===========================================================================


def test_cold_forum_turn_seeds_brief_and_recent_messages_exactly_once():
    agent = _RecordingAgent()
    brief = "**Wave 5 render**\n\nI need an A100 for a week of rendering."
    store = _StateStore(
        by_thread={
            111: {
                "id": 5,
                "status": "active",
                "gpu_type": "A100_80GB",
                "thread_id": 111,
                "thread_content": brief,
            }
        },
        verified=None,
    )
    cog, _, _ = _cog(agent=agent, store=store, service=_StateService(store))

    # Discord yields history newest-first.
    history = [
        _hmsg("pom", "Newest note"),
        _hmsg("pom", "Middle note"),
        _hmsg("artbot", "Oldest note", bot=True),
    ]
    thread = _thread(111, history=history)

    assert agent._conversations == {}
    asyncio.run(
        cog.run_forum_compute_turn(
            _forum_message("can you start it?", thread=thread), grant_thread_id=111
        )
    )
    first = agent.calls[-1].user_message

    assert "[Project Brief & Recent Thread Context]" in first
    assert "Wave 5 render" in first
    assert "I need an A100 for a week of rendering." in first
    assert "- artbot (bot): Oldest note" in first
    assert "- pom: Newest note" in first
    # Oldest first, and the seed sits below the state block.
    assert first.index("Oldest note") < first.index("Newest note")
    assert first.index(STATE_PREFIX_HEADER) < first.index(
        "[Project Brief & Recent Thread Context]"
    )

    # Second turn is warm: the (large) seed is not re-injected.
    asyncio.run(
        cog.run_forum_compute_turn(
            _forum_message("and stop it", thread=thread), grant_thread_id=111
        )
    )
    second = agent.calls[-1].user_message
    assert "[Project Brief & Recent Thread Context]" not in second
    assert "I need an A100 for a week of rendering." not in second
    assert "- pom: Newest note" not in second
    # Live state is still present on the warm turn.
    assert second.startswith(STATE_PREFIX_HEADER)
    assert "Machine: None running" in second


def test_cold_seed_survives_an_unavailable_history():
    agent = _RecordingAgent()
    store = _StateStore(
        by_thread={
            111: {
                "id": 5,
                "status": "active",
                "gpu_type": "L40S",
                "thread_id": 111,
                "thread_content": "**Brief**\n\nScope here.",
            }
        }
    )
    cog, _, _ = _cog(agent=agent, store=store, service=_StateService(store))
    thread = _thread(111, history=[])
    del thread.history  # channel.history unavailable

    asyncio.run(
        cog.run_forum_compute_turn(
            _forum_message("hi", thread=thread), grant_thread_id=111
        )
    )
    msg = agent.calls[-1].user_message
    assert "[Project Brief & Recent Thread Context]" in msg
    assert "Scope here." in msg
    assert "Recent thread messages" not in msg


def test_a_brand_new_forum_thread_with_nothing_to_seed_skips_the_section():
    agent = _RecordingAgent()
    store = _StateStore(by_thread={}, verified=None)
    cog, _, _ = _cog(agent=agent, store=store, service=_StateService(store))

    asyncio.run(
        cog.run_forum_compute_turn(
            _forum_message("first post", thread=_thread(111)), grant_thread_id=111
        )
    )
    msg = agent.calls[-1].user_message
    assert "[Project Brief & Recent Thread Context]" not in msg
    assert msg.startswith(STATE_PREFIX_HEADER)
    assert "Machine: None running" in msg


# ===========================================================================
# 4. Contextual DM replies for non-active applicants
# ===========================================================================


def test_total_stranger_gets_silence():
    store = _StateStore(grants=[], latest=None)
    cog, service, _ = _cog(agent=_RecordingAgent(), store=store, service=_StateService(store))
    message = _dm_message("hello")

    handled = asyncio.run(cog.handle_grantee_dm(message))

    assert handled is False
    assert message.channel.send.await_count == 0
    assert message.author.send.await_count == 0
    assert service.calls == []


@pytest.mark.parametrize("status", ["reviewing", "needs_info", "needs_review"])
def test_open_applicant_gets_one_line_with_a_thread_link(status):
    agent = _RecordingAgent()
    store = _StateStore(
        grants=[],
        latest={"status": status, "thread_id": 777, "grant_mode": "modal_compute"},
    )
    service = _StateService(store)
    cog, _, _ = _cog(agent=agent, store=store, service=service)
    message = _dm_message("hi")

    handled = asyncio.run(cog.handle_grantee_dm(message))

    assert handled is True
    assert message.channel.send.await_count == 1
    text = message.channel.send.await_args.args[0]
    assert status in text
    assert f"https://discord.com/channels/{GUILD_ID}/777" in text
    assert agent.calls == []  # never reaches the LLM
    assert service.calls == []  # and never touches compute state reads


@pytest.mark.parametrize("status", ["completed", "rejected", "cancelled"])
def test_finished_applicant_is_pointed_back_to_the_intake_channel(status):
    store = _StateStore(grants=[], latest={"status": status, "thread_id": 777})
    cog, _, _ = _cog(agent=_RecordingAgent(), store=store, service=_StateService(store))
    message = _dm_message("can I get a gpu?")

    handled = asyncio.run(cog.handle_grantee_dm(message))

    assert handled is True
    assert message.channel.send.await_count == 1
    text = message.channel.send.await_args.args[0]
    assert "#art-compute" in text


@pytest.mark.parametrize("status", ["awaiting_wallet", "payment_requested", "paid"])
def test_legacy_sol_applicants_are_left_untouched(status):
    latest = {"status": status, "thread_id": 777, "grant_mode": "legacy_sol"}
    store = _StateStore(grants=[], latest=latest)
    cog, _, _ = _cog(agent=_RecordingAgent(), store=store, service=_StateService(store))
    message = _dm_message("hello")

    handled = asyncio.run(cog.handle_grantee_dm(message))

    assert handled is False
    assert message.channel.send.await_count == 0
    assert message.author.send.await_count == 0


def test_legacy_sol_status_is_honoured_even_without_a_mode_field():
    store = _StateStore(grants=[], latest={"status": "awaiting_wallet", "thread_id": 1})
    cog, _, _ = _cog(agent=_RecordingAgent(), store=store, service=_StateService(store))

    assert asyncio.run(cog.handle_grantee_dm(_dm_message("x"))) is False


def test_active_grantee_keeps_the_fast_path_and_then_the_agent_flow():
    agent = _RecordingAgent()
    store = _StateStore(grants=[ACTIVE_GRANT])
    service = _StateService(store)
    cog, _, _ = _cog(agent=agent, store=store, service=service)

    # Deterministic fast path: answered without the agent.
    fast = _dm_message("status")
    assert asyncio.run(cog.handle_grantee_dm(fast)) is True
    assert service.calls == [("status", GUILD_ID, GRANTEE_ID)]
    assert agent.calls == []

    # Natural language reaches the agent, keyed to the DM surface.
    service.calls.clear()
    nl = _dm_message("what can this machine actually do?")
    assert asyncio.run(cog.handle_grantee_dm(nl)) is True
    assert len(agent.calls) == 1
    assert agent.calls[0].user_id == -GRANTEE_ID
    assert agent.calls[0].requester_id == GRANTEE_ID
    assert STATE_PREFIX_HEADER in agent.calls[0].user_message


def test_two_grants_offer_a_choice_without_consulting_the_agent():
    store = _StateStore(grants=[ACTIVE_GRANT, SECOND_GRANT])
    cog, _, _ = _cog(agent=_RecordingAgent(), store=store, service=_StateService(store))
    message = _dm_message("start")

    assert asyncio.run(cog.handle_grantee_dm(message)) is True
    text = message.channel.send.await_args.args[0]
    assert "more than one ArtCompute grant" in text


def test_a_dm_never_reads_a_public_thread_seed():
    """A cold forum thread's brief must not bleed into the private DM."""
    agent = _RecordingAgent()
    store = _StateStore(
        grants=[ACTIVE_GRANT],
        by_thread={
            111: {
                "id": 5,
                "status": "active",
                "gpu_type": "L40S",
                "thread_id": 111,
                "thread_content": "**Secret project**\n\nConfidential scope.",
            }
        },
    )
    cog, _, _ = _cog(agent=agent, store=store, service=_StateService(store))

    asyncio.run(
        cog.run_forum_compute_turn(
            _forum_message("kick it off", thread=_thread(111)), grant_thread_id=111
        )
    )
    asyncio.run(cog.handle_grantee_dm(_dm_message("and for me?", author_id=GRANTEE_ID)))

    dm_message = agent.calls[-1].user_message
    assert "Confidential scope." not in dm_message
    assert "[Project Brief & Recent Thread Context]" not in dm_message
    assert "Surface: DM (private)" in dm_message


def test_identical_state_produces_a_byte_identical_block():
    agent = _RecordingAgent()
    store = _StateStore(grants=[ACTIVE_GRANT])
    service = _StateService(
        store,
        machine={
            "ok": True,
            "active": True,
            "gpu_label": "L40S (48 GB)",
            "gpu_key": "L40S",
            "hard_deadline_at": datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc),
        },
        balance=_balance(auto_micros=1_000_000),
    )
    cog, _, _ = _cog(agent=agent, store=store, service=service)

    async def _prefix():
        return await cog._build_live_state_prefix(
            guild_id=GUILD_ID, user_id=GRANTEE_ID, surface="dm", grants=[ACTIVE_GRANT]
        )

    first = asyncio.run(_prefix())
    second = asyncio.run(_prefix())
    assert first == second
    # Golden shape — the block is previewable and stable across turns.
    assert first.splitlines() == [
        STATE_PREFIX_HEADER,
        "Surface: DM (private)",
        "Grant: #5 (active) — L40S",
        "Balance: $12.34 | Auto re-up left: $1.00",
        "Hours left: ~4.7h L40S / ~3.2h A100_80GB / ~2.0h H100",
        AVAILABLE_GPUS_LINE,
        "Machine: L40S (48 GB) — deadline 2026-01-01 12:00 UTC",
    ]


def test_live_state_block_advertises_every_catalog_gpu():
    """The agent must always see all launch SKUs — even before a balance read."""
    agent = _RecordingAgent()
    store = _StateStore(grants=[ACTIVE_GRANT])
    cog, _, _ = _cog(agent=agent, store=store, service=_StateService(store))

    prefix = asyncio.run(
        cog._build_live_state_prefix(
            guild_id=GUILD_ID, user_id=GRANTEE_ID, surface="dm", grants=[ACTIVE_GRANT]
        )
    )

    available = next(
        line for line in prefix.splitlines() if line.startswith("Available GPUs:")
    )
    for spec in catalog.list_enabled_gpus():
        if spec.is_rescue:
            continue
        assert f"{spec.key} ${spec.rate_usd_per_hour:.2f}/h" in available
    # The unmetered rescue SKU is never offered to the model, and the list runs
    # cheapest-first so the block reads identically on every turn.
    assert "RESCUE_CPU" not in available
    assert available.index("T4 ") < available.index("B200 ")


def test_hours_left_line_covers_every_gpu_the_balance_knows():
    hours = {
        spec.key: 10.0 for spec in catalog.list_enabled_gpus() if not spec.is_rescue
    }
    text = ComputeCog._balance_text({"remaining_usd": 100.0, "hours_by_gpu": hours})

    for key in hours:
        assert f"`{key}`" in text
    assert "RESCUE_CPU" not in text
    # Catalog order (cheapest first) so the table is stable and scannable.
    assert text.index("`T4`") < text.index("`B200`")


def test_latest_grant_falls_back_to_grant_history_when_the_store_lacks_the_helper():
    """A store predating ``get_latest_grant_for_user`` still answers correctly."""

    class _LegacyStore:
        async def get_active_modal_grants_for_user(self, guild_id, user_id):
            return []

    class _Db:
        def get_grant_history_for_applicant(self, applicant_id, guild_id=None):
            return [{"status": "needs_info", "thread_id": 888}]

    bot = SimpleNamespace(
        get_cog=lambda name: None, get_user=lambda uid: None, db_handler=_Db()
    )
    cog = ComputeCog(bot, _StateService(_LegacyStore()), guild_id=GUILD_ID)
    cog._resolve_guild_id = lambda: GUILD_ID
    cog._admin_chat_agent = lambda: _RecordingAgent()

    message = _dm_message("hi")
    handled = asyncio.run(cog.handle_grantee_dm(message))

    assert handled is True
    assert message.channel.send.await_count == 1
    assert (
        f"https://discord.com/channels/{GUILD_ID}/888"
        in message.channel.send.await_args.args[0]
    )
