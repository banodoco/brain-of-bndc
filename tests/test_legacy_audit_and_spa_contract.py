"""Adversarial Wave-4 contract tests: legacy-grant audit + ArtCompute SPA surface.

Three independent contracts are defended here:

1. ``scripts/audit_legacy_grants.py`` — the read-only P3 cutover gate. It must
   catch non-terminal legacy grant obligations across *both* provider names
   (``solana`` and ``solana_grants``) and the ``producer='grants'`` tag, bucket
   them correctly, ignore terminal / non-grant rows, and exit ``0`` only when a
   clean report proves cutover readiness (``2`` when obligations remain or when
   credentials are missing).
2. Cross-repo SQL -> SPA parity: every field the public site reads from
   ``public_grants_view`` / ``public_pool_view`` must actually exist in the
   migration that defines those views.
3. SPA / copy invariants: dead modules stay deleted, Railway never falls back to
   an un-pinned ``npx`` serve, Open Graph URLs stay absolute, the donations
   wallet is intact, and the "SOL payout"/OpenRouter-credits copy is gone.

The audit tests drive the *real* ``collect_in_flight`` / ``main`` code against a
faithful in-memory stand-in for the Supabase query builder (the only thing
faked is the network client; every classification / filtering decision is the
production code path).
"""

from __future__ import annotations

import io
import json
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

import pytest

from conftest import load_module_from_repo


REPO_ROOT = Path(__file__).resolve().parents[1]
AUDIT = load_module_from_repo("scripts/audit_legacy_grants.py", "tests_audit_legacy_grants")

SPA_ROOT = Path("/tmp/artcompute")
SQL_VIEWS_FILE = (
    Path("/tmp/wt-banodoco-workspace")
    / "supabase"
    / "migrations"
    / "20261218120200_compute_grants_public_views.sql"
)
GRANTS_POST = REPO_ROOT / "posts" / "grants.md"
GRANTS_COG = REPO_ROOT / "src" / "features" / "grants" / "grants_cog.py"

DONATION_WALLET = "FBXSuVueW9Z1U2RmgmYazAX1GGdzay75AKHD9ijJpszq"

# Exact output column sets declared by the two public views (see migration).
EXPECTED_GRANTS_VIEW_COLUMNS = {
    "id",
    "thread_id",
    "applicant_id",
    "guild_id",
    "grant_mode",
    "status",
    "gpu_type",
    "recommended_hours",
    "gpu_rate_usd",
    "total_cost_usd",
    "initial_credit_usd",
    "reup_credit_usd",
    "spent_usd",
    "remaining_usd",
    "hours_granted",
    "hours_used",
    "hours_remaining",
    "reup_count",
    "machine_state",
    "delivery_update_count",
    "latest_delivery_status",
    "display_name",
    "avatar_url",
    "thread_content",
    "public_response",
    "attachment_urls",
    "sol_amount",
    "tx_signature",
    "created_at",
    "approved_at",
    "paid_at",
    "compute_activated_at",
    "compute_depleted_at",
}
EXPECTED_POOL_VIEW_COLUMNS = {
    "guild_id",
    "treasury_funded_usd",
    "credits_available_usd",
    "h100_hours_available",
    "active_machines",
    "total_grants_modal",
    "total_hours_delivered",
    "solana_donation_wallet",
}


# --------------------------------------------------------------------------- fakes


class _FakeResponse:
    def __init__(self, data: List[Dict[str, Any]]) -> None:
        self.data = data


class _FakeQuery:
    """Minimal PostgREST query builder: select / eq / in_ / range / execute."""

    def __init__(self, rows: List[Dict[str, Any]]) -> None:
        self._rows = rows
        self._filters: List[Tuple[str, str, Any]] = []
        self._window: Optional[Tuple[int, int]] = None

    def select(self, _columns: str = "*") -> "_FakeQuery":
        return self

    def eq(self, column: str, value: Any) -> "_FakeQuery":
        self._filters.append(("eq", column, value))
        return self

    def in_(self, column: str, values: Sequence[Any]) -> "_FakeQuery":
        self._filters.append(("in_", column, list(values)))
        return self

    def range(self, start: int, end: int) -> "_FakeQuery":
        self._window = (start, end)
        return self

    def execute(self) -> _FakeResponse:
        rows = list(self._rows)
        for kind, column, value in self._filters:
            if kind == "eq":
                # PostgREST ``eq`` never matches NULL, so mirror that exactly.
                rows = [row for row in rows if row.get(column) == value]
            else:
                rows = [row for row in rows if row.get(column) in value]
        if self._window is not None:
            start, end = self._window
            rows = rows[start : end + 1]
        return _FakeResponse(rows)


class FakeSupabase:
    def __init__(self, tables: Dict[str, List[Dict[str, Any]]]) -> None:
        self._tables = tables

    def table(self, name: str) -> _FakeQuery:
        return _FakeQuery(self._tables.get(name, []))


def _payment(payment_id: str, **overrides: Any) -> Dict[str, Any]:
    row = {
        "payment_id": payment_id,
        "guild_id": 1,
        "provider": "solana",
        "producer": "grants",
        "status": "pending_confirmation",
        "tx_signature": None,
        "amount_token": 1.0,
        "amount_usd": 100.0,
        "recipient_wallet": "wallet",
        "is_test": False,
        "created_at": "2026-12-18T00:00:00+00:00",
        "updated_at": "2026-12-18T00:00:00+00:00",
    }
    row.update(overrides)
    return row


def _application(app_id: str, **overrides: Any) -> Dict[str, Any]:
    row = {
        "id": app_id,
        "guild_id": 1,
        "thread_id": f"thread-{app_id}",
        "applicant_id": f"applicant-{app_id}",
        "status": "reviewing",
        "grant_mode": "legacy_sol",
        "created_at": "2026-12-18T00:00:00+00:00",
        "updated_at": "2026-12-18T00:00:00+00:00",
    }
    row.update(overrides)
    return row


def _client(
    payments: Sequence[Dict[str, Any]] = (),
    applications: Sequence[Dict[str, Any]] = (),
) -> FakeSupabase:
    return FakeSupabase(
        {"payment_requests": list(payments), "grant_applications": list(applications)}
    )


def _run_main(
    monkeypatch: pytest.MonkeyPatch,
    tables: FakeSupabase,
    argv: Sequence[str] = (),
) -> Tuple[int, str]:
    """Run ``main`` with credentials present and the network client faked."""
    monkeypatch.setattr(AUDIT, "_load_dotenv", lambda: None)
    monkeypatch.setenv("SUPABASE_URL", "https://example.supabase.co")
    monkeypatch.setenv("SUPABASE_SERVICE_KEY", "service-role-key")
    monkeypatch.setattr(AUDIT, "_build_client", lambda url, key: tables)
    out = io.StringIO()
    code = AUDIT.main(list(argv), stdout=out)
    return code, out.getvalue()


# ------------------------------------------------------- 1. audit script gates


def test_constants_are_the_audited_contract():
    assert AUDIT.EXIT_OK == 0
    assert AUDIT.EXIT_NOT_READY == 2
    assert AUDIT.TERMINAL_PAYMENT_STATUSES == ("confirmed", "failed", "cancelled")
    assert AUDIT.GRANT_PRODUCER == "grants"
    assert AUDIT.GRANT_PROVIDER == "solana_grants"
    assert AUDIT.OPEN_LEGACY_GRANT_STATUSES == (
        "reviewing",
        "needs_info",
        "needs_review",
        "awaiting_wallet",
        "payment_requested",
    )
    assert AUDIT.LEGACY_GRANT_MODES == ("legacy_sol",)


def test_collect_catches_solana_provider_row_tagged_by_producer():
    report = AUDIT.collect_in_flight(_client([_payment("p-sol", provider="solana", producer="grants")]))
    assert report["summary"]["payment_requests"] == 1
    assert report["summary"]["in_flight_total"] == 1
    assert report["ready_for_cutover"] is False
    assert report["payment_requests"]["unsent"][0]["payment_id"] == "p-sol"


def test_collect_catches_solana_grants_provider_row_without_producer():
    # A row whose ``producer`` predates the column (NULL) is only reachable via
    # the provider filter — dropping that query would let it slip the gate.
    report = AUDIT.collect_in_flight(
        _client([_payment("p-grants", provider="solana_grants", producer=None, status="queued")])
    )
    assert report["summary"]["payment_requests"] == 1
    assert report["payment_requests"]["unsent"][0]["payment_id"] == "p-grants"
    assert report["payment_requests"]["by_provider"] == {"solana_grants": 1}


def test_collect_unions_and_dedupes_rows_matching_both_filters():
    # provider='solana_grants' AND producer='grants' is returned by *both*
    # queries; it must still count exactly once.
    report = AUDIT.collect_in_flight(
        _client([_payment("both", provider="solana_grants", producer="grants", status="processing")])
    )
    assert report["summary"]["payment_requests"] == 1


def test_collect_ignores_terminal_payment_rows():
    rows = [
        _payment("done", status="confirmed"),
        _payment("failed", status="failed"),
        _payment("cancelled", status="cancelled", provider="solana_grants", producer=None),
    ]
    report = AUDIT.collect_in_flight(_client(rows))
    assert report["summary"]["payment_requests"] == 0
    assert report["summary"]["in_flight_total"] == 0
    assert report["ready_for_cutover"] is True


def test_collect_ignores_non_grant_solana_payouts_rows():
    # Non-terminal, but neither producer='grants' nor provider='solana_grants',
    # so it is not a grant obligation and must never trip the gate.
    rows = [
        _payment("payout-1", provider="solana_payouts", producer="payouts", status="processing"),
        _payment("payout-2", provider="solana", producer="payouts", status="pending"),
        _payment("other-prod", provider="solana_payouts", producer=None, status="queued"),
    ]
    report = AUDIT.collect_in_flight(_client(rows))
    assert report["summary"]["payment_requests"] == 0
    assert report["ready_for_cutover"] is True


def test_collect_buckets_nonterminal_payments_by_progress():
    rows = [
        _payment("onchain", status="submitted"),
        _payment("unsent-a", status="pending_confirmation", provider="solana_grants", producer=None),
        _payment("unsent-b", status="queued"),
        _payment("unsent-c", status="processing"),
        _payment("unsent-d", status="pending"),
        _payment("hold", status="manual_hold"),
        _payment("weird", status="weird_state"),
    ]
    report = AUDIT.collect_in_flight(_client(rows))
    payments = report["payment_requests"]
    assert report["summary"]["payment_requests"] == 7
    assert report["summary"]["on_chain_submitted"] == 1
    assert report["summary"]["unsent"] == 4
    assert report["summary"]["manual_hold"] == 1
    assert [r["payment_id"] for r in payments["on_chain_submitted"]] == ["onchain"]
    assert sorted(r["payment_id"] for r in payments["unsent"]) == [
        "unsent-a",
        "unsent-b",
        "unsent-c",
        "unsent-d",
    ]
    assert [r["payment_id"] for r in payments["manual_hold"]] == ["hold"]
    assert [r["payment_id"] for r in payments["other"]] == ["weird"]
    assert report["ready_for_cutover"] is False


def test_collect_audits_open_legacy_grant_applications():
    rows = [
        _application("a-reviewing", status="reviewing", grant_mode="legacy_sol"),
        _application("a-awaiting", status="awaiting_wallet", grant_mode=None),
        _application("a-needs-info", status="needs_info", grant_mode="legacy_sol"),
        _application("a-needs-review", status="needs_review", grant_mode="legacy_sol"),
        _application("a-requested", status="payment_requested", grant_mode="legacy_sol"),
        # modal_compute is the NEW flow — never a legacy obligation.
        _application("a-modal", status="reviewing", grant_mode="modal_compute"),
        # terminal status is not even fetched by the in_ filter.
        _application("a-complete", status="completed", grant_mode="legacy_sol"),
    ]
    report = AUDIT.collect_in_flight(_client(applications=rows))
    assert report["summary"]["grant_applications"] == 5
    assert report["summary"]["payment_requests"] == 0
    assert set(report["grant_applications"]["by_status"]) == {
        "reviewing",
        "awaiting_wallet",
        "needs_info",
        "needs_review",
        "payment_requested",
    }
    ids = {row["id"] for row in report["grant_applications"]["rows"]}
    assert ids == {"a-reviewing", "a-awaiting", "a-needs-info", "a-needs-review", "a-requested"}
    assert report["ready_for_cutover"] is False


def test_collect_counts_applications_and_payments_together():
    report = AUDIT.collect_in_flight(
        _client(
            [_payment("p1", status="queued"), _payment("p2", status="submitted")],
            [_application("a1", status="needs_review")],
        )
    )
    assert report["summary"]["payment_requests"] == 2
    assert report["summary"]["grant_applications"] == 1
    assert report["summary"]["in_flight_total"] == 3


def test_collect_guild_filter_scopes_both_surfaces():
    payments = [
        _payment("g1-pay", guild_id=1, status="queued"),
        _payment("g2-pay", guild_id=2, status="queued"),
    ]
    applications = [
        _application("g1-app", guild_id=1, status="reviewing"),
        _application("g2-app", guild_id=2, status="reviewing"),
    ]
    report = AUDIT.collect_in_flight(_client(payments, applications), guild_id=1)
    assert report["guild_id"] == 1
    assert report["summary"]["payment_requests"] == 1
    assert report["summary"]["grant_applications"] == 1
    assert report["payment_requests"]["unsent"][0]["payment_id"] == "g1-pay"
    assert report["grant_applications"]["rows"][0]["id"] == "g1-app"


def test_legacy_mode_helpers_treat_null_and_blank_as_legacy():
    assert AUDIT._is_legacy_grant_mode("legacy_sol") is True
    assert AUDIT._is_legacy_grant_mode("LEGACY_SOL") is True
    assert AUDIT._is_legacy_grant_mode(None) is True
    assert AUDIT._is_legacy_grant_mode("") is True
    assert AUDIT._is_legacy_grant_mode("modal_compute") is False


@pytest.mark.parametrize(
    "status, bucket",
    [
        ("submitted", "on_chain_submitted"),
        ("pending_confirmation", "unsent"),
        ("queued", "unsent"),
        ("processing", "unsent"),
        ("pending", "unsent"),
        ("manual_hold", "manual_hold"),
        ("mystery", "other"),
        (None, "other"),
    ],
)
def test_classify_payment_buckets(status: Any, bucket: str):
    assert AUDIT._classify_payment(status) == bucket


def test_main_exits_zero_on_clean_report(monkeypatch: pytest.MonkeyPatch):
    code, output = _run_main(monkeypatch, _client())
    assert code == AUDIT.EXIT_OK == 0
    assert "READY" in output
    assert "EXIT: 0" in output


def test_main_exits_two_when_obligations_remain(monkeypatch: pytest.MonkeyPatch):
    code, output = _run_main(monkeypatch, _client([_payment("p1", status="submitted")]))
    assert code == AUDIT.EXIT_NOT_READY == 2
    assert "NOT READY" in output
    assert "EXIT: 2" in output


def test_main_exits_two_when_credentials_missing(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(AUDIT, "_load_dotenv", lambda: None)
    monkeypatch.delenv("SUPABASE_URL", raising=False)
    monkeypatch.delenv("SUPABASE_SERVICE_KEY", raising=False)
    monkeypatch.delenv("SUPABASE_KEY", raising=False)
    out = io.StringIO()
    code = AUDIT.main([], stdout=out)
    assert code == AUDIT.EXIT_NOT_READY
    assert "ERROR" in out.getvalue()


def test_main_credentials_missing_json_payload(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(AUDIT, "_load_dotenv", lambda: None)
    monkeypatch.delenv("SUPABASE_URL", raising=False)
    monkeypatch.delenv("SUPABASE_SERVICE_KEY", raising=False)
    monkeypatch.delenv("SUPABASE_KEY", raising=False)
    out = io.StringIO()
    code = AUDIT.main(["--json"], stdout=out)
    assert code == AUDIT.EXIT_NOT_READY
    payload = json.loads(out.getvalue())
    assert "error" in payload


def test_main_fails_closed_when_client_raises(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(AUDIT, "_load_dotenv", lambda: None)
    monkeypatch.setenv("SUPABASE_URL", "https://example.supabase.co")
    monkeypatch.setenv("SUPABASE_SERVICE_KEY", "service-role-key")

    def boom(_url: str, _key: str) -> Any:
        raise RuntimeError("database unreachable")

    monkeypatch.setattr(AUDIT, "_build_client", boom)
    out = io.StringIO()
    code = AUDIT.main([], stdout=out)
    assert code == AUDIT.EXIT_NOT_READY
    assert "ERROR" in out.getvalue()


def test_main_json_report_shape(monkeypatch: pytest.MonkeyPatch):
    code, output = _run_main(
        monkeypatch,
        _client([_payment("p1", status="queued")]),
        argv=["--json"],
    )
    assert code == AUDIT.EXIT_NOT_READY
    report = json.loads(output)
    assert report["ready_for_cutover"] is False
    assert report["summary"]["in_flight_total"] == 1
    assert report["payment_requests"]["total"] == 1
    assert report["guild_id"] is None


def test_main_guild_id_argument_is_forwarded(monkeypatch: pytest.MonkeyPatch):
    payments = [
        _payment("g1-pay", guild_id=1, status="queued"),
        _payment("g2-pay", guild_id=2, status="queued"),
    ]
    code, output = _run_main(monkeypatch, _client(payments), argv=["--guild-id", "2", "--json"])
    assert code == AUDIT.EXIT_NOT_READY
    report = json.loads(output)
    assert report["guild_id"] == 2
    assert report["summary"]["payment_requests"] == 1
    assert report["payment_requests"]["unsent"][0]["payment_id"] == "g2-pay"


# --------------------------------------------------- 2. SQL <-> SPA contract


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _view_body(sql_text: str, view_name: str) -> str:
    marker = f"CREATE VIEW public.{view_name} AS"
    assert marker in sql_text, f"missing `{marker}` in migration"
    rest = sql_text.split(marker, 1)[1]
    # Cut at the next top-level statement instead of the first ";": the grants
    # migration carries a `;` inside a SQL comment, which would truncate a naive
    # split-on-semicolon before the view's top-level SELECT was even reached.
    next_stmt = re.search(
        r"^(?:COMMENT\s+ON|DROP\s+VIEW|CREATE\s+(?:OR\s+REPLACE\s+)?(?:FUNCTION|VIEW|TABLE)"
        r"|GRANT\s|REVOKE\s)",
        rest,
        flags=re.MULTILINE,
    )
    return rest[: next_stmt.start()] if next_stmt else rest


def _view_output_columns(sql_text: str, view_name: str) -> set:
    """Column aliases of the view's *top-level* SELECT (CTE aliases excluded)."""
    lines = _view_body(sql_text, view_name).splitlines()
    select_rows = [i for i, line in enumerate(lines) if line.startswith("SELECT")]
    assert select_rows, f"no top-level SELECT found for {view_name}"
    top_select = select_rows[0]
    from_rows = [
        i for i, line in enumerate(lines) if i > top_select and line.startswith("FROM ")
    ]
    assert from_rows, f"no top-level FROM found for {view_name}"
    top_from = from_rows[0]
    columns = set()
    for line in lines[top_select + 1 : top_from]:
        aliases = re.findall(r"\bAS\s+([a-z_][a-z0-9_]*)\b", line, flags=re.IGNORECASE)
        if aliases:
            columns.add(aliases[-1].lower())
    return columns


def _ts_interface_fields(source: str, interface: str) -> List[str]:
    match = re.search(rf"interface\s+{interface}\s*\{{", source)
    assert match is not None, f"interface {interface} not found"
    depth = 1
    i = match.end()
    while depth and i < len(source):
        if source[i] == "{":
            depth += 1
        elif source[i] == "}":
            depth -= 1
        i += 1
    body = source[match.end() : i - 1]
    return re.findall(r"^\s*([A-Za-z_][A-Za-z0-9_]*)\??\s*:", body, flags=re.MULTILINE)


def _queried_columns(source: str, view_name: str) -> set:
    """Columns named in `?select=`/`?order=`/`?<col>=eq.` on a view request."""
    columns = set()
    for match in re.finditer(rf"{view_name}\?([^\"'`\s]+)", source):
        query = match.group(1)
        for select in re.findall(r"select=([^&]+)", query):
            if select != "*":
                columns.update(part for part in select.split(",") if part)
        for order in re.findall(r"(?:^|&)order=([a-z_][a-z0-9_]*)\.", query):
            columns.add(order)
        for column in re.findall(r"[?&]([a-z_][a-z0-9_]*)=eq\.", query):
            columns.add(column)
    return columns


@pytest.fixture(scope="module")
def views_sql() -> str:
    if not SQL_VIEWS_FILE.exists():
        pytest.skip(f"cross-repo migration unavailable: {SQL_VIEWS_FILE}")
    return _read(SQL_VIEWS_FILE)


@pytest.mark.parametrize(
    "view_name, expected",
    [
        ("public_grants_view", EXPECTED_GRANTS_VIEW_COLUMNS),
        ("public_pool_view", EXPECTED_POOL_VIEW_COLUMNS),
    ],
)
def test_view_output_columns_match_contract(views_sql: str, view_name: str, expected: set):
    assert _view_output_columns(views_sql, view_name) == expected


def test_grants_page_interface_is_subset_of_view(views_sql: str):
    source = _read(SPA_ROOT / "src" / "GrantsPage.tsx")
    fields = set(_ts_interface_fields(source, "Grant"))
    assert fields, "failed to parse Grant interface"
    view_columns = _view_output_columns(views_sql, "public_grants_view")
    missing = fields - view_columns
    assert not missing, f"GrantsPage.tsx reads fields absent from public_grants_view: {sorted(missing)}"


def test_app_pool_interface_is_subset_of_view(views_sql: str):
    source = _read(SPA_ROOT / "src" / "App.tsx")
    fields = set(_ts_interface_fields(source, "ComputePool"))
    assert fields, "failed to parse ComputePool interface"
    view_columns = _view_output_columns(views_sql, "public_pool_view")
    missing = fields - view_columns
    assert not missing, f"App.tsx reads fields absent from public_pool_view: {sorted(missing)}"


def test_explicit_query_columns_exist_in_views(views_sql: str):
    grants_source = _read(SPA_ROOT / "src" / "GrantsPage.tsx")
    app_source = _read(SPA_ROOT / "src" / "App.tsx")

    grants_cols = _queried_columns(grants_source, "public_grants_view")
    pool_cols = _queried_columns(app_source, "public_pool_view")

    # Guards that the extractor actually saw the embedded request URLs.
    assert "created_at" in grants_cols
    assert {"guild_id", "treasury_funded_usd"} <= pool_cols

    grants_view = _view_output_columns(views_sql, "public_grants_view")
    pool_view = _view_output_columns(views_sql, "public_pool_view")
    assert grants_cols <= grants_view, f"unknown columns queried: {sorted(grants_cols - grants_view)}"
    assert pool_cols <= pool_view, f"unknown columns queried: {sorted(pool_cols - pool_view)}"


# ------------------------------------------------------- 3. SPA / copy invariants


@pytest.mark.parametrize(
    "relative",
    ["src/services/funds.ts", "src/data/showcase.ts", "src/types/showcase.ts"],
)
def test_dead_spa_modules_stay_deleted(relative: str):
    if not SPA_ROOT.is_dir():
        pytest.skip(f"SPA checkout unavailable: {SPA_ROOT}")
    assert not (SPA_ROOT / relative).exists(), f"{relative} must not exist"


def test_railway_never_uses_npx_yes_serve():
    if not SPA_ROOT.is_dir():
        pytest.skip(f"SPA checkout unavailable: {SPA_ROOT}")
    railway_path = SPA_ROOT / "railway.json"
    if not railway_path.is_file():
        return  # Native Railway Railpack Caddy static deploy (no custom railway.json)
    text = _read(railway_path)
    assert "npx --yes serve" not in text
    config = json.loads(text)
    start = config["deploy"]["startCommand"]
    assert "npx" not in start


def test_index_html_open_graph_urls_are_absolute():
    if not SPA_ROOT.is_dir():
        pytest.skip(f"SPA checkout unavailable: {SPA_ROOT}")
    text = _read(SPA_ROOT / "index.html")
    for prop in ("og:url", "og:image", "twitter:image"):
        match = re.search(rf'property="{re.escape(prop)}"\s+content="([^"]+)"', text) or re.search(
            rf'name="{re.escape(prop)}"\s+content="([^"]+)"', text
        )
        assert match is not None, f"missing meta {prop}"
        value = match.group(1)
        assert value.startswith("https://artcompute.org/"), f"{prop} is not absolute: {value}"
    canonical = re.search(r'rel="canonical"\s+href="([^"]+)"', text)
    assert canonical is not None
    assert canonical.group(1) == "https://artcompute.org/"
    # No protocol-relative or root-relative asset references in the social tags.
    assert 'content="//artcompute.org' not in text
    assert 'content="/' not in text


def test_grants_post_copy_and_donation_wallet():
    text = _read(GRANTS_POST)
    assert DONATION_WALLET in text
    assert "paid in SOL" not in text.lower()
    assert "openrouter.ai" not in text.lower()
    # The donation wallet must be labelled as a treasury, not a payout path.
    assert "treasury" in text.lower()
    assert "never paid out in crypto" in text.lower()


def test_grants_cog_drops_openrouter_credits_reference():
    text = _read(GRANTS_COG)
    assert "openrouter.ai/credits" not in text


# ----------------------------------------------------------- 4. SPA build gate


def test_spa_lint_and_build_are_clean():
    if not SPA_ROOT.is_dir():
        pytest.skip(f"SPA checkout unavailable: {SPA_ROOT}")
    if shutil.which("npm") is None:
        pytest.skip("npm not available on PATH")
    if not (SPA_ROOT / "node_modules").is_dir():
        pytest.skip("node_modules not installed in SPA checkout")

    for script in ("lint", "build"):
        proc = subprocess.run(
            ["npm", "run", script],
            cwd=str(SPA_ROOT),
            capture_output=True,
            text=True,
            timeout=900,
        )
        assert proc.returncode == 0, (
            f"`npm run {script}` failed with {proc.returncode}:\n"
            f"--- stdout ---\n{proc.stdout}\n--- stderr ---\n{proc.stderr}"
        )
