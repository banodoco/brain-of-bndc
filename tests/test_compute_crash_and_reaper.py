"""Adversarial contract tests for the ArtCompute money/crash/reaper surface.

Wave 4 (adversarial swarm). These tests defend observable contracts that a
plausible regression would break:

* every crash boundary in ``ComputeService.start_machine`` closes the books and
  never strands a created, billable sandbox;
* the funded sandbox lifetime is handed to Modal *verbatim* (no ``+300s``
  readiness overshoot);
* ``COMPUTE_ADMISSIONS_ENABLED=false`` gates NEW spend only — stop/kill/rescue,
  key rotation, balance/status reads and every reconciler tick still work;
* the reaper reclaims stuck leases, sweeps only by identity, finalises
  preemptions at the provider's own ``since``, retries undelivered warnings, and
  never reads a failed ``nvidia-smi`` probe (or a reminder) as "terminate me";
* the shared LLM billing breaker detects 402/quota failures, ignores ordinary
  errors, points at the Modal billing page and never emits key material.

The service/reconciler are the *real* implementations; only the store, provider
and notifier are fakes (they are the process boundary).
"""

from __future__ import annotations

import asyncio
import os
import sys
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from src.common.llm import billing_breaker
from src.features.compute import catalog
from src.features.compute import service as compute_service
from src.features.compute.keys import EphemeralKeypair, fingerprint_public_key
from src.features.compute.metering import ComputeReconciler, TERMINATION_PREEMPTED
from src.features.compute.modal_provider import (
    GpuIdleSample,
    ListedSandbox,
    ProviderSandboxStatus,
    SandboxConnection,
)
from src.features.compute.service import (
    CUTOFF_GRACE_SECONDS,
    READY_TIMEOUT_SECONDS,
    SHUTDOWN_SYNC_COMMAND,
    ComputeError,
    ComputeService,
    utcnow,
)

pytestmark = pytest.mark.anyio

GUILD = 111_000_111
USER = 222_000_222
GRANT_ID = 333_000_333

#: A real, well-formed ed25519 public key (comment is dropped by validation).
TEST_PUBKEY = (
    "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIMXfzPEprOTUQVriN/qRKAJ+FlaBzBoHEmwWU+6tK/jO w4c"
)
TEST_KEY_FP = fingerprint_public_key(TEST_PUBKEY)


# --------------------------------------------------------------------------- fakes


class FakeStore:
    """Recording fake of the ``ComputeStoreProtocol`` surface.

    Every call is appended to ``self.calls`` and may be scripted to return a
    value (via ``results``) or raise (via ``raises``).
    """

    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple, dict]] = []
        self.results: dict[str, object] = {}
        self.raises: dict[str, Exception] = {}
        self.accounts: dict[tuple[int, int], object] = {}
        self.grants: dict[tuple[int, int], list] = {}
        self.sessions_by_user: dict[tuple[int, int], object] = {}
        self.sessions_by_uuid: dict[str, object] = {}
        self.open_sessions: list = []
        self.terminal_sessions: list = []
        #: When set, the matching list read fails: ``[]`` without ``raise_on_error``
        #: (the pre-fix, silent behaviour) and a raised error with it (the fix).
        self.open_read_failure: object = None
        self.terminal_read_failure: object = None
        self.meter = None  # callable(session_id, now) -> dict
        self.failed: list[tuple[int, str]] = []
        self.finalized: list[tuple[int, object, str]] = []
        self.marked_warnings: list[tuple[int, str]] = []
        self.idle_updates: list[tuple[int, object]] = []
        self.warned: set[str] = set()

    def _record(self, name: str, args: tuple, kwargs: dict) -> None:
        self.calls.append((name, args, kwargs))
        exc = self.raises.get(name)
        if exc is not None:
            raise exc

    def count(self, name: str) -> int:
        return sum(1 for call, _, _ in self.calls if call == name)

    # ---- admission RPCs ----
    async def approve_initial_modal_grant(self, *args, **kwargs):
        self._record("approve_initial_modal_grant", args, kwargs)
        return {"ok": True}

    async def reserve_compute_session(self, *args, **kwargs):
        self._record("reserve_compute_session", args, kwargs)
        return dict(self.results.get("reserve_compute_session") or {"ok": False, "error": "unscripted"})

    async def submit_compute_reup(self, *args, **kwargs):
        self._record("submit_compute_reup", args, kwargs)
        return {"ok": True}

    async def resolve_admin_reup(self, *args, **kwargs):
        self._record("resolve_admin_reup", args, kwargs)
        return {"ok": True}

    async def record_treasury_conversion(self, *args, **kwargs):
        self._record("record_treasury_conversion", args, kwargs)
        return {"ok": True}

    # ---- lifecycle RPCs ----
    async def bind_compute_sandbox(self, session_id, modal_sandbox_id):
        self._record("bind_compute_sandbox", (session_id, modal_sandbox_id), {})
        return dict(self.results.get("bind_compute_sandbox") or {"ok": True, "modal_sandbox_id": modal_sandbox_id})

    async def activate_compute_session(self, *args, **kwargs):
        self._record("activate_compute_session", args, kwargs)
        return dict(self.results.get("activate_compute_session") or {"ok": True})

    async def fail_compute_session(self, session_id, reason):
        self._record("fail_compute_session", (session_id, reason), {})
        self.failed.append((int(session_id), str(reason)))
        return {"ok": True, "state": "failed", "final_billed_usd_micros": 0}

    async def meter_compute_session(self, session_id, now=None):
        self._record("meter_compute_session", (session_id, now), {})
        if self.meter is None:
            return {"ok": True}
        return self.meter(session_id, now)

    async def mark_session_warning_sent(self, session_id, kind, sent_at=None):
        self._record("mark_session_warning_sent", (session_id, kind, sent_at), {})
        self.marked_warnings.append((int(session_id), str(kind)))
        self.warned.add(str(kind))
        return {"ok": True}

    async def finalize_compute_session(self, session_id, ended_at=None, termination_reason=None):
        self._record("finalize_compute_session", (session_id, ended_at, termination_reason), {})
        self.finalized.append((int(session_id), ended_at, str(termination_reason)))
        return {"ok": True, "state": "terminated", "final_billed_usd_micros": 123}

    # ---- reads ----
    async def get_compute_account(self, guild_id, discord_user_id):
        self._record("get_compute_account", (guild_id, discord_user_id), {})
        return self.accounts.get((int(guild_id), int(discord_user_id)))

    async def upsert_compute_account_ssh_key(self, guild_id, discord_user_id, ssh_public_key):
        self._record("upsert_compute_account_ssh_key", (guild_id, discord_user_id, ssh_public_key), {})
        return {"guild_id": guild_id, "discord_user_id": discord_user_id, "ssh_public_key": ssh_public_key}

    async def ban_compute_account(self, guild_id, discord_user_id, reason=None):
        self._record("ban_compute_account", (guild_id, discord_user_id, reason), {})
        return {"guild_id": guild_id, "ban_reason": reason}

    async def get_active_modal_grants_for_user(self, guild_id, discord_user_id):
        self._record("get_active_modal_grants_for_user", (guild_id, discord_user_id), {})
        return list(self.grants.get((int(guild_id), int(discord_user_id)), []))

    async def get_modal_grant_by_thread(self, guild_id, thread_id):
        self._record("get_modal_grant_by_thread", (guild_id, thread_id), {})
        return None

    async def get_active_compute_session_for_user(self, guild_id, discord_user_id):
        self._record("get_active_compute_session_for_user", (guild_id, discord_user_id), {})
        return self.sessions_by_user.get((int(guild_id), int(discord_user_id)))

    async def get_compute_session_by_id(self, session_id):
        self._record("get_compute_session_by_id", (session_id,), {})
        return None

    async def get_compute_session_by_uuid(self, session_uuid):
        self._record("get_compute_session_by_uuid", (session_uuid,), {})
        return self.sessions_by_uuid.get(str(session_uuid))

    async def get_compute_session_by_sandbox_id(self, modal_sandbox_id):
        self._record("get_compute_session_by_sandbox_id", (modal_sandbox_id,), {})
        return None

    async def list_open_compute_sessions(self, guild_id=None, *, raise_on_error=False):
        self._record("list_open_compute_sessions", (guild_id,), {"raise_on_error": raise_on_error})
        if self.open_read_failure is not None:
            # Mimic the real store: a Supabase read failure returns ``[]`` unless
            # the caller asked to be told (raise_on_error), which is exactly the
            # distinction the orphan sweep must make.
            if raise_on_error:
                raise self.open_read_failure
            return []
        return list(self.open_sessions)

    async def list_compute_sessions_by_states(self, states, guild_id=None, bound_only=False, *,
                                              raise_on_error=False):
        self._record(
            "list_compute_sessions_by_states",
            (tuple(states), guild_id, bound_only),
            {"raise_on_error": raise_on_error},
        )
        if self.terminal_read_failure is not None:
            if raise_on_error:
                raise self.terminal_read_failure
            return []
        wanted = {str(state) for state in states}
        return [session for session in self.terminal_sessions if str(session.get("state")) in wanted]

    async def sum_compute_debits_usd_micros(self, since, until, guild_id=None):
        self._record("sum_compute_debits_usd_micros", (since, until, guild_id), {})
        return 0

    async def get_compute_pool_state(self, guild_id):
        self._record("get_compute_pool_state", (guild_id,), {})
        return None

    async def get_compute_reup_request(self, request_id):
        self._record("get_compute_reup_request", (request_id,), {})
        return None

    async def get_latest_verified_delivery_update(self, *args, **kwargs):
        self._record("get_latest_verified_delivery_update", args, kwargs)
        return None

    async def update_compute_session_idle_since(self, session_id, idle_since=None):
        self._record("update_compute_session_idle_since", (session_id, idle_since), {})
        self.idle_updates.append((int(session_id), idle_since))
        return True


class FakeProvider:
    """Recording fake of the ``ComputeProvider`` surface."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple, dict]] = []
        self.create_result: object = None  # value or Exception
        self.wait_result: object = None  # SandboxConnection or Exception
        self.exec_result: object = (0, "", "")
        self.status_by_sandbox: dict[str, object] = {}
        self.idle_sample: object = None
        self.listed: list = []
        self.hourly_stats: list = []
        self.terminated: list[str] = []
        self.terminate_error: object = None  # Exception to raise from terminate_sandbox
        self.rotated: list[tuple[str, str]] = []
        self._seq = 0

    def _record(self, name, args, kwargs):
        self.calls.append((name, args, kwargs))

    def count(self, name: str) -> int:
        return sum(1 for call, _, _ in self.calls if call == name)

    def kwargs_for(self, name: str) -> dict:
        for call, _, kwargs in self.calls:
            if call == name:
                return kwargs
        raise AssertionError(f"{name} was never called")

    async def create_sandbox(self, spec, *, sandbox_name, volume_name, public_key, timeout_seconds, tags, is_rescue):
        self._record(
            "create_sandbox",
            (spec,),
            {
                "sandbox_name": sandbox_name,
                "volume_name": volume_name,
                "public_key": public_key,
                "timeout_seconds": timeout_seconds,
                "tags": tags,
                "is_rescue": is_rescue,
            },
        )
        if isinstance(self.create_result, Exception):
            raise self.create_result
        if self.create_result is not None:
            return self.create_result
        self._seq += 1
        return f"sb-auto-{self._seq}"

    async def wait_ready_and_connect(self, sandbox_id, *, ready_timeout=300):
        self._record("wait_ready_and_connect", (sandbox_id,), {"ready_timeout": ready_timeout})
        if isinstance(self.wait_result, Exception):
            raise self.wait_result
        if self.wait_result is not None:
            return self.wait_result
        return SandboxConnection(
            sandbox_id=str(sandbox_id),
            ssh_host="ssh.example",
            ssh_port=22,
            host_public_key=TEST_PUBKEY,
            host_key_fingerprint=TEST_KEY_FP,
        )

    async def get_status(self, sandbox_id):
        self._record("get_status", (sandbox_id,), {})
        value = self.status_by_sandbox.get(str(sandbox_id))
        if isinstance(value, Exception):
            raise value
        if value is not None:
            return value
        return ProviderSandboxStatus(
            state="READY",
            termination_reason=None,
            since=None,
            is_running=True,
            terminated_with_error=None,
        )

    async def exec_command(self, sandbox_id, cmd, *, timeout=15):
        self._record("exec_command", (sandbox_id, cmd), {"timeout": timeout})
        if isinstance(self.exec_result, Exception):
            raise self.exec_result
        return self.exec_result

    async def rotate_authorized_key(self, sandbox_id, new_public_key):
        self._record("rotate_authorized_key", (sandbox_id, new_public_key), {})
        self.rotated.append((str(sandbox_id), str(new_public_key)))

    async def terminate_sandbox(self, sandbox_id, *, wait=True):
        self._record("terminate_sandbox", (sandbox_id,), {"wait": wait})
        if self.terminate_error is not None:
            raise self.terminate_error
        self.terminated.append(str(sandbox_id))

    async def list_artcompute_sandboxes(self):
        self._record("list_artcompute_sandboxes", (), {})
        return list(self.listed)

    async def get_gpu_idle_sample(self, sandbox_id):
        self._record("get_gpu_idle_sample", (sandbox_id,), {})
        if isinstance(self.idle_sample, Exception):
            raise self.idle_sample
        return self.idle_sample

    async def get_hourly_stats(self, since_utc):
        self._record("get_hourly_stats", (since_utc,), {})
        return list(self.hourly_stats)


class RecordingNotifier:
    """Notifier whose delivery outcome is scripted by the caller."""

    def __init__(self, *, delivered: bool = True) -> None:
        self.delivered = delivered
        self.calls: list[tuple] = []

    def count(self, name: str) -> int:
        return sum(1 for call in self.calls if call[0] == name)

    async def session_terminated(self, session, *, reason, category, detail):
        self.calls.append(("session_terminated", reason, category))
        return self.delivered

    async def session_cutoff(self, session, *, reason, remaining_usd_micros, rescue_available, detail):
        self.calls.append(("session_cutoff", reason, rescue_available))
        return self.delivered

    async def budget_warning(self, session, *, kind, remaining_hours, remaining_usd_micros):
        self.calls.append(("budget_warning", kind))
        return self.delivered

    async def idle_reminder(self, session, *, idle_minutes):
        self.calls.append(("idle_reminder", idle_minutes))
        return self.delivered

    async def provisioning_failed(self, session, *, reason, detail):
        self.calls.append(("provisioning_failed", reason))
        return self.delivered

    async def admin_alert(self, *, title, detail, fields):
        self.calls.append(("admin_alert", title))
        return self.delivered


# --------------------------------------------------------------------------- helpers


def make_service(store, provider, *, admissions: bool = True) -> ComputeService:
    return ComputeService(store, provider, admissions_enabled_fn=lambda: admissions)


def reserve_payload(*, session_id=1, uuid="uuid-1", funded=3600, sandbox_name="ac-1", volume="vol-1"):
    return {
        "ok": True,
        "session_id": session_id,
        "session_uuid": uuid,
        "modal_sandbox_name": sandbox_name,
        "modal_volume_name": volume,
        "funded_timeout_seconds": funded,
        "reserved_usd_micros": 1_000_000,
        "grant_balance_usd_micros": 9_000_000,
    }


def running_session(session_id=1, sandbox_id="sb-1", *, deadline=None, **extra):
    session = {
        "id": session_id,
        "session_uuid": f"uuid-{session_id}",
        "guild_id": GUILD,
        "discord_user_id": USER,
        "grant_id": GRANT_ID,
        "gpu_type": "L40S",
        "is_rescue": False,
        "state": "running",
        "modal_sandbox_id": sandbox_id,
        "started_at": "2026-01-01T00:00:00+00:00",
        "hard_deadline_at": deadline,
        "funded_timeout_seconds": 3600,
        "reserved_usd_micros": 1_000_000,
        "billed_usd_micros": 0,
    }
    session.update(extra)
    return session


def live_status(state="READY", *, reason=None, since=None):
    return ProviderSandboxStatus(
        state=state,
        termination_reason=reason,
        since=since,
        is_running=state != "TERMINATED",
        terminated_with_error=None,
    )


# =========================================================================== 1. crash boundaries


async def test_create_sandbox_failure_fails_session_and_binds_nothing():
    """``create_sandbox`` raising must close the reservation and touch no sandbox."""
    store = FakeStore()
    store.accounts[(GUILD, USER)] = {"ssh_public_key": TEST_PUBKEY}
    store.results["reserve_compute_session"] = reserve_payload(session_id=7)
    provider = FakeProvider()
    provider.create_result = RuntimeError("modal unavailable")
    service = make_service(store, provider)

    with pytest.raises(ComputeError) as caught:
        await service.start_machine(GUILD, GRANT_ID, USER, "L40S")

    assert caught.value.code == "create_failed"
    assert store.count("fail_compute_session") == 1
    assert store.failed[0][0] == 7
    assert "create_failed" in store.failed[0][1]
    # Nothing was bound, activated or terminated: the sandbox never existed.
    assert store.count("bind_compute_sandbox") == 0
    assert store.count("activate_compute_session") == 0
    assert provider.count("terminate_sandbox") == 0


async def test_bind_failure_terminates_sandbox_and_fails_session():
    """A rejected ``bind_compute_sandbox`` must not strand a live sandbox."""
    store = FakeStore()
    store.accounts[(GUILD, USER)] = {"ssh_public_key": TEST_PUBKEY}
    store.results["reserve_compute_session"] = reserve_payload(session_id=7)
    store.results["bind_compute_sandbox"] = {"ok": False, "error": "bind_rpc_error"}
    provider = FakeProvider()
    provider.create_result = "sb-x"
    service = make_service(store, provider)

    with pytest.raises(ComputeError) as caught:
        await service.start_machine(GUILD, GRANT_ID, USER, "L40S")

    assert caught.value.code == "bind_failed"
    assert provider.terminated == ["sb-x"]
    assert store.failed[0][0] == 7
    assert "bind_failed" in store.failed[0][1]
    assert store.count("activate_compute_session") == 0


async def test_bind_exception_terminates_sandbox_and_fails_session():
    """A *raising* bind RPC must be as safe as a rejecting one (crash boundary)."""
    store = FakeStore()
    store.accounts[(GUILD, USER)] = {"ssh_public_key": TEST_PUBKEY}
    store.results["reserve_compute_session"] = reserve_payload(session_id=7)
    store.raises["bind_compute_sandbox"] = RuntimeError("connection reset")
    provider = FakeProvider()
    provider.create_result = "sb-x"
    service = make_service(store, provider)

    with pytest.raises(ComputeError) as caught:
        await service.start_machine(GUILD, GRANT_ID, USER, "L40S")

    assert caught.value.code == "bind_failed"
    assert provider.terminated == ["sb-x"]
    assert store.failed[0][0] == 7
    assert store.count("activate_compute_session") == 0


async def test_readiness_failure_after_bind_terminates_sandbox_and_fails_session():
    """A unready sandbox is terminated and its never-started row failed."""
    store = FakeStore()
    store.accounts[(GUILD, USER)] = {"ssh_public_key": TEST_PUBKEY}
    store.results["reserve_compute_session"] = reserve_payload(session_id=8)
    provider = FakeProvider()
    provider.create_result = "sb-y"
    provider.wait_result = RuntimeError("no tunnel on port 22")
    service = make_service(store, provider)

    with pytest.raises(ComputeError) as caught:
        await service.start_machine(GUILD, GRANT_ID, USER, "L40S")

    assert caught.value.code == "readiness_failed"
    assert store.count("bind_compute_sandbox") == 1
    assert provider.terminated == ["sb-y"]
    assert store.failed[0][0] == 8
    assert "readiness_failed" in store.failed[0][1]
    assert store.count("activate_compute_session") == 0


async def test_no_dm_and_no_saved_key_refuses_before_any_modal_call():
    """Undeliverable handoff is refused before reserving: zero Modal spend."""
    store = FakeStore()
    store.accounts[(GUILD, USER)] = None
    provider = FakeProvider()
    service = make_service(store, provider)

    with pytest.raises(ComputeError) as caught:
        await service.start_machine(GUILD, GRANT_ID, USER, "L40S", can_dm=False)

    assert caught.value.code == "dm_required"
    assert store.count("reserve_compute_session") == 0
    assert store.count("fail_compute_session") == 0
    assert provider.calls == []


# =========================================================================== 2. cutoff + flag


async def test_sandbox_timeout_is_funded_lifetime_verbatim():
    """Modal gets exactly the funded lifetime — never ``funded + 300s``."""
    store = FakeStore()
    store.accounts[(GUILD, USER)] = {"ssh_public_key": TEST_PUBKEY}
    store.results["reserve_compute_session"] = reserve_payload(session_id=5, funded=7200)
    provider = FakeProvider()
    provider.create_result = "sb-9"
    service = make_service(store, provider)

    result = await service.start_machine(GUILD, GRANT_ID, USER, "L40S")

    assert result.funded_timeout_seconds == 7200
    timeout = provider.kwargs_for("create_sandbox")["timeout_seconds"]
    assert timeout == 7200
    assert timeout != 7200 + READY_TIMEOUT_SECONDS


async def test_flag_off_blocks_initial_grant_and_paid_start():
    store = FakeStore()
    store.accounts[(GUILD, USER)] = {"ssh_public_key": TEST_PUBKEY}
    provider = FakeProvider()
    service = make_service(store, provider, admissions=False)

    granted = await service.approve_initial_grant(GUILD, 555, "L40S", 10.0, 1_000_000, 1)
    assert granted["ok"] is False
    assert granted["error"] == "admissions_disabled"
    assert store.count("approve_initial_modal_grant") == 0

    with pytest.raises(ComputeError) as caught:
        await service.start_machine(GUILD, GRANT_ID, USER, "L40S")
    assert caught.value.code == "admissions_disabled"
    assert store.count("reserve_compute_session") == 0
    assert provider.calls == []


async def test_flag_off_still_stops_and_kills_a_running_machine():
    store = FakeStore()
    store.sessions_by_user[(GUILD, USER)] = running_session(session_id=3, sandbox_id="sb-stop")
    provider = FakeProvider()
    service = make_service(store, provider, admissions=False)

    stopped = await service.stop_machine(GUILD, USER)
    assert stopped.ok is True
    assert provider.terminated == ["sb-stop"]
    assert store.count("finalize_compute_session") == 1
    assert SHUTDOWN_SYNC_COMMAND in [c[1][1] for c in provider.calls if c[0] == "exec_command"]

    store2 = FakeStore()
    store2.sessions_by_user[(GUILD, USER)] = running_session(session_id=4, sandbox_id="sb-kill")
    provider2 = FakeProvider()
    service2 = make_service(store2, provider2, admissions=False)

    killed = await service2.kill_machine(GUILD, USER)
    assert killed.ok is True
    assert provider2.terminated == ["sb-kill"]
    # A kill is not a graceful stop: no sync is attempted.
    assert SHUTDOWN_SYNC_COMMAND not in [c[1][1] for c in provider2.calls if c[0] == "exec_command"]


async def test_flag_off_still_opens_the_free_rescue_machine():
    store = FakeStore()
    store.accounts[(GUILD, USER)] = {"ssh_public_key": TEST_PUBKEY}
    store.results["reserve_compute_session"] = reserve_payload(
        session_id=11, uuid="uuid-rescue", funded=1800, sandbox_name="ac-r"
    )
    provider = FakeProvider()
    provider.create_result = "sb-rescue"
    service = make_service(store, provider, admissions=False)

    result = await service.open_rescue_machine(GUILD, GRANT_ID, USER)

    assert result.is_rescue is True
    assert result.gpu_key == "RESCUE_CPU"
    assert store.count("reserve_compute_session") == 1
    assert provider.count("create_sandbox") == 1


async def test_flag_off_still_sets_keys_reads_balance_and_status():
    store = FakeStore()
    store.accounts[(GUILD, USER)] = {"ssh_public_key": None, "banned_at": None}
    store.grants[(GUILD, USER)] = [
        {
            "id": GRANT_ID,
            "status": "active",
            "initial_credit_usd_micros": 10_000_000,
            "auto_reup_used_usd_micros": 0,
            "admin_reup_used_usd_micros": 0,
            "compute_spent_usd_micros": 1_000_000,
        }
    ]
    store.sessions_by_user[(GUILD, USER)] = None
    provider = FakeProvider()
    service = make_service(store, provider, admissions=False)

    saved = await service.set_ssh_key(GUILD, USER, TEST_PUBKEY)
    assert saved["ok"] is True
    assert saved["fingerprint"] == TEST_KEY_FP
    assert store.count("upsert_compute_account_ssh_key") == 1

    balance = await service.check_balance(GUILD, USER)
    assert balance["ok"] is True
    assert balance["remaining_usd_micros"] == 9_000_000
    assert balance["admissions_enabled"] is False

    status = await service.machine_status(GUILD, USER)
    assert status == {"ok": True, "active": False}


async def test_check_balance_quotes_hours_on_every_catalog_gpu():
    """``hours_by_gpu`` is derived from the catalog — all metered SKUs, no rescue."""
    store = FakeStore()
    store.accounts[(GUILD, USER)] = {"ssh_public_key": None, "banned_at": None}
    store.grants[(GUILD, USER)] = [
        {
            "id": GRANT_ID,
            "status": "active",
            "initial_credit_usd_micros": 100_000_000,
            "auto_reup_used_usd_micros": 0,
            "admin_reup_used_usd_micros": 0,
            "compute_spent_usd_micros": 0,
        }
    ]
    store.sessions_by_user[(GUILD, USER)] = None
    service = make_service(store, FakeProvider())

    balance = await service.check_balance(GUILD, USER)

    expected = [spec.key for spec in catalog.list_enabled_gpus() if not spec.is_rescue]
    assert len(expected) == 10
    assert list(balance["hours_by_gpu"]) == expected
    assert "RESCUE_CPU" not in balance["hours_by_gpu"]
    for key in expected:
        rate = catalog.get_gpu_spec(key).rate_usd_per_hour
        assert balance["hours_by_gpu"][key] == pytest.approx(100.0 / rate, rel=1e-6)


async def test_flag_off_still_rotates_credentials(monkeypatch):
    store = FakeStore()
    session = running_session(session_id=12, sandbox_id="sb-rot")
    session["session_uuid"] = "uuid-rot"
    session["host_key_fingerprint"] = TEST_KEY_FP
    store.sessions_by_uuid["uuid-rot"] = session
    store.grants[(GUILD, USER)] = [{"id": GRANT_ID, "initial_credit_usd_micros": 5_000_000}]
    provider = FakeProvider()
    provider.exec_result = (0, TEST_PUBKEY, "")
    published = EphemeralKeypair(
        private_key_pem="-----BEGIN OPENSSH PRIVATE KEY-----\nfake\n-----END OPENSSH PRIVATE KEY-----",
        public_key=TEST_PUBKEY,
        fingerprint=TEST_KEY_FP,
    )
    monkeypatch.setattr(compute_service, "generate_ephemeral_keypair", lambda comment: published)
    service = make_service(store, provider, admissions=False)

    result = await service.rotate_credentials(GUILD, "uuid-rot", USER)

    assert result.gpu_key == "L40S"
    assert result.uses_stored_key is False
    assert result.ephemeral_private_key == published.private_key_pem
    assert provider.rotated == [("sb-rot", TEST_PUBKEY)]


async def test_flag_off_reconciler_ticks_all_still_run():
    store = FakeStore()
    provider = FakeProvider()
    provider.idle_sample = GpuIdleSample(gpu_util_pct=0, vram_used_mib=0, compute_pids=0)
    store.open_sessions = [
        running_session(session_id=21, sandbox_id="sb-live", deadline=utcnow() + timedelta(hours=2))
    ]
    reconciler = ComputeReconciler(store, provider)

    settlement = await reconciler.run_settlement_tick()
    assert settlement["ok"] is True
    assert settlement["checked"] == 1
    assert store.count("meter_compute_session") == 1

    sweep = await reconciler.run_orphan_sweep()
    assert sweep["ok"] is True

    idle = await reconciler.run_idle_reminder_tick()
    assert idle["ok"] is True

    lagged = await reconciler.run_lagged_billing_reconcile()
    assert lagged["ok"] is True


# =========================================================================== 3. reaper + metering


async def test_expired_provisioning_lease_db_only_fails_without_terminate():
    store = FakeStore()
    provider = FakeProvider()
    notifier = RecordingNotifier()
    session = {
        "id": 42,
        "guild_id": GUILD,
        "state": "provisioning",
        "modal_sandbox_id": None,
        "provisioning_lease_until": "2000-01-01T00:00:00+00:00",
    }
    reconciler = ComputeReconciler(store, provider)

    outcome = await reconciler._reconcile_session(session, notifier)

    assert outcome == "reclaimed"
    assert store.failed == [(42, "provisioning_lease_expired")]
    assert provider.count("terminate_sandbox") == 0
    assert notifier.count("provisioning_failed") == 1


async def test_expired_provisioning_lease_with_live_sandbox_terminates_then_fails():
    store = FakeStore()
    provider = FakeProvider()
    provider.status_by_sandbox["sb-stuck"] = live_status("CREATED")
    notifier = RecordingNotifier()
    session = {
        "id": 42,
        "guild_id": GUILD,
        "state": "provisioning",
        "modal_sandbox_id": "sb-stuck",
        "provisioning_lease_until": "2000-01-01T00:00:00+00:00",
    }
    reconciler = ComputeReconciler(store, provider)

    outcome = await reconciler._reconcile_session(session, notifier)

    assert outcome == "reclaimed"
    assert provider.count("get_status") == 1
    assert provider.terminated == ["sb-stuck"]
    assert store.failed == [(42, "provisioning_lease_expired")]


async def test_expired_provisioning_lease_already_terminated_does_not_reterminate():
    store = FakeStore()
    provider = FakeProvider()
    provider.status_by_sandbox["sb-stuck"] = live_status("TERMINATED")
    session = {
        "id": 42,
        "guild_id": GUILD,
        "state": "provisioning",
        "modal_sandbox_id": "sb-stuck",
        "provisioning_lease_until": "2000-01-01T00:00:00+00:00",
    }
    reconciler = ComputeReconciler(store, provider)

    outcome = await reconciler._reconcile_session(session, RecordingNotifier())

    assert outcome == "reclaimed"
    assert provider.count("terminate_sandbox") == 0
    assert store.failed == [(42, "provisioning_lease_expired")]


async def test_expired_provisioning_lease_with_unreadable_status_still_terminates():
    """An unreadable sandbox must be treated as still-up, never as gone."""
    store = FakeStore()
    provider = FakeProvider()
    provider.status_by_sandbox["sb-stuck"] = RuntimeError("probe blew up")
    session = {
        "id": 42,
        "guild_id": GUILD,
        "state": "provisioning",
        "modal_sandbox_id": "sb-stuck",
        "provisioning_lease_until": "2000-01-01T00:00:00+00:00",
    }
    reconciler = ComputeReconciler(store, provider)

    outcome = await reconciler._reconcile_session(session, RecordingNotifier())

    assert outcome == "reclaimed"
    assert provider.terminated == ["sb-stuck"]
    assert store.failed == [(42, "provisioning_lease_expired")]


async def test_valid_provisioning_lease_is_left_untouched():
    store = FakeStore()
    provider = FakeProvider()
    session = {
        "id": 42,
        "guild_id": GUILD,
        "state": "provisioning",
        "modal_sandbox_id": "sb-live",
        "provisioning_lease_until": utcnow() + timedelta(minutes=5),
    }
    reconciler = ComputeReconciler(store, provider)

    outcome = await reconciler._reconcile_session(session, RecordingNotifier())

    assert outcome == "provisioning"
    assert store.count("fail_compute_session") == 0
    assert provider.count("terminate_sandbox") == 0


async def test_orphan_sweep_terminates_by_identity_only():
    store = FakeStore()
    provider = FakeProvider()
    store.open_sessions = [
        running_session(session_id=1, sandbox_id="sb-open"),
        {
            "id": 2,
            "guild_id": GUILD,
            "state": "provisioning",
            "session_uuid": "u-prebind",
            "modal_sandbox_id": None,
        },
    ]
    store.terminal_sessions = [
        {
            "id": 3,
            "guild_id": GUILD,
            "state": "terminated",
            "session_uuid": "u-term",
            "modal_sandbox_id": "sb-term",
        }
    ]
    provider.listed = [
        ListedSandbox("sb-open", {"session_uuid": "u-open"}),
        ListedSandbox("sb-prebind", {"session_uuid": "u-prebind"}),
        ListedSandbox("sb-orphan", {"session_uuid": "u-ghost"}),
        ListedSandbox("sb-term", {"session_uuid": "u-term"}),
    ]
    reconciler = ComputeReconciler(store, provider)

    sweep = await reconciler.run_orphan_sweep()

    assert sweep["ok"] is True
    assert sweep["kept"] == 2
    reasons = {entry["sandbox_id"]: entry["reason"] for entry in sweep["terminated"]}
    assert reasons == {"sb-orphan": "unreferenced", "sb-term": "terminal_session_row"}
    assert provider.terminated == ["sb-orphan", "sb-term"]
    # The healthy, tracked running session's sandbox is never touched.
    assert "sb-open" not in provider.terminated
    assert "sb-prebind" not in provider.terminated


async def test_orphan_sweep_matches_sandbox_id_even_with_a_foreign_uuid_tag():
    store = FakeStore()
    provider = FakeProvider()
    store.open_sessions = [running_session(session_id=4, sandbox_id="sb-d")]
    provider.listed = [ListedSandbox("sb-d", {"session_uuid": "u-foreign"})]
    reconciler = ComputeReconciler(store, provider)

    sweep = await reconciler.run_orphan_sweep()

    assert sweep["kept"] == 1
    assert sweep["terminated"] == []
    assert provider.count("terminate_sandbox") == 0


async def test_preemption_finalizes_at_provider_since_and_never_restarts():
    store = FakeStore()
    provider = FakeProvider()
    since = datetime(2026, 2, 3, 4, 5, 6, tzinfo=timezone.utc)
    provider.status_by_sandbox["sb-p"] = live_status("TERMINATED", reason="PREEMPTED", since=since)
    notifier = RecordingNotifier()
    session = running_session(session_id=9, sandbox_id="sb-p")
    reconciler = ComputeReconciler(store, provider)

    outcome = await reconciler._reconcile_session(session, notifier)

    assert outcome == "terminated:preempted"
    assert store.finalized == [(9, since, "PREEMPTED")]
    assert ("session_terminated", "PREEMPTED", TERMINATION_PREEMPTED) in notifier.calls
    # No silent replacement GPU is ever launched to "recover" the machine.
    assert provider.count("create_sandbox") == 0
    assert provider.count("terminate_sandbox") == 0


async def test_budget_warning_retries_until_delivered_then_is_not_duplicated():
    store = FakeStore()
    provider = FakeProvider()
    session = running_session(session_id=5, sandbox_id="sb-w", deadline=utcnow() + timedelta(hours=5))
    store.open_sessions = [session]

    def meter(session_id, now):
        return {
            "ok": True,
            "should_cutoff": False,
            "should_warn_3h": False,
            "should_warn_1h": "1h" not in store.warned,
            "should_warn_23h": False,
            "remaining_usd_micros": 100_000,
            "remaining_hours": 1.0,
        }

    store.meter = meter
    reconciler = ComputeReconciler(store, provider)

    undelivered = RecordingNotifier(delivered=False)
    await reconciler.run_settlement_tick(undelivered)
    assert undelivered.count("budget_warning") == 1
    assert store.marked_warnings == []  # delivery failed -> retry next tick

    delivered = RecordingNotifier(delivered=True)
    await reconciler.run_settlement_tick(delivered)
    assert delivered.count("budget_warning") == 1
    assert store.marked_warnings == [(5, "1h")]

    after = RecordingNotifier(delivered=True)
    await reconciler.run_settlement_tick(after)
    assert after.count("budget_warning") == 0  # already sent -> never duplicated
    assert store.marked_warnings == [(5, "1h")]


async def test_deadline_cutoff_syncs_terminates_finalizes_and_offers_rescue():
    store = FakeStore()
    provider = FakeProvider()
    session = running_session(
        session_id=6,
        sandbox_id="sb-cut",
        deadline=utcnow() + timedelta(seconds=CUTOFF_GRACE_SECONDS),
    )
    store.meter = lambda session_id, now: {"ok": True, "should_cutoff": False, "remaining_usd_micros": 0}
    notifier = RecordingNotifier(delivered=True)
    reconciler = ComputeReconciler(store, provider)

    outcome = await reconciler._reconcile_session(session, notifier)

    assert outcome == "cutoff:deadline_reached"
    assert SHUTDOWN_SYNC_COMMAND in [c[1][1] for c in provider.calls if c[0] == "exec_command"]
    assert provider.terminated == ["sb-cut"]
    assert store.count("finalize_compute_session") == 1
    assert notifier.calls == [("session_cutoff", "deadline_reached", True)]
    assert provider.count("create_sandbox") == 0


async def test_budget_exhausted_cutoff_uses_budget_reason():
    store = FakeStore()
    provider = FakeProvider()
    session = running_session(session_id=7, sandbox_id="sb-broke", deadline=utcnow() + timedelta(hours=4))
    store.meter = lambda session_id, now: {"ok": True, "should_cutoff": True, "remaining_usd_micros": 0}
    notifier = RecordingNotifier(delivered=True)
    reconciler = ComputeReconciler(store, provider)

    outcome = await reconciler._reconcile_session(session, notifier)

    assert outcome == "cutoff:budget_exhausted"
    assert provider.terminated == ["sb-broke"]
    assert store.finalized and store.finalized[0][2] == "budget_exhausted"
    assert notifier.calls == [("session_cutoff", "budget_exhausted", True)]


async def test_failed_idle_probe_is_never_read_as_idle():
    store = FakeStore()
    provider = FakeProvider()
    provider.idle_sample = RuntimeError("nvidia-smi: command not found")
    store.open_sessions = [running_session(session_id=8, sandbox_id="sb-idle")]
    reconciler = ComputeReconciler(store, provider)

    result = await reconciler.run_idle_reminder_tick(RecordingNotifier())

    assert result["outcomes"] == {"sample_failed": 1}
    assert store.idle_updates == []
    assert provider.count("terminate_sandbox") == 0
    assert store.count("mark_session_warning_sent") == 0


async def test_genuine_idle_reminds_only_and_never_terminates():
    store = FakeStore()
    provider = FakeProvider()
    provider.idle_sample = GpuIdleSample(gpu_util_pct=0, vram_used_mib=0, compute_pids=0)
    store.open_sessions = [
        running_session(
            session_id=8,
            sandbox_id="sb-idle",
            idle_since_at=utcnow() - timedelta(minutes=46),
            warned_idle_at=None,
        )
    ]
    notifier = RecordingNotifier(delivered=True)
    reconciler = ComputeReconciler(store, provider)

    result = await reconciler.run_idle_reminder_tick(notifier)

    assert result["outcomes"] == {"idle_notified": 1}
    assert notifier.count("idle_reminder") == 1
    assert store.marked_warnings == [(8, "idle")]
    assert provider.count("terminate_sandbox") == 0


async def test_idle_below_threshold_only_starts_the_idle_clock():
    store = FakeStore()
    provider = FakeProvider()
    provider.idle_sample = GpuIdleSample(gpu_util_pct=0, vram_used_mib=0, compute_pids=0)
    store.open_sessions = [
        running_session(
            session_id=8,
            sandbox_id="sb-idle",
            idle_since_at=utcnow() - timedelta(minutes=5),
            warned_idle_at=None,
        )
    ]
    notifier = RecordingNotifier(delivered=True)
    reconciler = ComputeReconciler(store, provider)

    result = await reconciler.run_idle_reminder_tick(notifier)

    assert result["outcomes"] == {"idle": 1}
    assert notifier.count("idle_reminder") == 0
    assert provider.count("terminate_sandbox") == 0


# =========================================================================== 4. billing breaker


@pytest.fixture(autouse=True)
def _reset_billing_pause():
    billing_breaker.reset_billing_pause("w4c")
    yield
    billing_breaker.reset_billing_pause("w4c")


class _StatusError(Exception):
    def __init__(self, message: str, status_code: int) -> None:
        super().__init__(message)
        self.status_code = status_code


def test_billing_breaker_detects_http_402_by_status_attribute():
    assert billing_breaker.is_billing_error(_StatusError("nope", 402)) is True


def test_billing_breaker_detects_modal_quota_and_balance_text():
    assert billing_breaker.is_billing_error(
        RuntimeError("You exceeded your current quota, please check your plan")
    )
    assert billing_breaker.is_billing_error(RuntimeError("Insufficient balance to run this request"))
    assert billing_breaker.is_billing_error(RuntimeError("Modal billing hard limit reached"))


def test_billing_breaker_detects_402_through_a_chained_cause():
    original = _StatusError("payment required", 402)
    wrapped = RuntimeError("review failed")
    wrapped.__cause__ = original
    assert billing_breaker.is_billing_error(wrapped) is True


def test_billing_breaker_detects_a_standalone_402_token_in_text():
    assert billing_breaker.is_billing_error(RuntimeError("upstream returned 402")) is True


def test_billing_breaker_ignores_an_embedded_402_inside_a_longer_number():
    assert billing_breaker.is_billing_error(RuntimeError("request id 1402123 failed")) is False


def test_billing_breaker_ignores_unrelated_errors():
    assert billing_breaker.is_billing_error(ValueError("invalid gpu key")) is False
    assert billing_breaker.is_billing_error(TimeoutError("timed out")) is False
    # "insufficient" alone is not a billing failure (deliberately specific).
    assert billing_breaker.is_billing_error(ValueError("insufficient arguments")) is False


def test_billing_alert_points_at_modal_billing_never_openrouter():
    message = billing_breaker.admin_billing_alert_message("Payment Required")
    assert billing_breaker.BILLING_TOPUP_URL in message
    assert billing_breaker.BILLING_TOPUP_URL == os.getenv(
        "MODAL_BILLING_URL", "https://modal.com/settings/billing"
    )
    assert "modal.com" in billing_breaker.BILLING_TOPUP_URL
    assert "openrouter.ai" not in message.lower()


def test_billing_alert_redacts_private_key_material():
    pem = (
        "-----BEGIN OPENSSH PRIVATE KEY-----\n"
        "b3BlbnNzaC1rZXktdjEAAAAABG5vbmUAAAAEbm9uZQAAAAAAAAAB\n"
        "-----END OPENSSH PRIVATE KEY-----"
    )
    message = billing_breaker.admin_billing_alert_message(f"provider echoed key: {pem}")

    assert "[redacted private key]" in message
    assert "BEGIN OPENSSH PRIVATE KEY" not in message
    assert "END OPENSSH PRIVATE KEY" not in message


def test_billing_pause_round_trip_and_non_positive_fallback():
    assert billing_breaker.billing_paused("w4c") is False

    billing_breaker.note_billing_paused(120, scope="w4c")
    assert billing_breaker.billing_paused("w4c") is True

    billing_breaker.reset_billing_pause("w4c")
    assert billing_breaker.billing_paused("w4c") is False

    # A non-positive cooldown must not silently disable the breaker.
    deadline = billing_breaker.note_billing_paused(0, scope="w4c")
    assert billing_breaker.billing_paused("w4c") is True
    assert deadline > datetime.now(timezone.utc)


@pytest.mark.anyio
async def test_modal_provider_list_sandboxes_uses_get_tags_aio():
    """Regression for Gate #2: modal.Sandbox.get_tags is synchronicity-wrapped (.aio)."""
    from src.features.compute.modal_provider import ModalComputeProvider

    class _SyncWrappedGetTags:
        def __call__(self):
            # Sync call returns a plain dict (not awaitable), matching Modal's wrapper.
            return {"artcompute": "true", "session_uuid": "sync-wrong-path"}

        async def aio(self):
            return {"artcompute": "true", "session_uuid": "uuid-via-aio"}

    class _FakeListedSb:
        object_id = "sb-listed-1"
        get_tags = _SyncWrappedGetTags()

    class _FakeSandboxCls:
        class list:
            @staticmethod
            async def aio(*, app_id, tags):
                assert app_id == "ap-123"
                assert tags == {"artcompute": "true"}
                yield _FakeListedSb()

    class _FakeApp:
        app_id = "ap-123"

    class _FakeModal:
        Sandbox = _FakeSandboxCls

    provider = ModalComputeProvider()
    provider._import_modal = lambda: _FakeModal  # type: ignore[method-assign]

    async def _fake_get_app():
        return _FakeApp()

    provider._get_app = _fake_get_app  # type: ignore[method-assign]

    listed = await provider.list_artcompute_sandboxes()
    assert len(listed) == 1
    assert listed[0].sandbox_id == "sb-listed-1"
    assert listed[0].tags == {"artcompute": "true", "session_uuid": "uuid-via-aio"}


# ===========================================================================
# 6. Modal environment isolation — ArtCompute never lands in 'main'
# ===========================================================================


class _ModalRecorder:
    """Records every Modal entry point the provider reaches, and its kwargs."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple, dict]] = []

    def record(self, name: str, args: tuple, kwargs: dict) -> None:
        self.calls.append((name, args, kwargs))

    def kwargs_for(self, name: str) -> list[dict]:
        return [kwargs for call, _args, kwargs in self.calls if call == name]


class _FakeApp:
    app_id = "ap-artcompute"


class _FakeVolume:
    pass


class _FakeImage:
    def __init__(self, name: str) -> None:
        self.name = name


class _FakeCreatedSandbox:
    object_id = "sb-created"


def _recording_modal(recorder: _ModalRecorder):
    """A ``modal`` module stand-in typed to the 1.7.1 surface the provider uses.

    Every fake signature mirrors the real one exactly, so an unexpected kwarg
    (e.g. ``environment_name`` on ``Sandbox.create``) fails loudly instead of
    being silently swallowed.
    """

    class _App:
        class lookup:
            @staticmethod
            async def aio(name, *, create_if_missing=False, environment_name=None):
                recorder.record(
                    "App.lookup.aio",
                    (name,),
                    {"create_if_missing": create_if_missing, "environment_name": environment_name},
                )
                return _FakeApp()

    class _Volume:
        @staticmethod
        def from_name(name, *, create_if_missing=False, environment_name=None):
            recorder.record(
                "Volume.from_name",
                (name,),
                {"create_if_missing": create_if_missing, "environment_name": environment_name},
            )
            return _FakeVolume()

    class _Image:
        @staticmethod
        def from_name(name, *, environment_name=None):
            recorder.record("Image.from_name", (name,), {"environment_name": environment_name})
            return _FakeImage(name)

    class _Probe:
        @staticmethod
        def with_tcp(port, *, interval_ms=None):
            return SimpleNamespace(port=port, interval_ms=interval_ms)

    class _SandboxCreate:
        @staticmethod
        async def aio(*args, **kwargs):
            recorder.record("Sandbox.create.aio", args, kwargs)
            return _FakeCreatedSandbox()

    class _SandboxFromId:
        @staticmethod
        async def aio(sandbox_id):
            recorder.record("Sandbox.from_id.aio", (sandbox_id,), {})
            return _FakeCreatedSandbox()

    class _SandboxList:
        @staticmethod
        async def aio(*, app_id=None, tags=None):
            recorder.record("Sandbox.list.aio", (), {"app_id": app_id, "tags": tags})
            for _sandbox in ():  # empty listing; the call itself is what we assert
                yield _sandbox

    class _Sandbox:
        create = _SandboxCreate
        from_id = _SandboxFromId
        list = _SandboxList

    return SimpleNamespace(
        App=_App, Volume=_Volume, Image=_Image, Probe=_Probe, Sandbox=_Sandbox
    )


def test_modal_provider_defaults_to_the_artcompute_environment(monkeypatch):
    from src.features.compute.modal_provider import ModalComputeProvider

    monkeypatch.delenv("MODAL_ENVIRONMENT", raising=False)
    monkeypatch.delenv("ARTCOMPUTE_ALLOW_MAIN_ENV", raising=False)
    assert ModalComputeProvider()._environment_name == "artcompute"
    # A blank name means "unset", never an environment literally called "".
    for blank in ("", "   "):
        assert ModalComputeProvider(environment_name=blank)._environment_name == "artcompute"

    monkeypatch.setenv("MODAL_ENVIRONMENT", "artcompute-staging")
    assert ModalComputeProvider()._environment_name == "artcompute-staging"
    assert ModalComputeProvider(environment_name="")._environment_name == "artcompute-staging"
    # An explicit name beats the environment variable.
    assert ModalComputeProvider(environment_name="artcompute")._environment_name == "artcompute"


def test_modal_provider_refuses_the_main_environment(monkeypatch):
    """`main` is the org's LLM-proxy environment — never launch there."""
    from src.features.compute.modal_provider import ModalComputeProvider

    monkeypatch.delenv("ARTCOMPUTE_ALLOW_MAIN_ENV", raising=False)
    for requested in ("main", "MAIN", "Main", "  main  "):
        with pytest.raises(ValueError, match="ARTCOMPUTE_ALLOW_MAIN_ENV"):
            ModalComputeProvider(environment_name=requested)

    # ...including when it arrives through MODAL_ENVIRONMENT, as it would in prod.
    monkeypatch.setenv("MODAL_ENVIRONMENT", "main")
    with pytest.raises(ValueError, match="main"):
        ModalComputeProvider()


def test_main_environment_needs_an_exact_opt_in(monkeypatch):
    """Only the literal string 'true' opts into the LLM-proxy environment."""

    from src.features.compute.modal_provider import ModalComputeProvider

    monkeypatch.setenv("MODAL_ENVIRONMENT", "main")
    monkeypatch.setenv("ARTCOMPUTE_ALLOW_MAIN_ENV", "true")
    assert ModalComputeProvider()._environment_name == "main"

    for near_miss in ("1", "yes", "on", "tru", ""):
        monkeypatch.setenv("ARTCOMPUTE_ALLOW_MAIN_ENV", near_miss)
        with pytest.raises(ValueError):
            ModalComputeProvider()


@pytest.mark.anyio
async def test_modal_provider_pins_lookups_to_the_environment_but_not_sandboxes(monkeypatch):
    """App/Volume/Image resolve in the environment; sandboxes inherit `app`."""
    from src.features.compute import catalog
    from src.features.compute.modal_provider import ModalComputeProvider

    monkeypatch.delenv("MODAL_ENVIRONMENT", raising=False)
    monkeypatch.delenv("ARTCOMPUTE_ALLOW_MAIN_ENV", raising=False)
    recorder = _ModalRecorder()
    provider = ModalComputeProvider()
    provider._import_modal = lambda: _recording_modal(recorder)  # type: ignore[method-assign]

    created = await provider.create_sandbox(
        catalog.get_gpu_spec("L40S"),
        sandbox_name="ac-deadbeef",
        volume_name="vol-deadbeef",
        public_key=TEST_PUBKEY,
        timeout_seconds=3600,
        tags={"session_uuid": "uuid-env"},
        is_rescue=False,
    )
    await provider._get_sandbox("sb-from-id")  # Sandbox.from_id
    await provider.list_artcompute_sandboxes()  # Sandbox.list

    assert created == "sb-created"
    for name in ("App.lookup.aio", "Volume.from_name", "Image.from_name"):
        assert recorder.kwargs_for(name), f"{name} was never called"
        assert [kwargs["environment_name"] for kwargs in recorder.kwargs_for(name)] == ["artcompute"]

    # Modal 1.7.1 marks Sandbox.create's own environment_name argument
    # deprecated: sandboxes are created inside `app`'s environment, so passing
    # it here would be a second, divergent source of truth.
    for name in ("Sandbox.create.aio", "Sandbox.from_id.aio", "Sandbox.list.aio"):
        assert recorder.kwargs_for(name), f"{name} was never called"
        for kwargs in recorder.kwargs_for(name):
            assert "environment_name" not in kwargs

    # The sandbox itself was created against the app lookup above.
    create_kwargs = recorder.kwargs_for("Sandbox.create.aio")[0]
    assert create_kwargs["image"].name == "artcompute-gpu-cu128"
    assert create_kwargs["tags"]["artcompute"] == "true"


async def test_provider_forwards_every_catalog_sku_to_modal(monkeypatch):
    """Each SKU reaches Modal with the exact name/CPU/RAM the catalog declares."""
    from src.features.compute.modal_provider import ModalComputeProvider

    monkeypatch.delenv("MODAL_ENVIRONMENT", raising=False)
    monkeypatch.delenv("ARTCOMPUTE_ALLOW_MAIN_ENV", raising=False)

    checked: list[str] = []
    for spec in catalog.list_enabled_gpus():
        if spec.is_rescue:
            continue
        recorder = _ModalRecorder()
        provider = ModalComputeProvider()
        provider._import_modal = lambda: _recording_modal(recorder)  # type: ignore[method-assign]
        await provider.create_sandbox(
            spec,
            sandbox_name="ac-sku",
            volume_name="vol-sku",
            public_key=TEST_PUBKEY,
            timeout_seconds=600,
            tags={},
            is_rescue=False,
        )
        kwargs = recorder.kwargs_for("Sandbox.create.aio")[0]
        assert kwargs["gpu"] == spec.modal_gpu
        assert kwargs["cpu"] == spec.cpu_bounds
        assert kwargs["memory"] == spec.memory_bounds
        checked.append(spec.key)

    assert checked == [s.key for s in catalog.list_enabled_gpus() if not s.is_rescue]


def test_build_compute_images_refuses_main_and_defaults_to_artcompute(capsys):
    """The image publisher is a second entry point into the same environment."""
    from conftest import load_module_from_repo

    builder = load_module_from_repo("scripts/build_compute_images.py", "tests_build_compute_images")
    assert builder.DEFAULT_ENVIRONMENT_NAME == "artcompute"

    def run_cli(*argv):
        original = sys.argv
        sys.argv = ["build_compute_images.py", *argv]
        try:
            return asyncio.run(builder.main())
        finally:
            sys.argv = original

    assert run_cli("--dry-run", "--cpu") == 0
    assert "environment: artcompute" in capsys.readouterr().out

    # Publishing into the LLM-proxy environment is refused with a non-zero exit.
    assert run_cli("--dry-run", "--cpu", "--environment-name", "main") == 2
    assert "main" in capsys.readouterr().err

    assert run_cli("--dry-run", "--cpu", "--environment-name", "artcompute-staging") == 0
    assert "environment: artcompute-staging" in capsys.readouterr().out


# ===========================================================================
# 7. read/termination failure injection (holistic review findings #1, #2)
# ===========================================================================


class _SandboxTimeoutError(Exception):
    """Stand-in for a Modal terminate that fails because the box already expired."""


# ---- Finding #1: a database read failure must never terminate a live fleet --


async def test_orphan_sweep_aborts_when_open_session_read_fails():
    store = FakeStore()
    provider = FakeProvider()
    provider.listed = [
        ListedSandbox("sb-live-1", {"session_uuid": "u1"}),
        ListedSandbox("sb-live-2", {"session_uuid": "u2"}),
    ]
    store.open_read_failure = RuntimeError("supabase unreachable")
    reconciler = ComputeReconciler(store, provider)

    sweep = await reconciler.run_orphan_sweep()

    assert sweep["ok"] is False
    assert sweep["error"] == "sessions_read_failed"
    # The two live sandboxes Modal reported are NEVER touched on a failed read.
    assert provider.count("terminate_sandbox") == 0
    assert provider.terminated == []


async def test_orphan_sweep_aborts_when_terminal_session_read_fails():
    store = FakeStore()
    provider = FakeProvider()
    provider.listed = [
        ListedSandbox("sb-live-1", {"session_uuid": "u1"}),
        ListedSandbox("sb-live-2", {"session_uuid": "u2"}),
    ]
    store.terminal_read_failure = RuntimeError("query timed out")
    reconciler = ComputeReconciler(store, provider)

    sweep = await reconciler.run_orphan_sweep()

    assert sweep["ok"] is False
    assert sweep["error"] == "sessions_read_failed"
    assert provider.count("terminate_sandbox") == 0


async def test_orphan_sweep_aborts_when_session_read_returns_none():
    """A store that yields ``None`` is a read failure, not an empty fleet."""

    class _NoneStore(FakeStore):
        async def list_open_compute_sessions(self, guild_id=None, *, raise_on_error=False):
            return None

    store = _NoneStore()
    provider = FakeProvider()
    provider.listed = [ListedSandbox("sb-live", {"session_uuid": "u1"})]
    reconciler = ComputeReconciler(store, provider)

    sweep = await reconciler.run_orphan_sweep()

    assert sweep["ok"] is False
    assert sweep["error"] == "sessions_read_failed"
    assert provider.count("terminate_sandbox") == 0


class _FailingQuery:
    """A Supabase query builder whose ``execute`` always raises."""

    def in_(self, *args, **kwargs):
        return self

    def eq(self, *args, **kwargs):
        return self

    def not_(self):
        return self

    def is_(self, *args, **kwargs):
        return self

    def order(self, *args, **kwargs):
        return self

    def limit(self, *args, **kwargs):
        return self

    def execute(self):
        raise RuntimeError("supabase read failed")


class _FailingClient:
    def table(self, name):
        return self

    def select(self, columns="*"):
        return _FailingQuery()


def test_db_handler_open_sessions_read_failure_never_masquerades_as_empty():
    """A failed read returns ``[]`` by default but *raises* when asked to."""
    from src.common.db_handler import DatabaseHandler

    handler = object.__new__(DatabaseHandler)
    handler.storage_handler = SimpleNamespace(supabase_client=_FailingClient())

    assert handler.list_open_compute_sessions() == []
    with pytest.raises(RuntimeError):
        handler.list_open_compute_sessions(raise_on_error=True)


def test_db_handler_sessions_by_states_read_failure_never_masquerades_as_empty():
    from src.common.db_handler import DatabaseHandler

    handler = object.__new__(DatabaseHandler)
    handler.storage_handler = SimpleNamespace(supabase_client=_FailingClient())

    assert handler.list_compute_sessions_by_states(["terminated"]) == []
    with pytest.raises(RuntimeError):
        handler.list_compute_sessions_by_states(["terminated"], raise_on_error=True)


async def test_compute_store_threads_raise_on_error_to_the_reader():
    from src.features.compute.compute_store import ComputeStore

    class _Db:
        def __init__(self):
            self.calls = []

        def list_open_compute_sessions(self, guild_id=None, raise_on_error=False):
            self.calls.append(("open", guild_id, raise_on_error))
            if raise_on_error:
                raise RuntimeError("supabase down")
            return []

        def list_compute_sessions_by_states(self, states, guild_id=None, bound_only=False,
                                           raise_on_error=False):
            self.calls.append(("states", tuple(states), raise_on_error))
            if raise_on_error:
                raise RuntimeError("supabase down")
            return []

    db = _Db()
    store = ComputeStore(db)

    assert await store.list_open_compute_sessions() == []
    with pytest.raises(RuntimeError):
        await store.list_open_compute_sessions(raise_on_error=True)
    with pytest.raises(RuntimeError):
        await store.list_compute_sessions_by_states(["terminated"], raise_on_error=True)

    assert db.calls == [
        ("open", None, False),
        ("open", None, True),
        ("states", ("terminated",), True),
    ]


# ---- Finding #2: never settle a session whose sandbox is not confirmed dead --


async def test_stop_machine_defers_when_termination_unconfirmed():
    store = FakeStore()
    store.sessions_by_user[(GUILD, USER)] = running_session(session_id=3, sandbox_id="sb-stuck")
    provider = FakeProvider()
    provider.terminate_error = RuntimeError("modal terminate blew up")
    provider.status_by_sandbox["sb-stuck"] = live_status("READY")
    service = make_service(store, provider)

    result = await service.stop_machine(GUILD, USER)

    assert result.ok is False
    assert result.reason == "termination_failed_will_retry"
    assert result.detail["error"] == "termination_failed_will_retry"
    # The reservation is retained: the row is neither finalized nor failed.
    assert store.count("finalize_compute_session") == 0
    assert store.count("fail_compute_session") == 0


async def test_kill_machine_defers_when_termination_unconfirmed():
    store = FakeStore()
    store.sessions_by_user[(GUILD, USER)] = running_session(session_id=4, sandbox_id="sb-stuck")
    provider = FakeProvider()
    provider.terminate_error = RuntimeError("nope")
    provider.status_by_sandbox["sb-stuck"] = live_status("READY")
    service = make_service(store, provider)

    result = await service.kill_machine(GUILD, USER)

    assert result.ok is False
    assert result.reason == "termination_failed_will_retry"
    assert store.count("finalize_compute_session") == 0


async def test_stop_machine_finalizes_when_terminate_error_but_confirmed_terminated():
    """Positive control: a terminate error plus a TERMINATED probe still settles."""
    store = FakeStore()
    store.sessions_by_user[(GUILD, USER)] = running_session(session_id=5, sandbox_id="sb-gone")
    since = datetime(2026, 4, 4, 4, 4, 4, tzinfo=timezone.utc)
    provider = FakeProvider()
    provider.terminate_error = _SandboxTimeoutError("sandbox already expired")
    provider.status_by_sandbox["sb-gone"] = live_status("TERMINATED", reason="TIMEOUT", since=since)
    service = make_service(store, provider)

    result = await service.stop_machine(GUILD, USER)

    assert result.ok is True
    assert store.count("finalize_compute_session") == 1
    # The provider's own ``since`` is the true end time, not our wall clock.
    assert store.finalized[0][1] == since


async def test_kill_all_sandboxes_keeps_session_open_when_termination_unconfirmed():
    store = FakeStore()
    provider = FakeProvider()
    provider.listed = [ListedSandbox("sb-x", {})]
    provider.terminate_error = RuntimeError("terminate failed")
    provider.status_by_sandbox["sb-x"] = live_status("READY")
    store.open_sessions = [running_session(session_id=1, sandbox_id="sb-x")]
    service = make_service(store, provider)

    result = await service.kill_all_sandboxes()

    assert result["ok"] is False
    assert result["terminated"] == []
    assert "sb-x" in result["failed"]
    assert result["sessions_closed"] == 0
    assert result["sessions_kept_open"] == [1]
    assert store.count("finalize_compute_session") == 0
    assert store.count("fail_compute_session") == 0


async def test_provision_cleanup_defers_when_termination_unconfirmed():
    """A failed bind whose sandbox won't die must not release the reservation."""
    store = FakeStore()
    store.accounts[(GUILD, USER)] = {"ssh_public_key": TEST_PUBKEY}
    store.results["reserve_compute_session"] = reserve_payload(session_id=7)
    store.results["bind_compute_sandbox"] = {"ok": False, "error": "bind_rpc_error"}
    provider = FakeProvider()
    provider.create_result = "sb-x"
    provider.terminate_error = RuntimeError("cannot terminate")
    provider.status_by_sandbox["sb-x"] = live_status("READY")
    service = make_service(store, provider)

    with pytest.raises(ComputeError) as caught:
        await service.start_machine(GUILD, GRANT_ID, USER, "L40S")

    assert caught.value.code == "bind_failed"
    # The row stays provisioning (bound to sb-x) for the reconciler to reclaim.
    assert store.count("fail_compute_session") == 0


async def test_budget_cutoff_defers_when_termination_unconfirmed():
    store = FakeStore()
    provider = FakeProvider()
    provider.terminate_error = RuntimeError("terminate failed")
    provider.status_by_sandbox["sb-broke"] = live_status("READY")
    session = running_session(
        session_id=7, sandbox_id="sb-broke", deadline=utcnow() + timedelta(hours=4)
    )
    store.meter = lambda session_id, now: {
        "ok": True,
        "should_cutoff": True,
        "remaining_usd_micros": 0,
    }
    notifier = RecordingNotifier(delivered=True)
    reconciler = ComputeReconciler(store, provider)

    outcome = await reconciler._reconcile_session(session, notifier)

    assert outcome == "terminate_failed"
    assert store.count("finalize_compute_session") == 0
    assert notifier.count("session_cutoff") == 0


async def test_reconcile_stopping_defers_when_termination_unconfirmed():
    store = FakeStore()
    provider = FakeProvider()
    provider.terminate_error = RuntimeError("terminate failed")
    provider.status_by_sandbox["sb-stop"] = live_status("TERMINATING")
    session = running_session(session_id=8, sandbox_id="sb-stop")
    session["state"] = "stopping"
    reconciler = ComputeReconciler(store, provider)

    outcome = await reconciler._reconcile_session(session, RecordingNotifier())

    assert outcome == "terminate_failed"
    assert store.count("finalize_compute_session") == 0


async def test_provisioning_lease_defers_when_termination_unconfirmed():
    store = FakeStore()
    provider = FakeProvider()
    provider.terminate_error = RuntimeError("terminate failed")
    provider.status_by_sandbox["sb-stuck"] = live_status("CREATED")
    session = {
        "id": 42,
        "guild_id": GUILD,
        "state": "provisioning",
        "modal_sandbox_id": "sb-stuck",
        "provisioning_lease_until": "2000-01-01T00:00:00+00:00",
    }
    reconciler = ComputeReconciler(store, provider)

    outcome = await reconciler._reconcile_session(session, RecordingNotifier())

    assert outcome == "terminate_failed"
    assert store.count("fail_compute_session") == 0


async def test_cutoff_finalizes_when_terminate_error_but_confirmed_terminated():
    """Positive control: a TERMINATED probe lets the cutoff settle at ``since``."""
    store = FakeStore()
    provider = FakeProvider()
    since = datetime(2026, 5, 5, 5, 5, 5, tzinfo=timezone.utc)
    provider.terminate_error = _SandboxTimeoutError("already expired")
    provider.status_by_sandbox["sb-done"] = live_status("TERMINATED", reason="TIMEOUT", since=since)
    session = running_session(session_id=8, sandbox_id="sb-done")
    notifier = RecordingNotifier(delivered=True)
    reconciler = ComputeReconciler(store, provider)

    outcome = await reconciler._cutoff(
        session, {"remaining_usd_micros": 0}, notifier, reason="budget_exhausted"
    )

    assert outcome == "cutoff:budget_exhausted"
    assert store.count("finalize_compute_session") == 1
    assert store.finalized[0][1] == since
    assert notifier.calls == [("session_cutoff", "budget_exhausted", True)]


# ---- Finding #4: slash commands must report the real DM delivery outcome ----


def _cog_interaction():
    return SimpleNamespace(
        user=SimpleNamespace(id=USER),
        guild_id=GUILD,
        channel=SimpleNamespace(guild=SimpleNamespace(id=GUILD)),
        response=SimpleNamespace(is_done=lambda: True, defer=AsyncMock()),
        followup=SimpleNamespace(send=AsyncMock()),
    )


class _CogStore:
    async def get_active_modal_grants_for_user(self, guild_id, user_id):
        return [{"id": GRANT_ID, "status": "active", "gpu_type": "L40S"}]


class _CogResult:
    gpu_label = "L40S (48 GB)"
    gpu_key = "L40S"
    remaining_hours = 2.0
    hard_deadline_at = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)

    def consume_ephemeral_private_key(self):
        return None


class _CogService:
    def __init__(self):
        self.store = _CogStore()

    async def start_machine(self, guild_id, grant_id, user_id, gpu_key, *, can_dm=True):
        return _CogResult()

    async def open_rescue_machine(self, guild_id, grant_id, user_id, *, can_dm=True):
        return _CogResult()


def _make_compute_cog():
    from src.features.compute.compute_cog import ComputeCog

    bot = SimpleNamespace(db_handler=None, get_cog=lambda name: None, get_user=lambda uid: None)
    return ComputeCog(bot, _CogService(), guild_id=GUILD)


async def test_slash_start_reports_failed_dm_delivery():
    cog = _make_compute_cog()
    cog.deliver_start_result = AsyncMock(return_value=False)  # DM blocked
    interaction = _cog_interaction()

    await type(cog).compute_start.callback(cog, interaction, SimpleNamespace(value="L40S"))

    text = interaction.followup.send.await_args.args[0]
    # Bug (#4) hardcoded dm_delivered=True and lied about the missing DM.
    assert "couldn't DM" in text


async def test_slash_start_reports_successful_dm_delivery():
    cog = _make_compute_cog()
    cog.deliver_start_result = AsyncMock(return_value=True)
    interaction = _cog_interaction()

    await type(cog).compute_start.callback(cog, interaction, SimpleNamespace(value="L40S"))

    text = interaction.followup.send.await_args.args[0]
    assert "sent to you by DM" in text
    assert "couldn't DM" not in text


def test_slash_start_advertises_every_catalog_gpu():
    """``/compute start`` offers all 10 SKUs — well inside Discord's 25-choice cap."""
    from src.features.compute.compute_cog import ComputeCog

    choices = [c.value for c in ComputeCog.compute_start._params["gpu"].choices]
    expected = [spec.key for spec in catalog.list_enabled_gpus() if not spec.is_rescue]
    assert choices == expected
    assert "RESCUE_CPU" not in choices
    assert len(choices) <= 25


async def test_slash_start_passes_a_top_sku_through_to_the_service():
    cog = _make_compute_cog()
    cog.deliver_start_result = AsyncMock(return_value=True)
    started: list[str] = []

    async def _start(guild_id, grant_id, user_id, gpu_key, *, can_dm=True):
        started.append(gpu_key)
        return _CogResult()

    cog.service.start_machine = _start
    interaction = _cog_interaction()

    await type(cog).compute_start.callback(cog, interaction, SimpleNamespace(value="B200"))

    assert started == ["B200"]


async def test_slash_rescue_reports_failed_dm_delivery():
    cog = _make_compute_cog()
    cog.deliver_start_result = AsyncMock(return_value=False)
    interaction = _cog_interaction()

    await type(cog).compute_rescue.callback(cog, interaction)

    text = interaction.followup.send.await_args.args[0]
    assert "couldn't DM" in text
