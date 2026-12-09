"""Unit tests for the central LLM routing layer (src/common/llm/routing.py).

Covers the contract the whole bot depends on: global defaults, per-role
overrides, and the reasoning-kwarg gate that keeps non-reasoning providers
from receiving DeepSeek-specific request params.
"""

import importlib
import os

import pytest

routing = importlib.import_module("src.common.llm.routing")


@pytest.fixture(autouse=True)
def _clear_llm_env(monkeypatch):
    for name in [k for k in os.environ if k.startswith("LLM_")]:
        monkeypatch.delenv(name, raising=False)


def test_defaults_are_modal_deepseek_high():
    r = routing.route("topic_editor")
    assert r.client == "deepseek"
    assert r.model == "deepseek-ai/DeepSeek-V4.1-Flash-1017"
    assert r.thinking is True
    assert r.reasoning_effort == "high"


def test_image_understanding_role_inherits_the_global_model():
    """Vision reads its model from the same routing table as text."""
    assert routing.route("image_understanding").model == routing.route(
        "topic_editor"
    ).model


def test_global_env_overrides_every_role(monkeypatch):
    monkeypatch.setenv("LLM_CLIENT", "claude")
    monkeypatch.setenv("LLM_MODEL", "claude-opus-4-6")
    monkeypatch.setenv("LLM_THINKING_ENABLED", "false")
    monkeypatch.setenv("LLM_REASONING_EFFORT", "low")
    r = routing.route("grants")
    assert (r.client, r.model, r.thinking, r.reasoning_effort) == (
        "claude",
        "claude-opus-4-6",
        False,
        "low",
    )


def test_per_role_override_wins_over_global(monkeypatch):
    monkeypatch.setenv("LLM_CLIENT", "deepseek")
    monkeypatch.setenv("LLM_GRANTS_CLIENT", "openrouter")
    monkeypatch.setenv("LLM_GRANTS_MODEL", "meta/muse-spark-1.3-contributor")
    r = routing.route("grants")
    assert r.client == "openrouter"
    assert r.model == "meta/muse-spark-1.3-contributor"
    # An untouched role still inherits the global default.
    assert routing.route("dispute").client == "deepseek"


def test_reasoning_kwargs_gated_by_client(monkeypatch):
    monkeypatch.setenv("LLM_CLIENT", "claude")
    assert routing.route("social_copy").reasoning_kwargs == {}

    monkeypatch.setenv("LLM_CLIENT", "deepseek")
    assert routing.route("social_copy").reasoning_kwargs == {
        "thinking_enabled": True,
        "reasoning_effort": "high",
    }


def test_role_level_thinking_and_effort_overrides(monkeypatch):
    monkeypatch.setenv("LLM_GRANTS_THINKING_ENABLED", "false")
    monkeypatch.setenv("LLM_GRANTS_REASONING_EFFORT", "none")
    r = routing.route("grants")
    assert r.thinking is False
    assert r.reasoning_effort == "none"


def test_every_declared_role_resolves():
    for role in routing.ROLES:
        r = routing.route(role)
        assert r.client
        assert r.model


def test_make_client_threads_role_reasoning_defaults(monkeypatch):
    """Direct-client call sites get per-role reasoning via the instance."""
    monkeypatch.setenv("LLM_GRANTS_THINKING_ENABLED", "false")
    monkeypatch.setenv("LLM_GRANTS_REASONING_EFFORT", "none")
    client = routing.make_client("grants")
    assert client.default_thinking_enabled is False
    assert client.default_reasoning_effort == "none"
    # A role with no override gets the global defaults.
    other = routing.make_client("dispute")
    assert other.default_thinking_enabled is True
    assert other.default_reasoning_effort == "high"
