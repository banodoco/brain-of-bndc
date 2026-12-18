"""Read-only P3 cutover audit for legacy (SOL) grant obligations.

Run from the project root::

    python scripts/audit_legacy_grants.py [--guild-id <id>] [--json]

Before legacy SOL grants can be retired the operator has to prove that **no
in-flight grant obligation is still unexplained**. This script is the machine
gate for that proof: it queries Supabase read-only (``SUPABASE_URL`` +
``SUPABASE_SERVICE_KEY``; it never writes) and lists every open obligation.

Two surfaces are audited:

1. Non-terminal ``payment_requests`` produced by the grants flow, across **all**
   provider names (``solana``, ``solana_grants`` — or any other). On-chain
   ``submitted`` rows are called out separately from unsent
   ``pending_confirmation``/``queued`` rows because a broadcast transaction has
   to be reconciled against the chain *before* the cutover.
2. ``grant_applications`` still in an open status (``reviewing``, ``needs_info``,
   ``needs_review``, ``awaiting_wallet``, ``payment_requested``) with a legacy
   grant mode (``legacy_sol`` or a pre-migration NULL).

Exit codes (CI / operator P3 gate):

* ``0`` — zero unexplained in-flight grant obligations: safe to proceed.
* ``2`` — obligations exist (or the audit could not run): **not** ready.

The script is fail-closed: a missing credential, an unreachable database or any
query error exits ``2`` rather than silently reporting readiness.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

REPO_ROOT = Path(__file__).resolve().parents[1]

PAGE_SIZE = 1000

#: ``payment_requests.status`` values that mean the obligation is settled (or
#: was cancelled); anything else is "in flight".
TERMINAL_PAYMENT_STATUSES: Tuple[str, ...] = ("confirmed", "failed", "cancelled")

#: ``payment_requests.producer`` that marks the grants flow.
GRANT_PRODUCER = "grants"
#: The grants-specific provider name (post-split). Rows carrying it are grant
#: payments even if ``producer`` predates the column, so it is audited directly.
GRANT_PROVIDER = "solana_grants"

#: Statuses that prove a transaction was actually broadcast to the chain.
ON_CHAIN_SUBMITTED_STATUSES: Tuple[str, ...] = ("submitted",)
#: Non-terminal statuses where nothing has been broadcast yet.
UNSENT_STATUSES: Tuple[str, ...] = ("pending_confirmation", "queued", "processing", "pending")
#: Parked rows that need a human decision before they can be resolved.
MANUAL_HOLD_STATUSES: Tuple[str, ...] = ("manual_hold",)

#: ``grant_applications.status`` values that represent an open legacy obligation.
OPEN_LEGACY_GRANT_STATUSES: Tuple[str, ...] = (
    "reviewing",
    "needs_info",
    "needs_review",
    "awaiting_wallet",
    "payment_requested",
)
#: Grant modes that are still legacy SOL. A NULL mode is a pre-migration row and
#: is treated as legacy too (the migration backfills it to ``legacy_sol``).
LEGACY_GRANT_MODES: Tuple[str, ...] = ("legacy_sol",)

EXIT_OK = 0
EXIT_NOT_READY = 2


# --------------------------------------------------------------------------- env


def _load_dotenv() -> None:
    """Tiny .env loader so the script is self-contained (mirrors sibling audits)."""
    env_path = REPO_ROOT / ".env"
    if not env_path.exists():
        return
    for raw in env_path.read_text().splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


def _json_default(value: Any) -> Any:
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)


# --------------------------------------------------------------------------- io


def _build_client(url: str, key: str) -> Any:
    """Create a service-role Supabase client (read-only usage only)."""
    from supabase import create_client

    return create_client(url, key)


def _fetch_all(
    client: Any,
    table: str,
    *,
    columns: str = "*",
    filters: Optional[Sequence[Tuple[str, str, Any]]] = None,
) -> List[Dict[str, Any]]:
    """Page a Supabase table with the given ``(method, column, value)`` filters."""
    rows: List[Dict[str, Any]] = []
    page = 0
    while True:
        query = client.table(table).select(columns)
        for method, column, value in filters or ():
            query = getattr(query, method)(column, value)
        response = query.range(page * PAGE_SIZE, (page + 1) * PAGE_SIZE - 1).execute()
        batch = response.data or []
        rows.extend(batch)
        if len(batch) < PAGE_SIZE:
            break
        page += 1
    return rows


# ------------------------------------------------------------------- classify


def _norm(value: Any) -> str:
    return str(value or "").strip().lower()


def _is_legacy_grant_mode(mode: Any) -> bool:
    """True for ``legacy_sol`` or a pre-migration NULL grant mode."""
    return _norm(mode) in ("", *LEGACY_GRANT_MODES)


def _classify_payment(status: Any) -> str:
    """Bucket one non-terminal payment row by how far it has progressed."""
    normalized = _norm(status)
    if normalized in ON_CHAIN_SUBMITTED_STATUSES:
        return "on_chain_submitted"
    if normalized in UNSENT_STATUSES:
        return "unsent"
    if normalized in MANUAL_HOLD_STATUSES:
        return "manual_hold"
    return "other"


def _payment_row(row: Dict[str, Any]) -> Dict[str, Any]:
    """Trim a payment row to the fields an operator needs to reconcile it."""
    return {
        "payment_id": row.get("payment_id"),
        "guild_id": row.get("guild_id"),
        "provider": row.get("provider"),
        "producer": row.get("producer"),
        "status": row.get("status"),
        "tx_signature": row.get("tx_signature"),
        "amount_token": row.get("amount_token"),
        "amount_usd": row.get("amount_usd"),
        "recipient_wallet": row.get("recipient_wallet"),
        "is_test": row.get("is_test"),
        "created_at": row.get("created_at"),
        "updated_at": row.get("updated_at"),
    }


def _application_row(row: Dict[str, Any]) -> Dict[str, Any]:
    """Trim a grant-application row to the fields an operator needs."""
    return {
        "id": row.get("id"),
        "guild_id": row.get("guild_id"),
        "thread_id": row.get("thread_id"),
        "applicant_id": row.get("applicant_id"),
        "status": row.get("status"),
        "grant_mode": row.get("grant_mode"),
        "created_at": row.get("created_at"),
        "updated_at": row.get("updated_at"),
    }


# ------------------------------------------------------------------- collect


def collect_in_flight(client: Any, guild_id: Optional[int] = None) -> Dict[str, Any]:
    """Gather every in-flight legacy grant obligation into a structured report."""
    guild_filter: List[Tuple[str, str, Any]] = (
        [] if guild_id is None else [("eq", "guild_id", guild_id)]
    )

    # (1a) Producer-tagged grant payments, all providers.
    by_producer = _fetch_all(
        client,
        "payment_requests",
        filters=[("eq", "producer", GRANT_PRODUCER), *guild_filter],
    )
    # (1b) Grants-provider rows, catching any row whose ``producer`` predates the
    # column. Union by payment_id so nothing is double-counted.
    by_provider = _fetch_all(
        client,
        "payment_requests",
        filters=[("eq", "provider", GRANT_PROVIDER), *guild_filter],
    )
    payments_by_id: Dict[str, Dict[str, Any]] = {}
    for row in [*by_producer, *by_provider]:
        payment_id = str(row.get("payment_id"))
        payments_by_id.setdefault(payment_id, row)

    nonterminal = [
        row for row in payments_by_id.values() if _norm(row.get("status")) not in TERMINAL_PAYMENT_STATUSES
    ]

    # (2) Open legacy grant applications.
    applications = _fetch_all(
        client,
        "grant_applications",
        filters=[("in_", "status", list(OPEN_LEGACY_GRANT_STATUSES)), *guild_filter],
    )
    legacy_applications = [
        row for row in applications if _is_legacy_grant_mode(row.get("grant_mode"))
    ]

    buckets: Dict[str, List[Dict[str, Any]]] = {
        "on_chain_submitted": [],
        "unsent": [],
        "manual_hold": [],
        "other": [],
    }
    for row in nonterminal:
        buckets[_classify_payment(row.get("status"))].append(_payment_row(row))

    status_counts = Counter(_norm(row.get("status")) for row in nonterminal)
    provider_counts = Counter(str(row.get("provider") or "unknown") for row in nonterminal)
    app_status_counts = Counter(_norm(row.get("status")) for row in legacy_applications)

    payment_total = len(nonterminal)
    application_total = len(legacy_applications)
    in_flight_total = payment_total + application_total

    return {
        "generated_at": datetime.now(timezone.utc),
        "guild_id": guild_id,
        "ready_for_cutover": in_flight_total == 0,
        "summary": {
            "in_flight_total": in_flight_total,
            "payment_requests": payment_total,
            "grant_applications": application_total,
            "on_chain_submitted": len(buckets["on_chain_submitted"]),
            "unsent": len(buckets["unsent"]),
            "manual_hold": len(buckets["manual_hold"]),
        },
        "payment_requests": {
            "total": payment_total,
            "by_status": dict(sorted(status_counts.items())),
            "by_provider": dict(sorted(provider_counts.items())),
            "on_chain_submitted": buckets["on_chain_submitted"],
            "unsent": buckets["unsent"],
            "manual_hold": buckets["manual_hold"],
            "other": buckets["other"],
        },
        "grant_applications": {
            "total": application_total,
            "by_status": dict(sorted(app_status_counts.items())),
            "rows": [_application_row(row) for row in legacy_applications],
        },
    }


# ---------------------------------------------------------------------- render


def _render_text(report: Dict[str, Any], out: Any) -> None:
    summary = report["summary"]
    payments = report["payment_requests"]
    applications = report["grant_applications"]

    def line(text: str = "") -> None:
        print(text, file=out)

    line("=" * 72)
    line("LEGACY SOL GRANT CUTOVER AUDIT (read-only)")
    line("=" * 72)
    line(f"generated_at : {report['generated_at'].isoformat()}")
    line(f"guild_id     : {report['guild_id'] if report['guild_id'] is not None else 'ALL'}")
    line(f"verdict      : {'READY' if report['ready_for_cutover'] else 'NOT READY'}")
    line()
    line(f"in-flight obligations : {summary['in_flight_total']}")
    line(f"  payment_requests     : {summary['payment_requests']}")
    line(f"  grant_applications   : {summary['grant_applications']}")
    line()

    line("-" * 72)
    line("PAYMENT REQUESTS (producer='grants' / provider='solana_grants')")
    line("-" * 72)
    line(f"non-terminal total : {payments['total']}")
    line(f"by_status          : {payments['by_status'] or '{}'}")
    line(f"by_provider        : {payments['by_provider'] or '{}'}")
    line()

    def section(title: str, rows: Iterable[Dict[str, Any]], note: str) -> None:
        rows = list(rows)
        line(f"{title} ({len(rows)}) — {note}")
        if not rows:
            line("  (none)")
        for row in rows:
            line(
                "  - payment_id={pid} guild={guild} provider={provider} "
                "status={status} tx={tx} amount_token={amount} updated_at={updated}".format(
                    pid=row.get("payment_id"),
                    guild=row.get("guild_id"),
                    provider=row.get("provider"),
                    status=row.get("status"),
                    tx=row.get("tx_signature"),
                    amount=row.get("amount_token"),
                    updated=row.get("updated_at"),
                )
            )
        line()

    section(
        "ON-CHAIN SUBMITTED",
        payments["on_chain_submitted"],
        "reconcile against the chain BEFORE cutover",
    )
    section(
        "UNSENT",
        payments["unsent"],
        "pending_confirmation/queued — nothing broadcast yet",
    )
    section(
        "MANUAL HOLD",
        payments["manual_hold"],
        "parked for a human decision",
    )
    if payments["other"]:
        section(
            "OTHER NON-TERMINAL",
            payments["other"],
            "unrecognized status — investigate",
        )

    line("-" * 72)
    line("GRANT APPLICATIONS (grant_mode='legacy_sol' or NULL, open status)")
    line("-" * 72)
    line(f"total     : {applications['total']}")
    line(f"by_status : {applications['by_status'] or '{}'}")
    if not applications["rows"]:
        line("  (none)")
    for row in applications["rows"]:
        line(
            "  - id={id} guild={guild} thread={thread} applicant={applicant} "
            "status={status} grant_mode={mode} updated_at={updated}".format(
                id=row.get("id"),
                guild=row.get("guild_id"),
                thread=row.get("thread_id"),
                applicant=row.get("applicant_id"),
                status=row.get("status"),
                mode=row.get("grant_mode"),
                updated=row.get("updated_at"),
            )
        )
    line()
    line("=" * 72)
    line(f"EXIT: {EXIT_OK if report['ready_for_cutover'] else EXIT_NOT_READY} "
         f"({'ready' if report['ready_for_cutover'] else 'in-flight obligations remain'})")
    line("=" * 72)


# ------------------------------------------------------------------------ main


def main(argv: Optional[Sequence[str]] = None, *, stdout: Any = None) -> int:
    parser = argparse.ArgumentParser(
        prog="audit_legacy_grants.py",
        description=(
            "Read-only P3 cutover audit for legacy SOL grant obligations. "
            "Exits 0 when zero in-flight grant obligations remain, else 2."
        ),
    )
    parser.add_argument(
        "--guild-id",
        type=int,
        default=None,
        help="Restrict the audit to a single guild_id (default: all guilds)",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Emit the report as JSON instead of the human-readable text",
    )
    args = parser.parse_args(argv)

    out = stdout or sys.stdout
    _load_dotenv()

    url = os.getenv("SUPABASE_URL")
    key = os.getenv("SUPABASE_SERVICE_KEY") or os.getenv("SUPABASE_KEY")
    if not url or not key:
        message = (
            "SUPABASE_URL and SUPABASE_SERVICE_KEY must both be set "
            "(fail-closed: cannot prove cutover readiness)"
        )
        if args.as_json:
            print(json.dumps({"error": message}, indent=2), file=out)
        else:
            print(f"ERROR: {message}", file=out)
        return EXIT_NOT_READY

    try:
        client = _build_client(url, key)
        report = collect_in_flight(client, guild_id=args.guild_id)
    except Exception as exc:  # noqa: BLE001 - any failure must fail closed
        if args.as_json:
            print(
                json.dumps(
                    {
                        "error": str(exc),
                        "error_type": type(exc).__name__,
                        "generated_at": datetime.now(timezone.utc),
                    },
                    indent=2,
                    default=_json_default,
                    sort_keys=True,
                ),
                file=out,
            )
        else:
            print(f"ERROR: audit failed ({type(exc).__name__}): {exc}", file=out)
        return EXIT_NOT_READY

    if args.as_json:
        print(json.dumps(report, indent=2, default=_json_default, sort_keys=True), file=out)
    else:
        _render_text(report, out)

    return EXIT_OK if report["ready_for_cutover"] else EXIT_NOT_READY


if __name__ == "__main__":
    raise SystemExit(main())
