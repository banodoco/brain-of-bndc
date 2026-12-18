"""Async store facade over the Modal compute-grant persistence layer.

``ComputeStore`` is a thin async skin over the ``DatabaseHandler`` compute
accessors in ``src/common/db_handler.py``. Those accessors are synchronous
(they drive ``supabase-py``), so every call here is dispatched through
``asyncio.to_thread`` — the Discord event loop is never blocked by Postgres
latency, and the store stays usable from plain ``asyncio.gather`` fan-out.

Everything about *policy* lives elsewhere:

- the feature flag gates admissions inside the accessors (and the service
  above them); nothing here suppresses settlement so a guild disabled mid-run
  can still meter, stop and finalize a running sandbox;
- ``ComputeStoreProtocol`` exists so the service and its tests can bind
  against the surface rather than the concrete class — a fake only has to
  implement the methods it is asked for.

Private SSH key material never passes through this module: keys are generated
and held by ``keys.py`` / the provider, and the only key-shaped value stored
here is the artist's *public* key.
"""

from __future__ import annotations

import asyncio
from datetime import datetime
from typing import (
    TYPE_CHECKING,
    Any,
    Dict,
    List,
    Optional,
    Protocol,
    Sequence,
    Union,
    runtime_checkable,
)

if TYPE_CHECKING:  # pragma: no cover - typing-only import, keeps this module dependency-free
    from src.common.db_handler import DatabaseHandler

__all__ = ["ComputeStore", "ComputeStoreProtocol"]


@runtime_checkable
class ComputeStoreProtocol(Protocol):
    """Structural surface the compute service and its fakes bind against.

    RPC methods return the frozen ``20261218120100_compute_grants_rpcs.sql``
    JSONB payload verbatim — always a dict carrying ``ok`` and ``error`` — and
    never raise. Row reads return ``None``/``[]`` when nothing matches or the
    read fails. Timestamps may be passed as aware ``datetime`` or ISO strings.
    """

    # ---- admission RPCs (feature-flagged inside the store) ----

    async def approve_initial_modal_grant(
        self,
        guild_id: int,
        thread_id: int,
        gpu_type: str,
        hours: float,
        credit_usd_micros: int,
        actor_id: int,
        is_admin_override: bool = False,
    ) -> Dict[str, Any]:
        ...

    async def reserve_compute_session(
        self,
        guild_id: int,
        grant_id: int,
        discord_user_id: int,
        gpu_type: str,
        image_name: str,
        rate_usd_micros_per_sec: int,
        is_rescue: bool = False,
        lease_seconds: int = 420,
    ) -> Dict[str, Any]:
        ...

    async def submit_compute_reup(
        self,
        guild_id: int,
        thread_id: int,
        request_message_id: int,
        requested_by: int,
        gpu_type: str,
        requested_hours: float,
        computed_usd_micros: int,
        evidence_message_id: Optional[int] = None,
        has_verified_progress: bool = False,
    ) -> Dict[str, Any]:
        ...

    async def resolve_admin_reup(
        self, request_id: int, admin_id: int, approve: bool
    ) -> Dict[str, Any]:
        ...

    async def record_treasury_conversion(
        self,
        guild_id: int,
        sol_tx_sig: str,
        sol_amount: float,
        usd_micros: int,
        admin_id: int,
    ) -> Dict[str, Any]:
        ...

    async def seed_pilot_appropriation(
        self,
        guild_id: int,
        appropriation_key: str,
        allocatable_usd_micros: int,
        note: Optional[str],
        admin_id: int,
    ) -> Dict[str, Any]:
        ...

    async def record_org_overhead(
        self,
        guild_id: int,
        idempotency_key: str,
        usd_micros: int,
        category: Optional[str],
        note: Optional[str],
        admin_id: int,
    ) -> Dict[str, Any]:
        ...

    async def set_compute_admissions_paused(
        self,
        guild_id: int,
        paused: bool,
        reason: Optional[str] = None,
        admin_id: Optional[int] = None,
    ) -> Dict[str, Any]:
        ...

    # ---- session-lifecycle RPCs (never gated) ----

    async def bind_compute_sandbox(
        self, session_id: int, modal_sandbox_id: str
    ) -> Dict[str, Any]:
        ...

    async def activate_compute_session(
        self,
        session_id: int,
        ssh_host: str,
        ssh_port: int,
        ssh_pubkey_fingerprint: str,
        host_key_fingerprint: str,
        started_at: Optional[datetime] = None,
        hard_deadline_at: Optional[datetime] = None,
    ) -> Dict[str, Any]:
        ...

    async def fail_compute_session(self, session_id: int, reason: str) -> Dict[str, Any]:
        ...

    async def meter_compute_session(
        self, session_id: int, now: Optional[datetime] = None
    ) -> Dict[str, Any]:
        ...

    async def mark_session_warning_sent(
        self, session_id: int, kind: str, sent_at: Optional[datetime] = None
    ) -> Dict[str, Any]:
        ...

    async def finalize_compute_session(
        self,
        session_id: int,
        ended_at: Optional[datetime] = None,
        termination_reason: Optional[str] = None,
    ) -> Dict[str, Any]:
        ...

    # ---- reads ----

    async def get_compute_account(
        self, guild_id: int, discord_user_id: int
    ) -> Optional[Dict[str, Any]]:
        ...

    async def upsert_compute_account_ssh_key(
        self, guild_id: int, discord_user_id: int, ssh_public_key: str
    ) -> Optional[Dict[str, Any]]:
        ...

    async def ban_compute_account(
        self, guild_id: int, discord_user_id: int, reason: Optional[str] = None
    ) -> Optional[Dict[str, Any]]:
        ...

    async def get_active_modal_grants_for_user(
        self, guild_id: int, discord_user_id: int
    ) -> List[Dict[str, Any]]:
        ...

    async def get_modal_grant_by_thread(
        self, guild_id: int, thread_id: int
    ) -> Optional[Dict[str, Any]]:
        ...

    async def get_latest_grant_for_user(
        self, guild_id: int, discord_user_id: int
    ) -> Optional[Dict[str, Any]]:
        ...

    async def get_active_compute_session_for_user(
        self, guild_id: int, discord_user_id: int
    ) -> Optional[Dict[str, Any]]:
        ...

    async def get_compute_session_by_id(self, session_id: int) -> Optional[Dict[str, Any]]:
        ...

    async def get_compute_session_by_uuid(
        self, session_uuid: str
    ) -> Optional[Dict[str, Any]]:
        ...

    async def get_compute_session_by_sandbox_id(
        self, modal_sandbox_id: str
    ) -> Optional[Dict[str, Any]]:
        ...

    async def list_open_compute_sessions(
        self, guild_id: Optional[int] = None, *, raise_on_error: bool = False
    ) -> List[Dict[str, Any]]:
        ...

    async def list_compute_sessions_by_states(
        self,
        states: Sequence[str],
        guild_id: Optional[int] = None,
        bound_only: bool = False,
        *,
        raise_on_error: bool = False,
    ) -> List[Dict[str, Any]]:
        ...

    async def sum_compute_debits_usd_micros(
        self,
        since: Union[datetime, str],
        until: Union[datetime, str],
        guild_id: Optional[int] = None,
    ) -> int:
        ...

    async def get_compute_pool_state(self, guild_id: int) -> Optional[Dict[str, Any]]:
        ...

    async def get_compute_reup_request(
        self, request_id: int
    ) -> Optional[Dict[str, Any]]:
        ...

    async def get_latest_verified_delivery_update(
        self, guild_id: int, thread_id: int, applicant_id: int
    ) -> Optional[Dict[str, Any]]:
        ...

    async def update_compute_session_idle_since(
        self, session_id: int, idle_since: Optional[datetime] = None
    ) -> bool:
        ...


class ComputeStore:
    """Async facade over ``DatabaseHandler``'s compute accessors.

    ``ComputeStore`` adds no caching and no retries: it moves the synchronous
    Supabase call off the event loop and nothing else, so the SQL functions
    stay the single source of truth for money and state.
    """

    def __init__(self, db: "DatabaseHandler"):
        self.db = db

    @property
    def client(self):
        """Raw service-role Supabase client, for reads outside this surface."""
        return getattr(getattr(self.db, "storage_handler", None), "supabase_client", None)

    async def _run(self, method: str, /, *args: Any, **kwargs: Any) -> Any:
        """Run one synchronous ``DatabaseHandler`` method in a worker thread."""
        fn = getattr(self.db, method)
        return await asyncio.to_thread(fn, *args, **kwargs)

    # ---- admission RPCs ----

    async def approve_initial_modal_grant(
        self,
        guild_id: int,
        thread_id: int,
        gpu_type: str,
        hours: float,
        credit_usd_micros: int,
        actor_id: int,
        is_admin_override: bool = False,
    ) -> Dict[str, Any]:
        """Fund a grant application as a modal_compute grant (idempotent)."""
        return await self._run(
            "approve_initial_modal_grant",
            guild_id,
            thread_id,
            gpu_type,
            hours,
            credit_usd_micros,
            actor_id,
            is_admin_override,
        )

    async def reserve_compute_session(
        self,
        guild_id: int,
        grant_id: int,
        discord_user_id: int,
        gpu_type: str,
        image_name: str,
        rate_usd_micros_per_sec: int,
        is_rescue: bool = False,
        lease_seconds: int = 420,
    ) -> Dict[str, Any]:
        """Reserve pool + grant budget and create a provisioning session row."""
        return await self._run(
            "reserve_compute_session",
            guild_id,
            grant_id,
            discord_user_id,
            gpu_type,
            image_name,
            rate_usd_micros_per_sec,
            is_rescue,
            lease_seconds,
        )

    async def submit_compute_reup(
        self,
        guild_id: int,
        thread_id: int,
        request_message_id: int,
        requested_by: int,
        gpu_type: str,
        requested_hours: float,
        computed_usd_micros: int,
        evidence_message_id: Optional[int] = None,
        has_verified_progress: bool = False,
    ) -> Dict[str, Any]:
        """Submit a compute top-up: auto-approved within headroom, else parked."""
        return await self._run(
            "submit_compute_reup",
            guild_id,
            thread_id,
            request_message_id,
            requested_by,
            gpu_type,
            requested_hours,
            computed_usd_micros,
            evidence_message_id,
            has_verified_progress,
        )

    async def resolve_admin_reup(
        self, request_id: int, admin_id: int, approve: bool
    ) -> Dict[str, Any]:
        """Consume a pending_admin top-up exactly once (approve or reject)."""
        return await self._run("resolve_admin_reup", request_id, admin_id, approve)

    async def record_treasury_conversion(
        self,
        guild_id: int,
        sol_tx_sig: str,
        sol_amount: float,
        usd_micros: int,
        admin_id: int,
    ) -> Dict[str, Any]:
        """Record an on-chain SOL -> compute-pool conversion (idempotent)."""
        return await self._run(
            "record_treasury_conversion",
            guild_id,
            sol_tx_sig,
            sol_amount,
            usd_micros,
            admin_id,
        )

    async def seed_pilot_appropriation(
        self,
        guild_id: int,
        appropriation_key: str,
        allocatable_usd_micros: int,
        note: Optional[str],
        admin_id: int,
    ) -> Dict[str, Any]:
        """Fund the pool from the pilot appropriation, exactly once per key."""
        return await self._run(
            "seed_pilot_appropriation",
            guild_id,
            appropriation_key,
            allocatable_usd_micros,
            note,
            admin_id,
        )

    async def record_org_overhead(
        self,
        guild_id: int,
        idempotency_key: str,
        usd_micros: int,
        category: Optional[str],
        note: Optional[str],
        admin_id: int,
    ) -> Dict[str, Any]:
        """Record organisation overhead, exactly once per key."""
        return await self._run(
            "record_org_overhead",
            guild_id,
            idempotency_key,
            usd_micros,
            category,
            note,
            admin_id,
        )

    async def set_compute_admissions_paused(
        self,
        guild_id: int,
        paused: bool,
        reason: Optional[str] = None,
        admin_id: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Flip the pool's admissions kill-switch."""
        return await self._run(
            "set_compute_admissions_paused",
            guild_id,
            paused,
            reason,
            admin_id,
        )

    # ---- session-lifecycle RPCs ----

    async def bind_compute_sandbox(
        self, session_id: int, modal_sandbox_id: str
    ) -> Dict[str, Any]:
        """Bind a Modal sandbox id to a provisioning session (pre-readiness)."""
        return await self._run("bind_compute_sandbox", session_id, modal_sandbox_id)

    async def activate_compute_session(
        self,
        session_id: int,
        ssh_host: str,
        ssh_port: int,
        ssh_pubkey_fingerprint: str,
        host_key_fingerprint: str,
        started_at: Optional[datetime] = None,
        hard_deadline_at: Optional[datetime] = None,
    ) -> Dict[str, Any]:
        """Transition provisioning -> running with the connected SSH details."""
        return await self._run(
            "activate_compute_session",
            session_id,
            ssh_host,
            ssh_port,
            ssh_pubkey_fingerprint,
            host_key_fingerprint,
            started_at,
            hard_deadline_at,
        )

    async def fail_compute_session(self, session_id: int, reason: str) -> Dict[str, Any]:
        """Terminal path for a never-started provisioning failure."""
        return await self._run("fail_compute_session", session_id, reason)

    async def meter_compute_session(
        self, session_id: int, now: Optional[datetime] = None
    ) -> Dict[str, Any]:
        """Meter a session and report remaining budget plus due warnings."""
        return await self._run("meter_compute_session", session_id, now)

    async def mark_session_warning_sent(
        self, session_id: int, kind: str, sent_at: Optional[datetime] = None
    ) -> Dict[str, Any]:
        """Record that a '3h'/'1h'/'23h'/'idle' warning was delivered."""
        return await self._run("mark_session_warning_sent", session_id, kind, sent_at)

    async def finalize_compute_session(
        self,
        session_id: int,
        ended_at: Optional[datetime] = None,
        termination_reason: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Idempotent final settlement: bills, refunds over-charge, terminates."""
        return await self._run(
            "finalize_compute_session", session_id, ended_at, termination_reason
        )

    # ---- account rows ----

    async def get_compute_account(
        self, guild_id: int, discord_user_id: int
    ) -> Optional[Dict[str, Any]]:
        """Return the per-user compute account row, or None."""
        return await self._run("get_compute_account", guild_id, discord_user_id)

    async def upsert_compute_account_ssh_key(
        self, guild_id: int, discord_user_id: int, ssh_public_key: str
    ) -> Optional[Dict[str, Any]]:
        """Store the artist's public SSH key, creating the account row if needed."""
        return await self._run(
            "upsert_compute_account_ssh_key", guild_id, discord_user_id, ssh_public_key
        )

    async def ban_compute_account(
        self, guild_id: int, discord_user_id: int, reason: Optional[str] = None
    ) -> Optional[Dict[str, Any]]:
        """Ban compute access for a user; an abuse response, so never gated."""
        return await self._run("ban_compute_account", guild_id, discord_user_id, reason)

    # ---- grant rows ----

    async def get_active_modal_grants_for_user(
        self, guild_id: int, discord_user_id: int
    ) -> List[Dict[str, Any]]:
        """Modal compute grants for a user that can still be drawn on."""
        return await self._run(
            "get_active_modal_grants_for_user", guild_id, discord_user_id
        )

    async def get_modal_grant_by_thread(
        self, guild_id: int, thread_id: int
    ) -> Optional[Dict[str, Any]]:
        """Return the grant row for a thread (check ``grant_mode`` yourself)."""
        return await self._run("get_modal_grant_by_thread", guild_id, thread_id)

    async def get_latest_grant_for_user(
        self, guild_id: int, discord_user_id: int
    ) -> Optional[Dict[str, Any]]:
        """Most recent grant application for a user, whatever lane it is in."""
        return await self._run("get_latest_grant_for_user", guild_id, discord_user_id)

    # ---- session rows ----

    async def get_active_compute_session_for_user(
        self, guild_id: int, discord_user_id: int
    ) -> Optional[Dict[str, Any]]:
        """Return the user's live machine, if any (one per user per guild)."""
        return await self._run(
            "get_active_compute_session_for_user", guild_id, discord_user_id
        )

    async def get_compute_session_by_id(self, session_id: int) -> Optional[Dict[str, Any]]:
        """Return a compute session by primary key."""
        return await self._run("get_compute_session_by_id", session_id)

    async def get_compute_session_by_uuid(
        self, session_uuid: str
    ) -> Optional[Dict[str, Any]]:
        """Return a compute session by its stable uuid (survives restarts)."""
        return await self._run("get_compute_session_by_uuid", session_uuid)

    async def get_compute_session_by_sandbox_id(
        self, modal_sandbox_id: str
    ) -> Optional[Dict[str, Any]]:
        """Return a compute session by its bound Modal sandbox id."""
        return await self._run("get_compute_session_by_sandbox_id", modal_sandbox_id)

    async def list_open_compute_sessions(
        self, guild_id: Optional[int] = None, *, raise_on_error: bool = False
    ) -> List[Dict[str, Any]]:
        """Every machine still on the clock (provisioning/running/stopping).

        ``raise_on_error`` propagates a read failure instead of returning
        ``[]``; the orphan sweep needs to tell "no sessions" apart from
        "database unreachable".
        """
        return await self._run(
            "list_open_compute_sessions", guild_id, raise_on_error
        )

    async def get_compute_pool_state(self, guild_id: int) -> Optional[Dict[str, Any]]:
        """Return the guild's compute pool row (treasury, reservations)."""
        return await self._run("get_compute_pool_state", guild_id)

    async def get_compute_reup_request(
        self, request_id: int
    ) -> Optional[Dict[str, Any]]:
        """Return one compute re-up request row by id."""
        return await self._run("get_compute_reup_request", request_id)

    async def get_latest_verified_delivery_update(
        self, guild_id: int, thread_id: int, applicant_id: int
    ) -> Optional[Dict[str, Any]]:
        """Latest unredeemed delivery update that proves verified progress."""
        return await self._run(
            "get_latest_verified_delivery_update", guild_id, thread_id, applicant_id
        )

    async def update_compute_session_idle_since(
        self, session_id: int, idle_since: Optional[datetime] = None
    ) -> bool:
        """Persist (or clear) a session's idle watermark; metering never stops."""
        return await self._run("update_compute_session_idle_since", session_id, idle_since)

    async def list_compute_sessions_by_states(
        self,
        states: Sequence[str],
        guild_id: Optional[int] = None,
        bound_only: bool = False,
        *,
        raise_on_error: bool = False,
    ) -> List[Dict[str, Any]]:
        """Sessions in any of ``states``, newest first (bound_only = sandbox set).

        ``raise_on_error`` propagates a read failure instead of returning
        ``[]`` — the orphan sweep can then abort rather than treat a database
        outage as "nothing is tracked".
        """
        return await self._run(
            "list_compute_sessions_by_states", states, guild_id, bound_only,
            raise_on_error,
        )

    async def sum_compute_debits_usd_micros(
        self,
        since: Union[datetime, str],
        until: Union[datetime, str],
        guild_id: Optional[int] = None,
    ) -> int:
        """Raw ``session_debit`` ledger total in ``[since, until)``, micro-USD.

        Refunds are not netted out: this reconciles the ledger against provider
        telemetry, it is not a spendable balance. Returns 0 on read failure.
        """
        return await self._run(
            "sum_compute_debits_usd_micros", since, until, guild_id
        )
