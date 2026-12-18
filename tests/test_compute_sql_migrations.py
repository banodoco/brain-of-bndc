"""Wave 4 adversarial tests for the ArtCompute Modal Compute Grants SQL.

Covers migrations

    20261218120000_compute_grants_schema.sql
    20261218120100_compute_grants_rpcs.sql
    20261218120200_compute_grants_public_views.sql
    20261218120300_lockdown_grant_applications_rls.sql
    20261218120400_pilot_budget_caps.sql

against a throwaway PostgreSQL 16 cluster started from local binaries.  The
suite skips cleanly (``pytest.skip``) when no local Postgres install is found,
so it is safe inside a serial full-suite run.

What is proven here
-------------------
1.  Clean replay of 120000 -> 120100 -> 120200 -> 120300, plus an idempotent
    re-replay of 120000 -> 120100 -> 120200.  The §1,000 pilot-budget delta
    (120400) is replayed on top of a populated database too.
2.  Legacy-populated replay: pre-existing ``paid`` / ``awaiting_wallet`` /
    ``rejected`` SOL rows survive untouched as ``grant_mode='legacy_sol'``.
3.  A *real* multi-connection concurrency race: 6 simultaneous
    ``reserve_compute_session`` calls against a $100 daily cap can never
    reserve more than $100 in total; a double-start for one artist yields
    exactly one live session.
4.  Solvency and exactly-once accounting: a zero treasury rejects credit
    issuance and reservation; finished spend is not re-spendable; provisional
    meter ticks retire the billed part of the pool reservation so net debits
    plus live reservations never double-count the daily cap.
5.  Meter/finalize race: a provisional tick to T+120s followed by an
    authoritative finalize at T+60s emits a positive ``reconciliation_adj``
    returning the exact overcharge; a second finalize is a no-op; and
    ``fail_compute_session`` refuses a ``running`` session.
6.  Disabled-guild settlement bypass: flipping ``write_enabled`` to FALSE
    mid-session blocks new reservations/re-ups but still allows metering and
    finalization; the ``app.compute_settlement_bypass`` GUC never leaks out of
    the RPC; an untrusted role cannot spoof it.
7.  Public view security under ``SET ROLE anon``: the views work on populated
    rows, redact ``reasoning``, hide non-public statuses, expose Solana
    settlement detail only for legacy grants, never fan out, pin the BNDC pool
    row deterministically, and after 120300 anon is denied on the base table.

Every fixture is torn down in a ``finally`` block, and each test drops its own
database with ``WITH (FORCE)``, so no stray postmasters or ``/tmp`` data
directories are left behind.
"""

from __future__ import annotations

import concurrent.futures
import glob
import os
import re
import shutil
import socket
import subprocess
import tempfile
import threading
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

psycopg2 = pytest.importorskip("psycopg2")

# --------------------------------------------------------------------------
# Locations
# --------------------------------------------------------------------------

MIGRATION_FILES = [
    "20261218120000_compute_grants_schema.sql",
    "20261218120100_compute_grants_rpcs.sql",
    "20261218120200_compute_grants_public_views.sql",
    "20261218120300_lockdown_grant_applications_rls.sql",
    "20261218120400_pilot_budget_caps.sql",
]

# The §1,000 pilot-budget delta on its own, for idempotent re-application.
PILOT_MIGRATION = "20261218120400_pilot_budget_caps.sql"

BNDC_GUILD_ID = 1076117621407223829

_USD = 1_000_000  # micro-USD per USD


def _find_migrations_dir() -> Path | None:
    """Locate the Supabase migrations directory holding the 120000-120300 files."""
    candidates: list[Path] = []
    env = os.environ.get("COMPUTE_MIGRATIONS_DIR") or os.environ.get("SUPABASE_MIGRATIONS_DIR")
    if env:
        candidates.append(Path(env))
    here = Path(__file__).resolve()
    for root in here.parents:
        candidates.append(root / "supabase" / "migrations")
        candidates.append(root / "banodoco-workspace" / "supabase" / "migrations")
        candidates.append(root / "banodoco-workspace-direct-invite" / "supabase" / "migrations")
        candidates.append(root / "wt-banodoco-workspace" / "supabase" / "migrations")
    candidates.append(Path("/tmp/wt-banodoco-workspace/supabase/migrations"))
    candidates.append(Path.home() / "Documents" / "banodoco-workspace-direct-invite" / "supabase" / "migrations")
    for cand in candidates:
        if all((cand / name).is_file() for name in MIGRATION_FILES):
            return cand
    return None


def _discover_pg_bin() -> Path | None:
    """Return a bin dir containing initdb/pg_ctl/psql, preferring Postgres 16."""
    candidates: list[Path] = []
    env = os.environ.get("PG_BIN")
    if env:
        candidates.append(Path(env))
    for exe in ("initdb", "pg_ctl", "psql"):
        found = shutil.which(exe)
        if found:
            candidates.append(Path(found).resolve().parent)
    for pattern in (
        "/Library/PostgreSQL/*/bin",
        "/opt/homebrew/opt/postgresql@*/bin",
        "/usr/local/opt/postgresql@*/bin",
        "/Applications/Postgres.app/Contents/Versions/*/bin",
        "/usr/lib/postgresql/*/bin",
        "/opt/homebrew/bin",
        "/usr/local/bin",
    ):
        candidates.extend(Path(p) for p in sorted(glob.glob(pattern), reverse=True))

    seen: set[str] = set()
    usable: list[Path] = []
    for cand in candidates:
        key = str(cand)
        if key in seen:
            continue
        seen.add(key)
        if all((cand / exe).exists() for exe in ("initdb", "pg_ctl", "psql")):
            usable.append(cand)
    if not usable:
        return None

    def rank(path: Path) -> tuple[int, int]:
        match = re.search(r"(\d+)(?:\.\d+)?/bin$", str(path))
        major = int(match.group(1)) if match else 0
        if major == 16:
            return (0, 0)
        if major > 16:
            return (1, major)
        return (2, major)

    usable.sort(key=rank)
    return usable[0]


def _free_port() -> int:
    sock = socket.socket()
    try:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])
    finally:
        sock.close()


# --------------------------------------------------------------------------
# Throwaway cluster
# --------------------------------------------------------------------------


class PgCluster:
    """A single-purpose PostgreSQL 16 cluster running on a unix socket."""

    def __init__(self, bin_dir: Path, root: Path) -> None:
        self.bin_dir = bin_dir
        self.root = root
        self.data_dir = root / "data"
        self.sock_dir = root / "sock"
        self.log_file = root / "postgres.log"
        self.port = _free_port()

    # -- lifecycle ---------------------------------------------------------

    def start(self) -> None:
        self.sock_dir.mkdir(parents=True, exist_ok=True)
        initdb = subprocess.run(
            [
                str(self.bin_dir / "initdb"),
                "-D",
                str(self.data_dir),
                "-U",
                "postgres",
                "-A",
                "trust",
                "--encoding=UTF8",
                "--no-locale",
            ],
            capture_output=True,
            text=True,
        )
        if initdb.returncode != 0:
            raise RuntimeError(f"initdb failed:\n{initdb.stdout}\n{initdb.stderr}")

        options = (
            f"-k {self.sock_dir} -p {self.port} "
            "-c listen_addresses= "
            "-c fsync=off -c full_page_writes=off -c synchronous_commit=off "
            "-c max_connections=64"
        )
        start = subprocess.run(
            [
                str(self.bin_dir / "pg_ctl"),
                "-D",
                str(self.data_dir),
                "-l",
                str(self.log_file),
                "-o",
                options,
                "-w",
                "-t",
                "90",
                "start",
            ],
            capture_output=True,
            text=True,
        )
        if start.returncode != 0:
            log = ""
            if self.log_file.exists():
                log = self.log_file.read_text(errors="replace")[-4000:]
            raise RuntimeError(f"pg_ctl start failed:\n{start.stdout}\n{start.stderr}\n{log}")

        self.ensure_roles()

    def stop(self) -> None:
        if self.data_dir.exists():
            subprocess.run(
                [
                    str(self.bin_dir / "pg_ctl"),
                    "-D",
                    str(self.data_dir),
                    "-m",
                    "immediate",
                    "-w",
                    "-t",
                    "30",
                    "stop",
                ],
                capture_output=True,
                text=True,
            )

    # -- helpers -----------------------------------------------------------

    def connect(self, dbname: str = "postgres", autocommit: bool = True):
        conn = psycopg2.connect(
            host=str(self.sock_dir),
            port=self.port,
            user="postgres",
            dbname=dbname,
            connect_timeout=20,
        )
        conn.autocommit = autocommit
        return conn

    def psql(self, dbname: str, *args: str) -> subprocess.CompletedProcess:
        cmd = [
            str(self.bin_dir / "psql"),
            "-X",
            "-q",
            "-v",
            "ON_ERROR_STOP=1",
            "-h",
            str(self.sock_dir),
            "-p",
            str(self.port),
            "-U",
            "postgres",
            "-d",
            dbname,
            *args,
        ]
        return subprocess.run(cmd, capture_output=True, text=True)

    def ensure_roles(self) -> None:
        conn = self.connect()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    DO $$
                    BEGIN
                        IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'anon') THEN
                            CREATE ROLE anon NOLOGIN;
                        END IF;
                        IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'authenticated') THEN
                            CREATE ROLE authenticated NOLOGIN;
                        END IF;
                        IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'service_role') THEN
                            CREATE ROLE service_role NOLOGIN;
                        END IF;
                        IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'compute_untrusted') THEN
                            CREATE ROLE compute_untrusted NOLOGIN;
                        END IF;
                        -- A role that IS a member of service_role: the trusted
                        -- half of the settlement-bypass authority check.
                        IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'compute_trusted') THEN
                            CREATE ROLE compute_trusted NOLOGIN;
                        END IF;
                    END $$;
                    """
                )
                cur.execute("GRANT service_role TO compute_trusted")
        finally:
            conn.close()


@pytest.fixture(scope="module")
def pg_cluster():
    bin_dir = _discover_pg_bin()
    if bin_dir is None:
        pytest.skip(
            "No local PostgreSQL binaries (initdb/pg_ctl/psql) found; "
            "install PostgreSQL 16 to run the ArtCompute migration suite"
        )
    root = Path(tempfile.mkdtemp(prefix="pg_compute_"))
    cluster = PgCluster(bin_dir, root)
    try:
        cluster.start()
    except Exception:
        shutil.rmtree(root, ignore_errors=True)
        raise
    try:
        yield cluster
    finally:
        try:
            cluster.stop()
        finally:
            shutil.rmtree(root, ignore_errors=True)


@pytest.fixture
def db(pg_cluster):
    """A fresh database with the faithful pre-120000 base schema."""
    name = f"w4a_{uuid.uuid4().hex[:14]}"
    admin = pg_cluster.connect("postgres")
    try:
        with admin.cursor() as cur:
            cur.execute(f'CREATE DATABASE "{name}"')
    finally:
        admin.close()

    conn = pg_cluster.connect(name)
    try:
        _bootstrap_base_schema(conn)
        yield conn
    finally:
        conn.close()
        admin = pg_cluster.connect("postgres")
        try:
            with admin.cursor() as cur:
                cur.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
        finally:
            admin.close()


# --------------------------------------------------------------------------
# Base schema (mirrors the pre-existing migrations the 120000 slice builds on)
# --------------------------------------------------------------------------

_BASE_SCHEMA_SQL = """
CREATE TABLE public.server_config (
    guild_id      BIGINT PRIMARY KEY,
    guild_name    TEXT,
    enabled       BOOLEAN DEFAULT TRUE,
    write_enabled BOOLEAN NOT NULL DEFAULT FALSE,
    solana_wallet TEXT
);
ALTER TABLE public.server_config ENABLE ROW LEVEL SECURITY;
CREATE POLICY "Allow service role full access on server_config"
    ON public.server_config FOR ALL USING (true) WITH CHECK (true);

CREATE TABLE public.members (
    member_id         BIGINT PRIMARY KEY,
    username          TEXT NOT NULL,
    global_name       TEXT,
    discriminator     TEXT,
    avatar_url        TEXT,
    stored_avatar_url TEXT,
    updated_at        TIMESTAMPTZ DEFAULT now()
);
ALTER TABLE public.members ENABLE ROW LEVEL SECURITY;

CREATE TABLE public.grant_applications (
    id              SERIAL PRIMARY KEY,
    guild_id        BIGINT NOT NULL REFERENCES public.server_config(guild_id),
    thread_id       BIGINT NOT NULL UNIQUE,
    applicant_id    BIGINT NOT NULL,
    status          TEXT NOT NULL DEFAULT 'reviewing',
    gpu_type        TEXT,
    recommended_hours NUMERIC,
    gpu_rate_usd    NUMERIC,
    total_cost_usd  NUMERIC,
    sol_amount      NUMERIC,
    sol_price_usd   NUMERIC,
    wallet_address  TEXT,
    tx_signature    TEXT,
    llm_assessment  TEXT,
    thread_content  TEXT,
    payment_status  TEXT NOT NULL DEFAULT 'none',
    attachment_urls JSONB DEFAULT '[]'::jsonb,
    created_at      TIMESTAMPTZ DEFAULT now(),
    approved_at     TIMESTAMPTZ,
    paid_at         TIMESTAMPTZ,
    rejected_at     TIMESTAMPTZ
);
ALTER TABLE public.grant_applications ENABLE ROW LEVEL SECURITY;

-- Mirrors 20260309300000_fix_grants_rls.sql: the world-readable policy that
-- 120300 later drops.
CREATE POLICY "Allow public read access to grant_applications"
    ON public.grant_applications FOR SELECT USING (true);
GRANT SELECT ON public.grant_applications TO anon, authenticated;
GRANT ALL ON public.grant_applications TO service_role;
GRANT USAGE, SELECT ON SEQUENCE public.grant_applications_id_seq
    TO service_role, anon, authenticated;

-- Pre-120000 guild-write guard, exactly as 20260320170000 installs it.
CREATE OR REPLACE FUNCTION public.enforce_writable_server_guild()
RETURNS TRIGGER AS $fn$
DECLARE
    guild_is_writable BOOLEAN;
BEGIN
    IF NEW.guild_id IS NULL THEN
        RAISE EXCEPTION 'guild_id is required for writes to %', TG_TABLE_NAME;
    END IF;

    SELECT (enabled AND write_enabled)
    INTO guild_is_writable
    FROM public.server_config
    WHERE guild_id = NEW.guild_id;

    IF guild_is_writable IS DISTINCT FROM TRUE THEN
        RAISE EXCEPTION 'Writes are disabled for guild % on table %', NEW.guild_id, TG_TABLE_NAME;
    END IF;

    RETURN NEW;
END;
$fn$ LANGUAGE plpgsql;

CREATE TRIGGER trg_enforce_writable_server_grant_applications
    BEFORE INSERT OR UPDATE ON public.grant_applications
    FOR EACH ROW EXECUTE FUNCTION public.enforce_writable_server_guild();
"""


def _bootstrap_base_schema(conn) -> None:
    with conn.cursor() as cur:
        cur.execute(_BASE_SCHEMA_SQL)


# --------------------------------------------------------------------------
# Query helpers
# --------------------------------------------------------------------------


def apply_migrations(cluster: PgCluster, dbname: str, names=None) -> None:
    migrations_dir = _find_migrations_dir()
    if migrations_dir is None:
        pytest.skip("Sibling banodoco-workspace migrations directory not present")
    files = names if names is not None else MIGRATION_FILES
    file_args: list[str] = []
    for name in files:
        file_args.extend(["-f", str(migrations_dir / name)])
    result = cluster.psql(dbname, *file_args)
    assert result.returncode == 0, (
        f"psql failed applying {files}:\n{result.stdout}\n{result.stderr}"
    )


def fetch_all(conn, sql: str, params=None):
    with conn.cursor() as cur:
        cur.execute(sql, params)
        return cur.fetchall()


def scalar(conn, sql: str, params=None):
    rows = fetch_all(conn, sql, params)
    return rows[0][0] if rows else None


def rpc(conn, fn_name: str, args) -> dict:
    placeholders = ", ".join(["%s"] * len(args))
    with conn.cursor() as cur:
        cur.execute(f"SELECT public.{fn_name}({placeholders})", args)
        return cur.fetchone()[0]


def insert_server_config(
    conn,
    guild_id: int,
    *,
    enabled: bool = True,
    write_enabled: bool = True,
) -> None:
    """Insert only the ``server_config`` row (valid before 120000 is applied)."""
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO public.server_config (guild_id, guild_name, enabled, write_enabled)
            VALUES (%s, %s, %s, %s)
            ON CONFLICT (guild_id) DO UPDATE
                SET enabled = EXCLUDED.enabled,
                    write_enabled = EXCLUDED.write_enabled
            """,
            (guild_id, f"guild-{guild_id}", enabled, write_enabled),
        )


def set_treasury(conn, guild_id: int, treasury_micros: int, daily_cap_micros: int) -> None:
    """Fund the pool and set the daily cap (requires 120000 to be applied)."""
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO public.compute_pool_state (guild_id, treasury_funded_usd_micros)
            VALUES (%s, %s)
            ON CONFLICT (guild_id) DO UPDATE
                SET treasury_funded_usd_micros = EXCLUDED.treasury_funded_usd_micros
            """,
            (guild_id, treasury_micros),
        )
        cur.execute(
            "UPDATE public.server_config SET compute_daily_usd_cap_micros = %s WHERE guild_id = %s",
            (daily_cap_micros, guild_id),
        )


def insert_guild(
    conn,
    guild_id: int,
    *,
    treasury_micros: int = 0,
    daily_cap_micros: int = 100 * _USD,
    enabled: bool = True,
    write_enabled: bool = True,
    solana_wallet: str | None = None,
) -> None:
    """Insert ``server_config`` + funded pool row (requires 120000)."""
    insert_server_config(conn, guild_id, enabled=enabled, write_enabled=write_enabled)
    set_treasury(conn, guild_id, treasury_micros, daily_cap_micros)
    if solana_wallet is not None:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE public.server_config SET solana_donation_wallet = %s WHERE guild_id = %s",
                (solana_wallet, guild_id),
            )


def insert_grant(
    conn,
    *,
    guild_id: int,
    thread_id: int,
    applicant_id: int,
    status: str = "active",
    grant_mode: str = "modal_compute",
    credit_micros: int | None = None,
    sol_amount: float | None = None,
    tx_signature: str | None = None,
    llm_assessment: str | None = None,
    gpu_rate_usd: float | None = None,
    recommended_hours: float | None = None,
) -> int:
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO public.grant_applications (
                guild_id, thread_id, applicant_id, status, grant_mode,
                initial_credit_usd_micros, sol_amount, tx_signature,
                llm_assessment, gpu_rate_usd, recommended_hours
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            RETURNING id
            """,
            (
                guild_id,
                thread_id,
                applicant_id,
                status,
                grant_mode,
                credit_micros,
                sol_amount,
                tx_signature,
                llm_assessment,
                gpu_rate_usd,
                recommended_hours,
            ),
        )
        return cur.fetchone()[0]


def insert_legacy_grant(
    conn,
    *,
    guild_id: int,
    thread_id: int,
    applicant_id: int,
    status: str,
    sol_amount: float | None = None,
    tx_signature: str | None = None,
    llm_assessment: str | None = None,
) -> int:
    """Insert a grant using only pre-120000 columns (no ``grant_mode`` yet)."""
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO public.grant_applications (
                guild_id, thread_id, applicant_id, status, sol_amount,
                tx_signature, llm_assessment
            ) VALUES (%s, %s, %s, %s, %s, %s, %s)
            RETURNING id
            """,
            (guild_id, thread_id, applicant_id, status, sol_amount, tx_signature, llm_assessment),
        )
        return cur.fetchone()[0]


def activate_session(conn, session_id: int, started_at: datetime, deadline_at: datetime) -> dict:
    return rpc(
        conn,
        "activate_compute_session",
        (session_id, "ssh.example", 22, "fp", "hk", started_at, deadline_at),
    )


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


# ==========================================================================
# 1. Clean replay + idempotent re-replay
# ==========================================================================


def test_clean_replay_and_idempotent_rereplay(pg_cluster, db):
    apply_migrations(pg_cluster, db.info.dbname)
    for _ in range(2):
        apply_migrations(
            pg_cluster,
            db.info.dbname,
            MIGRATION_FILES[:3],  # 120000 -> 120100 -> 120200
        )

    # RPCs exist and are owned by postgres (SECURITY DEFINER).
    rpc_names = {
        "approve_initial_modal_grant",
        "reserve_compute_session",
        "bind_compute_sandbox",
        "activate_compute_session",
        "fail_compute_session",
        "_settle_session_to",
        "meter_compute_session",
        "mark_session_warning_sent",
        "finalize_compute_session",
        "submit_compute_reup",
        "resolve_admin_reup",
        "record_treasury_conversion",
    }
    found = {
        row[0]
        for row in fetch_all(
            db,
            """
            SELECT p.proname
              FROM pg_proc p
              JOIN pg_namespace n ON n.oid = p.pronamespace
             WHERE n.nspname = 'public' AND p.proname = ANY(%s)
            """,
            (list(rpc_names),),
        )
    }
    assert found == rpc_names

    for table in (
        "compute_pool_state",
        "compute_accounts",
        "compute_reup_requests",
        "compute_sessions",
        "compute_ledger",
        "grant_delivery_updates",
    ):
        assert (
            scalar(db, "SELECT to_regclass(%s) IS NOT NULL", (f"public.{table}",)) is True
        ), f"missing relation public.{table}"

    for view in ("public_grants_view", "public_pool_view"):
        assert (
            scalar(
                db,
                "SELECT c.relkind = 'v' FROM pg_class c "
                "JOIN pg_namespace n ON n.oid = c.relnamespace "
                "WHERE n.nspname = 'public' AND c.relname = %s",
                (view,),
            )
            is True
        ), f"missing view public.{view}"

    # The public read grants survive the replay.
    for role in ("anon", "authenticated"):
        assert scalar(
            db,
            "SELECT has_table_privilege(%s, 'public.public_grants_view', 'SELECT')",
            (role,),
        )
        assert scalar(
            db,
            "SELECT has_function_privilege(%s, 'public.redact_grant_assessment(text)', 'EXECUTE')",
            (role,),
        )


# ==========================================================================
# 2. Legacy-populated replay
# ==========================================================================


def test_legacy_rows_survive_replay_as_legacy_sol(pg_cluster, db):
    # The guild must exist (and be writable) before the additive replay, but the
    # compute_pool_state table does not exist until 120000 runs.
    insert_server_config(db, BNDC_GUILD_ID, write_enabled=True)

    legacy = {
        "paid": insert_legacy_grant(
            db,
            guild_id=BNDC_GUILD_ID,
            thread_id=9001,
            applicant_id=501,
            status="paid",
            sol_amount=1.5,
            tx_signature="SIG-PAID",
            llm_assessment='{"response": "paid response", "reasoning": "PAID-SECRET"}',
        ),
        "awaiting_wallet": insert_legacy_grant(
            db,
            guild_id=BNDC_GUILD_ID,
            thread_id=9002,
            applicant_id=502,
            status="awaiting_wallet",
            sol_amount=2.25,
            tx_signature="SIG-AWAITING",
            llm_assessment='{"response": "awaiting response", "reasoning": "AWAITING-SECRET"}',
        ),
        "rejected": insert_legacy_grant(
            db,
            guild_id=BNDC_GUILD_ID,
            thread_id=9003,
            applicant_id=503,
            status="rejected",
            sol_amount=0.5,
            tx_signature="SIG-REJECTED",
        ),
    }
    before = {
        row[0]: row
        for row in fetch_all(
            db,
            """
            SELECT id, status, sol_amount, tx_signature, llm_assessment
              FROM public.grant_applications
             ORDER BY id
            """,
        )
    }

    apply_migrations(pg_cluster, db.info.dbname)
    set_treasury(db, BNDC_GUILD_ID, 100 * _USD, 100 * _USD)

    after = {
        row[0]: row
        for row in fetch_all(
            db,
            """
            SELECT id, status, sol_amount, tx_signature, llm_assessment
              FROM public.grant_applications
             ORDER BY id
            """,
        )
    }
    assert set(after) == set(before)
    for grant_id, row in before.items():
        assert after[grant_id] == row, "legacy row mutated by the replay"

    # New columns land with safe defaults and never touch legacy data.
    defaults = fetch_all(
        db,
        """
        SELECT grant_mode, initial_credit_usd_micros, auto_reup_used_usd_micros,
               admin_reup_used_usd_micros, compute_spent_usd_micros
          FROM public.grant_applications
         ORDER BY id
        """,
    )
    assert defaults == [("legacy_sol", None, 0, 0, 0)] * 3

    # All three legacy statuses are inside the new CHECK, so it validates cleanly.
    assert scalar(
        db,
        """
        SELECT convalidated
          FROM pg_constraint
         WHERE conrelid = 'public.grant_applications'::regclass
           AND conname = 'grant_applications_status_check'
        """,
    ) is True

    # ...and the public view shows the settleable ones but hides `rejected`.
    visible = {
        row[0]
        for row in fetch_all(db, "SELECT id::bigint FROM public.public_grants_view")
    }
    assert legacy["paid"] in visible
    assert legacy["awaiting_wallet"] in visible
    assert legacy["rejected"] not in visible


# ==========================================================================
# 3. Real concurrency race
# ==========================================================================


def _run_concurrent(cluster, dbname: str, calls):
    """Run one RPC per thread, released simultaneously, on private connections."""
    barrier = threading.Barrier(len(calls), timeout=60)

    def worker(fn_name, args):
        conn = cluster.connect(dbname)
        try:
            barrier.wait()
            return rpc(conn, fn_name, args)
        finally:
            conn.close()

    with concurrent.futures.ThreadPoolExecutor(max_workers=len(calls)) as pool:
        futures = [pool.submit(worker, fn, args) for fn, args in calls]
        return [f.result(timeout=120) for f in futures]


def test_concurrent_reservations_never_exceed_daily_cap(pg_cluster, db):
    apply_migrations(pg_cluster, db.info.dbname)

    cap = 100 * _USD
    rate = 1_000  # micro-USD/s == $0.001/s
    per_session_max = 86_400 * rate  # 86.4e6 == $86.40
    insert_guild(db, BNDC_GUILD_ID, treasury_micros=10_000 * _USD, daily_cap_micros=cap)

    grants = []
    for i in range(6):
        user = 700 + i
        grant_id = insert_grant(
            db,
            guild_id=BNDC_GUILD_ID,
            thread_id=7000 + i,
            applicant_id=user,
            credit_micros=100 * _USD,
        )
        grants.append((grant_id, user))

    calls = [
        (
            "reserve_compute_session",
            (BNDC_GUILD_ID, grant_id, user, "H100", "img:latest", rate, False, 420),
        )
        for grant_id, user in grants
    ]
    results = _run_concurrent(pg_cluster, db.info.dbname, calls)

    winners = [r for r in results if r["ok"]]
    losers = [r for r in results if not r["ok"]]

    # The completed order is non-deterministic, but the totals are not: the
    # first winner takes the whole per-session ceiling and the second takes the
    # exact remainder.
    reserved_sum = sum(r["reserved_usd_micros"] for r in winners)
    assert reserved_sum <= cap, f"reserved {reserved_sum} exceeds the ${cap / _USD} cap"
    assert reserved_sum == cap, "serialized reservations should consume the cap exactly"

    # The race is real: the losers lost on the daily cap, not on some other gate.
    assert {r["error"] for r in losers} == {"daily_cap_exceeded"}
    assert len(winners) == 2
    assert sorted(r["reserved_usd_micros"] for r in winners) == sorted(
        [per_session_max, cap - per_session_max]
    )

    pool_active = scalar(
        db,
        "SELECT active_reserved_usd_micros FROM public.compute_pool_state WHERE guild_id = %s",
        (BNDC_GUILD_ID,),
    )
    assert pool_active == reserved_sum == cap

    live = scalar(
        db,
        """
        SELECT count(*)
          FROM public.compute_sessions
         WHERE guild_id = %s AND state IN ('provisioning', 'running', 'stopping')
        """,
        (BNDC_GUILD_ID,),
    )
    assert live == 2


def test_double_start_same_user_yields_single_active_session(pg_cluster, db):
    apply_migrations(pg_cluster, db.info.dbname)

    rate = 1_000
    insert_guild(db, BNDC_GUILD_ID, treasury_micros=10_000 * _USD, daily_cap_micros=100 * _USD)
    user = 811
    grant_id = insert_grant(
        db,
        guild_id=BNDC_GUILD_ID,
        thread_id=8101,
        applicant_id=user,
        credit_micros=100 * _USD,
    )

    calls = [
        (
            "reserve_compute_session",
            (BNDC_GUILD_ID, grant_id, user, "H100", "img:latest", rate, False, 420),
        )
        for _ in range(6)
    ]
    results = _run_concurrent(pg_cluster, db.info.dbname, calls)

    winners = [r for r in results if r["ok"]]
    assert len(winners) == 1
    assert {r["error"] for r in results if not r["ok"]} == {"active_session_exists"}

    sessions = fetch_all(
        db,
        """
        SELECT id, state, reserved_usd_micros
          FROM public.compute_sessions
         WHERE guild_id = %s AND discord_user_id = %s
        """,
        (BNDC_GUILD_ID, user),
    )
    assert len(sessions) == 1
    assert sessions[0][1] == "provisioning"
    assert sessions[0][2] == winners[0]["reserved_usd_micros"]

    pool_active = scalar(
        db,
        "SELECT active_reserved_usd_micros FROM public.compute_pool_state WHERE guild_id = %s",
        (BNDC_GUILD_ID,),
    )
    assert pool_active == sessions[0][2]


# ==========================================================================
# 4. Solvency + exactly-once accounting
# ==========================================================================


def test_zero_treasury_rejects_credit_and_reservation(pg_cluster, db):
    apply_migrations(pg_cluster, db.info.dbname)

    insert_guild(db, BNDC_GUILD_ID, treasury_micros=0)
    # A legacy application the treasury cannot fund.
    thread_id = 9500
    insert_grant(
        db,
        guild_id=BNDC_GUILD_ID,
        thread_id=thread_id,
        applicant_id=601,
        status="paid",
        grant_mode="legacy_sol",
        sol_amount=1.0,
        tx_signature="SIG-ZERO",
    )
    # A modal_compute grant with ledger credit but no treasury cash behind it.
    grant_id = insert_grant(
        db,
        guild_id=BNDC_GUILD_ID,
        thread_id=9501,
        applicant_id=602,
        credit_micros=100 * _USD,
    )

    approve = rpc(
        db,
        "approve_initial_modal_grant",
        (BNDC_GUILD_ID, thread_id, "H100", 10, 10 * _USD, 999),
    )
    assert approve["ok"] is False
    assert approve["error"] == "pool_insufficient_funds"

    reserve = rpc(
        db,
        "reserve_compute_session",
        (BNDC_GUILD_ID, grant_id, 602, "H100", "img:latest", 1_000, False, 420),
    )
    assert reserve["ok"] is False
    assert reserve["error"] == "pool_insufficient_funds"

    assert scalar(db, "SELECT count(*) FROM public.compute_sessions") == 0
    assert scalar(
        db, "SELECT count(*) FROM public.compute_ledger WHERE entry_type = 'initial_grant'"
    ) == 0


def test_finished_spend_is_not_respendable(pg_cluster, db):
    apply_migrations(pg_cluster, db.info.dbname)

    rate = 1_000
    big_cap = 1_000_000 * _USD
    treasury = 100 * _USD
    insert_guild(db, BNDC_GUILD_ID, treasury_micros=treasury, daily_cap_micros=big_cap)

    def new_grant(thread_id: int, user: int) -> int:
        return insert_grant(
            db,
            guild_id=BNDC_GUILD_ID,
            thread_id=thread_id,
            applicant_id=user,
            credit_micros=100 * _USD,
        )

    grant_a = new_grant(9601, 701)
    res_a = rpc(
        db,
        "reserve_compute_session",
        (BNDC_GUILD_ID, grant_a, 701, "H100", "img:latest", rate, False, 420),
    )
    assert res_a["ok"] is True

    t0 = utc_now() - timedelta(seconds=60_000)
    assert activate_session(db, res_a["session_id"], t0, t0 + timedelta(seconds=50_000))["ok"]
    fin_a = rpc(
        db,
        "finalize_compute_session",
        (res_a["session_id"], t0 + timedelta(seconds=50_000), "done"),
    )
    assert fin_a["ok"] is True
    assert fin_a["delta_usd_micros"] == 50_000 * rate  # exactly $50 spent

    assert scalar(
        db,
        "SELECT COALESCE(SUM(amount_usd_micros), 0) FROM public.compute_ledger "
        "WHERE entry_type = 'session_debit'",
    ) == 50 * _USD
    assert scalar(
        db,
        "SELECT active_reserved_usd_micros FROM public.compute_pool_state WHERE guild_id = %s",
        (BNDC_GUILD_ID,),
    ) == 0

    # Only the unspent $50 of the original treasury can still be reserved.
    grant_b = new_grant(9602, 702)
    res_b = rpc(
        db,
        "reserve_compute_session",
        (BNDC_GUILD_ID, grant_b, 702, "H100", "img:latest", rate, False, 420),
    )
    assert res_b["ok"] is True, res_b
    assert res_b["reserved_usd_micros"] == 50 * _USD

    # Finish B too: the pool is now fully spent...
    assert activate_session(db, res_b["session_id"], t0, t0 + timedelta(seconds=50_000))["ok"]
    assert rpc(
        db,
        "finalize_compute_session",
        (res_b["session_id"], t0 + timedelta(seconds=50_000), "done"),
    )["ok"]

    # ...so a third reservation finds zero unspent cash and is refused even
    # though the daily cap is effectively infinite.
    grant_c = new_grant(9603, 703)
    res_c = rpc(
        db,
        "reserve_compute_session",
        (BNDC_GUILD_ID, grant_c, 703, "H100", "img:latest", rate, False, 420),
    )
    assert res_c["ok"] is False
    assert res_c["error"] == "pool_insufficient_funds"

    assert scalar(
        db,
        "SELECT COALESCE(SUM(amount_usd_micros), 0) FROM public.compute_ledger "
        "WHERE entry_type = 'session_debit'",
    ) == treasury


def test_provisional_ticks_do_not_double_count_the_daily_cap(pg_cluster, db):
    apply_migrations(pg_cluster, db.info.dbname)

    rate = 1_000
    cap = 100 * _USD
    insert_guild(db, BNDC_GUILD_ID, treasury_micros=200 * _USD, daily_cap_micros=cap)

    def new_grant(thread_id: int, user: int, credit: int) -> int:
        return insert_grant(
            db,
            guild_id=BNDC_GUILD_ID,
            thread_id=thread_id,
            applicant_id=user,
            credit_micros=credit,
        )

    # A reserves $40, B reserves $20 -> $60 live, $40 headroom.
    grant_a = new_grant(9701, 711, 40 * _USD)
    res_a = rpc(
        db, "reserve_compute_session", (BNDC_GUILD_ID, grant_a, 711, "H100", "img:latest", rate, False, 420)
    )
    assert res_a["ok"] and res_a["reserved_usd_micros"] == 40 * _USD

    grant_b = new_grant(9702, 712, 20 * _USD)
    res_b = rpc(
        db, "reserve_compute_session", (BNDC_GUILD_ID, grant_b, 712, "H100", "img:latest", rate, False, 420)
    )
    assert res_b["ok"] and res_b["reserved_usd_micros"] == 20 * _USD
    assert scalar(
        db, "SELECT active_reserved_usd_micros FROM public.compute_pool_state WHERE guild_id = %s", (BNDC_GUILD_ID,)
    ) == 60 * _USD

    # Meter B provisionally by exactly $5.  The clamp on the session's own
    # hard deadline makes the billed target exact and jitter-free.
    t0 = utc_now() - timedelta(seconds=20_000)
    assert activate_session(db, res_b["session_id"], t0, t0 + timedelta(seconds=5_000))["ok"]
    tick = rpc(db, "meter_compute_session", (res_b["session_id"], utc_now()))
    assert tick["ok"] is True
    assert tick["delta_usd_micros"] == 5 * _USD

    # The billed $5 left the pool reservation in the same lock, so
    # net debits ($5) + live reservations ($55) == $60 consumed, leaving exactly
    # $40 of the $100 cap.  A double-counting implementation would report $35,
    # and one that retired the whole reservation would report $95.
    assert scalar(
        db, "SELECT active_reserved_usd_micros FROM public.compute_pool_state WHERE guild_id = %s", (BNDC_GUILD_ID,)
    ) == 55 * _USD
    assert scalar(
        db,
        "SELECT COALESCE(SUM(amount_usd_micros), 0) FROM public.compute_ledger "
        "WHERE entry_type = 'session_debit'",
    ) == 5 * _USD

    grant_c = new_grant(9703, 713, 40 * _USD)
    res_c = rpc(
        db, "reserve_compute_session", (BNDC_GUILD_ID, grant_c, 713, "H100", "img:latest", rate, False, 420)
    )
    assert res_c["ok"] is True, res_c
    assert res_c["reserved_usd_micros"] == 40 * _USD

    # Cap is now exactly exhausted; nothing more can be reserved.
    grant_d = new_grant(9704, 714, 100 * _USD)
    res_d = rpc(
        db, "reserve_compute_session", (BNDC_GUILD_ID, grant_d, 714, "H100", "img:latest", rate, False, 420)
    )
    assert res_d["ok"] is False
    assert res_d["error"] == "daily_cap_exceeded"


# ==========================================================================
# 5. Meter/finalize race, refunds, and fail_compute_session
# ==========================================================================


def test_finalize_refunds_overcharge_and_is_idempotent(pg_cluster, db):
    apply_migrations(pg_cluster, db.info.dbname)

    rate = 1_000
    insert_guild(db, BNDC_GUILD_ID, treasury_micros=200 * _USD, daily_cap_micros=10_000 * _USD)
    grant_id = insert_grant(
        db,
        guild_id=BNDC_GUILD_ID,
        thread_id=9801,
        applicant_id=721,
        credit_micros=100 * _USD,
    )

    res = rpc(
        db, "reserve_compute_session", (BNDC_GUILD_ID, grant_id, 721, "H100", "img:latest", rate, False, 420)
    )
    assert res["ok"] is True
    session_id = res["session_id"]

    t0 = utc_now() - timedelta(seconds=200)
    assert activate_session(db, session_id, t0, t0 + timedelta(seconds=80_000))["ok"]

    # Provisional meter run to T+120s.
    tick = rpc(db, "meter_compute_session", (session_id, t0 + timedelta(seconds=120)))
    assert tick["ok"] is True
    assert tick["delta_usd_micros"] == 120 * rate

    # Authoritative finalize says the machine really stopped at T+60s.
    fin = rpc(
        db, "finalize_compute_session", (session_id, t0 + timedelta(seconds=60), "user_stop")
    )
    assert fin["ok"] is True
    assert fin["already_terminated"] is False
    assert fin["final_billed_usd_micros"] == 60 * rate
    assert fin["delta_usd_micros"] == -(60 * rate)

    recon = fetch_all(
        db,
        """
        SELECT amount_usd_micros
          FROM public.compute_ledger
         WHERE session_id = %s AND entry_type = 'reconciliation_adj'
        """,
        (session_id,),
    )
    assert recon == [(60 * rate,)], "the overcharge must be returned as a positive adjustment"

    assert scalar(
        db, "SELECT compute_spent_usd_micros FROM public.grant_applications WHERE id = %s", (grant_id,)
    ) == 60 * rate
    assert scalar(
        db, "SELECT active_reserved_usd_micros FROM public.compute_pool_state WHERE guild_id = %s", (BNDC_GUILD_ID,)
    ) == 0
    assert scalar(db, "SELECT state FROM public.compute_sessions WHERE id = %s", (session_id,)) == "terminated"

    ledger_before = scalar(db, "SELECT count(*) FROM public.compute_ledger")

    # A second finalize is a no-op.
    again = rpc(
        db, "finalize_compute_session", (session_id, t0 + timedelta(seconds=60), "user_stop")
    )
    assert again["ok"] is True
    assert again["already_terminated"] is True
    assert again["delta_usd_micros"] == 0
    assert scalar(db, "SELECT count(*) FROM public.compute_ledger") == ledger_before
    assert scalar(
        db, "SELECT compute_spent_usd_micros FROM public.grant_applications WHERE id = %s", (grant_id,)
    ) == 60 * rate


def test_fail_compute_session_refuses_a_running_session(pg_cluster, db):
    apply_migrations(pg_cluster, db.info.dbname)

    rate = 1_000
    insert_guild(db, BNDC_GUILD_ID, treasury_micros=200 * _USD, daily_cap_micros=10_000 * _USD)
    grant_id = insert_grant(
        db,
        guild_id=BNDC_GUILD_ID,
        thread_id=9811,
        applicant_id=731,
        credit_micros=100 * _USD,
    )

    res = rpc(
        db, "reserve_compute_session", (BNDC_GUILD_ID, grant_id, 731, "H100", "img:latest", rate, False, 420)
    )
    assert res["ok"] is True
    session_id = res["session_id"]

    # A provisioning session may be failed (reservation released).
    stalled = rpc(db, "fail_compute_session", (session_id, "provision_timeout"))
    assert stalled["ok"] is True
    assert stalled["state"] == "failed"
    assert scalar(
        db, "SELECT active_reserved_usd_micros FROM public.compute_pool_state WHERE guild_id = %s", (BNDC_GUILD_ID,)
    ) == 0

    # A started session may not.
    grant_b = insert_grant(
        db,
        guild_id=BNDC_GUILD_ID,
        thread_id=9812,
        applicant_id=732,
        credit_micros=100 * _USD,
    )
    res_b = rpc(
        db, "reserve_compute_session", (BNDC_GUILD_ID, grant_b, 732, "H100", "img:latest", rate, False, 420)
    )
    assert res_b["ok"] is True
    t0 = utc_now() - timedelta(seconds=30)
    assert activate_session(db, res_b["session_id"], t0, t0 + timedelta(seconds=1_000))["ok"]

    refusal = rpc(db, "fail_compute_session", (res_b["session_id"], "oops"))
    assert refusal["ok"] is False
    assert refusal["error"] == "session_already_started_use_finalize"
    assert scalar(db, "SELECT state FROM public.compute_sessions WHERE id = %s", (res_b["session_id"],)) == "running"


# ==========================================================================
# 6. Disabled-guild settlement bypass
# ==========================================================================


def test_disabled_guild_blocks_new_work_but_allows_settlement(pg_cluster, db):
    apply_migrations(pg_cluster, db.info.dbname)

    rate = 1_000
    insert_guild(db, BNDC_GUILD_ID, treasury_micros=200 * _USD, daily_cap_micros=100 * _USD)

    grant_a = insert_grant(
        db, guild_id=BNDC_GUILD_ID, thread_id=9901, applicant_id=741, credit_micros=100 * _USD
    )
    res_a = rpc(
        db, "reserve_compute_session", (BNDC_GUILD_ID, grant_a, 741, "H100", "img:latest", rate, False, 420)
    )
    assert res_a["ok"] is True
    t0 = utc_now() - timedelta(seconds=100)
    assert activate_session(db, res_a["session_id"], t0, t0 + timedelta(seconds=50_000))["ok"]

    # A second application exists before the guild is switched off, so the
    # refusal below is the RPC's writability gate rather than the write trigger.
    grant_b = insert_grant(
        db, guild_id=BNDC_GUILD_ID, thread_id=9902, applicant_id=742, credit_micros=100 * _USD
    )

    # The guild is switched off mid-session.
    with db.cursor() as cur:
        cur.execute(
            "UPDATE public.server_config SET write_enabled = FALSE WHERE guild_id = %s",
            (BNDC_GUILD_ID,),
        )

    # New work is refused...
    blocked_reserve = rpc(
        db, "reserve_compute_session", (BNDC_GUILD_ID, grant_b, 742, "H100", "img:latest", rate, False, 420)
    )
    assert blocked_reserve["ok"] is False and blocked_reserve["error"] == "guild_not_writable"

    blocked_reup = rpc(
        db,
        "submit_compute_reup",
        (BNDC_GUILD_ID, 9902, 777, 742, "H100", 1, 5 * _USD, None, True),
    )
    assert blocked_reup["ok"] is False and blocked_reup["error"] == "guild_not_writable"

    blocked_treasury = rpc(
        db, "record_treasury_conversion", (BNDC_GUILD_ID, "SIG-DISABLED", 1.0, 10 * _USD, 1)
    )
    assert blocked_treasury["ok"] is False and blocked_treasury["error"] == "guild_not_writable"

    # ...but closing out the running session still works.
    tick = rpc(db, "meter_compute_session", (res_a["session_id"], t0 + timedelta(seconds=50)))
    assert tick["ok"] is True, tick
    assert tick["delta_usd_micros"] == 50 * rate

    assert _setting(db, "app.compute_settlement_bypass") in ("", None)

    fin = rpc(
        db, "finalize_compute_session", (res_a["session_id"], t0 + timedelta(seconds=50), "guild_off")
    )
    assert fin["ok"] is True, fin
    assert fin["already_terminated"] is False

    # The bypass never leaked out of the RPC.
    assert _setting(db, "app.compute_settlement_bypass") in ("", None)
    assert scalar(
        db, "SELECT state FROM public.compute_sessions WHERE id = %s", (res_a["session_id"],)
    ) == "terminated"


def _setting(conn, name: str):
    return scalar(conn, "SELECT current_setting(%s, true)", (name,))


def test_untrusted_role_cannot_spoof_the_settlement_bypass(pg_cluster, db):
    apply_migrations(pg_cluster, db.info.dbname)

    # Fund the pool while the guild is still writable, then disable it: the
    # pool row itself is guarded by the same trigger.
    insert_guild(db, BNDC_GUILD_ID, treasury_micros=10 * _USD)
    with db.cursor() as cur:
        cur.execute(
            "UPDATE public.server_config SET write_enabled = FALSE WHERE guild_id = %s",
            (BNDC_GUILD_ID,),
        )
        cur.execute(
            "SELECT enabled, write_enabled FROM public.server_config WHERE guild_id = %s",
            (BNDC_GUILD_ID,),
        )
        assert cur.fetchone() == (True, False)

    # A probe relation whose bare table name is in the bypass allow-list, with
    # the real trigger attached.  `SELECT` on server_config is granted so the
    # statement actually reaches the trigger's *authority* check instead of
    # stopping at a privilege error.
    with db.cursor() as cur:
        cur.execute("CREATE SCHEMA probe")
        cur.execute("CREATE TABLE probe.compute_sessions (guild_id BIGINT NOT NULL)")
        cur.execute(
            "CREATE TRIGGER trg_probe BEFORE INSERT OR UPDATE ON probe.compute_sessions "
            "FOR EACH ROW EXECUTE FUNCTION public.enforce_writable_server_guild()"
        )
        for role in ("compute_untrusted", "compute_trusted"):
            cur.execute(f"GRANT USAGE ON SCHEMA probe TO {role}")
            cur.execute(f"GRANT INSERT ON probe.compute_sessions TO {role}")
            cur.execute(f"GRANT SELECT ON public.server_config TO {role}")

    def probe_insert_as(role: str | None):
        with db.cursor() as cur:
            if role is not None:
                cur.execute(f"SET ROLE {role}")
            cur.execute("SELECT set_config('app.compute_settlement_bypass', 'on', false)")
            try:
                cur.execute(
                    "INSERT INTO probe.compute_sessions (guild_id) VALUES (%s)", (BNDC_GUILD_ID,)
                )
                return None
            except psycopg2.Error as exc:
                return str(exc)
            finally:
                cur.execute("RESET ROLE")

    # Positive control 1: postgres is a trusted settlement principal.
    assert probe_insert_as(None) is None
    # Positive control 2: a member of service_role is trusted on the strength
    # of the *role*, not merely the table name.
    assert probe_insert_as("compute_trusted") is None

    # The untrusted role can set the GUC (custom settings need no privilege)
    # but it buys no authority.
    error = probe_insert_as("compute_untrusted")
    assert error is not None, "an untrusted role spoofed the settlement bypass"
    assert "Writes are disabled" in error

    # Sanity: the roles really do differ in service_role membership.
    assert scalar(
        db, "SELECT pg_has_role('compute_untrusted', 'service_role', 'MEMBER')"
    ) is False
    assert scalar(
        db, "SELECT pg_has_role('compute_trusted', 'service_role', 'MEMBER')"
    ) is True
    # ...and that the two probe writes left exactly one row behind.
    assert scalar(db, "SELECT count(*) FROM probe.compute_sessions") == 2


# ==========================================================================
# 7. Public view security
# ==========================================================================


_LLM_PAID = '{"response": "Your grant was approved.", "reasoning": "PAID-REASONING-SECRET"}'


def _populate_public_surface(db):
    """Two guilds, public + private grants, with deliberate 1:N fanout bait."""
    insert_guild(
        db,
        BNDC_GUILD_ID,
        treasury_micros=500 * _USD,
        solana_wallet="BNDC-DONATION-WALLET",
    )
    insert_guild(
        db,
        42,
        treasury_micros=10 * _USD,
        solana_wallet="OTHER-DONATION-WALLET",
    )

    with db.cursor() as cur:
        cur.execute(
            "INSERT INTO public.members (member_id, username, global_name, avatar_url, stored_avatar_url) "
            "VALUES (%s, %s, %s, %s, %s)",
            (801, "artist", "The Artist", "http://a/1.png", "http://s/1.png"),
        )

    paid_id = insert_grant(
        db,
        guild_id=BNDC_GUILD_ID,
        thread_id=10001,
        applicant_id=801,
        status="paid",
        grant_mode="legacy_sol",
        sol_amount=1.25,
        tx_signature="PAID-TX-SIG",
        llm_assessment=_LLM_PAID,
        gpu_rate_usd=5.814,
        recommended_hours=4,
    )
    modal_id = insert_grant(
        db,
        guild_id=BNDC_GUILD_ID,
        thread_id=10002,
        applicant_id=802,
        status="active",
        grant_mode="modal_compute",
        credit_micros=40 * _USD,
        sol_amount=9.99,          # must never surface for modal grants
        tx_signature="MUST-NOT-LEAK",
        llm_assessment='{"response": "modal approved", "reasoning": "MODAL-SECRET"}',
        gpu_rate_usd=3.0,
    )
    rejected_id = insert_grant(
        db,
        guild_id=BNDC_GUILD_ID,
        thread_id=10003,
        applicant_id=803,
        status="rejected",
        grant_mode="legacy_sol",
        sol_amount=0.1,
        tx_signature="REJECTED-TX",
    )
    reviewing_id = insert_grant(
        db,
        guild_id=BNDC_GUILD_ID,
        thread_id=10004,
        applicant_id=804,
        status="reviewing",
        grant_mode="legacy_sol",
    )
    awaiting_id = insert_grant(
        db,
        guild_id=BNDC_GUILD_ID,
        thread_id=10005,
        applicant_id=805,
        status="awaiting_wallet",
        grant_mode="legacy_sol",
        sol_amount=2.0,
        tx_signature="AWAITING-TX",
    )

    # Fanout bait: three sessions + two approved re-ups + two delivery updates
    # all hanging off `modal_id`.
    with db.cursor() as cur:
        for idx, state in enumerate(("terminated", "failed", "running")):
            cur.execute(
                """
                INSERT INTO public.compute_sessions (
                    guild_id, grant_id, discord_user_id, modal_sandbox_name, gpu_type,
                    image_name, is_rescue, rate_usd_micros_per_sec, reserved_usd_micros,
                    funded_timeout_seconds, provisioning_lease_until, state,
                    started_at, ended_at
                ) VALUES (%s, %s, %s, %s, 'H100', 'img:latest', FALSE, 3000, 0, 3600,
                          now(), %s, now() - interval '2 hours',
                          CASE WHEN %s = 'running' THEN NULL ELSE now() - interval '1 hour' END)
                """,
                (BNDC_GUILD_ID, modal_id, 802, f"ac-bait-{idx}", state, state),
            )
        for idx, state in enumerate(("approved_auto", "approved_admin")):
            cur.execute(
                """
                INSERT INTO public.compute_reup_requests (
                    guild_id, grant_id, thread_id, request_message_id, requested_by,
                    gpu_type, requested_hours, computed_usd_micros, state
                ) VALUES (%s, %s, 10002, %s, 802, 'H100', 1, 5000000, %s)
                """,
                (BNDC_GUILD_ID, modal_id, 20000 + idx, state),
            )
        for idx, state in enumerate(("assessed", "acknowledged")):
            cur.execute(
                """
                INSERT INTO public.grant_delivery_updates (
                    guild_id, message_id, thread_id, applicant_id, content, state
                ) VALUES (%s, %s, 10002, 802, 'progress', %s)
                """,
                (BNDC_GUILD_ID, 30000 + idx, state),
            )

    return {
        "paid": paid_id,
        "modal": modal_id,
        "rejected": rejected_id,
        "reviewing": reviewing_id,
        "awaiting": awaiting_id,
    }


def test_public_grants_view_is_anon_safe_and_redacted(pg_cluster, db):
    apply_migrations(pg_cluster, db.info.dbname)
    ids = _populate_public_surface(db)

    try:
        with db.cursor() as cur:
            cur.execute("SET ROLE anon")
            cur.execute(
                "SELECT id::bigint, status, grant_mode, sol_amount, tx_signature, "
                "public_response, reup_count, delivery_update_count, machine_state, "
                "display_name, avatar_url, total_cost_usd "
                "FROM public.public_grants_view"
            )
            columns = [c.name for c in cur.description]
            rows = [dict(zip(columns, row)) for row in cur.fetchall()]
    finally:
        with db.cursor() as cur:
            cur.execute("RESET ROLE")

    by_id = {row["id"]: row for row in rows}

    # Row-shape guarantee: exactly one row per visible grant, no cartesian fanout.
    assert sorted(by_id) == sorted([ids["paid"], ids["modal"], ids["awaiting"]])
    assert len(rows) == 3

    modal = by_id[ids["modal"]]
    assert modal["reup_count"] == 2
    assert modal["delivery_update_count"] == 2
    assert modal["machine_state"] == "running"
    # Solana settlement detail is legacy-only.
    assert modal["sol_amount"] is None
    assert modal["tx_signature"] is None

    paid = by_id[ids["paid"]]
    assert float(paid["sol_amount"]) == pytest.approx(1.25)
    assert paid["tx_signature"] == "PAID-TX-SIG"
    assert paid["display_name"] == "The Artist"
    assert paid["avatar_url"] == "http://s/1.png"
    # `reasoning` is never exposed, only the public `response`.
    assert paid["public_response"] == "Your grant was approved."

    serialized = repr(rows)
    for secret in ("PAID-REASONING-SECRET", "MODAL-SECRET", "MUST-NOT-LEAK"):
        assert secret not in serialized, f"{secret} leaked through the public view"

    # Non-public statuses can never leak.
    assert ids["rejected"] not in by_id
    assert ids["reviewing"] not in by_id


def test_redact_grant_assessment_drops_reasoning_for_anon(pg_cluster, db):
    apply_migrations(pg_cluster, db.info.dbname)
    try:
        with db.cursor() as cur:
            cur.execute("SET ROLE anon")
            cur.execute(
                "SELECT public.redact_grant_assessment(%s), "
                "       public.redact_grant_assessment(%s), "
                "       public.redact_grant_assessment(%s)",
                (
                    '{"response": "keep me", "reasoning": "drop me", "extra": 1}',
                    "{not json",
                    None,
                ),
            )
            row = cur.fetchone()
    finally:
        with db.cursor() as cur:
            cur.execute("RESET ROLE")
    assert row[0] == "keep me"
    assert row[1] is None
    assert row[2] is None


def test_public_pool_view_pins_the_bndc_row(pg_cluster, db):
    apply_migrations(pg_cluster, db.info.dbname)
    # BNDC is pinned first despite not being the busiest or best-funded pool.
    insert_guild(db, 42, treasury_micros=1 * _USD, solana_wallet="OTHER")
    insert_guild(db, BNDC_GUILD_ID, treasury_micros=500 * _USD, solana_wallet="BNDC")
    # A third *enabled* guild with no donation wallet is not a public pool at all.
    insert_guild(db, 43, treasury_micros=999 * _USD)
    insert_guild(db, 44, treasury_micros=999 * _USD, solana_wallet="DISABLED")
    with db.cursor() as cur:
        # Enabled only long enough to fund the pool; then switch off.
        cur.execute("UPDATE public.server_config SET enabled = FALSE WHERE guild_id = 44")
        cur.execute(
            "UPDATE public.server_config SET solana_donation_wallet = NULL WHERE guild_id = 43"
        )

    try:
        with db.cursor() as cur:
            cur.execute("SET ROLE anon")
            # The view's own ORDER BY pins BNDC, so even an unordered LIMIT 1 read
            # can never surface the wrong guild.
            cur.execute("SELECT guild_id FROM public.public_pool_view LIMIT 1")
            first = cur.fetchone()[0]
            cur.execute("SELECT guild_id FROM public.public_pool_view ORDER BY guild_id")
            all_ids = [r[0] for r in cur.fetchall()]
    finally:
        with db.cursor() as cur:
            cur.execute("RESET ROLE")

    assert first == str(BNDC_GUILD_ID)
    assert sorted(all_ids) == sorted([str(BNDC_GUILD_ID), "42"])


def test_anon_is_denied_on_grant_applications_after_lockdown(pg_cluster, db):
    # Everything except the 120300 lockdown: the base table is still world-readable.
    apply_migrations(pg_cluster, db.info.dbname, MIGRATION_FILES[:3])
    _populate_public_surface(db)

    # Before the lockdown the base table is world-readable...
    assert scalar(
        db,
        "SELECT has_table_privilege('anon', 'public.grant_applications', 'SELECT')",
    ) is True

    apply_migrations(pg_cluster, db.info.dbname, MIGRATION_FILES[3:])

    assert scalar(
        db,
        "SELECT has_table_privilege('anon', 'public.grant_applications', 'SELECT')",
    ) is False
    assert scalar(
        db,
        "SELECT count(*) FROM pg_policies "
        "WHERE schemaname = 'public' AND tablename = 'grant_applications' "
        "AND policyname = 'Allow public read access to grant_applications'",
    ) == 0

    try:
        with db.cursor() as cur:
            cur.execute("SET ROLE anon")
            with pytest.raises(psycopg2.Error) as excinfo:
                cur.execute("SELECT count(*) FROM public.grant_applications")
            assert "permission denied" in str(excinfo.value).lower()
    finally:
        with db.cursor() as cur:
            cur.execute("RESET ROLE")

    # ...while the sanctioned view path keeps working for anon.
    try:
        with db.cursor() as cur:
            cur.execute("SET ROLE anon")
            cur.execute("SELECT count(*) FROM public.public_grants_view")
            assert cur.fetchone()[0] >= 1
    finally:
        with db.cursor() as cur:
            cur.execute("RESET ROLE")


# ==========================================================================
# 8. §1,000 pilot budget caps + admissions kill-switch (120400)
# ==========================================================================


def _add_delivery_update(db, guild_id: int, message_id: int, thread_id: int, applicant_id: int) -> None:
    """A verified progress delivery update owned by ``applicant_id``."""
    with db.cursor() as cur:
        cur.execute(
            """
            INSERT INTO public.grant_delivery_updates
                (guild_id, message_id, thread_id, applicant_id, content, state)
            VALUES (%s, %s, %s, %s, 'progress', 'assessed')
            """,
            (guild_id, message_id, thread_id, applicant_id),
        )


def _add_pending_reup(db, guild_id: int, grant_id: int, thread_id: int,
                      request_message_id: int, requested_by: int, usd_micros: int) -> int:
    """A `pending_admin` re-up request, returned so it can be resolved later."""
    with db.cursor() as cur:
        cur.execute(
            """
            INSERT INTO public.compute_reup_requests (
                guild_id, grant_id, thread_id, request_message_id, requested_by,
                gpu_type, requested_hours, computed_usd_micros, state
            ) VALUES (%s, %s, %s, %s, %s, 'H100', 1, %s, 'pending_admin')
            RETURNING id
            """,
            (guild_id, grant_id, thread_id, request_message_id, requested_by, usd_micros),
        )
        return cur.fetchone()[0]


def test_pilot_budget_caps_schema_defaults_and_privileges(pg_cluster, db):
    apply_migrations(pg_cluster, db.info.dbname)

    # --- new pool columns ---
    pool_cols = {
        row[0]: row[1]
        for row in fetch_all(
            db,
            """
            SELECT column_name, data_type
              FROM information_schema.columns
             WHERE table_schema = 'public' AND table_name = 'compute_pool_state'
            """,
        )
    }
    assert pool_cols.get("admissions_paused") == "boolean"
    assert pool_cols.get("admissions_paused_reason") == "text"
    assert scalar(
        db,
        """
        SELECT column_default FROM information_schema.columns
         WHERE table_schema = 'public' AND table_name = 'compute_pool_state'
           AND column_name = 'admissions_paused'
        """,
    ) == "false"

    # --- pilot ceilings on server_config ---
    assert scalar(
        db,
        """
        SELECT column_default FROM information_schema.columns
         WHERE table_schema = 'public' AND table_name = 'server_config'
           AND column_name = 'compute_max_initial_grant_usd_micros'
        """,
    ) == "75000000"
    assert scalar(
        db,
        """
        SELECT column_default FROM information_schema.columns
         WHERE table_schema = 'public' AND table_name = 'server_config'
           AND column_name = 'compute_daily_usd_cap_micros'
        """,
    ) == "150000000"

    # --- the three new RPCs exist ---
    new_fns = {
        "seed_pilot_appropriation",
        "record_org_overhead",
        "set_compute_admissions_paused",
    }
    found = {
        row[0]
        for row in fetch_all(
            db,
            """
            SELECT p.proname
              FROM pg_proc p
              JOIN pg_namespace n ON n.oid = p.pronamespace
             WHERE n.nspname = 'public' AND p.proname = ANY(%s)
            """,
            (list(new_fns),),
        )
    }
    assert found == new_fns

    # --- approve_initial_modal_grant is now exactly one, 7-argument function ---
    #     (the superseded 6-arg overload is dropped, so a 6-arg call resolves to
    #     this definition via the trailing DEFAULT and still gets the cap check.)
    assert scalar(
        db,
        """
        SELECT count(*) FROM pg_proc p
          JOIN pg_namespace n ON n.oid = p.pronamespace
         WHERE n.nspname = 'public' AND p.proname = 'approve_initial_modal_grant'
        """,
    ) == 1
    assert scalar(
        db,
        """
        SELECT p.pronargs FROM pg_proc p
          JOIN pg_namespace n ON n.oid = p.pronamespace
         WHERE n.nspname = 'public' AND p.proname = 'approve_initial_modal_grant'
        """,
    ) == 7

    # --- service_role only; PUBLIC / anon / authenticated get nothing ---
    signatures = (
        "public.approve_initial_modal_grant(bigint,bigint,text,numeric,bigint,bigint,boolean)",
        "public.reserve_compute_session(bigint,bigint,bigint,text,text,bigint,boolean,integer)",
        "public.submit_compute_reup(bigint,bigint,bigint,bigint,text,numeric,bigint,bigint,boolean)",
        "public.resolve_admin_reup(bigint,bigint,boolean)",
        "public.seed_pilot_appropriation(bigint,text,bigint,text,bigint)",
        "public.record_org_overhead(bigint,text,bigint,text,text,bigint)",
        "public.set_compute_admissions_paused(bigint,boolean,text,bigint)",
    )
    for sig in signatures:
        assert (
            scalar(db, "SELECT has_function_privilege('service_role', %s, 'EXECUTE')", (sig,))
            is True
        ), sig
        for role in ("anon", "authenticated"):
            assert (
                scalar(db, "SELECT has_function_privilege(%s, %s, 'EXECUTE')", (role, sig))
                is False
            ), f"{role} can execute {sig}"

    # --- the whole delta is idempotent ---
    apply_migrations(pg_cluster, db.info.dbname, [PILOT_MIGRATION])


def test_seed_pilot_appropriation_funds_pool_idempotently(pg_cluster, db):
    apply_migrations(pg_cluster, db.info.dbname)
    insert_guild(db, BNDC_GUILD_ID, treasury_micros=0, daily_cap_micros=1000 * _USD)

    first = rpc(
        db,
        "seed_pilot_appropriation",
        (BNDC_GUILD_ID, "pilot-appropriation-2026", 1000 * _USD, "1000 pilot", 42),
    )
    assert first["ok"] is True
    assert first["already_recorded"] is False
    assert first["appropriation_key"] == "pilot-appropriation-2026"
    assert first["allocatable_usd_micros"] == 1000 * _USD
    assert first["treasury_funded_usd_micros"] == 1000 * _USD

    assert scalar(
        db,
        "SELECT treasury_funded_usd_micros FROM public.compute_pool_state WHERE guild_id = %s",
        (BNDC_GUILD_ID,),
    ) == 1000 * _USD
    assert scalar(
        db,
        "SELECT metadata->>'source' FROM public.compute_ledger "
        "WHERE entry_type = 'treasury_credit' AND idempotency_key = %s",
        ("pilot-appropriation-2026",),
    ) == "pilot_appropriation"
    assert scalar(
        db,
        "SELECT metadata->>'note' FROM public.compute_ledger "
        "WHERE entry_type = 'treasury_credit' AND idempotency_key = %s",
        ("pilot-appropriation-2026",),
    ) == "1000 pilot"
    assert scalar(
        db,
        "SELECT (metadata->>'admin_id')::bigint FROM public.compute_ledger "
        "WHERE entry_type = 'treasury_credit' AND idempotency_key = %s",
        ("pilot-appropriation-2026",),
    ) == 42

    # Replay is inert: no second ledger row, no double funding.
    again = rpc(
        db,
        "seed_pilot_appropriation",
        (BNDC_GUILD_ID, "pilot-appropriation-2026", 1000 * _USD, "1000 pilot", 42),
    )
    assert again["ok"] is True
    assert again["already_recorded"] is True
    assert again["treasury_funded_usd_micros"] == 1000 * _USD
    assert scalar(
        db, "SELECT count(*) FROM public.compute_ledger WHERE entry_type = 'treasury_credit'"
    ) == 1

    # Bad input is refused.
    assert rpc(
        db, "seed_pilot_appropriation", (BNDC_GUILD_ID, "   ", 10 * _USD, None, 1)
    )["error"] == "invalid_appropriation_key"
    assert rpc(
        db, "seed_pilot_appropriation", (BNDC_GUILD_ID, "k2", 0, None, 1)
    )["error"] == "invalid_amount"


def test_record_org_overhead_is_unified_across_both_equations(pg_cluster, db):
    apply_migrations(pg_cluster, db.info.dbname)
    big_cap = 100_000 * _USD
    rate = 2_000  # micro-USD/s

    # ---- allocation equation: approve_initial_modal_grant ----
    alloc_guild = BNDC_GUILD_ID
    insert_guild(db, alloc_guild, treasury_micros=500 * _USD, daily_cap_micros=big_cap)
    oh = rpc(
        db, "record_org_overhead", (alloc_guild, "oh-alloc", 100 * _USD, "ops", "infra", 7)
    )
    assert oh["ok"] is True
    assert oh["already_recorded"] is False
    assert oh["org_overhead_usd_micros"] == 100 * _USD

    # The append-only ledger row and the pool column move together.
    assert scalar(
        db,
        "SELECT COALESCE(SUM(amount_usd_micros), 0) FROM public.compute_ledger "
        "WHERE entry_type = 'org_overhead' AND guild_id = %s",
        (alloc_guild,),
    ) == 100 * _USD
    assert scalar(
        db,
        "SELECT org_overhead_usd_micros FROM public.compute_pool_state WHERE guild_id = %s",
        (alloc_guild,),
    ) == 100 * _USD

    # Re-applying the same overhead key is inert.
    replay = rpc(
        db, "record_org_overhead", (alloc_guild, "oh-alloc", 100 * _USD, "ops", "infra", 7)
    )
    assert replay["ok"] is True and replay["already_recorded"] is True
    assert replay["org_overhead_usd_micros"] == 100 * _USD

    insert_grant(
        db, guild_id=alloc_guild, thread_id=8500, applicant_id=901,
        status="reviewing", grant_mode="legacy_sol",
    )
    # $500 funding - $100 overhead == $400 unallocated, so a $450 credit is
    # refused even with the admin override (the override lifts the $75 initial
    # cap, never solvency).
    refused = rpc(
        db, "approve_initial_modal_grant", (alloc_guild, 8500, "H100", 10, 450 * _USD, 1, True)
    )
    assert refused["ok"] is False
    assert refused["error"] == "pool_insufficient_funds"
    assert refused["org_overhead_usd_micros"] == 100 * _USD
    assert refused["unallocated_usd_micros"] == 400 * _USD

    allowed = rpc(
        db, "approve_initial_modal_grant", (alloc_guild, 8500, "H100", 10, 400 * _USD, 1, True)
    )
    assert allowed["ok"] is True
    assert allowed["initial_credit_usd_micros"] == 400 * _USD

    # ---- reservation equation: reserve_compute_session ----
    res_guild = 42
    insert_guild(db, res_guild, treasury_micros=100 * _USD, daily_cap_micros=big_cap)
    assert rpc(
        db, "record_org_overhead", (res_guild, "oh-res", 100 * _USD, "ops", None, 7)
    )["ok"] is True
    res_grant = insert_grant(
        db, guild_id=res_guild, thread_id=8600, applicant_id=902, credit_micros=100 * _USD
    )
    blocked = rpc(
        db,
        "reserve_compute_session",
        (res_guild, res_grant, 902, "H100", "img:latest", rate, False, 420),
    )
    assert blocked["ok"] is False
    assert blocked["error"] == "pool_insufficient_funds"
    # The reservation path reads the SAME overhead, from the ledger.
    assert blocked["cash_spent_usd_micros"] == 100 * _USD
    assert blocked["pool_available_usd_micros"] == 0

    # Control: identical funding with NO overhead reserves cleanly, so the
    # refusal above is the overhead and not some other gate.
    control_guild = 43
    insert_guild(db, control_guild, treasury_micros=100 * _USD, daily_cap_micros=big_cap)
    control_grant = insert_grant(
        db, guild_id=control_guild, thread_id=8601, applicant_id=903, credit_micros=100 * _USD
    )
    ok_res = rpc(
        db,
        "reserve_compute_session",
        (control_guild, control_grant, 903, "H100", "img:latest", rate, False, 420),
    )
    assert ok_res["ok"] is True, ok_res
    assert ok_res["reserved_usd_micros"] == 100 * _USD

    # Both overhead ledger rows exist (allocation guild + reservation guild).
    assert scalar(
        db, "SELECT count(*) FROM public.compute_ledger WHERE entry_type = 'org_overhead'"
    ) == 2


def test_admissions_paused_blocks_all_paths_but_not_rescue(pg_cluster, db):
    apply_migrations(pg_cluster, db.info.dbname)
    rate = 1_000
    insert_guild(db, BNDC_GUILD_ID, treasury_micros=1000 * _USD, daily_cap_micros=1000 * _USD)

    # A modal_compute grant the reservation / re-up paths draw on.
    modal = insert_grant(
        db, guild_id=BNDC_GUILD_ID, thread_id=9002, applicant_id=512, credit_micros=100 * _USD
    )
    # A queued admin re-up, created before the freeze.
    pending = _add_pending_reup(db, BNDC_GUILD_ID, modal, 9002, 7099, 512, 5 * _USD)

    pause = rpc(db, "set_compute_admissions_paused", (BNDC_GUILD_ID, True, "pilot freeze", 5))
    assert pause["ok"] is True
    assert pause["admissions_paused"] is True
    assert pause["admissions_paused_reason"] == "pilot freeze"
    assert scalar(
        db,
        "SELECT admissions_paused FROM public.compute_pool_state WHERE guild_id = %s",
        (BNDC_GUILD_ID,),
    ) is True

    # 1) initial grant
    insert_grant(
        db, guild_id=BNDC_GUILD_ID, thread_id=9001, applicant_id=511,
        status="reviewing", grant_mode="legacy_sol",
    )
    approve = rpc(
        db, "approve_initial_modal_grant", (BNDC_GUILD_ID, 9001, "H100", 10, 50 * _USD, 1)
    )
    assert approve["ok"] is False
    assert approve["error"] == "admissions_paused"
    assert approve["reason"] == "pilot freeze"

    # 2) paid reservation
    paid = rpc(
        db,
        "reserve_compute_session",
        (BNDC_GUILD_ID, modal, 512, "H100", "img:latest", rate, False, 420),
    )
    assert paid["ok"] is False and paid["error"] == "admissions_paused"

    # 3) autonomous re-up
    reup = rpc(
        db, "submit_compute_reup", (BNDC_GUILD_ID, 9002, 7100, 512, "H100", 1, 5 * _USD, None, True)
    )
    assert reup["ok"] is False and reup["error"] == "admissions_paused"

    # 4) admin resolution — the request stays pending, no credit is written.
    resolve = rpc(db, "resolve_admin_reup", (pending, 1, True))
    assert resolve["ok"] is False and resolve["error"] == "admissions_paused"
    assert resolve["reason"] == "pilot freeze"
    assert scalar(
        db, "SELECT state FROM public.compute_reup_requests WHERE id = %s", (pending,)
    ) == "pending_admin"

    # Rescue still works: no new credit, and a stalled machine can be clawed back.
    rescue = rpc(
        db,
        "reserve_compute_session",
        (BNDC_GUILD_ID, modal, 512, "RESCUE_CPU", "img:latest", 0, True, 420),
    )
    assert rescue["ok"] is True, rescue
    assert rescue["reserved_usd_micros"] == 0

    # Resume re-opens admissions.
    resume = rpc(db, "set_compute_admissions_paused", (BNDC_GUILD_ID, False, None, 5))
    assert resume["ok"] is True
    assert resume["admissions_paused"] is False
    assert resume["admissions_paused_reason"] is None

    unblocked = rpc(
        db, "approve_initial_modal_grant", (BNDC_GUILD_ID, 9001, "H100", 10, 50 * _USD, 1)
    )
    assert unblocked["ok"] is True


def test_paused_pool_replays_a_funded_approval_but_refuses_new_credit(pg_cluster, db):
    """Finding #3: the freeze must not break idempotent approval replay.

    A retried ``approve_initial_modal_grant`` for a grant that is ALREADY
    funded returns its existing success payload (``already_active = TRUE``) and
    issues zero new credit even while admissions are paused; a brand-new,
    never-funded grant is still refused with ``admissions_paused``.
    """
    apply_migrations(pg_cluster, db.info.dbname)
    insert_guild(db, BNDC_GUILD_ID, treasury_micros=1000 * _USD, daily_cap_micros=1000 * _USD)

    credit = 50 * _USD
    funded = insert_grant(
        db, guild_id=BNDC_GUILD_ID, thread_id=9101, applicant_id=611,
        status="reviewing", grant_mode="legacy_sol",
    )

    # First approval, while admissions are open, actually funds the grant.
    first = rpc(
        db, "approve_initial_modal_grant", (BNDC_GUILD_ID, 9101, "H100", 10, credit, 1)
    )
    assert first["ok"] is True, first
    assert first["already_active"] is False
    assert first["status"] == "active"
    assert first["initial_credit_usd_micros"] == credit

    # Freeze the pool.
    pause = rpc(db, "set_compute_admissions_paused", (BNDC_GUILD_ID, True, "pilot freeze", 5))
    assert pause["ok"] is True and pause["admissions_paused"] is True

    # Replaying the approval of the already-funded grant is idempotent: it must
    # return its existing success payload, NOT a spurious `admissions_paused`.
    replay = rpc(
        db, "approve_initial_modal_grant", (BNDC_GUILD_ID, 9101, "H100", 10, credit, 1)
    )
    assert replay["ok"] is True, replay
    assert replay["error"] is None
    assert replay["already_active"] is True
    assert replay["status"] == "active"
    assert replay["initial_credit_usd_micros"] == credit
    assert replay["modal_volume_name"] == f"artcompute-g{BNDC_GUILD_ID}-u611"

    # ...and the replay issued zero new credit.
    assert scalar(
        db,
        "SELECT count(*) FROM public.compute_ledger "
        "WHERE grant_id = %s AND entry_type = 'initial_grant'",
        (funded,),
    ) == 1
    assert scalar(
        db,
        "SELECT COALESCE(SUM(amount_usd_micros), 0) FROM public.compute_ledger "
        "WHERE grant_id = %s AND entry_type = 'initial_grant'",
        (funded,),
    ) == credit

    # A brand-new, never-funded grant is still rejected while the pool is paused
    # and writes neither a credit nor a ledger row.
    pending = insert_grant(
        db, guild_id=BNDC_GUILD_ID, thread_id=9102, applicant_id=612,
        status="reviewing", grant_mode="legacy_sol",
    )
    blocked = rpc(
        db, "approve_initial_modal_grant", (BNDC_GUILD_ID, 9102, "H100", 10, credit, 1)
    )
    assert blocked["ok"] is False, blocked
    assert blocked["error"] == "admissions_paused"
    assert blocked["reason"] == "pilot freeze"
    assert scalar(
        db, "SELECT initial_credit_usd_micros FROM public.grant_applications WHERE id = %s",
        (pending,),
    ) is None
    assert scalar(
        db, "SELECT count(*) FROM public.compute_ledger WHERE grant_id = %s", (pending,)
    ) == 0


def test_seventy_five_dollar_autonomous_ceilings(pg_cluster, db):
    apply_migrations(pg_cluster, db.info.dbname)
    insert_guild(db, BNDC_GUILD_ID, treasury_micros=1000 * _USD, daily_cap_micros=1000 * _USD)

    assert scalar(
        db,
        "SELECT compute_max_initial_grant_usd_micros FROM public.server_config WHERE guild_id = %s",
        (BNDC_GUILD_ID,),
    ) == 75 * _USD

    # (a) an autonomous initial grant above $75 is refused...
    insert_grant(
        db, guild_id=BNDC_GUILD_ID, thread_id=9101, applicant_id=521,
        status="reviewing", grant_mode="legacy_sol",
    )
    over = rpc(db, "approve_initial_modal_grant", (BNDC_GUILD_ID, 9101, "H100", 10, 76 * _USD, 1))
    assert over["ok"] is False
    assert over["error"] == "exceeds_max_initial_grant_cap"
    assert over["max_initial_grant_usd_micros"] == 75 * _USD

    # ...but exactly $75 is allowed.
    at_cap = rpc(
        db, "approve_initial_modal_grant", (BNDC_GUILD_ID, 9101, "H100", 10, 75 * _USD, 1)
    )
    assert at_cap["ok"] is True
    assert at_cap["initial_credit_usd_micros"] == 75 * _USD

    # (b) an explicit admin override may exceed $75 on the initial grant...
    insert_grant(
        db, guild_id=BNDC_GUILD_ID, thread_id=9102, applicant_id=522,
        status="reviewing", grant_mode="legacy_sol",
    )
    big = rpc(
        db, "approve_initial_modal_grant", (BNDC_GUILD_ID, 9102, "H100", 10, 200 * _USD, 1, True)
    )
    assert big["ok"] is True
    assert big["initial_credit_usd_micros"] == 200 * _USD

    # ...but the AUTONOMOUS re-up ceiling stays at $75 for that same $200 grant.
    _add_delivery_update(db, BNDC_GUILD_ID, 9200, 9102, 522)
    _add_delivery_update(db, BNDC_GUILD_ID, 9201, 9102, 522)

    first = rpc(
        db, "submit_compute_reup", (BNDC_GUILD_ID, 9102, 9301, 522, "H100", 1, 75 * _USD, 9200, True)
    )
    assert first["ok"] is True, first
    assert first["approved"] is True
    assert first["state"] == "approved_auto"

    # That $75 consumed the whole autonomous headroom, so a second request
    # parks for an admin: the ceiling is $75, not the $200 initial credit.
    second = rpc(
        db, "submit_compute_reup", (BNDC_GUILD_ID, 9102, 9302, 522, "H100", 1, 1 * _USD, 9201, True)
    )
    assert second["ok"] is True, second
    assert second["approved"] is False
    assert second["state"] == "pending_admin"
    assert second["escalation_reason"] == "auto_reup_cap_reached"
    assert second["auto_headroom_usd_micros"] == 0


def test_daily_cap_default_and_bndc_migration(pg_cluster, db):
    apply_migrations(pg_cluster, db.info.dbname)

    # A guild created after the delta inherits the $150 pilot default.
    insert_server_config(db, 55)
    assert scalar(
        db, "SELECT compute_daily_usd_cap_micros FROM public.server_config WHERE guild_id = 55"
    ) == 150_000_000

    # The live BNDC guild, still on the stale $500 default, is moved to $150...
    with db.cursor() as cur:
        cur.execute(
            "INSERT INTO public.server_config (guild_id, guild_name) VALUES (%s, 'bndc') "
            "ON CONFLICT (guild_id) DO NOTHING",
            (BNDC_GUILD_ID,),
        )
        cur.execute(
            "UPDATE public.server_config SET compute_daily_usd_cap_micros = 500000000 "
            "WHERE guild_id = %s",
            (BNDC_GUILD_ID,),
        )
    apply_migrations(pg_cluster, db.info.dbname, [PILOT_MIGRATION])
    assert scalar(
        db,
        "SELECT compute_daily_usd_cap_micros FROM public.server_config WHERE guild_id = %s",
        (BNDC_GUILD_ID,),
    ) == 150_000_000

    # ...but an operator-chosen cap is left strictly alone.
    with db.cursor() as cur:
        cur.execute(
            "UPDATE public.server_config SET compute_daily_usd_cap_micros = 777000000 "
            "WHERE guild_id = %s",
            (BNDC_GUILD_ID,),
        )
    apply_migrations(pg_cluster, db.info.dbname, [PILOT_MIGRATION])
    assert scalar(
        db,
        "SELECT compute_daily_usd_cap_micros FROM public.server_config WHERE guild_id = %s",
        (BNDC_GUILD_ID,),
    ) == 777000000
