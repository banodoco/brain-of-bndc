"""Metering, reconciliation and idle detection for ArtCompute Modal sandboxes.

``ComputeReconciler`` is the only component that looks at sandboxes the bot did
not just act on. Its contract is deliberately narrow:

* **It never starts anything.** No path here may launch a fresh GPU, not even to
  "recover" a machine that died — a silent restart would spend an artist's
  balance without their consent.
* **It never trusts a story over a probe.** A failed ``nvidia-smi`` sample is not
  evidence of idleness; a missing status is not evidence of termination.
* **It repairs, then reports.** Billing (``meter``/``finalize``/``fail``) is
  always written before the artist is told anything, and warnings are only
  recorded as sent after Discord confirms delivery.
* **Every session is isolated.** One wedged sandbox cannot stop the sweep: each
  step runs under its own timeout inside its own ``try``/``except``.
"""

from __future__ import annotations

import asyncio
import inspect
import logging
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any, Mapping, Optional, Protocol, Sequence

from src.features.compute.catalog import SECONDS_PER_HOUR
from src.features.compute.service import (
    CUTOFF_GRACE_SECONDS,
    GRACEFUL_SYNC_TIMEOUT_SECONDS,
    OPEN_SESSION_STATES,
    SHUTDOWN_SYNC_COMMAND,
    TERMINAL_SESSION_STATES,
    _ensure_sandbox_terminated,
    parse_ts,
    utcnow,
)

if TYPE_CHECKING:  # pragma: no cover - typing only, keeps Modal out of imports
    from src.features.compute.modal_provider import ComputeProvider

logger = logging.getLogger("DiscordBot")

#: Per-session ceiling for one reconcile step (provider calls included).
SESSION_TICK_TIMEOUT_SECONDS = 15
#: Ceiling for one notification attempt, so a slow Discord never blocks the tick.
NOTIFY_TIMEOUT_SECONDS = 10
#: Bounded fan-out: enough to keep the sweep quick, small enough to stay polite.
DEFAULT_CONCURRENCY = 8

#: Modal states that mean "this sandbox is gone" / "this sandbox is live".
TERMINATED_PROVIDER_STATES = frozenset({"TERMINATED"})
LIVE_PROVIDER_STATES = frozenset({"CREATED", "SCHEDULED", "STARTING", "READY", "TERMINATING"})

#: Idle definition: <5% util, <512 MiB VRAM, no compute processes at all.
IDLE_UTIL_PCT = 5
IDLE_VRAM_MIB = 512
IDLE_PIDS = 0
DEFAULT_IDLE_NUDGE_MINUTES = 45

#: Lagged-billing drift thresholds (alert only when BOTH are exceeded).
DEFAULT_DRIFT_THRESHOLD_PCT = 5.0
DEFAULT_DRIFT_THRESHOLD_USD = 5.0
#: Reconcile the hour that closed this long ago; look back this far in total.
DEFAULT_LAG_HOURS = 1
DEFAULT_LOOKBACK_HOURS = 6
MAX_LOOKBACK_HOURS = 7 * 24

#: Termination-reason families the artist is told about in different words.
TERMINATION_PREEMPTED = "preempted"
TERMINATION_TIMEOUT = "timeout"
TERMINATION_SPEND_LIMIT = "spend_limit"
TERMINATION_FAILED = "failed"
TERMINATION_NORMAL = "normal"
TERMINATION_UNKNOWN = "unknown"

_PREEMPTED_REASONS = frozenset({"PREEMPTED"})
_TIMEOUT_REASONS = frozenset({"TIMEOUT", "IDLE_TIMEOUT", "SCHEDULING_TIMEOUT"})
_SPEND_LIMIT_REASONS = frozenset({"SPEND_LIMIT"})
_FAILED_REASONS = frozenset(
    {
        "FAILED",
        "START_FAILED",
        "PLATFORM_ERROR",
        "MEMORY_LIMIT",
        "MEMORY_CONTENTION",
        "MEMORY_THRASHING",
        "SECURITY_POLICY",
        "APP_STOPPED",
    }
)
_NORMAL_REASONS = frozenset({"EXITED", "USER_TERMINATED"})


def termination_category(reason: Optional[str]) -> str:
    """Collapse a Modal termination reason into the family the artist sees."""
    normalized = str(reason or "").strip().upper()
    if normalized in _PREEMPTED_REASONS:
        return TERMINATION_PREEMPTED
    if normalized in _TIMEOUT_REASONS:
        return TERMINATION_TIMEOUT
    if normalized in _SPEND_LIMIT_REASONS:
        return TERMINATION_SPEND_LIMIT
    if normalized in _FAILED_REASONS:
        return TERMINATION_FAILED
    if normalized in _NORMAL_REASONS:
        return TERMINATION_NORMAL
    return TERMINATION_UNKNOWN


class ComputeNotifier(Protocol):
    """Delivery surface the reconciler talks to.

    Every method returns ``True`` **only** when the message actually reached
    Discord; the reconciler records a warning as sent purely on that signal, so
    a silent failure means the artist is told again on the next tick. Delivery
    must never propagate an exception (the reconciler catches them anyway).
    """

    async def session_terminated(
        self,
        session: Mapping[str, Any],
        *,
        reason: str,
        category: str,
        detail: Mapping[str, Any],
    ) -> bool: ...

    async def session_cutoff(
        self,
        session: Mapping[str, Any],
        *,
        reason: str,
        remaining_usd_micros: Optional[int],
        rescue_available: bool,
        detail: Mapping[str, Any],
    ) -> bool: ...

    async def budget_warning(
        self,
        session: Mapping[str, Any],
        *,
        kind: str,
        remaining_hours: Optional[float],
        remaining_usd_micros: Optional[int],
    ) -> bool: ...

    async def idle_reminder(
        self, session: Mapping[str, Any], *, idle_minutes: int
    ) -> bool: ...

    async def provisioning_failed(
        self, session: Mapping[str, Any], *, reason: str, detail: Mapping[str, Any]
    ) -> bool: ...

    async def admin_alert(
        self, *, title: str, detail: str, fields: Mapping[str, Any]
    ) -> bool: ...


class NullNotifier:
    """Notifier that delivers nothing and claims nothing.

    Returning ``False`` (rather than ``True``) is deliberate: it guarantees a
    run without a real notifier can never mark a warning as delivered.
    """

    async def session_terminated(self, session: Mapping[str, Any], **_: Any) -> bool:
        return False

    async def session_cutoff(self, session: Mapping[str, Any], **_: Any) -> bool:
        return False

    async def budget_warning(self, session: Mapping[str, Any], **_: Any) -> bool:
        return False

    async def idle_reminder(self, session: Mapping[str, Any], **_: Any) -> bool:
        return False

    async def provisioning_failed(self, session: Mapping[str, Any], **_: Any) -> bool:
        return False

    async def admin_alert(self, **_: Any) -> bool:
        return False


class ComputeReconciler:
    """Periodic money-and-sandbox reconciliation for compute sessions."""

    def __init__(
        self,
        store: Any,
        provider: "ComputeProvider",
        *,
        logger: Optional[logging.Logger] = None,
        concurrency: int = DEFAULT_CONCURRENCY,
        session_timeout: float = SESSION_TICK_TIMEOUT_SECONDS,
        notify_timeout: float = NOTIFY_TIMEOUT_SECONDS,
        idle_nudge_minutes: int = DEFAULT_IDLE_NUDGE_MINUTES,
        idle_util_pct: int = IDLE_UTIL_PCT,
        idle_vram_mib: int = IDLE_VRAM_MIB,
        drift_threshold_pct: float = DEFAULT_DRIFT_THRESHOLD_PCT,
        drift_threshold_usd: float = DEFAULT_DRIFT_THRESHOLD_USD,
        reconcile_lag_hours: int = DEFAULT_LAG_HOURS,
        reconcile_lookback_hours: int = DEFAULT_LOOKBACK_HOURS,
    ) -> None:
        if store is None:
            raise ValueError("ComputeReconciler requires a store")
        if provider is None:
            raise ValueError("ComputeReconciler requires a provider")
        self.store = store
        self.provider = provider
        self.log = logger or logging.getLogger("DiscordBot")
        self.concurrency = max(1, int(concurrency))
        self.session_timeout = float(session_timeout)
        self.notify_timeout = float(notify_timeout)
        self.idle_nudge_minutes = max(1, int(idle_nudge_minutes))
        self.idle_util_pct = int(idle_util_pct)
        self.idle_vram_mib = int(idle_vram_mib)
        self.drift_threshold_pct = float(drift_threshold_pct)
        self.drift_threshold_usd = float(drift_threshold_usd)
        self.reconcile_lag_hours = max(0, int(reconcile_lag_hours))
        self.reconcile_lookback_hours = min(MAX_LOOKBACK_HOURS, max(1, int(reconcile_lookback_hours)))

    # ------------------------------------------------------------- settlement

    async def run_settlement_tick(self, notifier: Optional[ComputeNotifier] = None) -> dict[str, Any]:
        """Bill every live session, cut off exhausted ones, notify the rest."""
        notifier = notifier or NullNotifier()
        sessions = list(await self.store.list_open_compute_sessions() or [])
        if not sessions:
            return {"ok": True, "checked": 0, "outcomes": {}}

        semaphore = asyncio.Semaphore(self.concurrency)
        outcomes = await asyncio.gather(
            *(self._settle_one(session, notifier, semaphore) for session in sessions)
        )
        summary: dict[str, int] = {}
        for outcome in outcomes:
            summary[outcome] = summary.get(outcome, 0) + 1
        return {"ok": True, "checked": len(sessions), "outcomes": summary}

    async def _settle_one(
        self,
        session: Mapping[str, Any],
        notifier: ComputeNotifier,
        semaphore: asyncio.Semaphore,
    ) -> str:
        session_id = session.get("id")
        async with semaphore:
            try:
                return await asyncio.wait_for(
                    self._reconcile_session(session, notifier), timeout=self.session_timeout
                )
            except asyncio.TimeoutError:
                self.log.warning("settlement tick timed out for session %s", session_id)
                return "timeout"
            except Exception:  # noqa: BLE001 - one session must never stop the sweep
                self.log.error("settlement tick failed for session %s", session_id, exc_info=True)
                return "error"

    async def _reconcile_session(self, session: Mapping[str, Any], notifier: ComputeNotifier) -> str:
        now = utcnow()
        state = str(session.get("state") or "").lower()
        if state == "provisioning":
            return await self._reconcile_provisioning(session, now, notifier)
        if state not in ("running", "stopping"):
            return "ignored"

        sandbox_id = session.get("modal_sandbox_id")
        if not sandbox_id:
            return await self._reconcile_unbound(session, now)

        try:
            status = await self.provider.get_status(str(sandbox_id))
        except Exception:  # noqa: BLE001 - a vanished sandbox must not wedge the tick
            self.log.warning("status probe failed for session %s", session.get("id"), exc_info=True)
            return await self._reconcile_unreachable(session, now)

        provider_state = str(getattr(status, "state", "") or "").upper()
        if provider_state in TERMINATED_PROVIDER_STATES:
            return await self._reconcile_terminated(session, status, now, notifier)
        if provider_state in LIVE_PROVIDER_STATES:
            if state == "stopping":
                return await self._reconcile_stopping(session, status, now, notifier)
            return await self._reconcile_running(session, status, now, notifier)
        self.log.warning(
            "session %s reports provider state %r; leaving it for an operator",
            session.get("id"),
            provider_state,
        )
        return "unknown_state"

    async def _reconcile_provisioning(
        self, session: Mapping[str, Any], now: datetime, notifier: ComputeNotifier
    ) -> str:
        """Reclaim a session that never finished provisioning."""
        session_id = int(session.get("id") or 0)
        lease_until = parse_ts(session.get("provisioning_lease_until"))
        if lease_until is not None and lease_until > now:
            return "provisioning"

        sandbox_id = session.get("modal_sandbox_id")
        if sandbox_id:
            provider_state = ""
            try:
                status = await self.provider.get_status(str(sandbox_id))
                provider_state = str(getattr(status, "state", "") or "").upper()
            except Exception:  # noqa: BLE001 - an unreadable sandbox counts as still up
                self.log.warning(
                    "provisioning status probe failed for session %s", session_id, exc_info=True
                )
            if provider_state not in TERMINATED_PROVIDER_STATES:
                # The sandbox came up but the session never activated: shut it
                # down first, then close the row, so we never bill for a machine
                # we failed to record. (A probe failure lands here too: the row
                # stops being live either way, so the sandbox must not survive.)
                terminated, _ = await _ensure_sandbox_terminated(
                    self.provider, str(sandbox_id)
                )
                if not terminated:
                    self.log.error(
                        "could not confirm termination of provisioning sandbox %s for "
                        "session %s; keeping the reservation for the next tick",
                        sandbox_id,
                        session_id,
                    )
                    return "terminate_failed"

        reason = "provisioning_lease_expired"
        result = await self.store.fail_compute_session(session_id, reason)
        await self._notify(
            lambda: notifier.provisioning_failed(session, reason=reason, detail=result),
            "provisioning_failed",
        )
        self.log.warning("reclaimed stuck provisioning session %s (%s)", session_id, reason)
        return "reclaimed"

    async def _reconcile_terminated(
        self,
        session: Mapping[str, Any],
        status: Any,
        now: datetime,
        notifier: ComputeNotifier,
    ) -> str:
        """Settle a sandbox Modal already stopped."""
        reason = str(getattr(status, "termination_reason", None) or TERMINATION_UNKNOWN)
        ended_at = parse_ts(getattr(status, "since", None)) or now
        result = await self.store.finalize_compute_session(int(session.get("id") or 0), ended_at, reason)
        category = termination_category(reason)
        await self._notify(
            lambda: notifier.session_terminated(
                session, reason=reason, category=category, detail=result
            ),
            f"session_terminated:{category}",
        )
        self.log.info(
            "settled terminated compute session %s (reason=%s)", session.get("id"), reason
        )
        return f"terminated:{category}"

    async def _reconcile_stopping(
        self,
        session: Mapping[str, Any],
        status: Any,
        now: datetime,
        notifier: ComputeNotifier,
    ) -> str:
        """Finish a stop that was interrupted (a ``stopping`` row can't be live)."""
        session_id = int(session.get("id") or 0)
        sandbox_id = session.get("modal_sandbox_id")
        if sandbox_id:
            await self._graceful_sync(str(sandbox_id))
            terminated, _ = await _ensure_sandbox_terminated(
                self.provider, str(sandbox_id)
            )
            if not terminated:
                self.log.error(
                    "could not confirm termination of sandbox %s for stopping session %s; "
                    "keeping the reservation for the next tick",
                    sandbox_id,
                    session_id,
                )
                return "terminate_failed"
        result = await self.store.finalize_compute_session(session_id, now, "reconcile_stopped")
        await self._notify(
            lambda: notifier.session_terminated(
                session,
                reason="reconcile_stopped",
                category=TERMINATION_NORMAL,
                detail=result,
            ),
            "session_stopped",
        )
        self.log.info("finished interrupted stop for compute session %s", session_id)
        return "stopped"

    async def _reconcile_unbound(self, session: Mapping[str, Any], now: datetime) -> str:
        """A running row with no sandbox id — only a crash can produce this."""
        deadline = parse_ts(session.get("hard_deadline_at"))
        session_id = int(session.get("id") or 0)
        if deadline is not None and deadline <= now:
            await self.store.finalize_compute_session(session_id, now, "sandbox_missing")
            self.log.error("session %s has no sandbox id; closed at deadline", session_id)
            return "closed_unbound"
        self.log.error("session %s is running with no sandbox id; needs an operator", session_id)
        return "unbound"

    async def _reconcile_unreachable(self, session: Mapping[str, Any], now: datetime) -> str:
        """Status probe failed: only close the books once the clock has run out."""
        deadline = parse_ts(session.get("hard_deadline_at"))
        session_id = int(session.get("id") or 0)
        if deadline is not None and deadline <= now:
            await self.store.finalize_compute_session(session_id, now, "sandbox_unreachable")
            self.log.error("session %s unreachable past its deadline; closed", session_id)
            return "closed_unreachable"
        return "status_error"

    async def _reconcile_running(
        self,
        session: Mapping[str, Any],
        status: Any,
        now: datetime,
        notifier: ComputeNotifier,
    ) -> str:
        """Meter a live session, then cut off or warn."""
        session_id = int(session.get("id") or 0)
        meter = await self.store.meter_compute_session(session_id, now)
        if not meter.get("ok"):
            self.log.warning(
                "metering failed for session %s (%s)", session_id, meter.get("error")
            )
            return "meter_failed"

        deadline = parse_ts(session.get("hard_deadline_at"))
        seconds_left = (deadline - now).total_seconds() if deadline else None
        out_of_money = bool(meter.get("should_cutoff"))
        out_of_time = seconds_left is not None and seconds_left <= CUTOFF_GRACE_SECONDS
        if out_of_money or out_of_time:
            reason = "budget_exhausted" if out_of_money else "deadline_reached"
            return await self._cutoff(session, meter, notifier, reason=reason)

        warned = 0
        for kind, flag in (("3h", "should_warn_3h"), ("1h", "should_warn_1h"), ("23h", "should_warn_23h")):
            if meter.get(flag) and await self._warn(session, meter, kind, now, notifier):
                warned += 1
        return "warned" if warned else "ok"

    async def _cutoff(
        self,
        session: Mapping[str, Any],
        meter: Mapping[str, Any],
        notifier: ComputeNotifier,
        *,
        reason: str,
    ) -> str:
        """Stop a session that has run out of budget or time."""
        session_id = int(session.get("id") or 0)
        sandbox_id = session.get("modal_sandbox_id")
        ended_at = utcnow()
        if sandbox_id:
            await self._graceful_sync(str(sandbox_id))
            terminated, status = await _ensure_sandbox_terminated(
                self.provider, str(sandbox_id)
            )
            if not terminated:
                self.log.error(
                    "could not confirm termination of sandbox %s for session %s; "
                    "keeping the reservation for the next tick",
                    sandbox_id,
                    session_id,
                )
                return "terminate_failed"
            status_since = parse_ts(getattr(status, "since", None)) if status else None
            if status_since:
                ended_at = status_since
        result = await self.store.finalize_compute_session(session_id, ended_at, reason)
        rescue_available = not bool(session.get("is_rescue"))
        await self._notify(
            lambda: notifier.session_cutoff(
                session,
                reason=reason,
                remaining_usd_micros=meter.get("remaining_usd_micros"),
                rescue_available=rescue_available,
                detail=result,
            ),
            f"session_cutoff:{reason}",
        )
        self.log.info("cut off compute session %s (%s)", session_id, reason)
        return f"cutoff:{reason}"

    async def _warn(
        self,
        session: Mapping[str, Any],
        meter: Mapping[str, Any],
        kind: str,
        now: datetime,
        notifier: ComputeNotifier,
    ) -> bool:
        """Deliver one warning, recording it only once Discord confirms."""
        session_id = int(session.get("id") or 0)
        delivered = await self._notify(
            lambda: notifier.budget_warning(
                session,
                kind=kind,
                remaining_hours=meter.get("remaining_hours"),
                remaining_usd_micros=meter.get("remaining_usd_micros"),
            ),
            f"budget_warning:{kind}",
        )
        if not delivered:
            self.log.warning(
                "compute warning %s for session %s was not delivered; will retry",
                kind,
                session_id,
            )
            return False
        await self.store.mark_session_warning_sent(session_id, kind, now)
        return True

    # ------------------------------------------------------------ orphan sweep

    async def run_orphan_sweep(self) -> dict[str, Any]:
        """Terminate ArtCompute sandboxes the database does not account for.

        Matching is strictly by ``session_uuid`` tag / ``modal_sandbox_id`` — a
        sandbox is only ever killed because of *identity*, never because it looks
        old. That is what makes this safe to run against live machines.
        """
        try:
            listed = list(await self.provider.list_artcompute_sandboxes() or [])
        except Exception as exc:  # noqa: BLE001
            self.log.error("orphan sweep could not list sandboxes", exc_info=True)
            return {"ok": False, "error": "list_failed", "detail": str(exc)}

        # A failed read must never masquerade as "nothing is tracked": that would
        # make every live sandbox look unreferenced and terminate a running
        # fleet. Abort the whole sweep with zero terminations instead.
        try:
            open_raw = await self.store.list_open_compute_sessions(raise_on_error=True)
            terminal_raw = await self.store.list_compute_sessions_by_states(
                list(TERMINAL_SESSION_STATES), raise_on_error=True
            )
            if open_raw is None or terminal_raw is None:
                raise RuntimeError("session listing returned no rows object")
            open_sessions = list(open_raw)
            terminal_sessions = list(terminal_raw)
        except Exception as exc:  # noqa: BLE001 - fail closed, never kill a live GPU
            self.log.error(
                "orphan sweep aborted: could not read tracked sessions from the database",
                exc_info=True,
            )
            return {"ok": False, "error": "sessions_read_failed", "detail": str(exc)}

        open_by_sandbox = _index_by_sandbox_id(open_sessions)
        open_by_uuid = _index_by_session_uuid(open_sessions)
        terminal_by_sandbox = _index_by_sandbox_id(terminal_sessions)
        terminal_by_uuid = _index_by_session_uuid(terminal_sessions)

        terminated: list[dict[str, str]] = []
        failed: dict[str, str] = {}
        kept = 0
        listed_ids: set[str] = set()

        for sandbox in listed:
            sandbox_id = str(getattr(sandbox, "sandbox_id", "") or "")
            if not sandbox_id:
                continue
            listed_ids.add(sandbox_id)
            tags = dict(getattr(sandbox, "tags", None) or {})
            session_uuid = str(tags.get("session_uuid") or "")

            tracked = (
                sandbox_id in open_by_sandbox
                or sandbox_id in terminal_by_sandbox
                or (session_uuid and session_uuid in open_by_uuid)
                or (session_uuid and session_uuid in terminal_by_uuid)
            )
            stale = sandbox_id in terminal_by_sandbox or (
                session_uuid and session_uuid in terminal_by_uuid
            )
            if tracked and not stale:
                kept += 1
                continue

            reason = "terminal_session_row" if stale else "unreferenced"
            try:
                await self.provider.terminate_sandbox(sandbox_id, wait=True)
                terminated.append({"sandbox_id": sandbox_id, "reason": reason})
                self.log.warning(
                    "orphan sweep terminated sandbox %s (%s)", sandbox_id, reason
                )
            except Exception as exc:  # noqa: BLE001 - keep sweeping
                failed[sandbox_id] = str(exc)
                self.log.error("orphan sweep could not terminate %s", sandbox_id, exc_info=True)

        missing = [
            int(session.get("id") or 0)
            for session in open_sessions
            if session.get("modal_sandbox_id")
            and str(session.get("modal_sandbox_id")) not in listed_ids
        ]
        if missing:
            self.log.error(
                "sweep: %d live session(s) have a sandbox Modal does not list: %s",
                len(missing),
                missing,
            )
        return {
            "ok": not failed,
            "listed": len(listed_ids),
            "kept": kept,
            "terminated": terminated,
            "failed": failed,
            "missing_in_provider": missing,
        }

    # ------------------------------------------------------------ idle nudges

    async def run_idle_reminder_tick(self, notifier: Optional[ComputeNotifier] = None) -> dict[str, Any]:
        """Nudge artists who left a paid GPU idle. Warnings only — never kills."""
        notifier = notifier or NullNotifier()
        sessions = [
            session
            for session in (await self.store.list_open_compute_sessions() or [])
            if str(session.get("state") or "").lower() == "running"
            and not session.get("is_rescue")
            and session.get("modal_sandbox_id")
        ]
        if not sessions:
            return {"ok": True, "checked": 0, "outcomes": {}}

        nudges: dict[int, int] = {}
        for guild_id in {int(session.get("guild_id") or 0) for session in sessions}:
            nudges[guild_id] = await self._idle_nudge_minutes(guild_id)

        semaphore = asyncio.Semaphore(self.concurrency)
        outcomes = await asyncio.gather(
            *(
                self._idle_one(session, notifier, semaphore, nudges.get(int(session.get("guild_id") or 0), self.idle_nudge_minutes))
                for session in sessions
            )
        )
        summary: dict[str, int] = {}
        for outcome in outcomes:
            summary[outcome] = summary.get(outcome, 0) + 1
        return {"ok": True, "checked": len(sessions), "outcomes": summary}

    async def _idle_one(
        self,
        session: Mapping[str, Any],
        notifier: ComputeNotifier,
        semaphore: asyncio.Semaphore,
        nudge_minutes: int,
    ) -> str:
        session_id = session.get("id")
        async with semaphore:
            try:
                return await asyncio.wait_for(
                    self._idle_check(session, notifier, nudge_minutes), timeout=self.session_timeout
                )
            except asyncio.TimeoutError:
                self.log.warning("idle check timed out for session %s", session_id)
                return "timeout"
            except Exception:  # noqa: BLE001
                self.log.error("idle check failed for session %s", session_id, exc_info=True)
                return "error"

    async def _idle_check(
        self, session: Mapping[str, Any], notifier: ComputeNotifier, nudge_minutes: int
    ) -> str:
        session_id = int(session.get("id") or 0)
        sandbox_id = str(session.get("modal_sandbox_id") or "")
        try:
            sample = await self.provider.get_gpu_idle_sample(sandbox_id)
        except RuntimeError:
            # The probe failed, so we know nothing: never read that as "idle".
            self.log.warning("idle probe failed for session %s; skipping this tick", session_id)
            return "sample_failed"

        idle = (
            int(sample.gpu_util_pct) <= self.idle_util_pct
            and int(sample.vram_used_mib) <= self.idle_vram_mib
            and int(sample.compute_pids) <= IDLE_PIDS
        )
        now = utcnow()
        idle_since = parse_ts(session.get("idle_since_at"))

        if not idle:
            if idle_since is not None:
                await self.store.update_compute_session_idle_since(session_id, None)
                return "active"
            return "active"

        if idle_since is None:
            await self.store.update_compute_session_idle_since(session_id, now)
            return "idle_started"

        if session.get("warned_idle_at") is not None:
            return "idle_warned"

        idle_minutes = int((now - idle_since).total_seconds() // 60)
        if idle_minutes < nudge_minutes:
            return "idle"

        delivered = await self._notify(
            lambda: notifier.idle_reminder(session, idle_minutes=idle_minutes),
            "idle_reminder",
        )
        if not delivered:
            self.log.warning(
                "idle reminder for session %s was not delivered; will retry", session_id
            )
            return "idle_undelivered"
        await self.store.mark_session_warning_sent(session_id, "idle", now)
        self.log.info("nudged idle compute session %s after %d minutes", session_id, idle_minutes)
        return "idle_notified"

    async def _idle_nudge_minutes(self, guild_id: int) -> int:
        """Per-guild idle threshold (``server_config.compute_idle_nudge_minutes``).

        Read through ``DatabaseHandler.server_config`` (cache-backed) rather than
        the compute store: it is server configuration, not compute state.
        """
        server_config = getattr(getattr(self.store, "db", None), "server_config", None)
        if server_config is None:
            return self.idle_nudge_minutes
        try:
            value = await asyncio.to_thread(
                lambda: server_config.get_server_field(
                    int(guild_id), "compute_idle_nudge_minutes", cast=int
                )
            )
        except Exception:  # noqa: BLE001 - config is never worth failing a tick over
            self.log.warning("could not read compute knobs for guild %s", guild_id, exc_info=True)
            return self.idle_nudge_minutes
        try:
            return max(1, int(value)) if value is not None else self.idle_nudge_minutes
        except (TypeError, ValueError):
            return self.idle_nudge_minutes

    # ------------------------------------------------------- billing drift

    async def run_lagged_billing_reconcile(
        self, notifier: Optional[ComputeNotifier] = None
    ) -> dict[str, Any]:
        """Compare what we billed against what Modal actually charged.

        Only *completed* hour windows are compared (default: the hour that closed
        one hour ago), because Modal's own stats lag behind its API.
        """
        notifier = notifier or NullNotifier()
        now = utcnow()
        current_hour = now.replace(minute=0, second=0, microsecond=0)
        window_end = current_hour - timedelta(hours=self.reconcile_lag_hours)
        window_start = window_end - timedelta(hours=self.reconcile_lookback_hours)
        if window_end <= window_start:
            return {"ok": False, "error": "invalid_window"}

        billed_micros = int(
            await self.store.sum_compute_debits_usd_micros(window_start, window_end) or 0
        )
        billed_usd = billed_micros / 1_000_000

        try:
            up_to_now = await self.provider.get_hourly_stats(window_start)
            after_window = await self.provider.get_hourly_stats(window_end)
        except Exception as exc:  # noqa: BLE001
            self.log.error("lagged billing reconcile: stats unavailable", exc_info=True)
            return {"ok": False, "error": "stats_unavailable", "detail": str(exc)}

        modal_usd = _sum_costs(up_to_now) - _sum_costs(after_window)
        diff_usd = billed_usd - modal_usd
        drift_pct: Optional[float] = None
        if modal_usd > 0:
            drift_pct = abs(diff_usd) / modal_usd * 100.0

        drifting = abs(diff_usd) > self.drift_threshold_usd and (
            modal_usd <= 0 or (drift_pct or 0.0) > self.drift_threshold_pct
        )
        if drifting:
            await self._notify(
                lambda: notifier.admin_alert(
                    title="ArtCompute billing drift",
                    detail=(
                        f"Settled spend differs from Modal's charge for "
                        f"{window_start.isoformat()} to {window_end.isoformat()}."
                    ),
                    fields={
                        "window_start": window_start.isoformat(),
                        "window_end": window_end.isoformat(),
                        "billed_usd": round(billed_usd, 4),
                        "modal_usd": round(modal_usd, 4),
                        "diff_usd": round(diff_usd, 4),
                        "drift_pct": None if drift_pct is None else round(drift_pct, 2),
                        "threshold_pct": self.drift_threshold_pct,
                        "threshold_usd": self.drift_threshold_usd,
                    },
                ),
                "admin_alert",
            )
            self.log.error(
                "billing drift: billed=$%.4f modal=$%.4f diff=$%.4f",
                billed_usd,
                modal_usd,
                diff_usd,
            )

        return {
            "ok": True,
            "window_start": window_start,
            "window_end": window_end,
            "billed_usd": billed_usd,
            "modal_usd": modal_usd,
            "diff_usd": diff_usd,
            "drift_pct": drift_pct,
            "alerted": drifting,
        }

    # ---------------------------------------------------------------- helpers

    async def _notify(self, call: Any, what: str) -> bool:
        """Run one notification, bounded and never fatal."""
        try:
            result = call()
            if inspect.isawaitable(result):
                result = await asyncio.wait_for(result, timeout=self.notify_timeout)
            return bool(result)
        except Exception:  # noqa: BLE001 - notification failure is never a crash
            self.log.warning("compute notification %s failed", what, exc_info=True)
            return False

    async def _graceful_sync(self, sandbox_id: str) -> None:
        try:
            await self.provider.exec_command(
                sandbox_id, SHUTDOWN_SYNC_COMMAND, timeout=GRACEFUL_SYNC_TIMEOUT_SECONDS
            )
        except Exception:  # noqa: BLE001
            self.log.warning("graceful sync failed on sandbox %s", sandbox_id, exc_info=True)


def _index_by_sandbox_id(sessions: Sequence[Mapping[str, Any]]) -> dict[str, Mapping[str, Any]]:
    index: dict[str, Mapping[str, Any]] = {}
    for session in sessions:
        sandbox_id = session.get("modal_sandbox_id")
        if sandbox_id:
            index[str(sandbox_id)] = session
    return index


def _index_by_session_uuid(sessions: Sequence[Mapping[str, Any]]) -> dict[str, Mapping[str, Any]]:
    index: dict[str, Mapping[str, Any]] = {}
    for session in sessions:
        session_uuid = session.get("session_uuid")
        if session_uuid:
            index[str(session_uuid)] = session
    return index


def _sum_costs(groups: Sequence[Mapping[str, Any]]) -> float:
    """Total Modal cost of a ``get_hourly_stats`` group list."""
    total = 0.0
    for group in groups or ():
        try:
            total += float(group.get("cost_usd") or 0.0)
        except (TypeError, ValueError):
            continue
    return total


__all__ = [
    "DEFAULT_CONCURRENCY",
    "DEFAULT_DRIFT_THRESHOLD_PCT",
    "DEFAULT_DRIFT_THRESHOLD_USD",
    "DEFAULT_IDLE_NUDGE_MINUTES",
    "DEFAULT_LAG_HOURS",
    "DEFAULT_LOOKBACK_HOURS",
    "ComputeNotifier",
    "ComputeReconciler",
    "LIVE_PROVIDER_STATES",
    "NOTIFY_TIMEOUT_SECONDS",
    "NullNotifier",
    "OPEN_SESSION_STATES",
    "SESSION_TICK_TIMEOUT_SECONDS",
    "TERMINATED_PROVIDER_STATES",
    "TERMINATION_FAILED",
    "TERMINATION_NORMAL",
    "TERMINATION_PREEMPTED",
    "TERMINATION_SPEND_LIMIT",
    "TERMINATION_TIMEOUT",
    "TERMINATION_UNKNOWN",
    "SECONDS_PER_HOUR",
    "termination_category",
]
