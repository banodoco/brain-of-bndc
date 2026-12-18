"""ArtCompute compute cog (Wave 3): the Discord surface for Modal compute grants.

This cog is the only place where compute state becomes *discord-shaped*. It
never decides money: every reservation, settlement, refusal and rotation goes
through :class:`~src.features.compute.service.ComputeService`, and every
delivery goes through :mod:`src.features.compute.dm`.

It owns five things:

1. **Persistent views.** ``register_compute_views`` is called once on startup so
   the approve/reject, credential-recovery and idle-stop buttons survive a
   restart (safe and idempotent across reconnects).
2. **Four background loops** (settlement 60s, orphan sweep 5m, idle reminder
   15m, lagged-billing reconcile 60m). Each wraps its call in ``try/except`` so
   an unexpected error logs loudly and never kills the loop. None of them is
   ever disabled by ``COMPUTE_ADMISSIONS_ENABLED`` — that flag gates *new*
   spend only, so metering, settlement, stop, kill and rescue keep working.
3. **A deterministic DM fast-path.** A grantee can type ``status``, ``balance``,
   ``stop``, ``kill``, ``rescue``, ``start [gpu]`` or ``set my ssh key <key>``
   and get an exact answer with no model in the loop. Anything else falls
   through to the shared ``AdminChatAgent`` compute turn. With no *live* grant,
   the caller's most recent application is answered contextually; a stranger
   with no grant at all — and the legacy SOL lane — are ignored silently, so the
   DM surface never spams strangers.
4. **Live state + isolated surfaces.** Every natural-language turn (DM or forum)
   is prefixed with a compact ``[ArtCompute State — live from DB]`` block built
   from current reads — never the system prompt, so the provider prefix cache is
   preserved. Conversations are keyed by surface (a DM under ``-user_id``, each
   forum thread under its thread id) so a public thread never reads a private
   DM, and a cold forum turn is seeded once with the project brief.
5. **Slash commands** (``/compute …`` plus four admin-only controls).

SECURITY: SSH private keys are consumed exactly once from a
``StartMachineResult`` and only ever handed to :func:`dm.deliver_ssh_handoff`.
They never enter the LLM, turn history, the database, or a log line.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import sys
from collections.abc import MutableMapping
from typing import Any, Awaitable, Callable, Dict, List, Mapping, Optional, Tuple

import discord
from discord import app_commands
from discord.ext import commands, tasks

from src.features.compute import catalog
from src.features.compute import dm as compute_dm
from src.features.compute import views as compute_views
from src.features.compute.metering import (
    TERMINATION_FAILED,
    TERMINATION_PREEMPTED,
    TERMINATION_SPEND_LIMIT,
    TERMINATION_TIMEOUT,
    ComputeReconciler,
)
from src.features.compute.service import ComputeError, parse_ts
from src.features.compute.tools_compute import LAUNCH_GPU_TYPES

logger = logging.getLogger("DiscordBot")

_MICROS_PER_USD = 1_000_000

#: Fallback channel for operator alerts when the admin DM is closed. A channel
#: id (not a mention) so the alert is never gated on a role ping.
ADMIN_FALLBACK_CHANNEL_ENV_VAR = "ADMIN_FALLBACK_CHANNEL_ID"

#: Loop cadences. Deliberately independent of ``COMPUTE_ADMISSIONS_ENABLED``.
_SETTLEMENT_INTERVAL_SECONDS = 60
_ORPHAN_SWEEP_INTERVAL_MINUTES = 5
_IDLE_REMINDER_INTERVAL_MINUTES = 15
_LAGGED_BILLING_INTERVAL_MINUTES = 60

#: Soft cap on per-user DM locks so a long-lived process cannot grow unbounded.
_MAX_USER_LOCKS = 2048

_COMPUTE_DM_HELP = (
    "ArtCompute \u2014 what I understand here (case-insensitive):\n"
    "\u2022 `start` \u2014 launch a machine (add a GPU: `start a100`)\n"
    "\u2022 `status` \u2014 what your machine is doing right now\n"
    "\u2022 `balance` \u2014 credit left and what it buys\n"
    "\u2022 `stop` \u2014 shut your machine down; your credit is kept\n"
    "\u2022 `rescue` \u2014 a free 30-minute CPU machine to retrieve files\n"
    "\u2022 `set my ssh key <public key>` \u2014 save your own SSH public key\n"
    "\nAnything else, just ask in plain English."
)

_COMPUTE_AGENT_UNAVAILABLE = (
    "The compute assistant isn't available right now. You can still use the "
    "commands above (`start`, `status`, `balance`, `stop`, `rescue`)."
)
_COMPUTE_AGENT_ERROR = (
    "Something went wrong handling that. Nothing was started — please try again."
)

_START_COMMAND_RE = re.compile(
    r"^start(?:\s+(?:gpu\s+)?(?P<gpu>.+?))?\s*$", re.IGNORECASE
)
_SET_KEY_COMMAND_RE = re.compile(
    r"^set\s+(?:my\s+)?ssh\s+key\s+(?P<key>\S.*)$", re.IGNORECASE | re.DOTALL
)

_SIMPLE_COMMANDS = {
    "status": "status",
    "machine": "status",
    "machine status": "status",
    "state": "status",
    "balance": "balance",
    "credit": "balance",
    "credits": "balance",
    "funds": "balance",
    "stop": "stop",
    "shutdown": "stop",
    "shut down": "stop",
    "kill": "kill",
    "rescue": "rescue",
    "help": "help",
    "commands": "help",
    "?": "help",
}


def _env_int(name: str) -> Optional[int]:
    """Read a positive-ish integer id from the environment, or ``None``."""
    raw = os.getenv(name)
    if not raw or not str(raw).strip():
        return None
    try:
        return int(str(raw).strip())
    except (TypeError, ValueError):
        return None


def _fmt_dt(value: Any) -> str:
    """Render an aware datetime (or anything else) for a Discord message."""
    try:
        return value.strftime("%Y-%m-%d %H:%M UTC")
    except (AttributeError, ValueError):
        return str(value)


def _parse_dm_command(content: str) -> Tuple[Optional[str], Optional[str]]:
    """Parse a deterministic grantee DM command.

    Returns ``(command, argument)``; ``(None, None)`` means "not a command", so
    the caller routes the message to the agent turn. GPU names may be a single
    token or a familiar multi-word spelling (``start a100 80gb``).
    """
    text = " ".join(str(content or "").split()).strip()
    if not text:
        return None, None

    lowered = text.lower()
    if lowered in _SIMPLE_COMMANDS:
        return _SIMPLE_COMMANDS[lowered], None

    match = _SET_KEY_COMMAND_RE.match(text)
    if match:
        return "set_key", match.group("key").strip()

    match = _START_COMMAND_RE.match(text)
    if match:
        gpu = (match.group("gpu") or "").strip()
        # A single token is always a (possibly wrong) GPU choice: answer with the
        # menu rather than the model. A multi-word phrase is a start command only
        # when it names a real SKU (`start a100 80gb`, `start rtx pro 6000`), so
        # ordinary prose like "start a fresh run" still reaches the agent.
        if gpu and " " in gpu and catalog.resolve_gpu_key(gpu) is None:
            return None, None
        return "start", gpu or None

    return None, None


def _canonical_gpu_key(value: Optional[str]) -> Optional[str]:
    """Map a friendly, case-insensitive GPU token onto its catalog key.

    Thin wrapper over :func:`catalog.resolve_gpu_key`: the catalog owns the
    alias table, so the DM fast-path, the slash commands and the LLM tools can
    never disagree about what ``a100`` or ``rtx6000`` means. Only known launch
    SKUs and their documented spellings resolve, so an arbitrary string can
    never be smuggled through to the service.
    """
    return catalog.resolve_gpu_key(value) if value else None


def _gpu_key(session: Mapping[str, Any]) -> Optional[str]:
    """The launch SKU key for a session, or ``None`` for rescue/unknown GPUs."""
    try:
        spec = catalog.get_gpu_spec(str(session.get("gpu_type") or ""))
    except KeyError:
        return None
    return None if spec.is_rescue else spec.key


def _about_hours(value: object) -> str:
    """Round a credit balance for display: ``2.98`` -> ``"~3h"``.

    Granularity follows how the number is read: whole hours once there are
    ten, half hours below that (so 0.98h says ``~1h``, not ``~59m``), and
    minutes only for the last stretch.
    """
    try:
        hours = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return "~?h"
    if hours >= 10:
        return f"~{round(hours)}h"
    if hours >= 0.75:
        return f"~{round(hours * 2) / 2:g}h"
    return f"~{max(1, round(hours * 60))}m"


def _gpu_label(session: Mapping[str, Any]) -> str:
    """Human label for a session's GPU (``L40S (48 GB)``, ``CPU rescue``)."""
    key = str(session.get("gpu_type") or "")
    try:
        spec = catalog.get_gpu_spec(key)
    except KeyError:
        return key or "ArtCompute"
    if spec.is_rescue:
        return "CPU rescue"
    return f"{spec.modal_gpu} ({spec.vram_gb} GB)"


# ---------------------------------------------------------------------------
# Live state block (prepended to the turn's user message, never the system
# prompt, so the static DeepSeek prefix stays cacheable)
# ---------------------------------------------------------------------------

#: Opens every compute turn's live-state block. Rendered from the database on
#: each turn and prepended to the *user* message — never the system prompt —
#: so mutable state never breaks the provider's prefix cache.
STATE_PREFIX_HEADER = "[ArtCompute State — live from DB]"

#: Delimits the injected context from the artist's own words.
STATE_PREFIX_SEPARATOR = "---"

#: Cold-start forum seeding bounds. The brief is clipped (never the whole
#: application), and only a short tail of recent thread messages is replayed.
_SEED_BRIEF_CHARS = 1000
_SEED_HISTORY_LIMIT = 10
_SEED_HISTORY_KEEP = 8
_SEED_MESSAGE_CHARS = 400

#: Every mounted launch SKU with its all-in $/hr, rendered once from the catalog
#: (cheapest first). Injected on every turn so the agent always knows exactly
#: which GPUs it can spin up — the list is static, so it is built only once.
AVAILABLE_GPUS_LINE = "Available GPUs: " + ", ".join(
    f"{spec.key} ${spec.rate_usd_per_hour:.2f}/h"
    for spec in catalog.list_enabled_gpus()
    if not spec.is_rescue
)


def _grant_title(grant: Mapping[str, Any]) -> str:
    """Best-effort human title for a grant row.

    ``grant_applications`` has no dedicated title column: the thread name is
    the first line of ``thread_content`` (``**<name>**``). Fall back to the
    GPU so the line is always populated.
    """
    title = str(grant.get("title") or "").strip()
    if title:
        return title
    content = str(grant.get("thread_content") or "").strip()
    if content:
        first = content.splitlines()[0].strip().strip("*").strip()
        if first:
            return first[:120]
    return str(grant.get("gpu_type") or "ArtCompute grant")


def _usd_text(micros: object) -> str:
    """Render micro-USD as ``$12.34``; ``None``/garbage reads as ``$0.00``."""
    try:
        return f"${int(micros or 0) / _MICROS_PER_USD:,.2f}"
    except (TypeError, ValueError):
        return "$0.00"


def _hours_text(hours: object) -> str:
    """Render an hours-of-runtime figure (``4.7h``), or ``n/a`` when unknown."""
    try:
        return f"{float(hours):.1f}h"
    except (TypeError, ValueError):
        return "n/a"


def _gpu_hours(hours_by_gpu: Mapping[str, Any], key: str) -> str:
    """Hours figure for catalog ``key`` (``"4.7h"``), or ``n/a`` when absent."""
    return _hours_text(hours_by_gpu.get(key))


def _hours_left_line(hours_by_gpu: Mapping[str, Any]) -> str:
    """``~4.7h L40S / ~3.2h A100_80GB / …`` for every enabled SKU we know.

    Iterates the catalog, so a newly added GPU appears the moment it is
    installed; a SKU the balance omits (a partial read, or a rescue-only key)
    is simply left out rather than rendered as a bogus ``n/a``.
    """
    return " / ".join(
        f"~{_gpu_hours(hours_by_gpu, spec.key)} {spec.key}"
        for spec in catalog.list_enabled_gpus()
        if not spec.is_rescue and spec.key in hours_by_gpu
    )


def _conversation_registry(agent: Any) -> Optional[MutableMapping[Any, Any]]:
    """The agent's in-memory conversation map, or ``None`` if unreadable.

    ``AdminChatAgent`` keys the module-level ``_conversations`` dict by the
    ``user_id`` it is handed. Reading it here (without importing agent internals
    into the cog's API) lets the forum surface tell a cold start from a warm
    one, so the project brief is seeded exactly once.
    """
    registry = getattr(agent, "_conversations", None)
    if isinstance(registry, MutableMapping):
        return registry
    module = sys.modules.get(getattr(type(agent), "__module__", "") or "")
    registry = getattr(module, "_conversations", None) if module is not None else None
    return registry if isinstance(registry, MutableMapping) else None


def _conversation_is_cold(agent: Any, key: int) -> bool:
    """True when ``key`` has no warm conversation yet.

    An unreadable registry is treated as warm, so a surface that cannot probe
    the agent never re-injects the (large) cold-start seed on every turn.
    """
    registry = _conversation_registry(agent)
    if registry is None:
        return False
    return key not in registry


def _clip_seed_text(text: str) -> str:
    """Collapse whitespace and clip a seeded message to a readable length."""
    collapsed = " ".join(str(text or "").split())
    if len(collapsed) <= _SEED_MESSAGE_CHARS:
        return collapsed
    return collapsed[:_SEED_MESSAGE_CHARS].rstrip() + "…"


# ---------------------------------------------------------------------------
# Notifier
# ---------------------------------------------------------------------------


class DiscordComputeNotifier:
    """``ComputeNotifier`` backed by DMs plus the artist's public grant thread.

    Every method returns ``True`` **only** when a message actually reached
    Discord. The reconciler records a warning as sent purely on that signal, so
    a silent failure means the artist is told again on the next tick — never
    that the meter believes it warned somebody it did not.
    """

    def __init__(
        self,
        bot: Any,
        *,
        store: Any = None,
        logger: Optional[logging.Logger] = None,
    ) -> None:
        self.bot = bot
        self.store = store
        self.log = logger or logging.getLogger("DiscordBot")

    # ------------------------------------------------------------- resolution

    async def _fetch_user(self, user_id: int) -> Any:
        getter = getattr(self.bot, "get_user", None)
        user = getter(int(user_id)) if callable(getter) else None
        if user is not None:
            return user
        fetcher = getattr(self.bot, "fetch_user", None)
        if not callable(fetcher):
            return None
        try:
            return await fetcher(int(user_id))
        except discord.NotFound:
            return None
        except (discord.HTTPException, discord.Forbidden) as exc:
            self.log.warning("ArtCompute notify: user fetch failed (%s)", type(exc).__name__)
            return None
        except Exception:  # noqa: BLE001 - notification must never be fatal
            return None

    async def _grant_thread_id(self, session: Mapping[str, Any]) -> Optional[int]:
        """The public grant thread for this session, or ``None``."""
        if self.store is None:
            return None
        try:
            guild_id = int(session.get("guild_id") or 0)
            user_id = int(session.get("discord_user_id") or 0)
        except (TypeError, ValueError):
            return None
        grant_id = session.get("grant_id")
        try:
            grants = list(
                await self.store.get_active_modal_grants_for_user(guild_id, user_id) or []
            )
        except Exception:  # noqa: BLE001
            self.log.warning("ArtCompute notify: grant lookup failed", exc_info=True)
            return None
        for grant in grants:
            if grant_id is not None:
                try:
                    if int(grant.get("id") or 0) != int(grant_id):
                        continue
                except (TypeError, ValueError):
                    continue
            thread_id = grant.get("thread_id")
            if thread_id is not None:
                try:
                    return int(thread_id)
                except (TypeError, ValueError):
                    continue
        return None

    async def _public_channel(self, session: Mapping[str, Any]) -> Any:
        thread_id = await self._grant_thread_id(session)
        if thread_id is None:
            return None
        getter = getattr(self.bot, "get_channel", None)
        channel = getter(thread_id) if callable(getter) else None
        if channel is not None:
            return channel
        fetcher = getattr(self.bot, "fetch_channel", None)
        if not callable(fetcher):
            return None
        try:
            return await fetcher(thread_id)
        except (discord.NotFound, discord.Forbidden, discord.HTTPException):
            return None
        except Exception:  # noqa: BLE001
            return None

    # --------------------------------------------------------------- delivery

    async def _send_to_user(self, user_id: int, text: str, *, view: Any = None) -> bool:
        user = await self._fetch_user(user_id)
        if user is None:
            return False
        try:
            if view is not None:
                await user.send(text, view=view)
            else:
                await user.send(text)
            return True
        except (discord.Forbidden, discord.HTTPException) as exc:
            self.log.warning("ArtCompute notify DM failed (%s)", type(exc).__name__)
            return False
        except Exception:  # noqa: BLE001
            self.log.warning("ArtCompute notify DM errored", exc_info=True)
            return False

    async def _send_to_channel(self, channel_id: int, text: str, *, view: Any = None) -> bool:
        getter = getattr(self.bot, "get_channel", None)
        channel = getter(int(channel_id)) if callable(getter) else None
        if channel is None:
            fetcher = getattr(self.bot, "fetch_channel", None)
            if callable(fetcher):
                try:
                    channel = await fetcher(int(channel_id))
                except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                    channel = None
                except Exception:  # noqa: BLE001
                    channel = None
        if channel is None:
            return False
        try:
            if view is not None:
                await channel.send(text, view=view)
            else:
                await channel.send(text)
            return True
        except (discord.Forbidden, discord.HTTPException) as exc:
            self.log.warning("ArtCompute notify channel post failed (%s)", type(exc).__name__)
            return False
        except Exception:  # noqa: BLE001
            self.log.warning("ArtCompute notify channel post errored", exc_info=True)
            return False

    async def _deliver(
        self, session: Mapping[str, Any], text: str, *, view: Any = None
    ) -> bool:
        """DM the artist, falling back to the public grant thread."""
        user_id = int(session.get("discord_user_id") or 0)
        if user_id and await self._send_to_user(user_id, text, view=view):
            return True
        channel = await self._public_channel(session)
        if channel is None:
            return False
        try:
            if view is not None:
                await channel.send(text, view=view)
            else:
                await channel.send(text)
            return True
        except (discord.Forbidden, discord.HTTPException) as exc:
            self.log.warning("ArtCompute notify thread post failed (%s)", type(exc).__name__)
            return False
        except Exception:  # noqa: BLE001
            return False

    # ---------------------------------------------------------------- helpers


    @staticmethod
    def _billed(detail: Mapping[str, Any]) -> Optional[str]:
        value = detail.get("final_billed_usd_micros")
        if value is None:
            return None
        try:
            return f"${int(value) / _MICROS_PER_USD:,.2f}"
        except (TypeError, ValueError):
            return None

    async def _grant_thread_link(self, session: Mapping[str, Any]) -> Optional[str]:
        """A clickable link to the artist's public grant thread, when known."""
        thread_id = await self._grant_thread_id(session)
        if thread_id is None:
            return None
        try:
            guild_id = int(session.get("guild_id") or 0)
        except (TypeError, ValueError):
            return None
        if not guild_id:
            return None
        return f"https://discord.com/channels/{guild_id}/{thread_id}"

    def _idle_stop_view(self, session: Mapping[str, Any]) -> Any:
        session_uuid = str(session.get("session_uuid") or "")
        factory = getattr(compute_views, "IdleStopView", None)
        if not session_uuid or factory is None:
            return None
        try:
            return factory(session_uuid)
        except Exception:  # noqa: BLE001 - a missing button must not lose the nudge
            self.log.warning("ArtCompute idle-stop view could not be built", exc_info=True)
            return None

    # ------------------------------------------------------- protocol methods

    async def session_terminated(
        self,
        session: Mapping[str, Any],
        *,
        reason: str,
        category: str,
        detail: Mapping[str, Any],
    ) -> bool:
        label = _gpu_label(session)
        gpu = _gpu_key(session)
        if category == TERMINATION_PREEMPTED:
            head = (
                f"\u26A0\uFE0F Modal reclaimed your {gpu or label}. Not your fault "
                "\u2014 your `/workspace` files are safe."
            )
        elif category == TERMINATION_TIMEOUT:
            head = f"\u23F1\uFE0F Your {label} machine reached its time limit and has stopped."
        elif category == TERMINATION_SPEND_LIMIT:
            head = f"\U0001F4B8 Your {label} machine ran out of credit and has stopped."
        elif category == TERMINATION_FAILED:
            head = f"\u274C Your {label} machine stopped after a platform error."
        else:
            head = f"\U0001F6D1 Your {label} machine has stopped."

        lines = [head]
        billed = self._billed(detail)
        if billed is not None:
            lines.append(f"Total billed: **{billed}**.")
        lines.append(
            "Reply `status` for detail, or "
            + (f"`start {gpu}`" if gpu else "`start`")
            + " to launch a fresh machine and resume."
        )
        return await self._deliver(session, "\n".join(lines))

    async def session_cutoff(
        self,
        session: Mapping[str, Any],
        *,
        reason: str,
        remaining_usd_micros: Optional[int],
        rescue_available: bool,
        detail: Mapping[str, Any],
    ) -> bool:
        label = _gpu_label(session)
        if reason == "deadline_reached":
            head = (
                f"\U0001F6D1 Out of time \u2014 your {label} machine reached its funded "
                "deadline and has stopped."
            )
        else:
            head = f"\U0001F6D1 Out of credit \u2014 your {label} machine has stopped."
        lines = [head]
        billed = self._billed(detail)
        if billed is not None:
            lines.append(f"Total billed: **{billed}**.")
        lines.append("Your `/workspace` files are safe.")
        if rescue_available:
            lines.append(
                "Reply `rescue` for a free 30-minute CPU machine to download them."
            )
        link = await self._grant_thread_link(session)
        if link is not None:
            lines.append(
                f"Want more GPU time? Post your progress in your grant thread: {link}"
            )
        return await self._deliver(session, "\n".join(lines))

    async def budget_warning(
        self,
        session: Mapping[str, Any],
        *,
        kind: str,
        remaining_hours: Optional[float],
        remaining_usd_micros: Optional[int],
    ) -> bool:
        label = _gpu_label(session)
        about = _about_hours(remaining_hours)
        if kind == "23h":
            text = (
                f"\u23F3 Your {label} machine has been up for about 23 hours. Modal caps "
                "machines at 24h, so it stops within the hour. `/workspace` is kept "
                "\u2014 reply `start` for a fresh one when you're ready."
            )
        elif kind == "1h":
            text = (
                f"\u23F3 **{about}** left on your {label} machine. Save anything "
                "important to `/workspace`."
            )
            link = await self._grant_thread_link(session)
            if link is not None:
                text += (
                    f" Want more time? Post your progress in your grant thread: {link}"
                )
        else:  # "3h"
            text = (
                f"\U0001F44B **{about}** of credit left on your {label} machine. "
                "Reply `stop` when you're done."
            )
        return await self._deliver(session, text)

    async def idle_reminder(self, session: Mapping[str, Any], *, idle_minutes: int) -> bool:
        label = _gpu_label(session)
        text = (
            f"\U0001F634 Your {label} machine has been idle for about {idle_minutes} "
            "minutes but is still billing. If you're done, press **Stop machine** below "
            "(or reply `stop`) to stop the meter."
        )
        return await self._deliver(session, text, view=self._idle_stop_view(session))

    async def provisioning_failed(
        self,
        session: Mapping[str, Any],
        *,
        reason: str,
        detail: Mapping[str, Any],
    ) -> bool:
        label = _gpu_label(session)
        gpu = _gpu_key(session)
        text = (
            f"\u26A0\uFE0F Your {label} machine never finished starting, so it was shut "
            "down and nothing was billed. You can "
            + (f"reply `start {gpu}`" if gpu else "reply `start`")
            + " to try again."
        )
        return await self._deliver(session, text)

    async def admin_alert(
        self, *, title: str, detail: str, fields: Mapping[str, Any]
    ) -> bool:
        lines = [f"🚨 **{title}**", str(detail or "").strip()]
        for key, value in (fields or {}).items():
            lines.append(f"• `{key}`: {value}")
        text = "\n".join(line for line in lines if line)

        admin_id = _env_int("ADMIN_USER_ID")
        if admin_id is not None and await self._send_to_user(admin_id, text):
            return True
        fallback_id = _env_int(ADMIN_FALLBACK_CHANNEL_ENV_VAR)
        if fallback_id is not None and await self._send_to_channel(fallback_id, text):
            return True
        self.log.error(
            "ArtCompute admin alert could not be delivered (set ADMIN_USER_ID or %s)",
            ADMIN_FALLBACK_CHANNEL_ENV_VAR,
        )
        return False


# ---------------------------------------------------------------------------
# Cog
# ---------------------------------------------------------------------------


class ComputeCog(commands.Cog):
    """Discord surface for ArtCompute Modal compute grants."""

    #: Application statuses that mean "your thread is live — go read it".
    _APPLICANT_OPEN_STATUSES = frozenset({"reviewing", "needs_info", "needs_review"})
    #: Terminal application statuses: no active grant, so point back to the
    #: intake channel rather than staying silent.
    _APPLICANT_TERMINAL_STATUSES = frozenset({"completed", "rejected", "cancelled"})
    #: Legacy SOL grant statuses. That lane keeps its own lifecycle and must
    #: never be answered by the compute DM surface.
    _LEGACY_SOL_STATUSES = frozenset({"awaiting_wallet", "payment_requested", "paid"})

    compute_group = app_commands.Group(
        name="compute",
        description="ArtCompute Modal compute grants (status, balance, start, stop).",
    )

    def __init__(
        self,
        bot: commands.Bot,
        compute_service: Any,
        *,
        guild_id: Optional[int] = None,
        logger: Optional[logging.Logger] = None,
    ) -> None:
        self.bot = bot
        self.service = compute_service
        self.db_handler = getattr(bot, "db_handler", None)
        self.log = logger or logging.getLogger("DiscordBot")

        self._explicit_guild_id = int(guild_id) if guild_id is not None else None
        self._guild_id = self._explicit_guild_id

        self.store = getattr(compute_service, "store", None)
        provider = getattr(compute_service, "provider", None)
        self.reconciler = (
            ComputeReconciler(self.store, provider, logger=self.log)
            if self.store is not None and provider is not None
            else None
        )
        self.notifier = DiscordComputeNotifier(bot, store=self.store, logger=self.log)

        self._user_locks: Dict[int, asyncio.Lock] = {}
        self._views_registered = False

    # -------------------------------------------------------------- lifecycle

    async def cog_load(self) -> None:
        await self._startup()

    async def cog_unload(self) -> None:
        for loop in self._loops():
            try:
                if loop.is_running():
                    loop.cancel()
            except Exception:  # noqa: BLE001
                self.log.warning("ArtCompute loop could not be cancelled", exc_info=True)

    @commands.Cog.listener()
    async def on_ready(self) -> None:
        # Idempotent: re-registering is a no-op and starting a running loop is
        # skipped, so a reconnect never doubles the timers.
        await self._startup()

    async def _startup(self) -> None:
        self._register_views()
        for loop in self._loops():
            try:
                if not loop.is_running():
                    loop.start()
            except Exception:  # noqa: BLE001 - must never stop the cog loading
                self.log.error("ArtCompute loop failed to start", exc_info=True)

    def _loops(self) -> Tuple[Any, ...]:
        return (
            self.settlement_loop,
            self.orphan_sweep_loop,
            self.idle_reminder_loop,
            self.lagged_billing_loop,
        )

    def _register_views(self) -> None:
        if self._views_registered:
            return
        try:
            ok = compute_views.register_compute_views(
                self.bot,
                service=self.service,
                session_lookup=self._lookup_session,
                grant_decision_handler=self._delegate_grant_decision,
            )
        except Exception:  # noqa: BLE001
            self.log.error("ArtCompute persistent views failed to register", exc_info=True)
            self._views_registered = True
            return
        self._views_registered = True
        if not ok:
            self.log.error(
                "ArtCompute persistent views are unavailable in this discord.py build"
            )

    # --------------------------------------------------------------- loom ps

    @tasks.loop(seconds=_SETTLEMENT_INTERVAL_SECONDS)
    async def settlement_loop(self) -> None:
        """Bill live sessions and deliver budget warnings (never flag-gated)."""
        try:
            if self.reconciler is None:
                return
            await self.reconciler.run_settlement_tick(self.notifier)
        except Exception:  # noqa: BLE001 - one bad tick must not kill the loop
            self.log.error("ArtCompute settlement tick failed", exc_info=True)

    @settlement_loop.before_loop
    async def _before_settlement_loop(self) -> None:
        await self.bot.wait_until_ready()

    @tasks.loop(minutes=_ORPHAN_SWEEP_INTERVAL_MINUTES)
    async def orphan_sweep_loop(self) -> None:
        """Terminate ArtCompute sandboxes the database does not account for."""
        try:
            if self.reconciler is None:
                return
            await self.reconciler.run_orphan_sweep()
        except Exception:  # noqa: BLE001
            self.log.error("ArtCompute orphan sweep failed", exc_info=True)

    @orphan_sweep_loop.before_loop
    async def _before_orphan_sweep_loop(self) -> None:
        await self.bot.wait_until_ready()

    @tasks.loop(minutes=_IDLE_REMINDER_INTERVAL_MINUTES)
    async def idle_reminder_loop(self) -> None:
        """Nudge artists who left a paid GPU idle (warnings only, never kills)."""
        try:
            if self.reconciler is None:
                return
            await self.reconciler.run_idle_reminder_tick(self.notifier)
        except Exception:  # noqa: BLE001
            self.log.error("ArtCompute idle reminder tick failed", exc_info=True)

    @idle_reminder_loop.before_loop
    async def _before_idle_reminder_loop(self) -> None:
        await self.bot.wait_until_ready()

    @tasks.loop(minutes=_LAGGED_BILLING_INTERVAL_MINUTES)
    async def lagged_billing_loop(self) -> None:
        """Compare settled spend against Modal's own hourly charge."""
        try:
            if self.reconciler is None:
                return
            await self.reconciler.run_lagged_billing_reconcile(self.notifier)
        except Exception:  # noqa: BLE001
            self.log.error("ArtCompute lagged-billing reconcile failed", exc_info=True)

    @lagged_billing_loop.before_loop
    async def _before_lagged_billing_loop(self) -> None:
        await self.bot.wait_until_ready()

    # ------------------------------------------------------------ guild & deps

    def _resolve_guild_id(self) -> Optional[int]:
        """The compute guild: explicit override, else the grants server."""
        if self._guild_id is not None:
            return self._guild_id
        server_config = getattr(self.db_handler, "server_config", None)
        if server_config is None:
            return None
        try:
            server = server_config.get_first_server_with_field(
                "grants_channel_id", require_write=False
            )
        except Exception:  # noqa: BLE001
            self.log.warning("ArtCompute: could not resolve the compute guild", exc_info=True)
            return None
        if not server:
            return None
        try:
            self._guild_id = int(server.get("guild_id"))
        except (TypeError, ValueError):
            return None
        return self._guild_id

    async def _lookup_session(self, session_uuid: str) -> Optional[dict]:
        if self.store is None:
            return None
        try:
            return await self.store.get_compute_session_by_uuid(str(session_uuid))
        except Exception:  # noqa: BLE001
            self.log.warning("ArtCompute session lookup failed", exc_info=True)
            return None

    async def _delegate_grant_decision(
        self, *, interaction: discord.Interaction, action: str, thread_id: int
    ) -> Any:
        """Forward an approve/reject button press to ``GrantsCog``."""
        getter = getattr(self.bot, "get_cog", None)
        cog = getter("GrantsCog") if callable(getter) else None
        handler = getattr(cog, "handle_admin_grant_button", None) if cog is not None else None
        if not callable(handler):
            self.log.warning(
                "ArtCompute grant decision pressed but GrantsCog has no handler"
            )
            return {"ok": False, "error": "grants_cog_unavailable"}
        return await handler(interaction=interaction, action=action, thread_id=int(thread_id))

    def _user_lock(self, user_id: int) -> asyncio.Lock:
        lock = self._user_locks.get(int(user_id))
        if lock is None:
            if len(self._user_locks) >= _MAX_USER_LOCKS:
                self._user_locks.clear()
            lock = asyncio.Lock()
            self._user_locks[int(user_id)] = lock
        return lock

    def _admin_chat_agent(self) -> Any:
        """The shared ``AdminChatAgent``, or ``None`` when it isn't available."""
        getter = getattr(self.bot, "get_cog", None)
        cog = getter("AdminChatCog") if callable(getter) else None
        if cog is None:
            return None
        for name in ("get_agent", "_ensure_agent"):
            method = getattr(cog, name, None)
            if callable(method):
                try:
                    return method()
                except Exception:  # noqa: BLE001
                    self.log.warning(
                        "ArtCompute: AdminChatAgent could not be initialised", exc_info=True
                    )
                    return None
        return None

    async def _resolve_user(self, user_id: int) -> Any:
        getter = getattr(self.bot, "get_user", None)
        user = getter(int(user_id)) if callable(getter) else None
        if user is not None:
            return user
        fetcher = getattr(self.bot, "fetch_user", None)
        if not callable(fetcher):
            return None
        try:
            return await fetcher(int(user_id))
        except (discord.NotFound, discord.Forbidden, discord.HTTPException):
            return None
        except Exception:  # noqa: BLE001
            return None

    # ------------------------------------------------------------ start / DM

    def _make_dm_deliver(self, user: Any) -> Callable[[List[str]], Awaitable[bool]]:
        """A per-turn ``dm_deliver_cb`` bound to one artist.

        The private key only ever travels through this closure into
        :func:`dm.deliver_ssh_handoff`.
        """

        async def _deliver(messages: List[str]) -> bool:
            if user is None:
                return False
            return await compute_dm.deliver_ssh_handoff(user, list(messages))

        return _deliver

    def _credential_recovery_view(self, result: Any) -> Any:
        session_uuid = str(getattr(result, "session_uuid", "") or "")
        factory = getattr(compute_views, "CredentialRecoveryView", None)
        if not session_uuid or factory is None:
            return None
        try:
            return factory(session_uuid)
        except Exception:  # noqa: BLE001
            self.log.warning("ArtCompute recovery view could not be built", exc_info=True)
            return None

    def _format_handoff(self, result: Any, private_key: Optional[str]) -> List[str]:
        try:
            return compute_dm.format_ssh_handoff_messages(
                gpu_label=str(getattr(result, "gpu_label", "") or "ArtCompute"),
                vram_gb=int(getattr(result, "vram_gb", 0) or 0),
                hours_left=float(getattr(result, "remaining_hours", 0.0) or 0.0),
                usd_left=float(getattr(result, "remaining_usd_micros", 0) or 0)
                / _MICROS_PER_USD,
                hard_deadline_utc=getattr(result, "hard_deadline_at", None),
                ssh_host=str(getattr(result, "ssh_host", "") or ""),
                ssh_port=int(getattr(result, "ssh_port", 22) or 22),
                host_public_key=str(getattr(result, "host_public_key", "") or ""),
                host_key_fingerprint=str(getattr(result, "host_key_fingerprint", "") or ""),
                session_short_id=str(getattr(result, "session_uuid", "") or "")[:8],
                ephemeral_private_key=private_key,
                is_rescue=bool(getattr(result, "is_rescue", False)),
            )
        except Exception as exc:  # never log the text: it can carry key material
            self.log.error(
                "ArtCompute SSH handoff could not be formatted (%s)", type(exc).__name__
            )
            return []

    @staticmethod
    def _start_status_text(result: Any, *, dm_delivered: bool) -> str:
        label = getattr(result, "gpu_label", None) or getattr(result, "gpu_key", "ArtCompute")
        lines = [f"✅ {label} machine is **running**."]
        hours = getattr(result, "remaining_hours", None)
        if isinstance(hours, (int, float)):
            lines.append(f"Funded for **{_about_hours(hours)}** of credit.")
        deadline = getattr(result, "hard_deadline_at", None)
        if deadline is not None:
            lines.append(f"Hard deadline: {_fmt_dt(deadline)}.")
        if dm_delivered:
            lines.append("SSH details were sent to you by DM — the private key never "
                         "touches this thread.")
        else:
            lines.append(
                "I couldn't DM you. Press **Send me fresh SSH keys** \u2014 they'll "
                "appear here, visible only to you. Copy them straight away; they "
                "disappear when Discord reloads."
            )
        return "\n".join(lines)

    @staticmethod
    async def _post_channel(channel: Any, text: str, *, view: Any = None) -> bool:
        if channel is None:
            return False
        try:
            if view is not None:
                await channel.send(text, view=view)
            else:
                await channel.send(text)
            return True
        except (discord.Forbidden, discord.HTTPException) as exc:
            logger.warning("ArtCompute channel post failed (%s)", type(exc).__name__)
            return False
        except Exception:  # noqa: BLE001
            logger.warning("ArtCompute channel post errored", exc_info=True)
            return False

    async def deliver_start_result(
        self, user: Any, result: Any, *, fallback_channel: Any = None
    ) -> bool:
        """Hand a freshly started machine to its owner, safely.

        The DM carries the setup block (with the one-shot private key); a public
        ``fallback_channel`` (the grant thread) only ever sees the redacted
        status. If the DM cannot be delivered, the recovery control goes
        somewhere the artist can actually see it and ``False`` is returned.

        Reusable by ``GrantsCog`` for a start driven from a public forum thread.
        """
        consumer = getattr(result, "consume_ephemeral_private_key", None)
        if callable(consumer):
            private_key = consumer()
        else:  # pragma: no cover - every real result exposes the consumer
            private_key = getattr(result, "ephemeral_private_key", None)

        messages = self._format_handoff(result, private_key)
        dm_ok = await compute_dm.deliver_ssh_handoff(user, messages) if messages else False

        status = self._start_status_text(result, dm_delivered=dm_ok)
        is_public = fallback_channel is not None and getattr(fallback_channel, "guild", None) is not None
        if is_public:
            await self._post_channel(
                fallback_channel,
                status,
                view=None if dm_ok else self._credential_recovery_view(result),
            )
        if dm_ok:
            return True
        if not is_public:
            # The DM channel is the only surface (the artist just messaged us),
            # so the recovery button lands beside them.
            await self._post_channel(
                fallback_channel, status, view=self._credential_recovery_view(result)
            )
        return False

    # ------------------------------------------------------- deterministic DM

    @staticmethod
    def _select_grant(
        grants: List[Mapping[str, Any]], *, prefer_active: bool = True
    ) -> Optional[Mapping[str, Any]]:
        """Pick the one unambiguous grant, or ``None`` when the artist must choose."""
        if not grants:
            return None
        if len(grants) == 1:
            return grants[0]
        if prefer_active:
            active = [g for g in grants if str(g.get("status")) == "active"]
            if len(active) == 1:
                return active[0]
        return None

    @staticmethod
    def _grant_choice_text(grants: List[Mapping[str, Any]]) -> str:
        lines = [
            "You have more than one ArtCompute grant, so tell me which one to use "
            "by its id (or just describe it in plain English):"
        ]
        for grant in grants:
            lines.append(
                f"• `{grant.get('id')}` — {grant.get('status')} · "
                f"{grant.get('gpu_type') or 'unknown GPU'}"
            )
        return "\n".join(lines)

    @staticmethod
    def _sole_grant_thread_id(grants: List[Mapping[str, Any]]) -> Optional[int]:
        if len(grants) != 1:
            return None
        thread_id = grants[0].get("thread_id")
        try:
            return int(thread_id) if thread_id is not None else None
        except (TypeError, ValueError):
            return None

    def _compute_context(
        self,
        *,
        source: str,
        guild_id: Optional[int],
        channel_id: int,
        message_id: int,
        grant_thread_id: Optional[int],
        user: Any,
        can_dm: bool,
    ) -> Dict[str, Any]:
        """The trusted channel context a compute turn requires.

        All identity keys here come from Discord, never from the model, matching
        the invariants in :mod:`src.features.compute.tools_compute`.
        """
        return {
            "compute_turn": True,
            "source": source,
            "guild_id": str(guild_id) if guild_id is not None else None,
            "channel_id": str(channel_id),
            "message_id": str(message_id),
            "grant_thread_id": (
                str(grant_thread_id) if grant_thread_id is not None else None
            ),
            "compute_service": self.service,
            "dm_deliver_cb": self._make_dm_deliver(user),
            "can_dm": bool(can_dm),
        }

    async def handle_grantee_dm(self, message: discord.Message) -> bool:
        """Route a DM: deterministic commands first, agent otherwise.

        Returns ``True`` when the message was handled. With no *live* Modal
        grant a returning applicant still gets a contextual one-liner (their
        open thread, or a pointer back to ``#art-compute``); a stranger with no
        grant at all — and the legacy SOL lane — get silence and ``False``, so
        callers can treat ``False`` as "not mine" and fall through.
        """
        if getattr(getattr(message, "author", None), "bot", False):
            return False
        if not isinstance(getattr(message, "channel", None), discord.DMChannel):
            return False

        guild_id = self._resolve_guild_id()
        if guild_id is None or self.store is None:
            return False

        user_id = int(message.author.id)
        try:
            grants = list(
                await self.store.get_active_modal_grants_for_user(guild_id, user_id) or []
            )
        except Exception:  # noqa: BLE001
            self.log.warning(
                "ArtCompute DM: grant lookup failed for %s", user_id, exc_info=True
            )
            return False
        if not grants:
            # No live Modal grant. A returning applicant still deserves a crisp,
            # contextual answer; a total stranger is met with total silence.
            return await self._reply_to_applicant_without_grant(
                message, guild_id, user_id
            )

        content = str(getattr(message, "content", "") or "").strip()
        command, argument = _parse_dm_command(content)
        if not content:
            # An attachment-only DM has no text for a turn; show the commands.
            await self._post_channel(message.channel, _COMPUTE_DM_HELP)
            return True

        try:
            if command == "help":
                await self._post_channel(message.channel, _COMPUTE_DM_HELP)
                return True
            if command == "status":
                data = await self.service.machine_status(guild_id, user_id)
                await self._post_channel(message.channel, self._status_text(data))
                return True
            if command == "balance":
                data = await self.service.check_balance(guild_id, user_id)
                await self._post_channel(message.channel, self._balance_text(data))
                return True
            if command == "stop":
                result = await self.service.stop_machine(
                    guild_id, user_id, reason="user_stopped"
                )
                await self._post_channel(message.channel, self._stop_text(result, verb="stopped"))
                return True
            if command == "kill":
                result = await self.service.kill_machine(guild_id, user_id)
                await self._post_channel(message.channel, self._stop_text(result, verb="killed"))
                return True
            if command == "rescue":
                await self._dm_start(
                    message, guild_id, user_id, grants, gpu_key=None, is_rescue=True
                )
                return True
            if command == "set_key":
                await self._dm_set_key(message, guild_id, user_id, argument)
                return True
            if command == "start":
                await self._dm_start(
                    message, guild_id, user_id, grants, gpu_key=argument, is_rescue=False
                )
                return True
        except ComputeError as exc:
            await self._post_channel(message.channel, str(exc) or "That didn't work.")
            return True
        except Exception:  # noqa: BLE001 - never drop a grantee's message
            self.log.error("ArtCompute DM handler failed", exc_info=True)
            await self._post_channel(
                message.channel, "Something went wrong handling that — please try again."
            )
            return True

        # Natural language → the shared admin-chat agent, serialized per user.
        return await self._dm_agent_turn(message, guild_id, user_id, grants)

    # ------------------------------------------------- live state & surfaces

    async def _latest_grant_for_user(
        self, guild_id: int, user_id: int
    ) -> Optional[Mapping[str, Any]]:
        """The user's most recent application, whatever lane it is in."""
        fetch = getattr(self.store, "get_latest_grant_for_user", None)
        if callable(fetch):
            try:
                row = await fetch(int(guild_id), int(user_id))
            except Exception:  # noqa: BLE001
                self.log.warning(
                    "ArtCompute: latest-grant lookup failed for %s", user_id,
                    exc_info=True,
                )
                return None
            return row if isinstance(row, Mapping) else None
        # Store predates the helper: the grant-history read is ordered
        # newest-first, so its head is the same row.
        history = getattr(self.db_handler, "get_grant_history_for_applicant", None)
        if not callable(history):
            return None
        try:
            rows = await asyncio.to_thread(history, int(user_id), guild_id=int(guild_id))
        except Exception:  # noqa: BLE001
            self.log.warning(
                "ArtCompute: grant-history lookup failed for %s", user_id,
                exc_info=True,
            )
            return None
        return rows[0] if rows else None

    async def _reply_to_applicant_without_grant(
        self, message: discord.Message, guild_id: int, user_id: int
    ) -> bool:
        """Answer a returning applicant who has no live Modal grant.

        A stranger (no grant at all) gets total silence. An applicant whose
        thread is still open gets a one-line pointer to it; a finished
        applicant is pointed back at the intake channel. The legacy SOL lane is
        left entirely alone.
        """
        grant = await self._latest_grant_for_user(guild_id, user_id)
        if not isinstance(grant, Mapping):
            return False
        status = str(grant.get("status") or "").strip().lower()
        mode = str(grant.get("grant_mode") or "").strip().lower()
        if mode == "legacy_sol" or status in self._LEGACY_SOL_STATUSES:
            # Legacy SOL grants keep their own lifecycle; never answer them here.
            return False

        thread_id = grant.get("thread_id")
        url: Optional[str] = None
        if thread_id is not None:
            try:
                url = f"https://discord.com/channels/{int(guild_id)}/{int(thread_id)}"
            except (TypeError, ValueError):
                url = None

        if status in self._APPLICANT_OPEN_STATUSES:
            tail = f" — follow it here: {url}" if url else ""
            await self._post_channel(
                message.channel,
                f"Your ArtCompute application is `{status}` — an admin will reply "
                f"in your thread{tail}.",
            )
            return True
        if status in self._APPLICANT_TERMINAL_STATUSES:
            await self._post_channel(
                message.channel,
                "You don't have an active Modal compute grant right now — head to "
                "**#art-compute** to apply again.",
            )
            return True
        return False

    async def _state_grant(
        self,
        guild_id: Optional[int],
        user_id: int,
        grants: Optional[List[Mapping[str, Any]]],
        grant_thread_id: Optional[int],
    ) -> Optional[Mapping[str, Any]]:
        """The one grant row this turn is about, or ``None``."""
        if grants:
            return self._select_grant(list(grants), prefer_active=True) or list(grants)[0]
        if self.store is None or grant_thread_id is None or guild_id is None:
            return None
        try:
            return await self.store.get_modal_grant_by_thread(
                int(guild_id), int(grant_thread_id)
            )
        except Exception:  # noqa: BLE001
            self.log.warning("ArtCompute state: grant read failed", exc_info=True)
            return None

    async def _build_live_state_prefix(
        self,
        *,
        guild_id: Optional[int],
        user_id: int,
        surface: str,
        grants: Optional[List[Mapping[str, Any]]] = None,
        grant_thread_id: Optional[int] = None,
    ) -> str:
        """The deterministic live-state block for one compute turn.

        Every line is a fresh read of durable, non-secret state; a helper that
        raises only omits its own line, so a database hiccup never kills a turn.
        No SSH key, token or host secret is ever read or rendered here.
        """
        is_forum = surface == "forum"
        lines = [STATE_PREFIX_HEADER]
        if is_forum and grant_thread_id is not None:
            lines.append(
                f"Surface: Forum thread #{int(grant_thread_id)} "
                "(public — never leak DM details or keys)"
            )
        else:
            lines.append("Surface: DM (private)")

        grant = await self._state_grant(guild_id, user_id, grants, grant_thread_id)
        if isinstance(grant, Mapping):
            title = _grant_title(grant)
            lines.append(
                f"Grant: #{grant.get('id')} ({grant.get('status') or 'unknown'}) — {title}"
            )
        else:
            lines.append("Grant: none")

        balance: Any = None
        try:
            balance = await self.service.check_balance(int(guild_id), int(user_id))
        except Exception:  # noqa: BLE001
            self.log.warning("ArtCompute state: balance read failed", exc_info=True)
        if isinstance(balance, Mapping):
            try:
                remaining = float(balance.get("remaining_usd"))
            except (TypeError, ValueError):
                remaining = 0.0
            hours_by_gpu = balance.get("hours_by_gpu")
            hours_by_gpu = hours_by_gpu if isinstance(hours_by_gpu, Mapping) else {}
            auto = _usd_text(balance.get("auto_reup_headroom_usd_micros"))
            lines.append(f"Balance: ${remaining:,.2f} | Auto re-up left: {auto}")
            hours_left = _hours_left_line(hours_by_gpu)
            if hours_left:
                lines.append(f"Hours left: {hours_left}")
        # The agent must always know every SKU it can spin up — even before a
        # balance or grant read has succeeded.
        lines.append(AVAILABLE_GPUS_LINE)

        status: Any = None
        try:
            status = await self.service.machine_status(int(guild_id), int(user_id))
        except Exception:  # noqa: BLE001
            self.log.warning("ArtCompute state: machine read failed", exc_info=True)
        if isinstance(status, Mapping) and status.get("active"):
            label = status.get("gpu_label") or status.get("gpu_key") or "Machine"
            line = f"Machine: {label}"
            deadline = status.get("hard_deadline_at")
            if deadline is not None:
                line += f" — deadline {_fmt_dt(deadline)}"
            lines.append(line)
        else:
            lines.append("Machine: None running")

        if is_forum and grant_thread_id is not None and self.store is not None:
            has_progress: Optional[bool] = None
            try:
                row = await self.store.get_latest_verified_delivery_update(
                    int(guild_id), int(grant_thread_id), int(user_id)
                )
                has_progress = row is not None
            except Exception:  # noqa: BLE001
                self.log.warning(
                    "ArtCompute state: verified-progress read failed", exc_info=True
                )
            if has_progress is not None:
                lines.append(
                    f"Verified progress in thread: {'yes' if has_progress else 'no'}"
                )

        return "\n".join(lines)

    @staticmethod
    def _compose_turn_message(
        state_prefix: str, seed: Optional[str], content: str
    ) -> str:
        """Assemble one turn: live state, optional cold seed, then the message."""
        parts = [state_prefix]
        if seed:
            parts.append(seed)
        parts.append(STATE_PREFIX_SEPARATOR)
        parts.append(content)
        return "\n".join(parts)

    async def _recent_thread_messages(self, channel: Any, message: Any) -> List[str]:
        """Up to ``_SEED_HISTORY_KEEP`` recent thread lines, oldest first."""
        history_fn = getattr(channel, "history", None)
        if not callable(history_fn):
            return []
        collected: List[Any] = []
        try:
            kwargs: Dict[str, Any] = {"limit": _SEED_HISTORY_LIMIT}
            if message is not None:
                kwargs["before"] = message
            async for item in history_fn(**kwargs):
                collected.append(item)
                if len(collected) >= _SEED_HISTORY_LIMIT:
                    break
        except Exception:  # noqa: BLE001
            self.log.warning("ArtCompute cold-start history read failed", exc_info=True)
            return []
        lines: List[str] = []
        # ``history`` yields newest-first; replay the newest slice oldest-first.
        for item in reversed(collected[:_SEED_HISTORY_KEEP]):
            text = _clip_seed_text(getattr(item, "content", ""))
            if not text:
                continue
            lines.append(f"- {self._seed_author_label(item)}: {text}")
        return lines

    @staticmethod
    def _seed_author_label(item: Any) -> str:
        author = getattr(item, "author", None)
        name = (
            getattr(author, "display_name", None)
            or getattr(author, "name", None)
            or "unknown"
        )
        return f"{name} (bot)" if getattr(author, "bot", False) else str(name)

    async def _build_forum_seed(
        self, guild_id: Optional[int], thread_id: int, message: Any, channel: Any
    ) -> Optional[str]:
        """Cold-start context for a forum thread: brief + recent messages.

        Injected only on the first turn of a conversation (or after a restart).
        Every read is best-effort: a missing brief or an unavailable history
        yields a smaller — never broken — seed.
        """
        brief = ""
        if self.store is not None and guild_id is not None:
            try:
                grant = await self.store.get_modal_grant_by_thread(
                    int(guild_id), int(thread_id)
                )
            except Exception:  # noqa: BLE001
                grant = None
            if isinstance(grant, Mapping):
                brief = str(grant.get("thread_content") or "").strip()

        lines: List[str] = ["[Project Brief & Recent Thread Context]"]
        if brief:
            lines.append(brief[:_SEED_BRIEF_CHARS])
        history = await self._recent_thread_messages(channel, message)
        if history:
            lines.append("Recent thread messages (oldest first):")
            lines.extend(history)
        if len(lines) == 1:
            return None
        return "\n".join(lines)

    async def _dm_agent_turn(
        self,
        message: discord.Message,
        guild_id: int,
        user_id: int,
        grants: List[Mapping[str, Any]],
    ) -> bool:
        agent = self._admin_chat_agent()
        if agent is None:
            await self._post_channel(message.channel, _COMPUTE_AGENT_UNAVAILABLE)
            return True

        # Surface-isolated history key: a DM never shares a conversation with
        # any public thread, and two threads never share one either. The
        # positive Discord id still travels as ``requester_id`` for authz.
        conversation_key = -abs(int(user_id))
        content = str(getattr(message, "content", "") or "").strip()
        try:
            state_prefix = await self._build_live_state_prefix(
                guild_id=guild_id,
                user_id=int(user_id),
                surface="dm",
                grants=grants,
            )
        except Exception:  # noqa: BLE001 - a state read must never block a turn
            self.log.warning("ArtCompute DM state prefix failed", exc_info=True)
            state_prefix = STATE_PREFIX_HEADER
        user_message = self._compose_turn_message(state_prefix, None, content)

        context = self._compute_context(
            source="dm",
            guild_id=guild_id,
            channel_id=int(getattr(message.channel, "id", 0) or 0),
            message_id=int(getattr(message, "id", 0) or 0),
            grant_thread_id=self._sole_grant_thread_id(grants),
            user=message.author,
            can_dm=True,
        )
        lock = self._user_lock(user_id)
        async with lock:
            try:
                await agent.chat(
                    user_id=conversation_key,
                    user_message=user_message,
                    requester_id=int(user_id),
                    channel_context=context,
                    channel=message.channel,
                )
            except Exception:  # noqa: BLE001
                self.log.error("ArtCompute DM agent turn failed", exc_info=True)
                await self._post_channel(message.channel, _COMPUTE_AGENT_ERROR)
        return True

    async def run_forum_compute_turn(
        self,
        message: discord.Message,
        *,
        grant_thread_id: int,
        fallback_channel: Any = None,
    ) -> Any:
        """Run one compute turn for a public grant thread.

        The conversation key is the thread id, so every thread keeps its own
        history and the public thread never reads the applicant's private DM;
        ``requester_id`` stays the applicant's real Discord id. On the first
        turn — or after a restart — the project brief and recent thread
        messages are seeded once. Returns the ``AdminChatResult`` or ``None``;
        never raises.
        """
        agent = self._admin_chat_agent()
        if agent is None or self.service is None:
            return None

        channel = getattr(message, "channel", None)
        applicant_id = int(
            getattr(channel, "owner_id", None)
            or getattr(getattr(message, "author", None), "id", 0)
            or 0
        )
        if not applicant_id:
            return None

        guild_id = self._resolve_guild_id()
        thread_key = int(grant_thread_id)
        content = str(getattr(message, "content", "") or "").strip()

        try:
            state_prefix = await self._build_live_state_prefix(
                guild_id=guild_id,
                user_id=applicant_id,
                surface="forum",
                grant_thread_id=thread_key,
            )
        except Exception:  # noqa: BLE001 - a state read must never block a turn
            self.log.warning("ArtCompute forum state prefix failed", exc_info=True)
            state_prefix = STATE_PREFIX_HEADER

        seed: Optional[str] = None
        if _conversation_is_cold(agent, thread_key):
            seed = await self._build_forum_seed(guild_id, thread_key, message, channel)
        user_message = self._compose_turn_message(state_prefix, seed, content)

        user = await self._resolve_user(applicant_id)
        context = self._compute_context(
            source="forum",
            guild_id=guild_id,
            channel_id=int(getattr(channel, "id", 0) or 0),
            message_id=int(getattr(message, "id", 0) or 0),
            grant_thread_id=grant_thread_id,
            user=user,
            can_dm=True,
        )
        lock = self._user_lock(applicant_id)
        async with lock:
            try:
                return await agent.chat(
                    user_id=thread_key,
                    user_message=user_message,
                    requester_id=applicant_id,
                    channel_context=context,
                    channel=channel,
                )
            except Exception:  # noqa: BLE001
                self.log.error("ArtCompute forum compute turn failed", exc_info=True)
                return None

    # -------------------------------------------------------------- DM helpers

    async def _dm_start(
        self,
        message: discord.Message,
        guild_id: int,
        user_id: int,
        grants: List[Mapping[str, Any]],
        *,
        gpu_key: Optional[str],
        is_rescue: bool,
    ) -> None:
        grant = self._select_grant(grants, prefer_active=not is_rescue)
        if grant is None:
            await self._post_channel(message.channel, self._grant_choice_text(grants))
            return

        if not is_rescue:
            canonical = _canonical_gpu_key(gpu_key)
            if canonical is None and not gpu_key:
                # Bare `start`: the grant already names a GPU, so use it rather
                # than making the artist spell it out.
                canonical = _canonical_gpu_key(grant.get("gpu_type")) or "L40S"
            if canonical is None:
                await self._post_channel(
                    message.channel,
                    "Which GPU? Reply `start <gpu>` with one of: "
                    + ", ".join(f"`{key}`" for key in LAUNCH_GPU_TYPES)
                    + " (shorthand works: `start a100`).",
                )
                return
            gpu_key = canonical

        grant_id = int(grant.get("id"))
        try:
            if is_rescue:
                result = await self.service.open_rescue_machine(
                    guild_id, grant_id, user_id, can_dm=True
                )
            else:
                result = await self.service.start_machine(
                    guild_id, grant_id, user_id, str(gpu_key), can_dm=True
                )
        except ComputeError as exc:
            await self._post_channel(
                message.channel, str(exc) or "That machine couldn't be started."
            )
            return
        await self.deliver_start_result(message.author, result, fallback_channel=message.channel)

    async def _dm_set_key(
        self, message: discord.Message, guild_id: int, user_id: int, raw_key: Optional[str]
    ) -> None:
        if not raw_key or not raw_key.strip():
            await self._post_channel(
                message.channel,
                "Paste your SSH **public** key after the command, e.g.\n"
                "`set my ssh key ssh-ed25519 AAAA... you@host`",
            )
            return
        try:
            data = await self.service.set_ssh_key(guild_id, user_id, raw_key.strip())
        except ComputeError as exc:
            await self._post_channel(message.channel, str(exc) or "That key didn't work.")
            return
        except Exception:  # noqa: BLE001
            self.log.error("ArtCompute set_ssh_key failed", exc_info=True)
            await self._post_channel(message.channel, "I couldn't save that key — try again.")
            return
        tail = (
            " It's already authorised on your running machine."
            if data.get("live_rotated")
            else ""
        )
        await self._post_channel(
            message.channel,
            f"✅ Saved your SSH public key (fingerprint `{data.get('fingerprint')}`).{tail}",
        )

    # ---------------------------------------------------------- text builders

    @staticmethod
    def _status_text(data: Mapping[str, Any]) -> str:
        if not data.get("active"):
            return (
                "You have no machine running right now. Reply `start` to launch one "
                "(or `rescue` for a free CPU machine)."
            )
        label = data.get("gpu_label") or data.get("gpu_key") or "Machine"
        suffix = " (rescue)" if data.get("is_rescue") else ""
        lines = [f"🖥️ **{label}** — `{data.get('state')}`{suffix}"]
        host, port = data.get("ssh_host"), data.get("ssh_port")
        if host and port:
            lines.append(f"SSH: `ssh -p {port} root@{host}`")
        hours = data.get("remaining_hours")
        if isinstance(hours, (int, float)):
            lines.append(f"Credit left: **{_about_hours(hours)}**")
        deadline = data.get("hard_deadline_at")
        if deadline is not None:
            lines.append(f"Deadline: {_fmt_dt(deadline)}")
        provider_state = data.get("provider_state")
        if provider_state:
            lines.append(f"Provider state: `{provider_state}`")
        return "\n".join(lines)

    @staticmethod
    def _balance_text(data: Mapping[str, Any]) -> str:
        try:
            remaining = float(data.get("remaining_usd") or 0)
        except (TypeError, ValueError):
            remaining = 0.0
        lines = [f"💰 Credit left: **${remaining:,.2f}**"]
        hours_by_gpu = data.get("hours_by_gpu")
        hours_by_gpu = hours_by_gpu if isinstance(hours_by_gpu, Mapping) else {}
        # Catalog order (cheapest first) so the table reads the same every time;
        # a SKU the balance omits is dropped rather than shown as a blank row.
        for spec in catalog.list_enabled_gpus():
            if spec.is_rescue:
                continue
            hours = hours_by_gpu.get(spec.key)
            if hours is None:
                continue
            try:
                lines.append(
                    f"• `{spec.key}`: ~{float(hours):.2f}h — ${spec.rate_usd_per_hour:.2f}/h"
                )
            except (TypeError, ValueError):
                continue
        if data.get("banned"):
            lines.append("⚠️ This account is banned from compute — contact an admin.")
        if data.get("admissions_enabled") is False:
            lines.append(
                "ℹ️ New GPU starts are paused right now; existing machines still run."
            )
        return "\n".join(lines)

    @staticmethod
    def _stop_text(result: Any, *, verb: str) -> str:
        ok = bool(getattr(result, "ok", False))
        reason = str(getattr(result, "reason", "") or "")
        if ok:
            try:
                billed = int(getattr(result, "billed_usd_micros", 0) or 0) / _MICROS_PER_USD
            except (TypeError, ValueError):
                billed = 0.0
            return f"🛑 Machine **{verb}**. Total billed ${billed:,.2f}."
        if reason == "no_active_session":
            return "You don't have a machine running right now."
        if reason == "session_mismatch":
            return "That isn't the session that's running. Reply `status` to see it."
        return f"I couldn't do that ({reason or 'unknown error'})."

    # ---------------------------------------------------------- slash commands

    @staticmethod
    async def _defer(interaction: discord.Interaction) -> None:
        try:
            if not interaction.response.is_done():
                await interaction.response.defer(ephemeral=True)
        except (discord.Forbidden, discord.HTTPException):
            pass

    @staticmethod
    async def _followup(interaction: discord.Interaction, text: str) -> None:
        try:
            await interaction.followup.send(text, ephemeral=True)
        except (discord.Forbidden, discord.HTTPException):
            return

    def _interaction_guild_id(self, interaction: discord.Interaction) -> Optional[int]:
        return interaction.guild_id or self._resolve_guild_id()

    async def _require_admin(self, interaction: discord.Interaction) -> bool:
        if compute_views.is_admin_user(interaction.user.id):
            return True
        try:
            if not interaction.response.is_done():
                await interaction.response.send_message(
                    "That command is admin-only.", ephemeral=True
                )
        except (discord.Forbidden, discord.HTTPException):
            pass
        return False

    @compute_group.command(name="status", description="Show your machine's live status.")
    async def compute_status(self, interaction: discord.Interaction) -> None:
        await self._defer(interaction)
        guild_id = self._interaction_guild_id(interaction)
        if guild_id is None:
            await self._followup(interaction, "Compute isn't configured for this server.")
            return
        try:
            data = await self.service.machine_status(int(guild_id), interaction.user.id)
        except ComputeError as exc:
            await self._followup(interaction, str(exc) or "Couldn't read your machine.")
            return
        except Exception:  # noqa: BLE001
            self.log.error("ArtCompute /compute status failed", exc_info=True)
            await self._followup(interaction, "Couldn't read your machine — try again.")
            return
        await self._followup(interaction, self._status_text(data))

    @compute_group.command(name="balance", description="Show your remaining compute credit.")
    async def compute_balance(self, interaction: discord.Interaction) -> None:
        await self._defer(interaction)
        guild_id = self._interaction_guild_id(interaction)
        if guild_id is None:
            await self._followup(interaction, "Compute isn't configured for this server.")
            return
        try:
            data = await self.service.check_balance(int(guild_id), interaction.user.id)
        except ComputeError as exc:
            await self._followup(interaction, str(exc) or "Couldn't read your balance.")
            return
        except Exception:  # noqa: BLE001
            self.log.error("ArtCompute /compute balance failed", exc_info=True)
            await self._followup(interaction, "Couldn't read your balance — try again.")
            return
        await self._followup(interaction, self._balance_text(data))

    @compute_group.command(name="stop", description="Stop your machine gracefully.")
    async def compute_stop(self, interaction: discord.Interaction) -> None:
        await self._defer(interaction)
        guild_id = self._interaction_guild_id(interaction)
        if guild_id is None:
            await self._followup(interaction, "Compute isn't configured for this server.")
            return
        try:
            result = await self.service.stop_machine(
                int(guild_id), interaction.user.id, reason="user_stopped"
            )
        except ComputeError as exc:
            await self._followup(interaction, str(exc) or "Couldn't stop the machine.")
            return
        except Exception:  # noqa: BLE001
            self.log.error("ArtCompute /compute stop failed", exc_info=True)
            await self._followup(interaction, "Couldn't stop the machine — try again.")
            return
        await self._followup(interaction, self._stop_text(result, verb="stopped"))

    @compute_group.command(name="kill", description="Kill your machine immediately.")
    async def compute_kill(self, interaction: discord.Interaction) -> None:
        await self._defer(interaction)
        guild_id = self._interaction_guild_id(interaction)
        if guild_id is None:
            await self._followup(interaction, "Compute isn't configured for this server.")
            return
        try:
            result = await self.service.kill_machine(int(guild_id), interaction.user.id)
        except ComputeError as exc:
            await self._followup(interaction, str(exc) or "Couldn't kill the machine.")
            return
        except Exception:  # noqa: BLE001
            self.log.error("ArtCompute /compute kill failed", exc_info=True)
            await self._followup(interaction, "Couldn't kill the machine — try again.")
            return
        await self._followup(interaction, self._stop_text(result, verb="killed"))

    @compute_group.command(
        name="rescue", description="Open a free CPU rescue machine on your grant."
    )
    async def compute_rescue(self, interaction: discord.Interaction) -> None:
        await self._defer(interaction)
        guild_id = self._interaction_guild_id(interaction)
        if guild_id is None or self.store is None:
            await self._followup(interaction, "Compute isn't configured for this server.")
            return
        try:
            grants = list(
                await self.store.get_active_modal_grants_for_user(
                    int(guild_id), interaction.user.id
                )
                or []
            )
            grant = self._select_grant(grants, prefer_active=False)
            if grant is None:
                await self._followup(interaction, self._grant_choice_text(grants))
                return
            result = await self.service.open_rescue_machine(
                int(guild_id), int(grant.get("id")), interaction.user.id, can_dm=True
            )
        except ComputeError as exc:
            await self._followup(interaction, str(exc) or "Couldn't open a rescue machine.")
            return
        except Exception:  # noqa: BLE001
            self.log.error("ArtCompute /compute rescue failed", exc_info=True)
            await self._followup(interaction, "Couldn't open a rescue machine — try again.")
            return
        delivered = await self.deliver_start_result(
            interaction.user, result, fallback_channel=interaction.channel
        )
        await self._followup(interaction, self._start_status_text(result, dm_delivered=delivered))

    @compute_group.command(name="start", description="Start a metered GPU on your grant.")
    @app_commands.choices(
        gpu=[app_commands.Choice(name=key, value=key) for key in LAUNCH_GPU_TYPES]
    )
    async def compute_start(
        self, interaction: discord.Interaction, gpu: app_commands.Choice[str]
    ) -> None:
        await self._defer(interaction)
        guild_id = self._interaction_guild_id(interaction)
        if guild_id is None or self.store is None:
            await self._followup(interaction, "Compute isn't configured for this server.")
            return
        try:
            grants = list(
                await self.store.get_active_modal_grants_for_user(
                    int(guild_id), interaction.user.id
                )
                or []
            )
            grant = self._select_grant(grants, prefer_active=True)
            if grant is None:
                await self._followup(interaction, self._grant_choice_text(grants))
                return
            result = await self.service.start_machine(
                int(guild_id),
                int(grant.get("id")),
                interaction.user.id,
                gpu.value,
                can_dm=True,
            )
        except ComputeError as exc:
            await self._followup(interaction, str(exc) or "Couldn't start that machine.")
            return
        except Exception:  # noqa: BLE001
            self.log.error("ArtCompute /compute start failed", exc_info=True)
            await self._followup(interaction, "Couldn't start that machine — try again.")
            return
        delivered = await self.deliver_start_result(
            interaction.user, result, fallback_channel=interaction.channel
        )
        await self._followup(interaction, self._start_status_text(result, dm_delivered=delivered))

    @compute_group.command(
        name="set-key", description="Save your own SSH public key for machine access."
    )
    @app_commands.describe(key="Your SSH public key (contents of ~/.ssh/id_ed25519.pub).")
    async def compute_set_key(self, interaction: discord.Interaction, key: str) -> None:
        await self._defer(interaction)
        guild_id = self._interaction_guild_id(interaction)
        if guild_id is None:
            await self._followup(interaction, "Compute isn't configured for this server.")
            return
        try:
            data = await self.service.set_ssh_key(int(guild_id), interaction.user.id, key)
        except ComputeError as exc:
            await self._followup(interaction, str(exc) or "That key didn't work.")
            return
        except Exception:  # noqa: BLE001
            self.log.error("ArtCompute /compute set-key failed", exc_info=True)
            await self._followup(interaction, "I couldn't save that key — try again.")
            return
        tail = " It's already authorised on your running machine." if data.get("live_rotated") else ""
        await self._followup(
            interaction,
            f"✅ Saved your SSH public key (fingerprint `{data.get('fingerprint')}`).{tail}",
        )

    # ------------------------------------------------------ admin-only commands

    @app_commands.command(
        name="compute-kill-all",
        description="Admin: terminate every ArtCompute sandbox and close its session.",
    )
    async def compute_kill_all(self, interaction: discord.Interaction) -> None:
        if not await self._require_admin(interaction):
            return
        await self._defer(interaction)
        try:
            result = await self.service.kill_all_sandboxes()
        except Exception:  # noqa: BLE001
            self.log.error("ArtCompute kill-all failed", exc_info=True)
            await self._followup(interaction, "Kill-all failed — check the logs.")
            return
        terminated = result.get("terminated") or []
        failed = result.get("failed") or {}
        lines = [
            f"Terminated **{len(terminated)}** sandbox(es); "
            f"closed **{result.get('sessions_closed', 0)}** session(s)."
        ]
        if failed:
            lines.append(f"⚠️ {len(failed)} sandbox(es) failed to terminate — see logs.")
        await self._followup(interaction, "\n".join(lines))

    @app_commands.command(
        name="compute-ban", description="Admin: ban a user from compute and stop their machine."
    )
    @app_commands.describe(user_id="Discord user id to ban", reason="Optional reason")
    async def compute_ban(
        self, interaction: discord.Interaction, user_id: str, reason: Optional[str] = None
    ) -> None:
        if not await self._require_admin(interaction):
            return
        await self._defer(interaction)
        guild_id = self._interaction_guild_id(interaction)
        if guild_id is None:
            await self._followup(interaction, "Compute isn't configured for this server.")
            return
        try:
            target = int(str(user_id).strip())
        except (TypeError, ValueError):
            await self._followup(interaction, "Give me a numeric Discord user id.")
            return
        try:
            result = await self.service.ban_account(
                int(guild_id), target, reason=(reason or None)
            )
        except Exception:  # noqa: BLE001
            self.log.error("ArtCompute ban failed", exc_info=True)
            await self._followup(interaction, "Ban failed — check the logs.")
            return
        stopped = "stopped" if result.get("machine_stopped") else "nothing was running"
        await self._followup(
            interaction,
            f"🚫 <@{target}> is banned from compute ({result.get('ban_reason') or 'no reason'}); "
            f"their machine was {stopped}.",
        )

    @app_commands.command(
        name="compute-record-topup",
        description="Admin: record an on-chain SOL → compute-pool conversion.",
    )
    @app_commands.describe(
        sol_tx_sig="Solana transaction signature",
        sol_amount="SOL amount converted",
        usd_micros="Micro-USD credited to the pool",
    )
    async def compute_record_topup(
        self,
        interaction: discord.Interaction,
        sol_tx_sig: str,
        sol_amount: float,
        usd_micros: int,
    ) -> None:
        if not await self._require_admin(interaction):
            return
        await self._defer(interaction)
        guild_id = self._interaction_guild_id(interaction)
        if guild_id is None:
            await self._followup(interaction, "Compute isn't configured for this server.")
            return
        try:
            result = await self.service.record_treasury_conversion(
                int(guild_id), sol_tx_sig, float(sol_amount), int(usd_micros),
                interaction.user.id,
            )
        except Exception:  # noqa: BLE001
            self.log.error("ArtCompute record-topup failed", exc_info=True)
            await self._followup(interaction, "Top-up failed — check the logs.")
            return
        ok = bool(result.get("ok", True))
        await self._followup(
            interaction,
            f"✅ Recorded treasury credit of **${int(usd_micros) / _MICROS_PER_USD:,.2f}** "
            f"(tx `{sol_tx_sig}`)." if ok else
            f"⚠️ Top-up not applied ({result.get('error') or 'unknown'}).",
        )

    @app_commands.command(
        name="compute-fleet", description="Admin: list every compute machine on the clock."
    )
    async def compute_fleet(self, interaction: discord.Interaction) -> None:
        if not await self._require_admin(interaction):
            return
        await self._defer(interaction)
        if self.store is None:
            await self._followup(interaction, "Compute isn't configured for this server.")
            return
        guild_id = self._interaction_guild_id(interaction)
        try:
            sessions = list(
                await self.store.list_open_compute_sessions(guild_id) or []
            )
        except Exception:  # noqa: BLE001
            self.log.error("ArtCompute fleet listing failed", exc_info=True)
            await self._followup(interaction, "Couldn't list the fleet — check the logs.")
            return
        if not sessions:
            await self._followup(interaction, "No compute machines are on the clock.")
            return
        lines = [f"**{len(sessions)}** machine(s) running:"]
        for session in sessions[:40]:
            label = _gpu_label(session)
            lines.append(
                f"• `{session.get('id')}` · <@{session.get('discord_user_id')}> · "
                f"{label} · `{session.get('state')}` · deadline "
                f"{_fmt_dt(parse_ts(session.get('hard_deadline_at')))}"
            )
        await self._followup(interaction, "\n".join(lines))


async def setup(bot: commands.Bot) -> None:
    """Load hook: ``main.py`` owns service construction and passes it in."""
    service = getattr(bot, "compute_service", None)
    if service is None:
        logger.warning("ComputeCog: no bot.compute_service; compute surface not loaded")
        return
    await bot.add_cog(ComputeCog(bot, service))
    logger.info("ComputeCog loaded.")
