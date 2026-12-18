"""Compute-grant tools for the ArtCompute agent turn.

This module is the single translation layer between an LLM tool call and
:class:`~src.features.compute.service.ComputeService`. It exists because a
compute turn is executor-scoped: any member can trigger it, so nothing the model
sends is trustworthy.

Two invariants are enforced here rather than by prompt text:

1. **Identity is never read from ``tool_input``.** ``user_id``,
   ``discord_user_id``, ``applicant_id``, ``guild_id``, ``thread_id`` and
   ``session_id`` are stripped before dispatch, and every call is made with the
   trusted ``requester_id`` / ``trusted_guild_id`` / ``trusted_grant_thread_id``
   arguments supplied by the caller. A prompt-injected model therefore cannot
   act on behalf of somebody else.

2. **Private keys never reach the model.** ``start_machine`` and
   ``open_rescue_machine`` hand the SSH handoff straight to ``dm_deliver_cb``
   (the DM sender) and return only redacted metadata. The ephemeral private key
   is consumed exactly once, in memory, and is never returned, logged or stored.

``request_reup`` is public-forum only: a re-up has to leave an evidence trail
and a visible request message, so a DM turn is refused outright.
"""

from __future__ import annotations

import logging
import math
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Dict, List, Mapping, Optional, Tuple

from src.features.compute import catalog

logger = logging.getLogger('DiscordBot')

#: Identity-bearing keys the LLM must never be able to set. Dropped from every
#: tool input before dispatch — identity comes only from the trusted kwargs.
_FORGED_IDENTITY_KEYS = frozenset({
    'user_id',
    'discord_user_id',
    'applicant_id',
    'guild_id',
    'thread_id',
    'session_id',
})

#: Tools that may only run in the public grant thread. Re-ups are a public,
#: reviewable act: the request message becomes the durable approval anchor and
#: the evidence must be visible to whoever reviews it.
FORUM_ONLY_TOOLS = frozenset({'request_reup'})

#: Launch SKUs the model may pick. Derived from the catalog so a new SKU shows
#: up here automatically; the zero-rate rescue CPU is never a model choice.
LAUNCH_GPU_TYPES: List[str] = [
    spec.key for spec in catalog.list_enabled_gpus() if not spec.is_rescue
]

_MICROS_PER_USD = 1_000_000


def _tool(name: str, description: str, properties: Optional[Dict[str, Any]] = None,
          required: Optional[List[str]] = None) -> Dict[str, Any]:
    """Build one Anthropic-format tool schema."""
    return {
        "name": name,
        "description": description,
        "input_schema": {
            "type": "object",
            "properties": properties or {},
            "required": required or [],
        },
    }


COMPUTE_TOOLS: List[Dict[str, Any]] = [
    _tool(
        "check_balance",
        (
            "Show the artist's ArtCompute credit: remaining USD, how many hours "
            "that buys on each GPU type, the auto re-up headroom left, and whether "
            "a machine is running right now. Read-only and safe to call freely."
        ),
    ),
    _tool(
        "machine_status",
        (
            "Report the artist's current compute machine: state, GPU, uptime, "
            "hours left, hard deadline and whether it is a rescue box. Read-only."
        ),
    ),
    _tool(
        "start_machine",
        (
            "Start a new metered GPU machine on the artist's grant and DM them "
            "their SSH credentials. The credentials are delivered out-of-band and "
            "are never shown to you, so never claim to know their private key. "
            "Never pass a user id, guild id or thread id: the machine always "
            "belongs to the person you are talking to."
        ),
        {
            "gpu_type": {
                "type": "string",
                "enum": LAUNCH_GPU_TYPES,
                "description": (
                    "Which GPU to run. Shorthands are accepted too "
                    "(e.g. `a100`, `rtx6000`, `h200`)."
                ),
            },
            "grant_id": {
                "type": "integer",
                "description": (
                    "Optional grant id. Omit it unless the artist has more than one "
                    "grant and named a specific one."
                ),
            },
        },
        ["gpu_type"],
    ),
    _tool(
        "stop_machine",
        (
            "Gracefully stop the artist's running machine: syncs the workspace "
            "volume, terminates the sandbox and settles the bill. Works even while "
            "new admissions are paused."
        ),
    ),
    _tool(
        "kill_machine",
        (
            "Kill the artist's running machine immediately, without the graceful "
            "workspace sync. Use only when a graceful stop is not possible or the "
            "artist explicitly asks for an immediate kill."
        ),
    ),
    _tool(
        "open_rescue_machine",
        (
            "Open the free CPU rescue box attached to the artist's persistent "
            "/workspace volume, to recover work after a machine died or ran out of "
            "credit. Free of charge and capped by a rolling rescue window, so it is "
            "never blocked by the admissions pause."
        ),
        {
            "grant_id": {
                "type": "integer",
                "description": "Optional grant id whose volume should be mounted.",
            },
        },
    ),
    _tool(
        "set_ssh_key",
        (
            "Save the artist's own SSH public key so future machines authorise it "
            "(and rotate the authorised key on the running machine, if any). Use "
            "this when the artist wants to use a key they already hold instead of "
            "the one-time key the bot DMs them."
        ),
        {
            "public_key": {
                "type": "string",
                "description": (
                    "The artist's SSH public key, e.g. the contents of "
                    "~/.ssh/id_ed25519.pub. A public key only — never a private key."
                ),
            },
        },
        ["public_key"],
    ),
    _tool(
        "request_reup",
        (
            "Request a compute top-up for the artist's grant. Only valid in the "
            "public grant forum thread (never in DMs), because the request message "
            "and its progress evidence are what the top-up is reviewed against. "
            "Name the hours and (optionally) the GPU; the price is always derived "
            "from the catalog, never from you. The request may be approved "
            "automatically or queued for an admin decision."
        ),
        {
            "hours": {
                "type": "number",
                "description": (
                    f"Hours of compute to top up (greater than 0, at most "
                    f"{catalog.MAX_GRANT_HOURS})."
                ),
            },
            "gpu_type": {
                "type": "string",
                "enum": LAUNCH_GPU_TYPES,
                "description": (
                    "Optional; defaults to the grant's current GPU. "
                    "Shorthands are accepted too (e.g. `a100`)."
                ),
            },
        },
        ["hours"],
    ),
]

COMPUTE_TOOL_NAMES = frozenset(tool["name"] for tool in COMPUTE_TOOLS)


def compute_tools_for_turn(*, is_dm: bool) -> List[Dict[str, Any]]:
    """Tool schemas the model may see in one compute turn.

    A DM turn offers everything except ``request_reup``: re-ups must happen in
    the public grant thread. This mirrors the executor-side refusal in
    :func:`execute_compute_tool`, so a hidden tool can never be smuggled back in
    by a crafted tool call.
    """
    if not is_dm:
        return list(COMPUTE_TOOLS)
    return [tool for tool in COMPUTE_TOOLS if tool["name"] not in FORUM_ONLY_TOOLS]


# --------------------------------------------------------------------------- helpers


def _error(code: str, message: str, **extra: Any) -> Dict[str, Any]:
    """Build a refusal result. ``success`` stays False so the loop flags it."""
    return {"success": False, "ok": False, "error": code, "message": message, **extra}


def strip_forged_identity_args(tool_input: Any) -> Dict[str, Any]:
    """Return a copy of ``tool_input`` with every identity-bearing key removed."""
    if not isinstance(tool_input, Mapping):
        return {}
    return {key: value for key, value in tool_input.items() if key not in _FORGED_IDENTITY_KEYS}


def _as_int(value: Any) -> Optional[int]:
    """Coerce a tool-supplied value to ``int``, rejecting bools and junk."""
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _as_hours(value: Any) -> Optional[float]:
    """Coerce a tool-supplied hour count to a finite, positive float."""
    if value is None or isinstance(value, bool):
        return None
    try:
        hours = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(hours) or hours <= 0:
        return None
    return hours


def _gpu_arg(args: Mapping[str, Any], *, fallback: Optional[str] = None
             ) -> Tuple[Optional[str], Optional[Dict[str, Any]]]:
    """Validate and canonicalise the ``gpu_type`` argument.

    Returns ``(gpu_key, error)``. An absent value yields ``fallback``; a value
    the catalog does not recognise is a refusal rather than a silent
    substitution. Friendly spellings (``a100``, ``rtx6000``, ``h200`` …) resolve
    through :func:`catalog.resolve_gpu_key`, so the model, the DM fast-path and
    the slash commands all land on the same SKU.
    """
    raw = args.get('gpu_type')
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return fallback, None
    key = catalog.resolve_gpu_key(str(raw))
    if key is None:
        return None, _error(
            'invalid_gpu',
            f"Unknown GPU {str(raw).strip()!r}. Choose one of: {', '.join(LAUNCH_GPU_TYPES)}.",
        )
    return key, None


@dataclass(frozen=True)
class _ToolContext:
    """Everything a handler may trust, resolved once by the dispatcher."""

    tool_name: str
    args: Dict[str, Any]
    service: Any
    bot: Any
    guild_id: int
    requester_id: int
    grant_thread_id: Optional[int]
    message_id: Optional[int]
    is_dm: bool
    dm_deliver_cb: Optional[Callable[[List[str]], Awaitable[bool]]]
    can_dm: bool


async def _resolve_grant(ctx: _ToolContext, *, require_active: bool
                         ) -> Tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]]]:
    """Pick the grant this call acts on.

    Returns ``(grant_row, error)``. The LLM may name a ``grant_id``, but only
    one of the requester's own grants will ever be returned, and only a funded
    (``active``) grant can be started on.
    """
    try:
        grants = list(
            await ctx.service.store.get_active_modal_grants_for_user(
                ctx.guild_id, ctx.requester_id
            ) or []
        )
    except Exception:
        logger.exception("[Compute] grant lookup failed for %s", ctx.tool_name)
        return None, _error('grant_lookup_failed', "I couldn't read your grant just now. Please try again.")

    if not grants:
        return None, _error(
            'no_grant',
            "You don't have an ArtCompute grant yet — apply in the grants forum and "
            "an admin will set one up.",
        )

    wanted = _as_int(ctx.args.get('grant_id'))
    if wanted is not None:
        grant = next((row for row in grants if _as_int(row.get('id')) == wanted), None)
        if grant is None:
            return None, _error('grant_not_found', "That grant id isn't one of your ArtCompute grants.")
    else:
        grant = next((row for row in grants if str(row.get('status')) == 'active'), None)
        if grant is None and not require_active:
            grant = grants[0]
        if grant is None:
            return None, _error(
                'no_active_grant',
                "Your grant is used up, so there's nothing left to start a machine on. "
                "Request a re-up in your grant thread first.",
            )

    if require_active and str(grant.get('status')) != 'active':
        return None, _error(
            'no_active_grant',
            "Your grant has no credit left, so a new machine can't start. "
            "Request a re-up in your grant thread first.",
        )
    return grant, None


async def _verified_evidence(ctx: _ToolContext) -> Tuple[Optional[int], bool]:
    """Find the newest verified progress update for this artist's thread.

    Returns ``(evidence_message_id, has_verified_progress)``. The store already
    filters to genuine progress that has not been spent on an earlier re-up, so
    a lookup failure simply means "no evidence yet" and the request becomes an
    admin decision.
    """
    if ctx.grant_thread_id is None:
        return None, False
    try:
        row = await ctx.service.store.get_latest_verified_delivery_update(
            ctx.guild_id, ctx.grant_thread_id, ctx.requester_id
        )
    except Exception:
        logger.warning(
            "[Compute] verified-delivery lookup failed (guild=%s thread=%s)",
            ctx.guild_id, ctx.grant_thread_id,
        )
        return None, False
    if not row:
        return None, False
    return _as_int(row.get('message_id')), True


async def _deliver_ssh_handoff(ctx: _ToolContext, result: Any) -> bool:
    """Send the SSH handoff for ``result`` through ``dm_deliver_cb``.

    The private key is consumed from ``result`` exactly once and only ever
    reaches the delivery callback. Nothing here is logged or returned.
    """
    # Imported lazily: ``dm`` pulls in discord, and only the start paths need it.
    from src.features.compute.dm import format_ssh_handoff_messages

    private_key = result.consume_ephemeral_private_key()
    try:
        messages = format_ssh_handoff_messages(
            gpu_label=result.gpu_label,
            vram_gb=result.vram_gb,
            hours_left=result.remaining_hours if result.remaining_hours is not None else 0.0,
            usd_left=result.remaining_usd_micros / _MICROS_PER_USD,
            hard_deadline_utc=result.hard_deadline_at,
            ssh_host=result.ssh_host,
            ssh_port=result.ssh_port,
            host_public_key=result.host_public_key,
            host_key_fingerprint=result.host_key_fingerprint,
            session_short_id=str(result.session_uuid)[:8],
            ephemeral_private_key=private_key,
            is_rescue=result.is_rescue,
        )
    except Exception as exc:
        # Never log the exception text: it can carry key material.
        logger.error(
            "[Compute] SSH handoff could not be formatted (%s)", type(exc).__name__
        )
        return False

    if ctx.dm_deliver_cb is None:
        logger.error(
            "[Compute] no DM delivery callback for a compute handoff; credentials "
            "were not delivered (session %s)", result.session_uuid,
        )
        return False

    try:
        return bool(await ctx.dm_deliver_cb(messages))
    except Exception as exc:
        logger.warning(
            "[Compute] SSH handoff delivery failed (%s)", type(exc).__name__
        )
        return False


async def _start_payload(ctx: _ToolContext, result: Any, *, action: str) -> Dict[str, Any]:
    """Build the redacted, model-safe answer for a machine that is now running."""
    delivered = await _deliver_ssh_handoff(ctx, result)
    payload: Dict[str, Any] = {
        "success": True,
        "ok": True,
        "action": action,
        "session_uuid": result.session_uuid,
        "gpu_type": result.gpu_key,
        "hours_left": result.remaining_hours,
        "hard_deadline_utc": result.hard_deadline_at.isoformat(),
        "dm_delivered": delivered,
    }
    if not delivered:
        payload["message"] = (
            "The machine is running and billing, but the credential DM could not be "
            "delivered. Tell the artist to use the 'Recover credentials' button on this "
            "message (or enable DMs / save a public key with set_ssh_key) — a fresh key "
            "will be generated for them. Never guess or invent their private key."
        )
        payload["recovery_available"] = True
    return payload


def _stop_payload(result: Any, *, action: str) -> Dict[str, Any]:
    """Redacted answer for a stop/kill."""
    payload: Dict[str, Any] = {
        "success": bool(result.ok),
        "ok": bool(result.ok),
        "action": action,
        "state": result.state,
        "session_uuid": result.session_uuid,
        "gpu_type": result.gpu_key,
        "billed_usd_micros": result.billed_usd_micros,
    }
    if result.ended_at is not None:
        payload["ended_at_utc"] = result.ended_at.isoformat()
    if not result.ok:
        payload["error"] = result.reason
        if result.reason == 'no_active_session':
            payload["message"] = "There's no machine running for you right now."
    return payload


# --------------------------------------------------------------------------- handlers


async def _tool_check_balance(ctx: _ToolContext) -> Dict[str, Any]:
    data = await ctx.service.check_balance(ctx.guild_id, ctx.requester_id)
    return {"success": True, **data}


async def _tool_machine_status(ctx: _ToolContext) -> Dict[str, Any]:
    data = await ctx.service.machine_status(ctx.guild_id, ctx.requester_id)
    return {"success": True, **data}


async def _tool_start_machine(ctx: _ToolContext) -> Dict[str, Any]:
    gpu_key, error = _gpu_arg(ctx.args)
    if error:
        return error
    if gpu_key is None:
        return _error('invalid_gpu', f"Pick a GPU: {', '.join(LAUNCH_GPU_TYPES)}.")
    grant, error = await _resolve_grant(ctx, require_active=True)
    if error:
        return error
    result = await ctx.service.start_machine(
        ctx.guild_id, int(grant['id']), ctx.requester_id, gpu_key, can_dm=ctx.can_dm
    )
    return await _start_payload(ctx, result, action='start_machine')


async def _tool_open_rescue_machine(ctx: _ToolContext) -> Dict[str, Any]:
    grant, error = await _resolve_grant(ctx, require_active=False)
    if error:
        return error
    result = await ctx.service.open_rescue_machine(
        ctx.guild_id, int(grant['id']), ctx.requester_id, can_dm=ctx.can_dm
    )
    return await _start_payload(ctx, result, action='open_rescue_machine')


async def _tool_stop_machine(ctx: _ToolContext) -> Dict[str, Any]:
    result = await ctx.service.stop_machine(ctx.guild_id, ctx.requester_id, reason="user_stopped")
    return _stop_payload(result, action='stop_machine')


async def _tool_kill_machine(ctx: _ToolContext) -> Dict[str, Any]:
    result = await ctx.service.kill_machine(ctx.guild_id, ctx.requester_id)
    return _stop_payload(result, action='kill_machine')


async def _tool_set_ssh_key(ctx: _ToolContext) -> Dict[str, Any]:
    raw_key = ctx.args.get('public_key')
    if not isinstance(raw_key, str) or not raw_key.strip():
        return _error(
            'invalid_ssh_key',
            "Paste your SSH *public* key (usually the contents of ~/.ssh/id_ed25519.pub).",
        )
    data = await ctx.service.set_ssh_key(ctx.guild_id, ctx.requester_id, raw_key)
    return {
        "success": True,
        "ok": True,
        "fingerprint": data.get('fingerprint'),
        "live_rotated": bool(data.get('live_rotated')),
    }


async def _tool_request_reup(ctx: _ToolContext) -> Dict[str, Any]:
    if ctx.is_dm or ctx.grant_thread_id is None or ctx.message_id is None:
        return _error(
            'reup_requires_forum_thread',
            "A re-up has to be requested in the public grant forum thread, not in DMs, "
            "so the request and its progress evidence stay reviewable. Post it there and "
            "I'll pick it up.",
        )

    hours = _as_hours(ctx.args.get('hours'))
    if hours is None:
        return _error('invalid_hours', "Tell me how many hours you need (greater than 0).")
    if hours > catalog.MAX_GRANT_HOURS:
        return _error(
            'invalid_hours',
            f"A single re-up can ask for at most {catalog.MAX_GRANT_HOURS} hours.",
        )

    grant, error = await _resolve_grant(ctx, require_active=False)
    if error:
        return error

    fallback_gpu = str(grant.get('gpu_type') or '') or None
    gpu_key, error = _gpu_arg(ctx.args, fallback=fallback_gpu)
    if error:
        return error
    if gpu_key is None:
        return _error('invalid_gpu', f"Pick a GPU: {', '.join(LAUNCH_GPU_TYPES)}.")

    evidence_message_id, has_verified_progress = await _verified_evidence(ctx)

    data = await ctx.service.submit_reup(
        ctx.guild_id,
        ctx.grant_thread_id,
        ctx.message_id,
        ctx.requester_id,
        gpu_key,
        hours,
        evidence_message_id=evidence_message_id,
        has_verified_progress=has_verified_progress,
    )

    state = str(data.get('state') or '')
    ok = bool(data.get('ok'))
    payload: Dict[str, Any] = {
        "success": ok,
        "ok": ok,
        "request_id": _as_int(data.get('request_id')),
        "state": state,
        "approved_auto": state == 'approved_auto',
        "requires_admin": bool(data.get('requires_admin')) or state == 'pending_admin',
        "escalation_reason": data.get('escalation_reason'),
        "auto_headroom_usd_micros": data.get('auto_headroom_usd_micros'),
        "grant_balance_usd_micros": data.get('grant_balance_usd_micros'),
        "gpu_type": gpu_key,
        "requested_hours": hours,
        "evidence_message_id": evidence_message_id,
        "has_verified_progress": has_verified_progress,
    }
    if not ok:
        payload["error"] = str(data.get('error') or 'reup_failed')
    else:
        # The cog reads this action result to attach the persistent
        # AdminReupApprovalButton for the queued request.
        payload["attach_admin_reup_button"] = state == 'pending_admin'
    return payload


_HANDLERS: Dict[str, Callable[[_ToolContext], Awaitable[Dict[str, Any]]]] = {
    'check_balance': _tool_check_balance,
    'machine_status': _tool_machine_status,
    'start_machine': _tool_start_machine,
    'stop_machine': _tool_stop_machine,
    'kill_machine': _tool_kill_machine,
    'open_rescue_machine': _tool_open_rescue_machine,
    'set_ssh_key': _tool_set_ssh_key,
    'request_reup': _tool_request_reup,
}


async def execute_compute_tool(
    tool_name: str,
    tool_input: Dict[str, Any],
    *,
    service: Any,
    bot: Any = None,
    requester_id: Optional[int] = None,
    trusted_guild_id: Optional[int] = None,
    trusted_grant_thread_id: Optional[int] = None,
    trusted_message_id: Optional[int] = None,
    is_dm: bool = False,
    dm_deliver_cb: Optional[Callable[[List[str]], Awaitable[bool]]] = None,
    can_dm: bool = True,
) -> Dict[str, Any]:
    """Run one compute tool on behalf of the trusted requester.

    Args:
        tool_name: the requested tool; must be in :data:`COMPUTE_TOOL_NAMES`.
        tool_input: raw model input. Identity-bearing keys are stripped and
            never read.
        service: the :class:`ComputeService` for this bot process.
        requester_id: the Discord user the turn belongs to (trusted, from the
            executor — never from ``tool_input``).
        trusted_guild_id: the guild the grant lives in (trusted).
        trusted_grant_thread_id: the public grant thread (trusted; forum turns).
        trusted_message_id: the Discord message that triggered this turn
            (trusted). This is the durable request anchor for a re-up.
        is_dm: whether this turn is a DM. Re-ups are refused in DMs.
        dm_deliver_cb: ``async (messages: list[str]) -> bool`` — the DM sender
            for SSH credential handoff. Returns False when delivery failed.
        can_dm: whether the bot may open a DM with this artist. False makes the
            service refuse a start that would need ephemeral credentials.
    """
    if tool_name not in _HANDLERS:
        return _error('unknown_tool', f"{tool_name!r} is not a compute tool.")

    args = strip_forged_identity_args(tool_input)

    if is_dm and tool_name in FORUM_ONLY_TOOLS:
        return _error(
            'reup_requires_forum_thread',
            "A re-up has to be requested in the public grant forum thread, not in DMs.",
        )

    guild_id = _as_int(trusted_guild_id)
    requester = _as_int(requester_id)
    if guild_id is None or requester is None:
        return _error(
            'missing_trusted_identity',
            "This tool needs a server-verified requester and guild; none was supplied.",
        )
    if service is None:
        return _error('compute_unavailable', "Compute is not configured for this bot yet.")

    ctx = _ToolContext(
        tool_name=tool_name,
        args=args,
        service=service,
        bot=bot,
        guild_id=guild_id,
        requester_id=requester,
        grant_thread_id=_as_int(trusted_grant_thread_id),
        message_id=_as_int(trusted_message_id),
        is_dm=bool(is_dm),
        dm_deliver_cb=dm_deliver_cb,
        can_dm=bool(can_dm),
    )

    logger.info(
        "[Compute] tool=%s guild=%s requester=%s dm=%s",
        tool_name, guild_id, requester, bool(is_dm),
    )

    try:
        return await _HANDLERS[tool_name](ctx)
    except Exception as exc:
        code = str(getattr(exc, 'code', '') or 'compute_error')
        detail = getattr(exc, 'detail', None) or {}
        payload = _error(code, str(exc) or "The compute service refused that request.")
        if isinstance(detail, Mapping):
            for key in ('session_id', 'request_id', 'grant_id'):
                value = _as_int(detail.get(key))
                if value is not None:
                    payload[key] = value
        logger.info("[Compute] tool=%s refused (%s)", tool_name, code)
        return payload


__all__ = [
    "COMPUTE_TOOLS",
    "COMPUTE_TOOL_NAMES",
    "FORUM_ONLY_TOOLS",
    "LAUNCH_GPU_TYPES",
    "compute_tools_for_turn",
    "execute_compute_tool",
    "strip_forged_identity_args",
]
