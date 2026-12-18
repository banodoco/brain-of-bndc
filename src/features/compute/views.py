"""Restart-safe persistent Discord views for ArtCompute (Wave 2).

Every control the bot posts for a compute session (grant approval, re-up
approval, credential recovery, idle-stop) must keep working after a Railway
restart — the process that rendered the button is gone, so the state has to
live somewhere durable.

We use :class:`discord.ui.DynamicItem` (discord.py >= 2.4): the item class is
registered once at startup and, on every interaction, discord.py rebuilds it
from the ``custom_id`` via a template regex. That lets a single registration
serve unbounded ids like ``ac:reup:approve:1234`` with no per-instance
``bot.add_view`` bookkeeping.

Dependencies (the compute service, the DM deliverer, a session lookup) are
injected through :func:`register_compute_views` and read from a module-level
registry, because :meth:`DynamicItem.from_custom_id` is a classmethod and has
no constructor-injection hook. Wave 3's ``ComputeCog`` calls
``register_compute_views`` in ``setup_hook``.

SECURITY: no callback in this module ever logs or returns SSH key material.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Optional

import discord
from discord import ui

from src.features.compute import dm as compute_dm

logger = logging.getLogger("DiscordBot")

DYNAMIC_ITEMS_SUPPORTED = hasattr(ui, "DynamicItem")

# Ids are Discord snowflakes or BIGSERIAL row ids (which start at 1), so keep
# the numeric pattern permissive but anchored: a stray suffix must never
# resolve to the wrong handler.
_ID = r"[0-9]{1,25}"
_UUID = r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"

_MICROS_PER_USD = 1_000_000


def is_admin_user(user_id: int) -> bool:
    """Return True only for the configured ``ADMIN_USER_ID``.

    Fail-closed: an unset, blank, or non-numeric ``ADMIN_USER_ID`` grants
    nobody admin rights.
    """
    raw = os.getenv("ADMIN_USER_ID")
    if not raw or not str(raw).strip():
        return False
    try:
        return int(str(user_id).strip()) == int(str(raw).strip())
    except (TypeError, ValueError):
        return False


# --------------------------------------------------------------------------
# Dependency injection
# --------------------------------------------------------------------------


@dataclass
class ComputeViewDeps:
    """Everything the persistent items need, supplied at startup."""

    service: Any = None
    # dm_deliver(user_or_interaction, messages) -> bool: delivers a formatted
    # SSH handoff. Unused by the views themselves (they post ephemerally) but
    # kept so Wave 3 can hand the same callable to both paths.
    dm_deliver: Optional[Callable[..., Awaitable[bool]]] = None
    # session_lookup(session_uuid) -> dict | None with discord_user_id + state.
    session_lookup: Optional[Callable[[str], Awaitable[Optional[dict]]]] = None
    # grant_decision_handler(*, interaction, action, thread_id) -> Any: the
    # grants cog owns the pending-application flow, so it supplies the handler.
    grant_decision_handler: Optional[Callable[..., Awaitable[Any]]] = None
    extras: dict = field(default_factory=dict)


_DEPS = ComputeViewDeps()


def get_deps() -> ComputeViewDeps:
    """Expose the live registry (tests / the cog may inspect or patch it)."""
    return _DEPS


def _set_deps(deps: ComputeViewDeps) -> None:
    global _DEPS
    _DEPS = deps


# --------------------------------------------------------------------------
# Interaction helpers
# --------------------------------------------------------------------------


async def _reply(interaction: discord.Interaction, text: str, *, ephemeral: bool = True) -> None:
    """Reply to an interaction that has not been responded to yet."""
    try:
        if interaction.response.is_done():
            await interaction.followup.send(text, ephemeral=ephemeral)
        else:
            await interaction.response.send_message(text, ephemeral=ephemeral)
    except (discord.Forbidden, discord.HTTPException) as exc:
        logger.warning("ArtCompute view reply failed: %s", type(exc).__name__)


async def _followup(interaction: discord.Interaction, text: str, *, ephemeral: bool = True) -> None:
    """Send a follow-up (interaction already deferred/responded)."""
    try:
        await interaction.followup.send(text, ephemeral=ephemeral)
    except (discord.Forbidden, discord.HTTPException) as exc:
        logger.warning("ArtCompute view follow-up failed: %s", type(exc).__name__)


def _field(result: Any, name: str, default: Any = None) -> Any:
    """Read ``name`` from a dataclass/object or a dict result."""
    if result is None:
        return default
    if isinstance(result, dict):
        return result.get(name, default)
    return getattr(result, name, default)


def _consume_private_key(result: Any) -> Optional[str]:
    """Take the one-shot private key off a result, preferring its own consumer.

    ``StartMachineResult.consume_ephemeral_private_key`` clears the field after
    the single read, so the secret's in-memory lifetime is as short as possible.
    """
    consumer = getattr(result, "consume_ephemeral_private_key", None)
    if callable(consumer):
        return consumer()
    return _field(result, "ephemeral_private_key")


def _is_ok(result: Any) -> bool:
    if result is None:
        return False
    if isinstance(result, dict):
        return bool(result.get("ok"))
    ok = getattr(result, "ok", None)
    return bool(ok) if ok is not None else True


def _artist_error_text(exc: Exception, fallback: str) -> str:
    """Use the service's own artist-facing message when it supplies one.

    ``ComputeError`` messages are written to be shown to the artist (with a
    stable machine-readable ``code``); anything else is unexpected, so we fall
    back to the generic text rather than leaking an internal ``str()``.
    """
    code = getattr(exc, "code", None)
    text = str(exc).strip()
    if code and text:
        return f"{text}\n-# `{code}`"
    return fallback


async def _lookup_session(session_uuid: str) -> Optional[dict]:
    lookup = _DEPS.session_lookup
    if lookup is None:
        return None
    try:
        return await lookup(session_uuid)
    except Exception as exc:  # a lookup failure must not become a silent allow
        logger.warning("ArtCompute session lookup failed: %s: %s", type(exc).__name__, exc)
        return None


def _session_owner_matches(session: Optional[dict], user_id: int) -> Optional[bool]:
    """``None`` when the session or its owner is unknown (defer to the service)."""
    if not isinstance(session, dict):
        return None
    owner = session.get("discord_user_id")
    if owner is None:
        return None
    try:
        return int(owner) == int(user_id)
    except (TypeError, ValueError):
        return False


def _resolve_guild_id(interaction: discord.Interaction, session: Any) -> Optional[int]:
    """The guild a control belongs to, falling back to the session row.

    The idle-stop and credential-recovery buttons normally live in a *DM*,
    where ``interaction.guild_id`` is ``None``. The looked-up session row is
    then the only trustworthy source — passing ``None`` straight to the
    service (``int(guild_id)``) is what used to blow up, leaving the machine
    billing. Returns ``None`` only when neither source names a guild.
    """
    guild_id = interaction.guild_id
    if guild_id is None and isinstance(session, dict):
        guild_id = session.get("guild_id")
    if guild_id is None:
        return None
    try:
        return int(guild_id)
    except (TypeError, ValueError):
        return None


async def _notify_user(client: Any, user_id: Any, text: str) -> None:
    """Best-effort DM. No key material ever passes through here."""
    if client is None or user_id is None:
        return
    try:
        user = client.get_user(int(user_id)) or await client.fetch_user(int(user_id))
    except Exception as exc:
        logger.warning("ArtCompute notify: user lookup failed: %s", type(exc).__name__)
        return
    if user is None:
        return
    try:
        await user.send(text)
    except (discord.Forbidden, discord.HTTPException) as exc:
        logger.warning("ArtCompute notify DM failed: %s", type(exc).__name__)


async def _handle_grant_decision(interaction: discord.Interaction, action: str, thread_id: int) -> None:
    await _reply_if_not_admin(interaction)
    if not is_admin_user(interaction.user.id):
        return
    await _defer(interaction, ephemeral=True)
    handler = _DEPS.grant_decision_handler
    if handler is None:
        await _followup(interaction, "Grant approvals aren't wired up in this deployment.")
        return
    try:
        result = await handler(interaction=interaction, action=action, thread_id=int(thread_id))
    except Exception as exc:
        logger.warning("ArtCompute grant decision failed: %s: %s", type(exc).__name__, exc)
        await _followup(interaction, "I couldn't process that grant decision \u2014 check the logs.")
        return
    verb = "approved" if action == "approve" else "rejected"
    if _is_ok(result) or result is None:
        await _followup(interaction, f"Grant decision recorded: **{verb}** (thread {thread_id}).")
    else:
        detail = _field(result, "error") or _field(result, "detail") or "unknown_error"
        await _followup(interaction, f"Grant decision not applied ({detail}).")


async def _reply_if_not_admin(interaction: discord.Interaction) -> None:
    """Reply 'admin-only' and log when a non-admin presses an admin control."""
    if is_admin_user(interaction.user.id):
        return
    logger.warning("ArtCompute admin control pressed by non-admin %s", interaction.user.id)
    await _reply(interaction, "This control is admin-only.", ephemeral=True)


async def _defer(interaction: discord.Interaction, *, ephemeral: bool) -> None:
    try:
        if not interaction.response.is_done():
            await interaction.response.defer(ephemeral=ephemeral)
    except (discord.Forbidden, discord.HTTPException) as exc:
        logger.warning("ArtCompute view defer failed: %s", type(exc).__name__)


# --------------------------------------------------------------------------
# Dynamic items (persistent across restarts)
# --------------------------------------------------------------------------

if DYNAMIC_ITEMS_SUPPORTED:

    class AdminGrantApprovalButton(ui.DynamicItem[ui.Button], template=rf"^ac:grant:(?P<action>approve|reject):(?P<thread_id>{_ID})$"):
        """Approve/reject a pending ``modal_compute`` grant application."""

        def __init__(self, action: str, thread_id: int):
            self.action = action if action in ("approve", "reject") else "approve"
            self.thread_id = int(thread_id)
            label = "Approve grant" if self.action == "approve" else "Reject grant"
            style = discord.ButtonStyle.success if self.action == "approve" else discord.ButtonStyle.danger
            super().__init__(
                ui.Button(label=label, style=style, custom_id=f"ac:grant:{self.action}:{self.thread_id}")
            )

        @classmethod
        async def from_custom_id(cls, interaction, item, match):
            return cls(action=match["action"], thread_id=int(match["thread_id"]))

        async def callback(self, interaction: discord.Interaction) -> None:
            await _handle_grant_decision(interaction, self.action, self.thread_id)

    class AdminReupApprovalButton(ui.DynamicItem[ui.Button], template=rf"^ac:reup:(?P<action>approve|reject):(?P<request_id>{_ID})$"):
        """Approve/reject a ``pending_admin`` compute re-up request."""

        def __init__(self, action: str, request_id: int):
            self.action = action if action in ("approve", "reject") else "approve"
            self.request_id = int(request_id)
            label = "Approve re-up" if self.action == "approve" else "Reject re-up"
            style = discord.ButtonStyle.success if self.action == "approve" else discord.ButtonStyle.danger
            super().__init__(
                ui.Button(label=label, style=style, custom_id=f"ac:reup:{self.action}:{self.request_id}")
            )

        @classmethod
        async def from_custom_id(cls, interaction, item, match):
            return cls(action=match["action"], request_id=int(match["request_id"]))

        async def callback(self, interaction: discord.Interaction) -> None:
            await _handle_reup_decision(interaction, self.action, self.request_id)

    class CredentialRecoveryButton(ui.DynamicItem[ui.Button], template=rf"^ac:rotate_creds:(?P<session_uuid>{_UUID})$"):
        """Rotate a session's SSH credentials and re-send the handoff."""

        def __init__(self, session_uuid: str):
            self.session_uuid = str(session_uuid)
            super().__init__(
                ui.Button(
                    label="Send me fresh SSH keys",
                    style=discord.ButtonStyle.primary,
                    custom_id=f"ac:rotate_creds:{self.session_uuid}",
                )
            )

        @classmethod
        async def from_custom_id(cls, interaction, item, match):
            return cls(session_uuid=match["session_uuid"])

        async def callback(self, interaction: discord.Interaction) -> None:
            await _handle_rotate_credentials(interaction, self.session_uuid)

    class IdleStopButton(ui.DynamicItem[ui.Button], template=rf"^ac:idle_stop:(?P<session_uuid>{_UUID})$"):
        """Stop the owner's running session (idle nudge control)."""

        def __init__(self, session_uuid: str):
            self.session_uuid = str(session_uuid)
            super().__init__(
                ui.Button(
                    label="Stop machine",
                    style=discord.ButtonStyle.danger,
                    custom_id=f"ac:idle_stop:{self.session_uuid}",
                )
            )

        @classmethod
        async def from_custom_id(cls, interaction, item, match):
            return cls(session_uuid=match["session_uuid"])

        async def callback(self, interaction: discord.Interaction) -> None:
            await _handle_idle_stop(interaction, self.session_uuid)

    class AdminGrantApprovalView(discord.ui.View):
        """Render the grant approve/reject pair on a message."""

        def __init__(self, thread_id: int):
            super().__init__(timeout=None)
            self.thread_id = int(thread_id)
            self.add_item(AdminGrantApprovalButton("approve", self.thread_id))
            self.add_item(AdminGrantApprovalButton("reject", self.thread_id))

    class AdminReupApprovalView(discord.ui.View):
        """Render the re-up approve/reject pair on a message."""

        def __init__(self, request_id: int):
            super().__init__(timeout=None)
            self.request_id = int(request_id)
            self.add_item(AdminReupApprovalButton("approve", self.request_id))
            self.add_item(AdminReupApprovalButton("reject", self.request_id))

    class CredentialRecoveryView(discord.ui.View):
        """Render the 'send me fresh SSH keys' control."""

        def __init__(self, session_uuid: str):
            super().__init__(timeout=None)
            self.session_uuid = str(session_uuid)
            self.add_item(CredentialRecoveryButton(self.session_uuid))

    class IdleStopView(discord.ui.View):
        """Render the idle-stop control."""

        def __init__(self, session_uuid: str):
            super().__init__(timeout=None)
            self.session_uuid = str(session_uuid)
            self.add_item(IdleStopButton(self.session_uuid))

else:  # pragma: no cover - discord.py is pinned to ~=2.7.1
    logger.warning(
        "discord.ui.DynamicItem unavailable (discord.py < 2.4); ArtCompute persistent views disabled"
    )


# --------------------------------------------------------------------------
# Re-up / credential-recovery / idle-stop handlers
# --------------------------------------------------------------------------


async def _handle_reup_decision(interaction: discord.Interaction, action: str, request_id: int) -> None:
    await _reply_if_not_admin(interaction)
    if not is_admin_user(interaction.user.id):
        return
    await _defer(interaction, ephemeral=True)

    service = _DEPS.service
    if service is None:
        await _followup(interaction, "Compute service isn't available in this deployment.")
        return

    approve = action == "approve"
    try:
        result = await service.resolve_admin_reup(
            int(request_id), interaction.user.id, approve=approve
        )
    except Exception as exc:
        logger.warning("ArtCompute re-up decision failed: %s: %s", type(exc).__name__, exc)
        await _followup(
            interaction,
            _artist_error_text(exc, "I couldn't record that re-up decision \u2014 check the logs."),
        )
        return

    ok = _is_ok(result)
    verb = "approved" if approve else "rejected"
    if ok:
        outcome = f"\u2705 Re-up request `{request_id}` **{verb}** by <@{interaction.user.id}>."
    else:
        detail = _field(result, "error") or _field(result, "detail") or "unknown_error"
        outcome = f"\u26A0\uFE0F Re-up request `{request_id}` not applied ({detail})."

    # Update the original approval message so the thread reflects reality.
    message = interaction.message
    if message is not None:
        try:
            original = message.content or ""
            await message.edit(content=f"{original}\n\n{outcome}".strip(), view=None)
        except (discord.Forbidden, discord.HTTPException) as exc:
            logger.warning("ArtCompute re-up message edit failed: %s", type(exc).__name__)

    await _followup(interaction, outcome)

    requested_by = _field(result, "requested_by")
    if requested_by is not None:
        if ok:
            note = (
                f"\U0001F501 Your compute re-up request (`{request_id}`) was **{verb}**. "
                "Reply `status` to see your updated balance."
            )
        else:
            detail = _field(result, "error") or _field(result, "detail") or "unknown_error"
            note = f"Your compute re-up request (`{request_id}`) was **{verb}** ({detail})."
        await _notify_user(interaction.client, requested_by, note)


async def _handle_rotate_credentials(interaction: discord.Interaction, session_uuid: str) -> None:
    user = interaction.user

    session = await _lookup_session(session_uuid)
    owner_ok = _session_owner_matches(session, user.id)
    if owner_ok is False:
        await _reply(interaction, "That machine isn't yours.", ephemeral=True)
        return
    if isinstance(session, dict):
        state = session.get("state")
        if state is not None and state != "running":
            await _reply(interaction, f"That machine isn't running (state: `{state}`).", ephemeral=True)
            return

    guild_id = _resolve_guild_id(interaction, session)
    if guild_id is None:
        await _reply(
            interaction,
            "I can't tell which server that machine belongs to \u2014 "
            "try again from your grant thread.",
            ephemeral=True,
        )
        return

    await _defer(interaction, ephemeral=True)

    service = _DEPS.service
    if service is None:
        await _followup(interaction, "Compute service isn't available in this deployment.")
        return

    try:
        result = await service.rotate_credentials(guild_id, session_uuid, user.id)
    except Exception as exc:
        logger.warning("ArtCompute credential rotation failed: %s: %s", type(exc).__name__, exc)
        await _followup(
            interaction,
            _artist_error_text(exc, "I couldn't rotate your keys \u2014 please try again shortly."),
        )
        return

    if not _is_ok(result):
        detail = _field(result, "error") or _field(result, "detail") or "unknown_error"
        await _followup(interaction, f"Rotation failed ({detail}).")
        return

    # Post the fresh handoff ephemerally — key material stays out of the channel.
    try:
        messages = compute_dm.format_ssh_handoff_messages(
            gpu_label=_field(result, "gpu_label", "ArtCompute"),
            vram_gb=_field(result, "vram_gb", 0) or 0,
            hours_left=_field(result, "remaining_hours", 0.0) or 0.0,
            usd_left=float(_field(result, "remaining_usd_micros", 0) or 0) / _MICROS_PER_USD,
            hard_deadline_utc=_field(result, "hard_deadline_at"),
            ssh_host=_field(result, "ssh_host", ""),
            ssh_port=_field(result, "ssh_port", 22),
            host_public_key=_field(result, "host_public_key", ""),
            host_key_fingerprint=_field(result, "host_key_fingerprint", ""),
            session_short_id=str(_field(result, "session_uuid", session_uuid))[:8],
            ephemeral_private_key=_consume_private_key(result),
            is_rescue=bool(_field(result, "is_rescue", False)),
        )
    except ValueError as exc:
        logger.error("ArtCompute handoff formatting failed: %s", exc)
        await _followup(interaction, "Fresh keys were rotated, but I couldn't format the handoff.")
        return

    for message in messages:
        await _followup(interaction, message, ephemeral=True)


async def _handle_idle_stop(interaction: discord.Interaction, session_uuid: str) -> None:
    user = interaction.user

    session = await _lookup_session(session_uuid)
    owner_ok = _session_owner_matches(session, user.id)
    if owner_ok is False:
        await _reply(interaction, "That machine isn't yours.", ephemeral=True)
        return

    guild_id = _resolve_guild_id(interaction, session)
    if guild_id is None:
        await _reply(
            interaction,
            "I can't tell which server that machine belongs to \u2014 "
            "try again from your grant thread.",
            ephemeral=True,
        )
        return

    await _defer(interaction, ephemeral=True)

    service = _DEPS.service
    if service is None:
        await _followup(interaction, "Compute service isn't available in this deployment.")
        return

    try:
        result = await service.stop_machine(
            guild_id, user.id, session_uuid=session_uuid, reason="user_stopped"
        )
    except Exception as exc:
        logger.warning("ArtCompute idle stop failed: %s: %s", type(exc).__name__, exc)
        await _followup(
            interaction,
            _artist_error_text(exc, "I couldn't stop that machine \u2014 check the logs."),
        )
        return

    if _is_ok(result):
        outcome = "\U0001F6D1 Machine **stopped**. Billing has ended."
    else:
        detail = _field(result, "error") or _field(result, "detail") or "unknown_error"
        outcome = f"Stop request not applied ({detail})."

    message = interaction.message
    if message is not None:
        try:
            original = message.content or ""
            await message.edit(content=f"{original}\n\n{outcome}".strip(), view=None)
        except (discord.Forbidden, discord.HTTPException) as exc:
            logger.warning("ArtCompute idle-stop message edit failed: %s", type(exc).__name__)

    await _followup(interaction, outcome)


# --------------------------------------------------------------------------
# Startup registration
# --------------------------------------------------------------------------


def register_compute_views(
    bot,
    *,
    service: Any = None,
    dm_deliver: Optional[Callable[..., Awaitable[bool]]] = None,
    session_lookup: Optional[Callable[[str], Awaitable[Optional[dict]]]] = None,
    grant_decision_handler: Optional[Callable[..., Awaitable[Any]]] = None,
    **extras: Any,
) -> bool:
    """Register the persistent ArtCompute items on ``bot`` and wire deps.

    Called once from ``ComputeCog.setup_hook``. Returns ``True`` on success;
    ``False`` (with a logged error) when the installed discord.py predates
    :class:`discord.ui.DynamicItem`.

    ``service`` defaults to ``bot.compute_service`` when omitted, so the cog can
    simply call ``register_compute_views(self.bot)`` after building the service.
    """
    _set_deps(
        ComputeViewDeps(
            service=service if service is not None else getattr(bot, "compute_service", None),
            dm_deliver=dm_deliver,
            session_lookup=session_lookup,
            grant_decision_handler=grant_decision_handler,
            extras=dict(extras),
        )
    )

    if not DYNAMIC_ITEMS_SUPPORTED:
        logger.error("Cannot register ArtCompute views: discord.ui.DynamicItem is unavailable.")
        return False

    try:
        bot.add_dynamic_items(
            AdminGrantApprovalButton,
            AdminReupApprovalButton,
            CredentialRecoveryButton,
            IdleStopButton,
        )
    except Exception as exc:
        logger.error("Failed to register ArtCompute dynamic items: %s: %s", type(exc).__name__, exc)
        return False
    logger.info("Registered ArtCompute persistent views (4 dynamic items).")
    return True


_BASE_EXPORTS = [
    "is_admin_user",
    "register_compute_views",
    "get_deps",
    "ComputeViewDeps",
    "DYNAMIC_ITEMS_SUPPORTED",
]
_ITEM_EXPORTS = [
    "AdminGrantApprovalButton",
    "AdminReupApprovalButton",
    "CredentialRecoveryButton",
    "IdleStopButton",
    "AdminGrantApprovalView",
    "AdminReupApprovalView",
    "CredentialRecoveryView",
    "IdleStopView",
]
__all__ = _BASE_EXPORTS + (_ITEM_EXPORTS if DYNAMIC_ITEMS_SUPPORTED else [])
