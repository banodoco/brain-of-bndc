"""Compute orchestration for ArtCompute Modal GPU grants.

``ComputeService`` is the single entry point every caller uses to spend money or
touch a sandbox: the Discord cogs, the admin LLM tool surface and the
reconciler all go through it, so the money path has exactly one implementation.

Design rules this module enforces:

* **Money moves only through the SQL RPCs.** The service never writes a balance
  itself; it calls the store, which calls the ``SECURITY DEFINER`` RPCs. USD
  figures always come from :mod:`src.features.compute.catalog`, never from a
  model or a command argument.
* **Crash-safe provisioning.** A sandbox is bound to its session row
  *immediately* after ``Sandbox.create`` — before the readiness wait — so a
  process that dies mid-provision still leaves a session pointing at a sandbox
  the reconciler can find and terminate.
* **No unpaid grace.** The Modal sandbox timeout is exactly the funded lifetime
  the reservation bought, so a machine can never outlive its balance.
* **The kill switch never blocks recovery.** ``COMPUTE_ADMISSIONS_ENABLED``
  gates only *new* spending (initial grants and paid GPU starts). Stopping,
  killing, rescuing, metering and settlement always work, including on the day
  the flag is turned off.
* **Private keys stay in memory.** An ephemeral key is generated per handoff and
  handed to the DM sender through :meth:`StartMachineResult.consume_ephemeral_private_key`;
  it is never logged, never stored and never placed in an LLM tool result.
"""

from __future__ import annotations

import asyncio
import logging
import os
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any, Mapping, Optional

from src.features.compute.catalog import (
    SECONDS_PER_HOUR,
    GpuSpec,
    get_gpu_spec,
    hours_for_usd_micros,
    list_enabled_gpus,
    usd_micros_for_hours,
)
from src.features.compute.keys import generate_ephemeral_keypair, validate_ssh_public_key
from src.features.compute.modal_provider import CPU_IMAGE_NAME, GPU_IMAGE_NAME

if TYPE_CHECKING:  # pragma: no cover - typing only, keeps Modal out of imports
    from src.features.compute.modal_provider import ComputeProvider, ProviderSandboxStatus

logger = logging.getLogger("DiscordBot")

#: Feature flag guarding NEW spend only (initial grants + paid GPU starts).
ADMISSIONS_ENV_VAR = "COMPUTE_ADMISSIONS_ENABLED"

#: The only free-of-charge SKU, reachable through ``open_rescue_machine``.
RESCUE_GPU_KEY = "RESCUE_CPU"

#: How long a ``provisioning`` row may stay unresolved before the reconciler
#: reclaims it (Modal sandbox creation plus a first readiness window).
PROVISIONING_LEASE_SECONDS = 420

#: Readiness budget handed to the provider once the sandbox exists.
READY_TIMEOUT_SECONDS = 300

#: Best-effort ``sync`` on the way out, so a shutdown never loses the artist's
#: last write to the shared Volume.
GRACEFUL_SYNC_TIMEOUT_SECONDS = 10
SHUTDOWN_SYNC_COMMAND = "sync"

#: Rotation re-reads the per-boot host key from the live machine. Images ship
#: zero static host keys, so this can only return a key this boot generated.
HOST_KEY_READ_COMMAND = "cat /etc/ssh/ssh_host_ed25519_key.pub"
HOST_KEY_READ_TIMEOUT_SECONDS = 15

#: Terminate this close to the hard deadline on the reconciler's side too, so a
#: machine that is about to run out of money is never left beating the meter.
CUTOFF_GRACE_SECONDS = 90

TERMINAL_SESSION_STATES = ("terminated", "failed")
OPEN_SESSION_STATES = ("provisioning", "running", "stopping")


class ComputeError(RuntimeError):
    """A refusal or failure a caller must show the artist.

    ``code`` is stable and machine-readable (safe to branch on in the cogs and
    to surface in tool results); ``detail`` carries the raw RPC payload.
    """

    def __init__(
        self,
        message: str,
        *,
        code: str = "compute_error",
        detail: Optional[Mapping[str, Any]] = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.detail: dict[str, Any] = dict(detail or {})

    def __repr__(self) -> str:  # tidy tracebacks / logs
        return f"ComputeError(code={self.code!r}, message={str(self)!r})"


# --------------------------------------------------------------------------- time


def utcnow() -> datetime:
    """Timezone-aware UTC now (every timestamp in this feature is aware UTC)."""
    return datetime.now(timezone.utc)


def parse_ts(value: Any) -> Optional[datetime]:
    """Parse a Supabase/JSON timestamp (or datetime) into an aware UTC datetime."""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        if text.endswith(("Z", "z")):
            text = text[:-1] + "+00:00"
        try:
            parsed = datetime.fromisoformat(text)
        except ValueError:
            return None
        return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)
    return None


# --------------------------------------------------------------------------- money


def grant_balance_micros(grant: Optional[Mapping[str, Any]]) -> int:
    """Spendable balance of a ``modal_compute`` grant, mirroring the RPCs.

    ``initial + auto_reup + admin_reup - spent``. Deliberately identical to the
    SQL so the bot never quotes a different number than the reservation takes.
    """
    if not grant:
        return 0
    return (
        int(grant.get("initial_credit_usd_micros") or 0)
        + int(grant.get("auto_reup_used_usd_micros") or 0)
        + int(grant.get("admin_reup_used_usd_micros") or 0)
        - int(grant.get("compute_spent_usd_micros") or 0)
    )


def auto_reup_headroom_micros(grant: Optional[Mapping[str, Any]]) -> int:
    """How much more the auto-reup path may still spend on this grant."""
    if not grant:
        return 0
    headroom = int(grant.get("initial_credit_usd_micros") or 0) - int(
        grant.get("auto_reup_used_usd_micros") or 0
    )
    return max(0, headroom)


def hours_for_balance(gpu_key: str, usd_micros: int) -> Optional[float]:
    """Hours ``usd_micros`` buys, or ``None`` for the unmetered rescue SKU."""
    try:
        return hours_for_usd_micros(gpu_key, max(0, int(usd_micros)))
    except ValueError:
        return None


def gpu_label(spec: GpuSpec) -> str:
    """Human label for a SKU (``"L40S (48 GB)"``, ``"CPU rescue"``)."""
    if spec.modal_gpu is None:
        return "CPU rescue"
    return f"{spec.modal_gpu} ({spec.vram_gb} GB)"


# --------------------------------------------------------------------------- results


@dataclass
class StartMachineResult:
    """Everything the artist needs to reach a machine that is already running.

    ``ephemeral_private_key`` is the one secret in the object. It is masked in
    ``repr`` (so it cannot leak through an exception log), and
    :meth:`consume_ephemeral_private_key` hands it to the DM sender exactly once
    and clears it. Callers that talk to a model must use
    :meth:`public_metadata` instead.
    """

    session_id: int
    session_uuid: str
    gpu_key: str
    gpu_label: str
    vram_gb: int
    is_rescue: bool
    ssh_host: str
    ssh_port: int
    host_public_key: str
    host_key_fingerprint: str
    authorized_public_key: str
    started_at: datetime
    hard_deadline_at: datetime
    funded_timeout_seconds: int
    reserved_usd_micros: int
    remaining_usd_micros: int
    remaining_hours: Optional[float]
    volume_name: str = ""
    #: True when the machine was authorized with the artist's own saved key,
    #: so there is no secret to export ("key already yours" vs "collect the DM").
    uses_stored_key: bool = False
    ephemeral_private_key: Optional[str] = field(default=None, repr=False)
    key_fingerprint: str = ""

    def consume_ephemeral_private_key(self) -> Optional[str]:
        """Return the private key once (for the DM sender) and forget it."""
        private_key = self.ephemeral_private_key
        self.ephemeral_private_key = None
        return private_key

    def public_metadata(self) -> dict[str, Any]:
        """Metadata safe for tool results, logs and embeds (no secrets)."""
        return {
            "session_id": self.session_id,
            "session_uuid": self.session_uuid,
            "gpu_key": self.gpu_key,
            "gpu_label": self.gpu_label,
            "vram_gb": self.vram_gb,
            "is_rescue": self.is_rescue,
            "ssh_host": self.ssh_host,
            "ssh_port": self.ssh_port,
            "host_key_fingerprint": self.host_key_fingerprint,
            "key_fingerprint": self.key_fingerprint,
            "started_at": self.started_at.isoformat(),
            "hard_deadline_at": self.hard_deadline_at.isoformat(),
            "funded_timeout_seconds": self.funded_timeout_seconds,
            "reserved_usd_micros": self.reserved_usd_micros,
            "remaining_usd_micros": self.remaining_usd_micros,
            "remaining_hours": self.remaining_hours,
            "volume_name": self.volume_name,
            "uses_stored_key": self.uses_stored_key,
        }

    def __repr__(self) -> str:
        private_key = "<redacted>" if self.ephemeral_private_key else None
        return (
            "StartMachineResult("
            f"session_id={self.session_id!r}, session_uuid={self.session_uuid!r}, "
            f"gpu_key={self.gpu_key!r}, ssh_host={self.ssh_host!r}, ssh_port={self.ssh_port!r}, "
            f"ephemeral_private_key={private_key!r})"
        )


@dataclass(frozen=True)
class StopMachineResult:
    """Outcome of stopping or killing the caller's machine."""

    ok: bool
    state: str
    reason: str
    session_id: Optional[int] = None
    session_uuid: Optional[str] = None
    gpu_key: Optional[str] = None
    billed_usd_micros: int = 0
    ended_at: Optional[datetime] = None
    detail: Mapping[str, Any] = field(default_factory=dict)


#: Provider states that mean a sandbox is gone for good.
_TERMINATED_PROVIDER_STATES = frozenset({"TERMINATED"})


def _looks_already_gone(exc: BaseException) -> bool:
    """True when a termination failure just means the sandbox is already gone."""
    name = type(exc).__name__.lower()
    if "notfound" in name or "not_found" in name:
        return True
    text = str(exc).lower()
    return "not found" in text or "no such sandbox" in text or "does not exist" in text


async def _ensure_sandbox_terminated(
    provider: "ComputeProvider", sandbox_id: str, *, wait: bool = True
) -> tuple[bool, Optional["ProviderSandboxStatus"]]:
    """Terminate ``sandbox_id`` and confirm it is really gone.

    Returns ``(True, status)`` only when ``terminate_sandbox`` succeeds or the
    provider confirms the sandbox is ``TERMINATED`` (or already gone). A swallowed
    ``terminate_sandbox`` error is never treated as success: if the call raises
    and the follow-up status probe fails or still reports a live sandbox,
    ``(False, status)`` is returned so the caller keeps the session open, its
    reservation held, and lets the next reconciler tick retry.
    """
    try:
        await provider.terminate_sandbox(str(sandbox_id), wait=wait)
        return True, None
    except Exception as exc:  # noqa: BLE001 - verify before trusting a failure
        if _looks_already_gone(exc):
            return True, None
        logger.warning(
            "terminate_sandbox raised for %s; verifying provider status",
            sandbox_id,
            exc_info=True,
        )
    try:
        status = await provider.get_status(str(sandbox_id))
    except Exception:  # noqa: BLE001 - an unreadable status is not proof of termination
        logger.error(
            "could not confirm termination of sandbox %s; keeping its reservation",
            sandbox_id,
            exc_info=True,
        )
        return False, None
    state = str(getattr(status, "state", "") or "").upper()
    return (state in _TERMINATED_PROVIDER_STATES), status


# --------------------------------------------------------------------------- service


class ComputeService:
    """Orchestrates reservations, sandboxes and settlement for one bot process.

    Args:
        store: the ``ComputeStore`` (async wrappers over the SQL RPCs).
        provider: the ``ComputeProvider`` (Modal in production).
        admissions_enabled_fn: sync predicate returning whether NEW spending is
            allowed; defaults to ``COMPUTE_ADMISSIONS_ENABLED``.
        logger: optional logger override.
    """

    def __init__(
        self,
        store: Any,
        provider: "ComputeProvider",
        *,
        admissions_enabled_fn: Optional[Any] = None,
        logger: Optional[logging.Logger] = None,
    ) -> None:
        if store is None:
            raise ValueError("ComputeService requires a store")
        if provider is None:
            raise ValueError("ComputeService requires a provider")
        self.store = store
        self.provider = provider
        self._admissions_enabled_fn = admissions_enabled_fn or _env_admissions_enabled
        self.log = logger or logging.getLogger("DiscordBot")

    # ------------------------------------------------------------------ flag

    def admissions_enabled(self) -> bool:
        """Whether NEW spend is allowed (initial grants + paid engine starts).

        Never consulted by stop/kill/rescue/metering/settlement paths.
        """
        try:
            return bool(self._admissions_enabled_fn())
        except Exception:  # pragma: no cover - a broken flag must fail closed
            self.log.error("compute admissions predicate failed; treating as disabled", exc_info=True)
            return False

    # -------------------------------------------------------------- starting

    async def start_machine(
        self,
        guild_id: int,
        grant_id: int,
        discord_user_id: int,
        gpu_key: str,
        *,
        can_dm: bool = True,
    ) -> StartMachineResult:
        """Reserve, create and hand off a metered GPU sandbox.

        Raises:
            ComputeError: with a stable ``code`` (``admissions_disabled``,
                ``invalid_gpu``, ``dm_required``, ``reserve_failed``,
                ``create_failed``, ``readiness_failed``, ...).
        """
        return await self._provision(
            guild_id=guild_id,
            grant_id=grant_id,
            discord_user_id=discord_user_id,
            gpu_key=gpu_key,
            is_rescue=False,
            can_dm=can_dm,
        )

    async def open_rescue_machine(
        self,
        guild_id: int,
        grant_id: int,
        discord_user_id: int,
        *,
        can_dm: bool = True,
    ) -> StartMachineResult:
        """Open the free CPU rescue sandbox (never gated by the feature flag)."""
        return await self._provision(
            guild_id=guild_id,
            grant_id=grant_id,
            discord_user_id=discord_user_id,
            gpu_key=RESCUE_GPU_KEY,
            is_rescue=True,
            can_dm=can_dm,
        )

    async def _provision(
        self,
        *,
        guild_id: int,
        grant_id: int,
        discord_user_id: int,
        gpu_key: str,
        is_rescue: bool,
        can_dm: bool,
    ) -> StartMachineResult:
        guild_id, grant_id, discord_user_id = int(guild_id), int(grant_id), int(discord_user_id)

        if not is_rescue and not self.admissions_enabled():
            raise ComputeError(
                "New compute grants are paused right now, so a new GPU can't be started. "
                "Existing machines can still be stopped, killed or rescued.",
                code="admissions_disabled",
            )

        spec = self._resolve_spec(gpu_key, is_rescue=is_rescue)

        # --- SSH identity (before any reservation, so a refusal costs nothing) --
        authorized_public_key, key_fingerprint, ephemeral_private_key = await self._resolve_public_key(
            guild_id=guild_id,
            discord_user_id=discord_user_id,
            can_dm=can_dm,
        )

        # --- Step 1: reserve pool + grant budget -------------------------------
        reserve = await self.store.reserve_compute_session(
            guild_id,
            grant_id,
            discord_user_id,
            spec.key,
            self._image_name(is_rescue),
            spec.rate_usd_micros_per_sec,
            is_rescue=is_rescue,
            lease_seconds=PROVISIONING_LEASE_SECONDS,
        )
        if not reserve.get("ok"):
            raise ComputeError(
                _reserve_refusal_message(reserve),
                code=str(reserve.get("error") or "reserve_failed"),
                detail=reserve,
            )

        session_id = int(reserve["session_id"])
        session_uuid = str(reserve["session_uuid"])
        sandbox_name = str(reserve["modal_sandbox_name"])
        volume_name = str(reserve["modal_volume_name"])
        funded_timeout_seconds = int(reserve["funded_timeout_seconds"])
        reserved_usd_micros = int(reserve.get("reserved_usd_micros") or 0)
        balance_usd_micros = max(0, int(reserve.get("grant_balance_usd_micros") or 0))

        # --- Step 2: create the sandbox (funded lifetime, no unpaid grace) -----
        try:
            sandbox_id = await self.provider.create_sandbox(
                spec,
                sandbox_name=sandbox_name,
                volume_name=volume_name,
                public_key=authorized_public_key,
                timeout_seconds=funded_timeout_seconds,
                tags={
                    "session_uuid": session_uuid,
                    "grant_id": str(grant_id),
                    "discord_id": str(discord_user_id),
                    "guild_id": str(guild_id),
                },
                is_rescue=is_rescue,
            )
        except Exception as exc:
            await self._fail_session(session_id, f"create_failed: {exc}")
            raise ComputeError(
                "The machine could not be created; nothing was billed. Please try again.",
                code="create_failed",
                detail={"session_id": session_id},
            ) from exc
        sandbox_id = str(sandbox_id)

        # --- Step 3: bind BEFORE waiting, so a crash here is still recoverable --
        try:
            bound = await self.store.bind_compute_sandbox(session_id, sandbox_id)
        except Exception as exc:  # noqa: BLE001 - a bind failure must not strand the sandbox
            await self._discard_unstarted_sandbox(session_id, sandbox_id, f"bind_failed: {exc}")
            raise ComputeError(
                "The machine could not be registered; nothing was billed. Please try again.",
                code="bind_failed",
                detail={"session_id": session_id},
            ) from exc
        if not bound.get("ok") and str(bound.get("modal_sandbox_id") or "") != sandbox_id:
            await self._discard_unstarted_sandbox(
                session_id, sandbox_id, f"bind_failed: {bound.get('error')}"
            )
            raise ComputeError(
                "The machine could not be registered; nothing was billed. Please try again.",
                code="bind_failed",
                detail={"session_id": session_id, **dict(bound)},
            )

        # --- Step 4: wait for readiness, then read the per-boot host key -------
        try:
            conn = await self.provider.wait_ready_and_connect(
                sandbox_id, ready_timeout=READY_TIMEOUT_SECONDS
            )
        except Exception as exc:
            await self._discard_unstarted_sandbox(
                session_id, sandbox_id, f"readiness_failed: {exc}"
            )
            raise ComputeError(
                "The machine failed to become reachable, so it was shut down and nothing was billed. "
                "Please try again.",
                code="readiness_failed",
                detail={"session_id": session_id},
            ) from exc

        # --- Step 5: activate (start billing) ---------------------------------
        started_at = utcnow()
        hard_deadline_at = started_at + timedelta(seconds=funded_timeout_seconds)
        activated = await self.store.activate_compute_session(
            session_id,
            conn.ssh_host,
            int(conn.ssh_port),
            key_fingerprint,
            conn.host_key_fingerprint,
            started_at,
            hard_deadline_at,
        )
        if not activated.get("ok"):
            await self._discard_unstarted_sandbox(
                session_id, sandbox_id, f"activate_failed: {activated.get('error')}"
            )
            raise ComputeError(
                "The machine started but could not be registered, so it was shut down. Please try again.",
                code="activate_failed",
                detail={"session_id": session_id, **dict(activated)},
            )

        self.log.info(
            "compute session %s started (gpu=%s rescue=%s sandbox=%s funded=%ss)",
            session_id,
            spec.key,
            is_rescue,
            sandbox_id,
            funded_timeout_seconds,
        )
        return StartMachineResult(
            session_id=session_id,
            session_uuid=session_uuid,
            gpu_key=spec.key,
            gpu_label=gpu_label(spec),
            vram_gb=spec.vram_gb,
            is_rescue=is_rescue,
            ssh_host=conn.ssh_host,
            ssh_port=int(conn.ssh_port),
            host_public_key=conn.host_public_key,
            host_key_fingerprint=conn.host_key_fingerprint,
            authorized_public_key=authorized_public_key,
            started_at=started_at,
            hard_deadline_at=hard_deadline_at,
            funded_timeout_seconds=funded_timeout_seconds,
            reserved_usd_micros=reserved_usd_micros,
            remaining_usd_micros=balance_usd_micros,
            remaining_hours=(
                hours_for_balance(spec.key, balance_usd_micros)
                if not is_rescue
                else funded_timeout_seconds / SECONDS_PER_HOUR
            ),
            volume_name=volume_name,
            uses_stored_key=ephemeral_private_key is None,
            ephemeral_private_key=ephemeral_private_key,
            key_fingerprint=key_fingerprint,
        )

    async def rotate_credentials(
        self,
        guild_id: int,
        session_uuid: str,
        requester_id: int,
    ) -> StartMachineResult:
        """Mint a fresh key for a *running* machine and hand it back for delivery.

        Works across restarts: nothing about the handoff is held in memory, so a
        locked-out artist can always recover access through Discord.
        """
        session = await self.store.get_compute_session_by_uuid(str(session_uuid))
        if not session:
            raise ComputeError("That machine no longer exists.", code="session_not_found")
        if int(session.get("guild_id") or 0) != int(guild_id):
            raise ComputeError("That machine belongs to another server.", code="guild_mismatch")
        if int(session.get("discord_user_id") or 0) != int(requester_id):
            raise ComputeError("Only the owner of this machine can rotate its key.", code="not_owner")
        state = str(session.get("state") or "").lower()
        if state != "running":
            raise ComputeError(
                f"That machine is not running (state: {state or 'unknown'}), so its key can't be rotated.",
                code="session_not_running",
                detail={"state": state},
            )
        sandbox_id = session.get("modal_sandbox_id")
        if not sandbox_id:
            raise ComputeError("That machine has no sandbox to rotate.", code="sandbox_missing")

        # The handoff pins the machine's host key, and the row only stores its
        # fingerprint: re-read the key from the live sandbox and check it still
        # matches, so a replaced machine is refused instead of silently trusted.
        host_public_key, host_key_fingerprint = await self._read_host_key(
            str(sandbox_id), expected_fingerprint=session.get("host_key_fingerprint")
        )
        keypair = await asyncio.to_thread(
            generate_ephemeral_keypair,
            f"artcompute-rotate-{guild_id}-{requester_id}",
        )
        await self.provider.rotate_authorized_key(str(sandbox_id), keypair.public_key)
        self.log.info("rotated credentials for compute session %s", session.get("id"))

        spec = self._spec_for_session(session)
        started_at = parse_ts(session.get("started_at")) or utcnow()
        hard_deadline_at = parse_ts(session.get("hard_deadline_at")) or (
            started_at + timedelta(seconds=int(session.get("funded_timeout_seconds") or 0))
        )
        grant = await self._grant_for_user(
            int(guild_id), int(requester_id), grant_id=session.get("grant_id")
        )
        balance = max(0, grant_balance_micros(grant))
        return StartMachineResult(
            session_id=int(session.get("id") or 0),
            session_uuid=str(session.get("session_uuid") or session_uuid),
            gpu_key=str(session.get("gpu_type") or spec.key),
            gpu_label=gpu_label(spec),
            vram_gb=spec.vram_gb,
            is_rescue=bool(session.get("is_rescue")),
            ssh_host=str(session.get("ssh_host") or ""),
            ssh_port=int(session.get("ssh_port") or 0),
            host_public_key=host_public_key,
            host_key_fingerprint=host_key_fingerprint,
            authorized_public_key=keypair.public_key,
            started_at=started_at,
            hard_deadline_at=hard_deadline_at,
            funded_timeout_seconds=int(session.get("funded_timeout_seconds") or 0),
            reserved_usd_micros=int(session.get("reserved_usd_micros") or 0),
            remaining_usd_micros=balance,
            remaining_hours=(
                hours_for_balance(spec.key, balance)
                if not spec.is_rescue
                else int(session.get("funded_timeout_seconds") or 0) / SECONDS_PER_HOUR
            ),
            volume_name=str(session.get("modal_volume_name") or ""),
            uses_stored_key=False,
            ephemeral_private_key=keypair.private_key_pem,
            key_fingerprint=keypair.fingerprint,
        )

    # -------------------------------------------------------------- stopping

    async def stop_machine(
        self,
        guild_id: int,
        discord_user_id: int,
        *,
        session_uuid: Optional[str] = None,
        reason: str = "user_stopped",
    ) -> StopMachineResult:
        """Gracefully stop the caller's machine (never gated by the flag)."""
        return await self._end_session(
            guild_id=guild_id,
            discord_user_id=discord_user_id,
            session_uuid=session_uuid,
            reason=reason,
            graceful=True,
        )

    async def kill_machine(
        self,
        guild_id: int,
        discord_user_id: int,
        *,
        session_uuid: Optional[str] = None,
    ) -> StopMachineResult:
        """Kill the caller's machine immediately (never gated by the flag)."""
        return await self._end_session(
            guild_id=guild_id,
            discord_user_id=discord_user_id,
            session_uuid=session_uuid,
            reason="user_killed",
            graceful=False,
        )

    async def _end_session(
        self,
        *,
        guild_id: int,
        discord_user_id: int,
        session_uuid: Optional[str],
        reason: str,
        graceful: bool,
    ) -> StopMachineResult:
        session = await self.store.get_active_compute_session_for_user(int(guild_id), int(discord_user_id))
        if not session:
            return StopMachineResult(ok=False, state="none", reason="no_active_session")
        if session_uuid and str(session.get("session_uuid") or "") != str(session_uuid):
            return StopMachineResult(
                ok=False,
                state=str(session.get("state") or ""),
                reason="session_mismatch",
                session_id=int(session.get("id") or 0),
                session_uuid=str(session.get("session_uuid") or ""),
            )

        session_id = int(session.get("id") or 0)
        sid_uuid = str(session.get("session_uuid") or "")
        gpu_key = str(session.get("gpu_type") or "")
        sandbox_id = session.get("modal_sandbox_id")
        state = str(session.get("state") or "").lower()

        ended_at = utcnow()
        if sandbox_id:
            if graceful:
                await self._graceful_sync(str(sandbox_id))
            terminated, status = await _ensure_sandbox_terminated(
                self.provider, str(sandbox_id), wait=True
            )
            if not terminated:
                # Never release the reservation while the GPU may still be up:
                # keep the session open and let the reconciler retry next tick.
                self.log.error(
                    "could not confirm termination of sandbox %s for session %s; "
                    "keeping the session open so the reconciler retries",
                    sandbox_id,
                    session_id,
                )
                return StopMachineResult(
                    ok=False,
                    state="termination_failed",
                    reason="termination_failed_will_retry",
                    session_id=session_id,
                    session_uuid=sid_uuid,
                    gpu_key=gpu_key or None,
                    detail={"ok": False, "error": "termination_failed_will_retry"},
                )
            status_since = parse_ts(getattr(status, "since", None)) if status else None
            if status_since:
                ended_at = status_since

        if state == "provisioning":
            # Never started billing: the failure path is the correct terminal one.
            detail = await self.store.fail_compute_session(session_id, reason)
        else:
            detail = await self.store.finalize_compute_session(session_id, ended_at, reason)
        billed = int(detail.get("final_billed_usd_micros") or 0)
        self.log.info("compute session %s ended (%s, billed=%s micros)", session_id, reason, billed)
        return StopMachineResult(
            ok=bool(detail.get("ok", True)),
            state=str(detail.get("state") or "terminated"),
            reason=reason,
            session_id=session_id,
            session_uuid=sid_uuid,
            gpu_key=gpu_key or None,
            billed_usd_micros=billed,
            ended_at=ended_at,
            detail=detail,
        )

    async def kill_all_sandboxes(self) -> dict[str, Any]:
        """Emergency stop: terminate every ArtCompute sandbox and close its session.

        Used by the kill switch / incident path, so it repairs the database as
        well as Modal — a terminated sandbox with a live session row would keep
        a reservation stuck and keep the artist's machine "running" forever.
        """
        terminated: list[str] = []
        failed: dict[str, str] = {}
        try:
            listed = await self.provider.list_artcompute_sandboxes()
        except Exception as exc:
            self.log.error("could not list ArtCompute sandboxes", exc_info=True)
            return {"ok": False, "error": "list_failed", "detail": str(exc)}

        for sandbox in listed:
            sandbox_id = str(getattr(sandbox, "sandbox_id", "") or "")
            if not sandbox_id:
                continue
            terminated_ok, _status = await _ensure_sandbox_terminated(
                self.provider, sandbox_id, wait=True
            )
            if terminated_ok:
                terminated.append(sandbox_id)
            else:  # keep going: one bad sandbox must not stop the purge
                failed[sandbox_id] = "termination_unconfirmed"
                self.log.error("failed to confirm termination of sandbox %s", sandbox_id)

        closed = 0
        kept_open: list[int] = []
        for session in await self.store.list_open_compute_sessions():
            session_id = int(session.get("id") or 0)
            sandbox_id = str(session.get("modal_sandbox_id") or "")
            if sandbox_id and sandbox_id in failed:
                # Termination could not be confirmed: leave the row open so its
                # reservation stays held while the GPU may still be running.
                kept_open.append(session_id)
                continue
            if str(session.get("state") or "").lower() == "provisioning":
                await self.store.fail_compute_session(session_id, "kill_all_sandboxes")
            else:
                await self.store.finalize_compute_session(session_id, utcnow(), "kill_all_sandboxes")
            closed += 1
        self.log.warning(
            "kill_all_sandboxes terminated %d sandbox(es), closed %d session(s), kept %d open",
            len(terminated),
            closed,
            len(kept_open),
        )
        return {
            "ok": not failed,
            "terminated": terminated,
            "failed": failed,
            "sessions_closed": closed,
            "sessions_kept_open": kept_open,
        }

    # ------------------------------------------------------------ read paths

    async def check_balance(self, guild_id: int, discord_user_id: int) -> dict[str, Any]:
        """Remaining credit, what it buys on each GPU, and the live machine."""
        guild_id, discord_user_id = int(guild_id), int(discord_user_id)
        account = await self.store.get_compute_account(guild_id, discord_user_id)
        grant = await self._grant_for_user(guild_id, discord_user_id)
        balance = max(0, grant_balance_micros(grant))
        hours_by_gpu: dict[str, Optional[float]] = {}
        for spec in list_enabled_gpus():
            if spec.rate_usd_micros_per_sec <= 0:
                continue
            hours_by_gpu[spec.key] = hours_for_balance(spec.key, balance)
        session = await self.store.get_active_compute_session_for_user(guild_id, discord_user_id)
        return {
            "ok": True,
            "grant_id": int(grant["id"]) if grant else None,
            "grant_status": (grant or {}).get("status"),
            "remaining_usd_micros": balance,
            "remaining_usd": balance / 1_000_000,
            "hours_by_gpu": hours_by_gpu,
            "auto_reup_headroom_usd_micros": auto_reup_headroom_micros(grant),
            "active_session": self._session_view(session, grant) if session else None,
            "banned": bool((account or {}).get("banned_at")),
            "admissions_enabled": self.admissions_enabled(),
        }

    async def machine_status(self, guild_id: int, discord_user_id: int) -> dict[str, Any]:
        """Live status of the caller's machine, or a clean "none running"."""
        guild_id, discord_user_id = int(guild_id), int(discord_user_id)
        session = await self.store.get_active_compute_session_for_user(guild_id, discord_user_id)
        if not session:
            return {"ok": True, "active": False}
        grant = await self._grant_for_user(guild_id, discord_user_id, grant_id=session.get("grant_id"))
        view = self._session_view(session, grant)
        live_state: Optional[str] = None
        sandbox_id = session.get("modal_sandbox_id")
        if sandbox_id:
            status = await self._safe_status(str(sandbox_id))
            if status is not None:
                live_state = str(getattr(status, "state", "") or "") or None
        view.update({"ok": True, "active": True, "provider_state": live_state})
        return view

    async def set_ssh_key(self, guild_id: int, discord_user_id: int, raw_key: str) -> dict[str, Any]:
        """Save the artist's own public key, and use it on the running machine too."""
        guild_id, discord_user_id = int(guild_id), int(discord_user_id)
        try:
            normalized, fingerprint = validate_ssh_public_key(raw_key or "")
        except ValueError as exc:
            raise ComputeError(f"That doesn't look like a valid SSH public key: {exc}", code="invalid_ssh_key") from exc

        row = await self.store.upsert_compute_account_ssh_key(guild_id, discord_user_id, normalized)
        live_rotated = False
        session = await self.store.get_active_compute_session_for_user(guild_id, discord_user_id)
        sandbox_id = (session or {}).get("modal_sandbox_id")
        if sandbox_id and str((session or {}).get("state") or "").lower() == "running":
            await self.provider.rotate_authorized_key(str(sandbox_id), normalized)
            live_rotated = True
            self.log.info(
                "live-rotated authorized_keys for guild=%s user=%s", guild_id, discord_user_id
            )
        return {
            "ok": True,
            "fingerprint": fingerprint,
            "normalized_key": normalized,
            "live_rotated": live_rotated,
            "account_found": row is not None,
        }

    # ------------------------------------------------------------- admin/grant

    async def approve_initial_grant(
        self,
        guild_id: int,
        thread_id: int,
        gpu_type: str,
        hours: float,
        credit_usd_micros: int,
        actor_id: int,
        *,
        is_admin_override: bool = False,
    ) -> dict[str, Any]:
        """Fund a grant application (gated by the feature flag).

        ``is_admin_override`` records that a human admin approved this grant
        through the approval buttons rather than the automatic assessor path,
        which is capped at the pilot's auto-approval ceiling. It is forwarded
        to the RPC so the ledger can tell the two funding paths apart.
        """
        if not self.admissions_enabled():
            return {
                "ok": False,
                "error": "admissions_disabled",
                "detail": "New compute grants are paused.",
            }
        return await self.store.approve_initial_modal_grant(
            int(guild_id),
            int(thread_id),
            str(gpu_type),
            float(hours),
            int(credit_usd_micros),
            int(actor_id),
            is_admin_override=bool(is_admin_override),
        )

    async def submit_reup(
        self,
        guild_id: int,
        thread_id: int,
        request_message_id: int,
        requested_by: int,
        gpu_key: str,
        requested_hours: float,
        *,
        evidence_message_id: Optional[int] = None,
        has_verified_progress: bool = False,
    ) -> dict[str, Any]:
        """Request a top-up; the USD figure is derived from the catalog rate.

        A model or a command may name hours and a GPU, never an amount: the
        price comes from :func:`catalog.usd_micros_for_hours`.
        """
        try:
            spec = get_gpu_spec(str(gpu_key))
        except KeyError as exc:
            raise ComputeError(f"Unknown GPU {gpu_key!r}.", code="invalid_gpu") from exc
        if spec.rate_usd_micros_per_sec <= 0:
            raise ComputeError("The rescue machine can't be topped up.", code="invalid_gpu")
        hours = float(requested_hours)
        if hours <= 0:
            raise ComputeError("Requested hours must be greater than zero.", code="invalid_hours")
        computed_usd_micros = usd_micros_for_hours(spec.key, hours)
        return await self.store.submit_compute_reup(
            int(guild_id),
            int(thread_id),
            int(request_message_id),
            int(requested_by),
            spec.key,
            hours,
            computed_usd_micros,
            int(evidence_message_id) if evidence_message_id else None,
            bool(has_verified_progress),
        )

    async def resolve_admin_reup(
        self, request_id: int, admin_id: int, *, approve: bool
    ) -> dict[str, Any]:
        """Approve or reject a queued top-up exactly once."""
        return await self.store.resolve_admin_reup(int(request_id), int(admin_id), bool(approve))

    async def record_treasury_conversion(
        self,
        guild_id: int,
        sol_tx_sig: str,
        sol_amount: float,
        usd_micros: int,
        admin_id: int,
    ) -> dict[str, Any]:
        """Record an on-chain SOL -> compute-pool conversion (idempotent)."""
        return await self.store.record_treasury_conversion(
            int(guild_id), str(sol_tx_sig), float(sol_amount), int(usd_micros), int(admin_id)
        )

    async def get_reup_request(self, request_id: int) -> Optional[dict[str, Any]]:
        """Look up a top-up request (admin views key off its state)."""
        return await self.store.get_compute_reup_request(int(request_id))

    async def get_grant_for_thread(self, guild_id: int, thread_id: int) -> Optional[dict[str, Any]]:
        """Look up the grant behind a thread (callers must check ``grant_mode``)."""
        return await self.store.get_modal_grant_by_thread(int(guild_id), int(thread_id))

    async def ban_account(
        self, guild_id: int, discord_user_id: int, *, reason: Optional[str] = None
    ) -> dict[str, Any]:
        """Ban an account and tear down anything it is running."""
        guild_id, discord_user_id = int(guild_id), int(discord_user_id)
        row = await self.store.ban_compute_account(guild_id, discord_user_id, reason)
        stopped = await self._end_session(
            guild_id=guild_id,
            discord_user_id=discord_user_id,
            session_uuid=None,
            reason="account_banned",
            graceful=False,
        )
        return {
            "ok": True,
            "banned": True,
            "ban_reason": (row or {}).get("ban_reason") or reason,
            "machine_stopped": stopped.ok,
            "session_id": stopped.session_id,
        }

    # -------------------------------------------------------------- internals

    def _resolve_spec(self, gpu_key: str, *, is_rescue: bool) -> GpuSpec:
        try:
            spec = get_gpu_spec(str(gpu_key))
        except KeyError as exc:
            raise ComputeError(f"Unknown GPU {gpu_key!r}.", code="invalid_gpu") from exc
        if spec.is_rescue != is_rescue:
            raise ComputeError(
                f"{spec.key} can't be started through this entry point.",
                code="invalid_gpu",
            )
        if not spec.enabled:
            raise ComputeError(f"{spec.key} is not available right now.", code="gpu_disabled")
        return spec

    def _spec_for_session(self, session: Mapping[str, Any]) -> GpuSpec:
        try:
            return get_gpu_spec(str(session.get("gpu_type") or ""))
        except KeyError:
            # A session row whose SKU left the catalog is still worth reporting.
            return get_gpu_spec(RESCUE_GPU_KEY if session.get("is_rescue") else "L40S")

    @staticmethod
    def _image_name(is_rescue: bool) -> str:
        return CPU_IMAGE_NAME if is_rescue else GPU_IMAGE_NAME

    async def _resolve_public_key(
        self, *, guild_id: int, discord_user_id: int, can_dm: bool
    ) -> tuple[str, str, Optional[str]]:
        """Return ``(authorized_public_key, fingerprint, ephemeral_private_key)``.

        A saved key is reused (no secret to deliver). Otherwise a fresh
        ephemeral keypair is minted — and if we have no way to DM it, we refuse
        *before* reserving, so no paid GPU can start undeliverably.
        """
        try:
            account = await self.store.get_compute_account(guild_id, discord_user_id)
        except Exception as exc:
            raise ComputeError(
                "Couldn't read your compute account right now. Please try again in a moment.",
                code="account_lookup_failed",
            ) from exc

        saved = (account or {}).get("ssh_public_key")
        if saved:
            try:
                normalized, fingerprint = validate_ssh_public_key(str(saved))
            except ValueError as exc:
                raise ComputeError(
                    "The SSH key saved on your account is not valid any more. Save a new one and try again.",
                    code="invalid_saved_key",
                ) from exc
            return normalized, fingerprint, None

        if not can_dm:
            raise ComputeError(
                "I can't open a DM with you, and you haven't saved an SSH key. "
                "Save a public key first (or open your DMs) and start again — nothing was started.",
                code="dm_required",
            )
        keypair = await asyncio.to_thread(
            generate_ephemeral_keypair, f"artcompute-{guild_id}-{discord_user_id}"
        )
        return keypair.public_key, keypair.fingerprint, keypair.private_key_pem

    async def _read_host_key(
        self, sandbox_id: str, *, expected_fingerprint: Any = None
    ) -> tuple[str, str]:
        """Read and verify the per-boot Ed25519 host key of a live sandbox.

        The session row stores only the fingerprint, but a handoff has to pin the
        host key itself, so rotation re-reads it from the machine and checks it
        against what the artist already trusts. A mismatch means the sandbox was
        replaced under us, and refusing is the only safe answer.
        """
        try:
            returncode, stdout, stderr = await self.provider.exec_command(
                str(sandbox_id), HOST_KEY_READ_COMMAND, timeout=HOST_KEY_READ_TIMEOUT_SECONDS
            )
        except Exception as exc:  # noqa: BLE001 - unreadable host key is a clean refusal
            raise ComputeError(
                "I couldn't read that machine's host key, so its key can't be rotated. Please try again.",
                code="host_key_unreadable",
            ) from exc
        if returncode != 0:
            raise ComputeError(
                "I couldn't read that machine's host key, so its key can't be rotated. Please try again.",
                code="host_key_unreadable",
                detail={"returncode": returncode, "stderr": stderr.strip()[:200]},
            )
        try:
            normalized, fingerprint = validate_ssh_public_key(stdout)
        except ValueError as exc:
            raise ComputeError(
                "That machine reported an unusable host key; it may need to be replaced.",
                code="host_key_invalid",
            ) from exc
        if expected_fingerprint and fingerprint != str(expected_fingerprint):
            raise ComputeError(
                "That machine's host key changed, so I stopped rather than hand you a key for an "
                "unexpected host. Kill the machine and start a fresh one.",
                code="host_key_mismatch",
                detail={"expected": str(expected_fingerprint), "actual": fingerprint},
            )
        return normalized, fingerprint

    async def _grant_for_user(
        self, guild_id: int, discord_user_id: int, *, grant_id: Any = None
    ) -> Optional[dict[str, Any]]:
        grants = await self.store.get_active_modal_grants_for_user(int(guild_id), int(discord_user_id))
        grants = list(grants or [])
        if not grants:
            return None
        if grant_id is None:
            return grants[0]
        wanted = int(grant_id)
        for grant in grants:
            if int(grant.get("id") or 0) == wanted:
                return grant
        return None

    def _session_view(
        self, session: Mapping[str, Any], grant: Optional[Mapping[str, Any]]
    ) -> dict[str, Any]:
        started_at = parse_ts(session.get("started_at"))
        now = utcnow()
        spec = self._spec_for_session(session)
        balance = max(0, grant_balance_micros(grant))
        is_rescue = bool(session.get("is_rescue"))
        remaining_hours = (
            int(session.get("funded_timeout_seconds") or 0) / SECONDS_PER_HOUR
            if is_rescue
            else hours_for_balance(str(session.get("gpu_type") or spec.key), balance)
        )
        return {
            "session_id": int(session.get("id") or 0),
            "session_uuid": str(session.get("session_uuid") or ""),
            "gpu_key": str(session.get("gpu_type") or ""),
            "gpu_label": gpu_label(spec),
            "state": str(session.get("state") or ""),
            "is_rescue": is_rescue,
            "ssh_host": session.get("ssh_host"),
            "ssh_port": session.get("ssh_port"),
            "host_key_fingerprint": session.get("host_key_fingerprint"),
            "started_at": started_at,
            "uptime_seconds": int((now - started_at).total_seconds()) if started_at else None,
            "hard_deadline_at": parse_ts(session.get("hard_deadline_at")),
            "billed_usd_micros": int(session.get("billed_usd_micros") or 0),
            "reserved_usd_micros": int(session.get("reserved_usd_micros") or 0),
            "remaining_usd_micros": balance,
            "remaining_hours": remaining_hours,
        }

    async def _fail_session(self, session_id: int, reason: str) -> dict[str, Any]:
        """Terminal failure for a never-started session; never raises."""
        try:
            return await self.store.fail_compute_session(int(session_id), reason)
        except Exception:
            self.log.error("could not fail compute session %s (%s)", session_id, reason, exc_info=True)
            return {"ok": False, "error": "fail_rpc_exception"}

    async def _discard_unstarted_sandbox(
        self, session_id: int, sandbox_id: str, reason: str
    ) -> None:
        """Tear down a sandbox whose session never activated, then close its row.

        The session row is only failed — releasing its reservation — once the
        sandbox is confirmed gone. If the provider cannot be reached to prove
        that, the row is left ``provisioning`` (still carrying the sandbox id)
        so ``_reconcile_provisioning`` reclaims it on a later tick rather than
        letting an unmetered GPU keep running.
        """
        terminated, _ = await _ensure_sandbox_terminated(
            self.provider, str(sandbox_id), wait=False
        )
        if terminated:
            await self._fail_session(session_id, reason)
            return
        self.log.error(
            "could not confirm termination of unstarted sandbox %s for session %s; "
            "leaving the session provisioning for the reconciler",
            sandbox_id,
            session_id,
        )

    async def _graceful_sync(self, sandbox_id: str) -> None:
        """Best-effort ``sync`` so a shutdown never loses the last write."""
        try:
            await self.provider.exec_command(
                sandbox_id, SHUTDOWN_SYNC_COMMAND, timeout=GRACEFUL_SYNC_TIMEOUT_SECONDS
            )
        except Exception:
            self.log.warning("graceful sync failed on sandbox %s", sandbox_id, exc_info=True)

    async def _safe_status(self, sandbox_id: str) -> Any:
        try:
            return await self.provider.get_status(str(sandbox_id))
        except Exception:
            self.log.warning("could not read status for sandbox %s", sandbox_id, exc_info=True)
            return None


def _env_admissions_enabled() -> bool:
    """Default flag reader: ``COMPUTE_ADMISSIONS_ENABLED`` (unset/anything but true = off)."""
    return os.getenv(ADMISSIONS_ENV_VAR, "false").strip().lower() == "true"


_RESERVE_MESSAGES: dict[str, str] = {
    "active_session_exists": "You already have a machine running — stop it before starting another.",
    "insufficient_balance": "This grant has no credit left. Ask for a top-up to keep going.",
    "account_banned": "Your compute access has been suspended.",
    "owner_mismatch": "That grant belongs to someone else.",
    "grant_not_found": "I couldn't find that grant.",
    "grant_not_active": "That grant is no longer active.",
    "grant_not_modal_compute": "That grant isn't a Modal compute grant.",
    "grant_guild_mismatch": "That grant belongs to another server.",
    "daily_cap_exceeded": "The server's daily compute budget is used up. Try again later.",
    "pool_insufficient_funds": "The server's compute pool is empty right now.",
    "rescue_window_exceeded": "You've used your rescue time for this window.",
    "volume_deletion_lease_active": "Your workspace is being cleaned up; try again shortly.",
    "guild_not_writable": "Compute is currently disabled for this server.",
    "invalid_rescue_gpu_type": "That SKU can't be started this way.",
    "invalid_rate": "That GPU has no billing rate configured.",
    "invalid_spec": "That machine specification isn't valid.",
    "invalid_arguments": "Those arguments aren't valid.",
}


def _reserve_refusal_message(payload: Mapping[str, Any]) -> str:
    """Artist-facing text for a refused reservation."""
    code = str(payload.get("error") or "reserve_failed")
    return _RESERVE_MESSAGES.get(code, "The machine couldn't be reserved. Please try again.")


__all__ = [
    "ADMISSIONS_ENV_VAR",
    "HOST_KEY_READ_COMMAND",
    "HOST_KEY_READ_TIMEOUT_SECONDS",
    "CUTOFF_GRACE_SECONDS",
    "ComputeError",
    "ComputeService",
    "GRACEFUL_SYNC_TIMEOUT_SECONDS",
    "OPEN_SESSION_STATES",
    "PROVISIONING_LEASE_SECONDS",
    "READY_TIMEOUT_SECONDS",
    "RESCUE_GPU_KEY",
    "SHUTDOWN_SYNC_COMMAND",
    "StartMachineResult",
    "StopMachineResult",
    "TERMINAL_SESSION_STATES",
    "auto_reup_headroom_micros",
    "grant_balance_micros",
    "gpu_label",
    "hours_for_balance",
    "parse_ts",
    "utcnow",
]
