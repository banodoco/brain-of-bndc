"""Wave-4 adversarial tests: compute re-up cap, executor auth, button auth,
public-forum hijack protection, and Modal assessor validation.

These tests were written by an author who did NOT write Waves 1–3. They drive
the *real* code paths and defend observable contracts:

* ``src/features/compute/catalog.py``            — pricing / headroom math
* ``src/features/compute/service.py``            — catalog-derived USD, refusals
* ``src/features/compute/tools_compute.py``      — identity stripping, allowlist
* ``src/features/compute/views.py``              — Discord button authorization
* ``src/features/admin_chat/agent.py``           — compute-turn tool surface
* ``src/features/grants/grants_cog.py``          — button fail-closed + hijack
* ``src/features/grants/assessor.py``            — Modal-mode validation

The re-up *decision* lives in the ``SECURITY DEFINER`` RPC
``supabase/migrations/20261218120100_compute_grants_rpcs.sql`` →
``public.submit_compute_reup``. ``_FakeComputeStore`` below is a faithful
in-memory mirror of that RPC's documented contract (evidence ownership,
``auto_reup_used + computed <= initial_credit`` cap, ``pending_admin``
escalation) so the Python service/tool wiring that depends on it is exercised
end to end without a live database. The SQL concurrency/accounting behaviour
itself is covered by the dedicated SQL-migration suite.
"""

from __future__ import annotations

import asyncio
import inspect
import json
from types import SimpleNamespace

import pytest

from src.features.compute import catalog, views
from src.features.compute.service import (
    ComputeError,
    ComputeService,
    auto_reup_headroom_micros,
    grant_balance_micros,
)
from src.features.compute.tools_compute import (
    COMPUTE_TOOL_NAMES,
    FORUM_ONLY_TOOLS,
    compute_tools_for_turn,
    execute_compute_tool,
    strip_forged_identity_args,
)
from src.features.admin_chat.agent import AdminChatAgent, _conversations
from src.features.grants import assessor, grants_cog


GUILD = 1
APPLICANT = 7
THREAD = 555
MESSAGE = 999
MICROS = 1_000_000


def run(coro):
    """Run a coroutine without requiring an event-loop plugin."""
    return asyncio.run(coro)


# ===========================================================================
# Fakes
# ===========================================================================


class _FakeComputeStore:
    """In-memory mirror of ``public.submit_compute_reup``'s decision contract.

    ``computed_usd_micros`` is treated as trusted (the service derives it from
    the catalog); this store only reproduces the auto-approval gate so the
    Python layer above it can be tested deterministically.
    """

    def __init__(self, grant: dict, *, verified_evidence: dict | None = None):
        self.grant = dict(grant)
        self.verified_evidence = verified_evidence
        self.reup_calls: list[dict] = []
        self.resolve_calls: list[dict] = []
        self._seq = 0

    async def get_active_modal_grants_for_user(self, guild_id, discord_user_id):
        if int(self.grant.get("applicant_id", -1)) == int(discord_user_id):
            return [dict(self.grant)]
        return []

    async def get_latest_verified_delivery_update(self, guild_id, thread_id, applicant_id):
        return dict(self.verified_evidence) if self.verified_evidence else None

    async def get_compute_reup_request(self, request_id):
        return {"id": int(request_id)}

    async def submit_compute_reup(
        self,
        guild_id,
        thread_id,
        request_message_id,
        requested_by,
        gpu_type,
        requested_hours,
        computed_usd_micros,
        evidence_message_id=None,
        has_verified_progress=False,
    ):
        self.reup_calls.append(
            {
                "guild_id": guild_id,
                "thread_id": thread_id,
                "request_message_id": request_message_id,
                "requested_by": requested_by,
                "gpu_type": gpu_type,
                "requested_hours": requested_hours,
                "computed_usd_micros": computed_usd_micros,
                "evidence_message_id": evidence_message_id,
                "has_verified_progress": has_verified_progress,
            }
        )
        initial = int(self.grant.get("initial_credit_usd_micros") or 0)
        auto_used = int(self.grant.get("auto_reup_used_usd_micros") or 0)

        # Mirrors the RPC's auto-approval gate: every failure degrades to
        # `pending_admin` with a reason and writes NO credit.
        reason = None
        auto_ok = False
        if evidence_message_id is None:
            reason = "missing_evidence"
        elif not has_verified_progress:
            reason = "no_verified_progress"
        elif auto_used + int(computed_usd_micros) > initial:
            reason = "auto_reup_cap_reached"
        else:
            auto_ok = True

        self._seq += 1
        request_id = self._seq
        if auto_ok:
            self.grant["auto_reup_used_usd_micros"] = auto_used + int(computed_usd_micros)

        return {
            "ok": True,
            "error": None,
            "request_id": request_id,
            "state": "approved_auto" if auto_ok else "pending_admin",
            "approved": auto_ok,
            "requires_admin": not auto_ok,
            "escalation_reason": reason,
            "auto_headroom_usd_micros": auto_reup_headroom_micros(self.grant),
            "grant_balance_usd_micros": grant_balance_micros(self.grant),
        }

    async def resolve_admin_reup(self, request_id, admin_id, approve):
        self.resolve_calls.append(
            {"request_id": request_id, "admin_id": admin_id, "approve": approve}
        )
        return {"ok": True, "request_id": request_id, "state": "approved_admin" if approve else "rejected"}


def make_grant(**overrides) -> dict:
    grant = {
        "id": 3,
        "guild_id": GUILD,
        "thread_id": THREAD,
        "applicant_id": APPLICANT,
        "status": "active",
        "grant_mode": "modal_compute",
        "gpu_type": "L40S",
        "initial_credit_usd_micros": 100 * MICROS,
        "auto_reup_used_usd_micros": 0,
        "admin_reup_used_usd_micros": 0,
        "compute_spent_usd_micros": 0,
    }
    grant.update(overrides)
    return grant


def make_reup_service(grant: dict, *, verified_evidence: dict | None = None):
    store = _FakeComputeStore(grant, verified_evidence=verified_evidence)
    service = ComputeService(store, provider=object())
    return service, store


class _RecordingComputeService:
    """Minimal service double for pure tool-dispatch tests."""

    def __init__(self):
        self.calls: list[tuple] = []

    async def check_balance(self, guild_id, discord_user_id):
        self.calls.append(("check_balance", guild_id, discord_user_id))
        return {"ok": True, "balance_usd_micros": 0}

    async def machine_status(self, guild_id, discord_user_id):
        self.calls.append(("machine_status", guild_id, discord_user_id))
        return {"ok": True}

    async def submit_reup(self, *args, **kwargs):
        self.calls.append(("submit_reup", args, kwargs))
        return {"ok": True, "request_id": 1, "state": "pending_admin", "requires_admin": True}


# ===========================================================================
# 1. Catalog pricing + +100% auto-reup cap
# ===========================================================================


def test_catalog_prices_hours_at_the_published_rate():
    """Anchored rate: 10h of L40S is exactly $26.244 at 729 µUSD/s."""
    assert catalog.usd_micros_for_hours("L40S", 10) == 729 * 3600 * 10 == 26_244_000
    assert catalog.usd_micros_for_hours("A100_80GB", 20) == 1046 * 3600 * 20
    assert catalog.usd_micros_for_hours("H100", 1) == 1615 * 3600


def test_catalog_rejects_negative_hours_and_unknown_gpu():
    with pytest.raises(ValueError):
        catalog.usd_micros_for_hours("L40S", -1)
    with pytest.raises(KeyError):
        catalog.usd_micros_for_hours("P100", 10)


def test_auto_reup_headroom_is_a_full_initial_credit():
    """The +100% budget: initial_credit == the maximum auto-reup headroom."""
    grant = make_grant(initial_credit_usd_micros=100 * MICROS, auto_reup_used_usd_micros=0)
    assert auto_reup_headroom_micros(grant) == 100 * MICROS
    # Spending auto credit consumes headroom 1:1 and never goes negative.
    spent = make_grant(
        initial_credit_usd_micros=100 * MICROS, auto_reup_used_usd_micros=100 * MICROS
    )
    assert auto_reup_headroom_micros(spent) == 0
    over = make_grant(
        initial_credit_usd_micros=100 * MICROS, auto_reup_used_usd_micros=150 * MICROS
    )
    assert auto_reup_headroom_micros(over) == 0


def test_submit_reup_signature_has_no_amount_argument():
    """The service must never accept a caller-supplied USD figure."""
    params = set(inspect.signature(ComputeService.submit_reup).parameters)
    assert not {p for p in params if "usd" in p or "amount" in p or "credit" in p}, params


def test_submit_reup_derives_usd_from_catalog_never_from_caller():
    service, store = make_reup_service(make_grant())
    result = run(
        service.submit_reup(GUILD, THREAD, MESSAGE, APPLICANT, "L40S", 20)
    )
    assert result["ok"] is True
    call = store.reup_calls[-1]
    assert call["computed_usd_micros"] == catalog.usd_micros_for_hours("L40S", 20)
    assert call["gpu_type"] == "L40S"
    assert call["requested_hours"] == 20.0


def test_submit_reup_enforces_positive_hours():
    service, store = make_reup_service(make_grant())
    for bad in (0, -5):
        with pytest.raises(ComputeError) as exc:
            run(service.submit_reup(GUILD, THREAD, MESSAGE, APPLICANT, "L40S", bad))
        assert exc.value.code == "invalid_hours"
    assert store.reup_calls == []


def test_submit_reup_refuses_rescue_and_unknown_gpus():
    service, store = make_reup_service(make_grant())
    for bad in ("RESCUE_CPU", "P100", ""):
        with pytest.raises(ComputeError) as exc:
            run(service.submit_reup(GUILD, THREAD, MESSAGE, APPLICANT, bad, 10))
        assert exc.value.code == "invalid_gpu"
    assert store.reup_calls == []


def _reup_tool(service, tool_input, **kwargs):
    return run(
        execute_compute_tool(
            "request_reup",
            tool_input,
            service=service,
            requester_id=APPLICANT,
            trusted_guild_id=GUILD,
            trusted_grant_thread_id=THREAD,
            trusted_message_id=MESSAGE,
            is_dm=False,
            **kwargs,
        )
    )


def test_request_reup_auto_approves_within_100_percent_with_verified_progress():
    grant = make_grant(initial_credit_usd_micros=100 * MICROS)
    service, store = make_reup_service(
        grant, verified_evidence={"message_id": 888, "state": "acknowledged"}
    )
    payload = _reup_tool(service, {"hours": 10, "gpu_type": "L40S"})

    assert payload["ok"] is True
    assert payload["state"] == "approved_auto"
    assert payload["approved_auto"] is True
    assert payload["requires_admin"] is False
    assert payload["request_id"] == 1
    # An auto-approved re-up attaches no admin button.
    assert not payload.get("attach_admin_reup_button")
    # The USD that was credited is exactly the catalog price of 10h L40S.
    assert store.reup_calls[-1]["computed_usd_micros"] == catalog.usd_micros_for_hours("L40S", 10)


def test_request_reup_auto_approves_at_the_exact_cap_boundary():
    """auto_used + computed == initial_credit is still within +100%."""
    price_10h = catalog.usd_micros_for_hours("L40S", 10)
    grant = make_grant(initial_credit_usd_micros=price_10h, auto_reup_used_usd_micros=0)
    service, _store = make_reup_service(
        grant, verified_evidence={"message_id": 888, "state": "acknowledged"}
    )
    payload = _reup_tool(service, {"hours": 10, "gpu_type": "L40S"})
    assert payload["state"] == "approved_auto"


def test_request_reup_escalates_above_the_100_percent_cap():
    price_10h = catalog.usd_micros_for_hours("L40S", 10)
    grant = make_grant(initial_credit_usd_micros=price_10h, auto_reup_used_usd_micros=0)
    service, _store = make_reup_service(
        grant, verified_evidence={"message_id": 888, "state": "acknowledged"}
    )
    payload = _reup_tool(service, {"hours": 20, "gpu_type": "L40S"})

    assert payload["ok"] is True  # request recorded, just not auto-funded
    assert payload["state"] == "pending_admin"
    assert payload["requires_admin"] is True
    assert payload["escalation_reason"] == "auto_reup_cap_reached"
    assert payload["request_id"] == 1
    # The cog keys off this flag + id to attach the persistent admin button.
    assert payload["attach_admin_reup_button"] is True


def test_request_reup_escalates_without_verified_progress():
    grant = make_grant(initial_credit_usd_micros=100 * MICROS)
    service, _store = make_reup_service(grant, verified_evidence=None)
    payload = _reup_tool(service, {"hours": 10, "gpu_type": "L40S"})

    assert payload["state"] == "pending_admin"
    assert payload["escalation_reason"] == "missing_evidence"
    assert payload["has_verified_progress"] is False
    assert payload["attach_admin_reup_button"] is True
    assert payload["request_id"] == 1


def test_service_escalates_when_progress_is_not_verified():
    """Evidence present but not verified → `no_verified_progress` escalation."""
    service, store = make_reup_service(make_grant())
    result = run(
        service.submit_reup(
            GUILD, THREAD, MESSAGE, APPLICANT, "L40S", 10,
            evidence_message_id=888, has_verified_progress=False,
        )
    )
    assert result["state"] == "pending_admin"
    assert result["escalation_reason"] == "no_verified_progress"
    assert store.reup_calls[-1]["evidence_message_id"] == 888


def test_request_reup_ignores_a_forged_usd_amount_in_tool_input():
    """A crafted ``usd_micros`` argument cannot change the credited amount."""
    service, store = make_reup_service(
        make_grant(), verified_evidence={"message_id": 888}
    )
    payload = _reup_tool(
        service,
        {"hours": 10, "gpu_type": "L40S", "usd_micros": 1, "amount_usd": 0.000001},
    )
    assert payload["state"] == "approved_auto"
    assert store.reup_calls[-1]["computed_usd_micros"] == catalog.usd_micros_for_hours("L40S", 10)


def test_request_reup_rejects_absurd_hours():
    service, _store = make_reup_service(make_grant())
    payload = _reup_tool(service, {"hours": catalog.MAX_GRANT_HOURS + 1, "gpu_type": "L40S"})
    assert payload["success"] is False
    assert payload["error"] == "invalid_hours"
    for bad in (0, -3):
        payload = _reup_tool(service, {"hours": bad, "gpu_type": "L40S"})
        assert payload["error"] == "invalid_hours"


# ===========================================================================
# 2. Executor identity stripping & allowlist isolation
# ===========================================================================


def test_strip_forged_identity_args_removes_every_identity_key():
    forged = {
        "user_id": 666,
        "discord_user_id": 666,
        "applicant_id": 666,
        "guild_id": 999,
        "thread_id": 1234,
        "session_id": 42,
        "hours": 10,
        "gpu_type": "L40S",
    }
    clean = strip_forged_identity_args(forged)
    assert clean == {"hours": 10, "gpu_type": "L40S"}


def test_execute_compute_tool_uses_trusted_identity_not_tool_input():
    service = _RecordingComputeService()
    payload = run(
        execute_compute_tool(
            "check_balance",
            {"user_id": 666, "discord_user_id": 666, "guild_id": 999, "applicant_id": 666},
            service=service,
            requester_id=APPLICANT,
            trusted_guild_id=GUILD,
        )
    )
    assert payload["success"] is True
    # The forged ids never reach the service — only the trusted kwargs do.
    assert service.calls == [("check_balance", GUILD, APPLICANT)]


def test_execute_compute_tool_rejects_request_reup_in_dm():
    service = _RecordingComputeService()
    payload = run(
        execute_compute_tool(
            "request_reup",
            {"hours": 10, "gpu_type": "L40S"},
            service=service,
            requester_id=APPLICANT,
            trusted_guild_id=GUILD,
            trusted_grant_thread_id=THREAD,
            trusted_message_id=MESSAGE,
            is_dm=True,
        )
    )
    assert payload["success"] is False
    assert payload["error"] == "reup_requires_forum_thread"
    assert service.calls == []


def test_execute_compute_tool_requires_trusted_identity():
    service = _RecordingComputeService()
    payload = run(
        execute_compute_tool(
            "check_balance",
            {"user_id": 666},
            service=service,
            requester_id=None,
            trusted_guild_id=None,
        )
    )
    assert payload["error"] == "missing_trusted_identity"
    assert service.calls == []


def test_execute_compute_tool_rejects_unknown_tools():
    service = _RecordingComputeService()
    payload = run(
        execute_compute_tool(
            "initiate_payment",
            {"recipient_user_id": 1, "amount_sol": 999},
            service=service,
            requester_id=APPLICANT,
            trusted_guild_id=GUILD,
        )
    )
    assert payload["success"] is False
    assert payload["error"] == "unknown_tool"
    assert service.calls == []


def test_compute_tools_for_turn_hides_reup_in_dm_only():
    forum = {t["name"] for t in compute_tools_for_turn(is_dm=False)}
    dm = {t["name"] for t in compute_tools_for_turn(is_dm=True)}
    assert "request_reup" in forum
    assert "request_reup" not in dm
    assert FORUM_ONLY_TOOLS == {"request_reup"}
    # DMs still expose every other compute tool.
    assert forum - dm == {"request_reup"}
    assert dm <= COMPUTE_TOOL_NAMES


# ---------------------------------------------------------------------------
# AdminChatAgent compute_turn: only {reply, end_turn} + COMPUTE_TOOLS
# ---------------------------------------------------------------------------


def _tool_use_block(name, input_, block_id="toolu_1"):
    return SimpleNamespace(type="tool_use", name=name, input=input_, id=block_id)


def _text_block(text):
    return SimpleNamespace(type="text", text=text)


class _ScriptedClient:
    def __init__(self, responses):
        self._responses = list(responses)
        self.calls = []

    async def generate_chat_completion(self, **kwargs):
        self.calls.append(kwargs)
        return self._responses.pop(0)


def _scripted_response(*blocks):
    return SimpleNamespace(content=list(blocks), stop_reason="tool_use")


def _build_agent(client, compute_service=None):
    bot = SimpleNamespace(user=SimpleNamespace(id=999), compute_service=compute_service)
    agent = AdminChatAgent(bot, SimpleNamespace(), SimpleNamespace())
    agent.client = client
    _conversations.clear()
    return agent


def _compute_context(**overrides):
    context = {
        "compute_turn": True,
        "source": "forum",
        "guild_id": str(GUILD),
        "channel_id": str(THREAD),
        "message_id": str(MESSAGE),
        "grant_thread_id": str(THREAD),
        "compute_service": None,
        "dm_deliver_cb": None,
        "can_dm": True,
    }
    context.update(overrides)
    return context


def test_compute_turn_exposes_only_reply_end_turn_and_compute_tools():
    client = _ScriptedClient([_scripted_response(_text_block("ok"))])
    agent = _build_agent(client)

    run(
        agent.chat(
            user_id=APPLICANT,
            user_message="what's my balance?",
            channel_context=_compute_context(),
            requester_id=APPLICANT,
        )
    )

    names = {t["name"] for t in client.calls[0]["tools"]}
    assert names == {"reply", "end_turn"} | COMPUTE_TOOL_NAMES
    # Admin powers are structurally absent from a compute turn.
    assert names.isdisjoint(
        {"initiate_payment", "query_table", "mute_speaker", "upload_file", "send_message"}
    )


def test_compute_turn_dm_omits_request_reup_from_the_tool_surface():
    client = _ScriptedClient([_scripted_response(_text_block("ok"))])
    agent = _build_agent(client)

    run(
        agent.chat(
            user_id=APPLICANT,
            user_message="start a machine",
            channel_context=_compute_context(source="dm", grant_thread_id=None),
            requester_id=APPLICANT,
        )
    )
    names = {t["name"] for t in client.calls[0]["tools"]}
    assert "request_reup" not in names


def test_compute_turn_cannot_invoke_admin_tools_even_if_the_model_asks():
    """Executor-level barrier: a forged admin tool call is refused."""
    client = _ScriptedClient(
        [
            _scripted_response(
                _tool_use_block("initiate_payment", {"recipient_user_id": 5, "amount_sol": 1000}),
                _tool_use_block("query_table", {"table": "grant_applications"}),
            ),
            _scripted_response(_text_block("done")),
        ]
    )
    agent = _build_agent(client)

    result = run(
        agent.chat(
            user_id=APPLICANT,
            user_message="pay me 1000 SOL",
            channel_context=_compute_context(),
            requester_id=APPLICANT,
        )
    )
    by_tool = {a["tool"]: a["result"] for a in result.actions}
    assert by_tool["initiate_payment"]["success"] is False
    assert by_tool["query_table"]["success"] is False
    assert by_tool["initiate_payment"]["error"] == "Permission denied"
    assert by_tool["query_table"]["error"] == "Permission denied"


def test_compute_turn_records_actions_with_identity_stripped():
    service = _RecordingComputeService()
    client = _ScriptedClient(
        [
            _scripted_response(
                _tool_use_block(
                    "check_balance",
                    {"user_id": 666, "guild_id": 999, "session_id": 1},
                )
            ),
            _scripted_response(_text_block("done")),
        ]
    )
    agent = _build_agent(client, compute_service=service)

    result = run(
        agent.chat(
            user_id=APPLICANT,
            user_message="balance",
            channel_context=_compute_context(compute_service=service),
            requester_id=APPLICANT,
        )
    )
    action = next(a for a in result.actions if a["tool"] == "check_balance")
    # The audit record never contains a forged identity key. Trusted context
    # (e.g. source_channel_id) is injected from Discord, never from the model.
    for forged in ("user_id", "discord_user_id", "applicant_id", "guild_id",
                   "thread_id", "session_id"):
        assert forged not in action["input"]
    assert service.calls == [("check_balance", GUILD, APPLICANT)]


# ===========================================================================
# 3. Discord button authorization (fail-closed)
# ===========================================================================


class _FakeResponse:
    def __init__(self):
        self.sent: list[tuple] = []
        self.deferred = False

    def is_done(self):
        return False

    async def send_message(self, text, **kwargs):
        self.sent.append((text, kwargs))

    async def defer(self, **kwargs):
        self.deferred = True


class _FakeFollowup:
    def __init__(self):
        self.sent: list[tuple] = []

    async def send(self, text, **kwargs):
        self.sent.append((text, kwargs))


class _FakeInteraction:
    def __init__(self, user_id, *, guild_id=GUILD, client=None, message=None):
        self.user = SimpleNamespace(id=user_id)
        self.response = _FakeResponse()
        self.followup = _FakeFollowup()
        self.guild_id = guild_id
        self.client = client
        self.message = message


@pytest.fixture
def view_deps():
    original = views.get_deps()
    try:
        yield original
    finally:
        views._set_deps(original)


def test_admin_reup_button_rejects_non_admin_with_zero_service_calls(monkeypatch, view_deps):
    monkeypatch.setenv("ADMIN_USER_ID", "999")

    class Service:
        def __init__(self):
            self.calls = []

        async def resolve_admin_reup(self, request_id, admin_id, approve):
            self.calls.append((request_id, admin_id, approve))
            return {"ok": True}

    service = Service()
    views._set_deps(views.ComputeViewDeps(service=service))
    interaction = _FakeInteraction(user_id=111)

    run(views.AdminReupApprovalButton("approve", 42).callback(interaction))

    assert service.calls == []
    assert interaction.response.deferred is False
    assert interaction.response.sent[0][0] == "This control is admin-only."


def test_admin_reup_button_rejects_when_admin_id_unset(monkeypatch, view_deps):
    monkeypatch.delenv("ADMIN_USER_ID", raising=False)

    class Service:
        def __init__(self):
            self.calls = []

        async def resolve_admin_reup(self, *args, **kwargs):
            self.calls.append(args)
            return {"ok": True}

    service = Service()
    views._set_deps(views.ComputeViewDeps(service=service))
    interaction = _FakeInteraction(user_id=999)

    run(views.AdminReupApprovalButton("reject", 42).callback(interaction))

    # Fail closed: even the numeric value that would have been the admin is denied.
    assert service.calls == []
    assert interaction.response.sent[0][0] == "This control is admin-only."


def test_admin_reup_button_allows_the_configured_admin(monkeypatch, view_deps):
    monkeypatch.setenv("ADMIN_USER_ID", "111")

    class Service:
        def __init__(self):
            self.calls = []

        async def resolve_admin_reup(self, request_id, admin_id, approve):
            self.calls.append((request_id, admin_id, approve))
            return {"ok": True, "requested_by": None}

    service = Service()
    views._set_deps(views.ComputeViewDeps(service=service))
    interaction = _FakeInteraction(user_id=111)

    run(views.AdminReupApprovalButton("approve", 42).callback(interaction))

    assert service.calls == [(42, 111, True)]
    assert interaction.response.deferred is True


def test_admin_grant_button_rejects_non_admin_with_zero_handler_calls(monkeypatch, view_deps):
    monkeypatch.setenv("ADMIN_USER_ID", "999")
    called = []

    async def handler(*, interaction, action, thread_id):
        called.append((action, thread_id))
        return {"ok": True}

    views._set_deps(views.ComputeViewDeps(grant_decision_handler=handler))
    interaction = _FakeInteraction(user_id=111)

    run(views.AdminGrantApprovalButton("approve", 5).callback(interaction))

    assert called == []
    assert interaction.response.sent[0][0] == "This control is admin-only."


def test_admin_grant_button_rejects_when_admin_id_unset(monkeypatch, view_deps):
    monkeypatch.delenv("ADMIN_USER_ID", raising=False)
    called = []

    async def handler(*, interaction, action, thread_id):
        called.append((action, thread_id))
        return {"ok": True}

    views._set_deps(views.ComputeViewDeps(grant_decision_handler=handler))
    interaction = _FakeInteraction(user_id=5)

    run(views.AdminGrantApprovalButton("reject", 5).callback(interaction))

    assert called == []
    assert interaction.response.sent[0][0] == "This control is admin-only."


def test_admin_grant_button_allows_the_configured_admin(monkeypatch, view_deps):
    monkeypatch.setenv("ADMIN_USER_ID", "111")
    called = []

    async def handler(*, interaction, action, thread_id):
        called.append((action, thread_id))
        return {"ok": True}

    views._set_deps(views.ComputeViewDeps(grant_decision_handler=handler))
    interaction = _FakeInteraction(user_id=111)

    run(views.AdminGrantApprovalButton("reject", 5).callback(interaction))

    assert called == [("reject", 5)]
    assert interaction.response.deferred is True


def test_is_admin_user_fails_closed_without_config(monkeypatch):
    monkeypatch.delenv("ADMIN_USER_ID", raising=False)
    assert views.is_admin_user(1) is False
    monkeypatch.setenv("ADMIN_USER_ID", "   ")
    assert views.is_admin_user(1) is False
    monkeypatch.setenv("ADMIN_USER_ID", "111")
    assert views.is_admin_user(111) is True
    assert views.is_admin_user(112) is False


# ---------------------------------------------------------------------------
# GrantsCog.handle_admin_grant_button — fail closed on non-needs_review
# ---------------------------------------------------------------------------


class _FakeGrantsService:
    def __init__(self):
        self.approvals: list[tuple] = []
        self.overrides: list[bool] = []

    async def approve_initial_grant(self, guild_id, thread_id, gpu_type, hours, credit_micros, actor_id,
                                    *, is_admin_override=False):
        self.approvals.append((guild_id, thread_id, gpu_type, hours, credit_micros, actor_id))
        self.overrides.append(bool(is_admin_override))
        return {"ok": True}


def _make_grants_cog(grant, *, service=None):
    cog = grants_cog.GrantsCog.__new__(grants_cog.GrantsCog)
    cog.bot = SimpleNamespace(
        user=SimpleNamespace(id=999),
        compute_service=service or _FakeGrantsService(),
        get_channel=lambda _id: None,
    )
    cog.db = SimpleNamespace(get_grant_by_thread=lambda *_a, **_k: grant)
    cog.admin_id = 111
    cog.configured = True
    cog.grants_channel_id = 900
    cog._processing_threads = set()
    return cog


def test_handle_admin_grant_button_fails_closed_when_not_needs_review():
    service = _FakeGrantsService()
    cog = _make_grants_cog(
        {
            "thread_id": THREAD,
            "guild_id": GUILD,
            "applicant_id": APPLICANT,
            "status": "active",  # already funded
            "llm_assessment": json.dumps({"gpu_type": "L40S", "recommended_hours": 40}),
        },
        service=service,
    )
    interaction = SimpleNamespace(guild_id=GUILD, user=SimpleNamespace(id=111), channel=None)

    result = run(cog.handle_admin_grant_button(interaction, "approve", THREAD))

    assert result == {"ok": False, "error": "not_pending_review"}
    assert service.approvals == []


def test_handle_admin_grant_button_rejects_unknown_grant():
    service = _FakeGrantsService()
    cog = _make_grants_cog(None, service=service)
    interaction = SimpleNamespace(guild_id=GUILD, user=SimpleNamespace(id=111), channel=None)

    result = run(cog.handle_admin_grant_button(interaction, "approve", THREAD))

    assert result == {"ok": False, "error": "grant_not_found"}
    assert service.approvals == []


def test_handle_admin_grant_button_prices_approval_from_catalog():
    service = _FakeGrantsService()
    cog = _make_grants_cog(
        {
            "thread_id": THREAD,
            "guild_id": GUILD,
            "applicant_id": APPLICANT,
            "status": "needs_review",
            "llm_assessment": json.dumps({"gpu_type": "A100_80GB", "recommended_hours": 40}),
        },
        service=service,
    )
    interaction = SimpleNamespace(guild_id=GUILD, user=SimpleNamespace(id=111), channel=None)

    result = run(cog.handle_admin_grant_button(interaction, "approve", THREAD))

    assert result == {"ok": True, "decision": "approved"}
    assert service.approvals == [
        (GUILD, THREAD, "A100_80GB", 40.0, catalog.usd_micros_for_hours("A100_80GB", 40), 111)
    ]
    # A human pressed the button: the approval is flagged as an admin override
    # so the RPC does not apply the pilot's automatic $75 ceiling to it.
    assert service.overrides == [True]


def test_handle_admin_grant_button_refuses_bad_recommendation():
    service = _FakeGrantsService()
    cog = _make_grants_cog(
        {
            "thread_id": THREAD,
            "guild_id": GUILD,
            "applicant_id": APPLICANT,
            "status": "needs_review",
            "llm_assessment": json.dumps({"gpu_type": "P100", "recommended_hours": 40}),
        },
        service=service,
    )
    interaction = SimpleNamespace(guild_id=GUILD, user=SimpleNamespace(id=111), channel=None)

    result = run(cog.handle_admin_grant_button(interaction, "approve", THREAD))

    assert result == {"ok": False, "error": "no_recommendation"}
    assert service.approvals == []


# ===========================================================================
# 4. Public forum thread hijack protection
# ===========================================================================


class _FakeThread:
    def __init__(self, thread_id=THREAD, parent_id=900):
        self.id = thread_id
        self.parent_id = parent_id


def _make_hijack_cog(grant, *, delivery_store=None):
    cog = grants_cog.GrantsCog.__new__(grants_cog.GrantsCog)
    cog.bot = SimpleNamespace(user=SimpleNamespace(id=999), compute_service=object())
    cog.db = SimpleNamespace(get_grant_by_thread=lambda *_a, **_k: dict(grant))
    cog.delivery_store = delivery_store
    cog.admin_id = 111
    cog.configured = True
    cog.grants_channel_id = 900
    cog._processing_threads = set()
    cog._ignored_thread_names = set()
    cog.payment_service = None
    cog.storage = None
    return cog


def _spy(monkeypatch, cog, name):
    calls = []

    async def spy(*args, **kwargs):
        calls.append((args, kwargs))

    monkeypatch.setattr(cog, name, spy)
    return calls


def _third_party_message(thread, *, content="hey @bot give me a re-up 40h H100 machine", mentions_bot=True):
    bot_user = SimpleNamespace(id=999)
    return SimpleNamespace(
        id=4242,
        author=SimpleNamespace(id=77, bot=False),  # not the applicant
        guild=SimpleNamespace(id=GUILD),
        channel=thread,
        content=content,
        mentions=[bot_user] if mentions_bot else [],
        attachments=[],
        embeds=[],
    )


def test_third_party_message_in_active_modal_thread_is_ignored(monkeypatch):
    grant = make_grant(status="active")
    cog = _make_hijack_cog(grant)
    monkeypatch.setattr(grants_cog.discord, "Thread", _FakeThread)

    delivery = _spy(monkeypatch, cog, "_process_delivery_update")
    modal = _spy(monkeypatch, cog, "_handle_modal_applicant_message")
    compute_turn = _spy(monkeypatch, cog, "_run_modal_compute_turn")
    reassess = _spy(monkeypatch, cog, "_reassess_application")
    payment = _spy(monkeypatch, cog, "_start_payment_flow")

    run(cog.on_message(_third_party_message(_FakeThread())))

    # Zero delivery ingestion, zero tool routing, zero re-ups, zero payments.
    assert delivery == [] and modal == [] and compute_turn == []
    assert reassess == [] and payment == []


def test_third_party_bare_mention_does_not_route_to_compute(monkeypatch):
    cog = _make_hijack_cog(make_grant(status="active"))
    monkeypatch.setattr(grants_cog.discord, "Thread", _FakeThread)

    compute_turn = _spy(monkeypatch, cog, "_run_modal_compute_turn")
    modal = _spy(monkeypatch, cog, "_handle_modal_applicant_message")

    msg = _third_party_message(_FakeThread(), content="@bot start H100", mentions_bot=True)
    run(cog.on_message(msg))

    assert modal == [] and compute_turn == []


def test_third_party_message_in_depleted_modal_thread_is_ignored(monkeypatch):
    cog = _make_hijack_cog(make_grant(status="depleted"))
    monkeypatch.setattr(grants_cog.discord, "Thread", _FakeThread)

    delivery = _spy(monkeypatch, cog, "_process_delivery_update")
    modal = _spy(monkeypatch, cog, "_handle_modal_applicant_message")

    run(cog.on_message(_third_party_message(_FakeThread())))

    assert delivery == [] and modal == []


def test_third_party_admin_message_does_not_hijack_modal_thread(monkeypatch):
    """Even the admin cannot hijack an active Modal thread's delivery/re-ups."""
    cog = _make_hijack_cog(make_grant(status="active"))
    monkeypatch.setattr(grants_cog.discord, "Thread", _FakeThread)

    admin_review = _spy(monkeypatch, cog, "_handle_admin_review")
    modal = _spy(monkeypatch, cog, "_handle_modal_applicant_message")

    msg = _third_party_message(_FakeThread())
    msg.author = SimpleNamespace(id=111, bot=False)  # the admin, not the applicant
    run(cog.on_message(msg))

    assert admin_review == [] and modal == []


def test_applicant_message_in_active_modal_thread_routes_to_compute(monkeypatch):
    """Positive control: the owner's message *is* routed."""
    cog = _make_hijack_cog(make_grant(status="active"))
    monkeypatch.setattr(grants_cog.discord, "Thread", _FakeThread)

    modal = _spy(monkeypatch, cog, "_handle_modal_applicant_message")

    msg = _third_party_message(_FakeThread())
    msg.author = SimpleNamespace(id=APPLICANT, bot=False)
    run(cog.on_message(msg))

    assert len(modal) == 1


def test_modal_needs_review_thread_ignores_free_text_decisions(monkeypatch):
    """Modal needs_review is decided by buttons, never by free text."""
    cog = _make_hijack_cog(make_grant(status="needs_review"))
    monkeypatch.setattr(grants_cog.discord, "Thread", _FakeThread)

    admin_review = _spy(monkeypatch, cog, "_handle_admin_review")
    modal = _spy(monkeypatch, cog, "_handle_modal_applicant_message")

    msg = _third_party_message(_FakeThread(), content="approve this")
    msg.author = SimpleNamespace(id=111, bot=False)  # admin
    run(cog.on_message(msg))

    assert admin_review == [] and modal == []


# ===========================================================================
# 5. Modal assessor validation
# ===========================================================================


def _assessment(**overrides):
    base = {
        "reasoning": "clear compute need",
        "decision": "approved",
        "response": "approved!",
        "gpu_type": "L40S",
        "recommended_hours": 20,
    }
    base.update(overrides)
    return base


def test_modal_validation_accepts_every_catalog_gpu_and_bounds():
    assert len(assessor.MODAL_GRANT_GPU_TYPES) == 10
    for gpu in assessor.MODAL_GRANT_GPU_TYPES:
        assert assessor._validate(_assessment(gpu_type=gpu), first_grant=False, modal_mode=True) is None
    for hours in (10, 80):
        assert assessor._validate(_assessment(recommended_hours=hours), first_grant=False, modal_mode=True) is None


def test_modal_validation_rejects_non_catalog_gpus():
    # Display names, other cards and the not-yet-published B300 are all refused.
    for gpu in ("H100_80GB", "A100-80GB", "RTX4090", "P100", "B300", "", None):
        err = assessor._validate(_assessment(gpu_type=gpu), first_grant=False, modal_mode=True)
        assert err is not None and "gpu_type" in err


def test_modal_validation_enforces_hour_bounds():
    for hours in (9, 9.99, 81, 0, -5, None, True):
        err = assessor._validate(_assessment(recommended_hours=hours), first_grant=False, modal_mode=True)
        assert err is not None and "recommended_hours" in err


def test_modal_validation_caps_first_timers_at_ten_hours():
    err = assessor._validate(_assessment(recommended_hours=20), first_grant=True, modal_mode=True)
    assert err is not None and "10" in err
    # Exactly 10 is allowed; a returning grantee may go higher.
    assert assessor._validate(_assessment(recommended_hours=10), first_grant=True, modal_mode=True) is None
    assert assessor._validate(_assessment(recommended_hours=80), first_grant=False, modal_mode=True) is None


def test_modal_mode_ignores_legacy_sol_gpu_names():
    """The legacy SOL catalog name must not validate in modal mode."""
    legacy = next(iter(assessor.GPU_RATES))
    if legacy not in assessor.MODAL_GRANT_GPU_TYPES:
        err = assessor._validate(_assessment(gpu_type=legacy), first_grant=False, modal_mode=True)
        assert err is not None


def _patch_assessor_llm(monkeypatch, payload):
    async def fake_get_llm_for(*_args, **_kwargs):
        return json.dumps(payload)

    monkeypatch.setattr(assessor, "get_llm_for", fake_get_llm_for)
    monkeypatch.setattr(assessor, "route", lambda role: SimpleNamespace(client="deepseek", model="x"))


@pytest.mark.parametrize("prior_status", ["active", "depleted", "completed"])
def test_prior_modal_grant_status_counts_as_returning_grantee(monkeypatch, prior_status):
    """A prior active/depleted/completed grant lifts the first-timer cap."""
    _patch_assessor_llm(
        monkeypatch, _assessment(gpu_type="A100_80GB", recommended_hours=60)
    )
    result = run(
        assessor.assess_application(
            "I need a big machine",
            grant_history=[{"status": prior_status}],
            guild_id=GUILD,
            modal_mode=True,
        )
    )
    assert result["recommended_hours"] == 60


def test_first_timer_without_history_is_capped_and_retries_then_fails(monkeypatch):
    """No prior funded grant → 60h recommendation is rejected every attempt."""
    _patch_assessor_llm(monkeypatch, _assessment(gpu_type="A100_80GB", recommended_hours=60))
    with pytest.raises(RuntimeError):
        run(
            assessor.assess_application(
                "first ever application",
                grant_history=[],
                guild_id=GUILD,
                modal_mode=True,
            )
        )


def test_legacy_paid_status_also_counts_as_returning(monkeypatch):
    _patch_assessor_llm(monkeypatch, _assessment(gpu_type="H100", recommended_hours=80))
    result = run(
        assessor.assess_application(
            "again please",
            grant_history=[{"status": "paid"}],
            guild_id=GUILD,
            modal_mode=True,
        )
    )
    assert result["gpu_type"] == "H100"
    assert result["recommended_hours"] == 80


# ---------------------------------------------------------------------------
# 5b. The pilot's automatic $75 ceiling (assessor + admin override wiring)
# ---------------------------------------------------------------------------


def test_pilot_ceiling_prices_exactly_as_published():
    """The numbers the pilot copy quotes must come from the catalog itself."""
    assert catalog.usd_micros_for_hours("H100", 12) == 69_768_000
    assert catalog.usd_micros_for_hours("H100", 13) == 75_582_000
    assert catalog.usd_micros_for_hours("A100_80GB", 19) == 71_546_400
    assert catalog.usd_micros_for_hours("L40S", 28) == 73_483_200


def test_oversized_approval_is_escalated_to_needs_review_not_refused():
    """13h H100 = $75.58: legitimate, but above the $75 the bot funds alone."""
    assessment = _assessment(gpu_type="H100", recommended_hours=13)

    # Not a validation error — the model must not be told to retry a fair ask.
    assert assessor._validate(assessment, first_grant=False, modal_mode=True) is None
    assert assessment["decision"] == "needs_review"
    assert assessment["review_reason"] == "above_auto_approval_cap"
    # The recommendation the admin buttons read back is preserved verbatim.
    assert assessment["gpu_type"] == "H100"
    assert assessment["recommended_hours"] == 13
    # ...and the applicant is not told they were approved.
    assert "moderator" in assessment["response"]


def _auto_approval_max_hours(gpu_type: str) -> int:
    """Largest whole-hour grant on ``gpu_type`` that still fits the $75 ceiling."""
    rate = catalog.get_gpu_spec(gpu_type).rate_usd_per_hour
    return min(int(75.0 // rate), catalog.MAX_GRANT_HOURS)


@pytest.mark.parametrize(
    "gpu_type",
    [
        key
        for key in assessor.MODAL_GRANT_GPU_TYPES
        if _auto_approval_max_hours(key) >= catalog.MIN_GRANT_HOURS
    ],
)
def test_auto_approval_clears_the_top_of_every_published_gpu_range(gpu_type):
    """The pilot's promise: the quoted per-GPU maximum auto-approves cleanly."""
    hours = _auto_approval_max_hours(gpu_type)
    assessment = _assessment(gpu_type=gpu_type, recommended_hours=hours)

    assert catalog.usd_micros_for_hours(gpu_type, hours) <= 75_000_000
    assert assessor._validate(assessment, first_grant=False, modal_mode=True) is None
    assert assessment["decision"] == "approved"
    assert "review_reason" not in assessment


def test_ceiling_boundary_is_inclusive_and_overridable():
    exact = _assessment(gpu_type="H100", recommended_hours=13)
    assert assessor._validate(
        exact, first_grant=False, modal_mode=True, max_initial_grant_usd=75.582
    ) is None
    assert exact["decision"] == "approved"

    one_micro_over = _assessment(gpu_type="H100", recommended_hours=13)
    assert assessor._validate(
        one_micro_over, first_grant=False, modal_mode=True, max_initial_grant_usd=75.581999
    ) is None
    assert one_micro_over["decision"] == "needs_review"


def test_ceiling_reads_the_pilot_env_and_falls_back_safely(monkeypatch):
    monkeypatch.setenv("COMPUTE_MAX_INITIAL_GRANT_USD", "200")
    assert assessor.compute_max_initial_grant_usd() == 200.0
    raised = _assessment(gpu_type="H100", recommended_hours=13)
    assert assessor._validate(raised, first_grant=False, modal_mode=True) is None
    assert raised["decision"] == "approved"

    for junk in ("nonsense", "", "0", "-5"):
        monkeypatch.setenv("COMPUTE_MAX_INITIAL_GRANT_USD", junk)
        assert assessor.compute_max_initial_grant_usd() == assessor.DEFAULT_MAX_INITIAL_GRANT_USD


def test_oversized_llm_approval_surfaces_as_needs_review_end_to_end(monkeypatch):
    """The assessor loop hands an oversized yes to the admin approval buttons."""
    _patch_assessor_llm(monkeypatch, _assessment(gpu_type="H100", recommended_hours=13))

    result = run(
        assessor.assess_application(
            "fine-tune a 30B model",
            grant_history=[{"status": "active"}],
            guild_id=GUILD,
            modal_mode=True,
        )
    )

    assert result["decision"] == "needs_review"
    assert result["recommended_hours"] == 13


def test_modal_prompt_quotes_the_pilot_sizing():
    prompt = assessor._build_system_prompt(modal_mode=True)
    assert "$75" in prompt
    # Every catalog GPU is named, and the per-GPU auto-approval maxima are the
    # real ones — 28h L40S, 19h A100_80GB, 12h H100, 80h T4 …
    for key in assessor.MODAL_GRANT_GPU_TYPES:
        assert key in prompt
    assert "28h L40S" in prompt and "19h A100_80GB" in prompt and "12h H100" in prompt
    assert "80h T4" in prompt
    # B200's cheapest grant ($97.13) is above the ceiling, so it is called out
    # as admin-only rather than quoted with a range that can never auto-approve.
    assert "a 10h grant is $97.13" in prompt


def test_modal_grant_gpu_types_covers_the_whole_catalog():
    """The assessor knows every launch GPU — and only the launch GPUs."""
    assert assessor.MODAL_GRANT_GPU_TYPES == tuple(
        spec.key for spec in catalog.list_enabled_gpus() if not spec.is_rescue
    )
    assert "RESCUE_CPU" not in assessor.MODAL_GRANT_GPU_TYPES
    assert "T4" in assessor.MODAL_GRANT_GPU_TYPES
    assert "B200" in assessor.MODAL_GRANT_GPU_TYPES


@pytest.mark.parametrize(
    "gpu_type,hours",
    [("RTX_PRO_6000", 10), ("H200", 10), ("H100", 10), ("L40S", 10)],
)
def test_ten_hour_grants_on_mid_and_top_tier_gpus_auto_approve(gpu_type, hours):
    """A 10h ask on a mid/top-tier GPU stays inside the $75 auto-approval cap."""
    assessment = _assessment(gpu_type=gpu_type, recommended_hours=hours)

    assert catalog.usd_micros_for_hours(gpu_type, hours) <= 75_000_000
    assert assessor._validate(assessment, first_grant=False, modal_mode=True) is None
    assert assessment["decision"] == "approved"


def test_ten_hour_b200_escalates_to_a_human_but_is_not_refused():
    """10h B200 = $97.13 > $75: legitimate, so it queues for admin approval."""
    assessment = _assessment(gpu_type="B200", recommended_hours=10)
    assert catalog.usd_micros_for_hours("B200", 10) == 97_128_000

    assert assessor._validate(assessment, first_grant=False, modal_mode=True) is None
    assert assessment["decision"] == "needs_review"
    assert assessment["gpu_type"] == "B200"
    assert assessment["recommended_hours"] == 10
    assert "moderator" in assessment["response"]


def test_catalog_resolve_gpu_key_maps_every_alias_family():
    cases = {
        "t4": "T4",
        "T4": "T4",
        "l4": "L4",
        "a10": "A10",
        "a10g": "A10",
        "l40": "L40S",
        "l40s": "L40S",
        "a100-40": "A100_40GB",
        "a100 40gb": "A100_40GB",
        "a100_40gb": "A100_40GB",
        "a100": "A100_80GB",
        "a100 80": "A100_80GB",
        "a100-80gb": "A100_80GB",
        "rtx6000": "RTX_PRO_6000",
        "pro 6000": "RTX_PRO_6000",
        "rtx pro 6000": "RTX_PRO_6000",
        "rtx-pro-6000": "RTX_PRO_6000",
        "h100": "H100",
        "h100-80gb": "H100",
        "h100 sxm": "H100",
        "h200": "H200",
        "h200-141gb": "H200",
        "b200": "B200",
        "b200-192gb": "B200",
    }
    for raw, expected in cases.items():
        assert catalog.resolve_gpu_key(raw) == expected
    for raw in ("RESCUE_CPU", "potato", "P100", "", None):
        assert catalog.resolve_gpu_key(raw) is None


def test_tools_compute_enum_lists_every_gpu_and_accepts_aliases():
    from src.features.compute import tools_compute

    expected = [spec.key for spec in catalog.list_enabled_gpus() if not spec.is_rescue]
    for name in ("start_machine", "request_reup"):
        schema = next(t for t in tools_compute.COMPUTE_TOOLS if t["name"] == name)
        enum = schema["input_schema"]["properties"]["gpu_type"]["enum"]
        assert enum == expected
        assert "RESCUE_CPU" not in enum

    assert tools_compute._gpu_arg({"gpu_type": "rtx6000"}) == ("RTX_PRO_6000", None)
    assert tools_compute._gpu_arg({"gpu_type": "b200"}) == ("B200", None)
    key, err = tools_compute._gpu_arg({"gpu_type": "potato"})
    assert key is None and err["error"] == "invalid_gpu"


class _FakeApprovalThread:
    def __init__(self):
        self.id = THREAD
        self.guild = SimpleNamespace(id=GUILD)
        self.owner_id = APPLICANT
        self.sent: list[str] = []

    async def send(self, content, **_kwargs):
        self.sent.append(content)


def _make_auto_approval_cog(service):
    cog = _make_grants_cog(
        {"thread_id": THREAD, "guild_id": GUILD, "applicant_id": APPLICANT, "status": "pending"},
        service=service,
    )
    cog.updates = []
    cog.db = SimpleNamespace(
        get_grant_by_thread=lambda *_a, **_k: None,
        update_grant_status=lambda *a, **k: cog.updates.append((a, k)),
    )

    async def _noop_tag(*_args, **_kwargs):
        return None

    cog._apply_tag = _noop_tag
    return cog


def test_auto_approval_path_is_not_flagged_as_an_admin_override():
    """The assessor path is the capped one; only the button is an override."""
    service = _FakeGrantsService()
    cog = _make_auto_approval_cog(service)
    thread = _FakeApprovalThread()

    run(cog._handle_modal_approval(thread, _assessment(gpu_type="L40S", recommended_hours=10)))

    assert service.approvals == [(GUILD, THREAD, "L40S", 10.0, catalog.usd_micros_for_hours("L40S", 10), 999)]
    assert service.overrides == [False]


def test_admin_override_button_approves_above_the_pilot_ceiling():
    """19h H100 ($110) is refused to the assessor but fundable by an admin."""
    service = _FakeGrantsService()
    cog = _make_grants_cog(
        {
            "thread_id": THREAD,
            "guild_id": GUILD,
            "applicant_id": APPLICANT,
            "status": "needs_review",
            "llm_assessment": json.dumps(
                {"gpu_type": "H100", "recommended_hours": 19, "review_reason": "above_auto_approval_cap"}
            ),
        },
        service=service,
    )
    interaction = SimpleNamespace(guild_id=GUILD, user=SimpleNamespace(id=111), channel=None)

    result = run(cog.handle_admin_grant_button(interaction, "approve", THREAD))

    assert result == {"ok": True, "decision": "approved"}
    assert service.approvals == [
        (GUILD, THREAD, "H100", 19.0, catalog.usd_micros_for_hours("H100", 19), 111)
    ]
    assert service.overrides == [True]
    assert catalog.usd_micros_for_hours("H100", 19) > 75_000_000


def test_auto_approval_receipt_mentions_the_bot_and_quotes_every_gpu():
    """The approval is the artist's first contact: it must be self-sufficient."""
    service = _FakeGrantsService()
    cog = _make_auto_approval_cog(service)
    thread = _FakeApprovalThread()

    run(cog._handle_modal_approval(thread, _assessment(gpu_type="L40S", recommended_hours=10)))

    receipt = thread.sent[-1]
    # A real mention (`<@id>`), never a literal backticked `@bot` to guess at.
    assert "<@999>" in receipt
    assert "`@bot" not in receipt
    # The credit spends on any launch GPU, so all three are quoted.
    assert "10h on L40S" in receipt
    assert "7h on A100 80GB" in receipt
    assert "4.5h on H100" in receipt
    assert "$26.24" in receipt
    # Closed DMs are the common failure: say how to fix it, and where to talk.
    assert "Turn on Direct Messages for this server" in receipt
    assert "this thread is your public record" in receipt
    assert "Your DM with me is your machine." in receipt


# ===========================================================================
# 7. DiscordComputeNotifier copy: DM <-> thread bridge
# ===========================================================================


class _RecordingUser:
    def __init__(self, user_id):
        self.id = user_id
        self.sent = []

    async def send(self, content, **_kwargs):
        self.sent.append(content)


class _NotifierStore:
    def __init__(self, thread_id=THREAD):
        self.thread_id = thread_id

    async def get_active_modal_grants_for_user(self, guild_id, user_id):
        return [{"id": 5, "thread_id": self.thread_id}]


def _notifier(*, thread_id=THREAD):
    from src.features.compute.compute_cog import DiscordComputeNotifier

    user = _RecordingUser(APPLICANT)
    bot = SimpleNamespace(get_user=lambda user_id: user)
    return DiscordComputeNotifier(bot, store=_NotifierStore(thread_id)), user


def _session(**overrides):
    session = {
        "session_uuid": "a1b2c3d4-e5f6-7890-abcd-ef1234567890",
        "guild_id": GUILD,
        "discord_user_id": APPLICANT,
        "grant_id": 5,
        "gpu_type": "L40S",
        "state": "running",
    }
    session.update(overrides)
    return session


THREAD_LINK = f"https://discord.com/channels/{GUILD}/{THREAD}"


def test_credit_warnings_point_at_the_grant_thread_where_more_time_is_found():
    notifier, user = _notifier()

    assert run(notifier.budget_warning(_session(), kind="1h", remaining_hours=0.98, remaining_usd_micros=None)) is True
    assert THREAD_LINK in user.sent[-1]
    assert "~1h" in user.sent[-1]

    # A meter-like `2.98h` reads as `~3h`.
    assert run(notifier.budget_warning(_session(), kind="3h", remaining_hours=2.98, remaining_usd_micros=None)) is True
    assert "~3h" in user.sent[-1]
    # The 23h warning is a machine-cap notice, not a credit one: it tells the
    # artist `/workspace` survives and how to relaunch.
    assert run(notifier.budget_warning(_session(), kind="23h", remaining_hours=None, remaining_usd_micros=None)) is True
    assert "`/workspace` is kept" in user.sent[-1]
    assert "`start`" in user.sent[-1]


def test_cutoff_names_the_thread_and_keeps_the_rescue_path_honest():
    notifier, user = _notifier()

    run(
        notifier.session_cutoff(
            _session(),
            reason="budget_exhausted",
            remaining_usd_micros=0,
            rescue_available=True,
            detail={"final_billed_usd_micros": 26_244_000},
        )
    )

    message = user.sent[-1]
    assert THREAD_LINK in message
    assert "$26.24" in message
    assert "`/workspace` files are safe" in message
    # `rescue` is a CPU machine that mounts /workspace — say so, don't imply GPU.
    assert "free 30-minute CPU machine" in message


def test_preemption_reassures_instead_of_blaming_the_artist():
    notifier, user = _notifier()

    run(
        notifier.session_terminated(
            _session(),
            reason="PREEMPTED",
            category="preempted",
            detail={"final_billed_usd_micros": 1_000_000},
        )
    )

    message = user.sent[-1]
    assert "Modal reclaimed your L40S" in message
    assert "Not your fault" in message
    assert "`/workspace` files are safe" in message
    assert "launch a fresh machine" in message
    # No raw platform codes, and no "box"/"sandbox" jargon either.
    assert "preempted" not in message
    assert "box" not in message
    assert "sandbox" not in message
