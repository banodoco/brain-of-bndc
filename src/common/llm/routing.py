"""Single source of truth for LLM routing.

Every LLM call in the bot resolves its provider, model and reasoning settings
here, so the whole bot can be moved between providers from one place instead of
editing a dozen bespoke environment variables across the feature tree.

Global default (applies to every role unless overridden):

    LLM_CLIENT              provider key: deepseek | openrouter | claude | openai | gemini
    LLM_MODEL               model name (provider aliases are accepted)
    LLM_THINKING_ENABLED    true | false          (default: true)
    LLM_REASONING_EFFORT    none | low | medium | high | xhigh   (default: high)

Per-role override (wins over the global default, same four knobs):

    LLM_<ROLE>_CLIENT / LLM_<ROLE>_MODEL /
    LLM_<ROLE>_THINKING_ENABLED / LLM_<ROLE>_REASONING_EFFORT

Roles are named in :data:`ROLES`. ``get_llm_for`` routes a call through the
dispatcher; ``make_client`` returns a ready client for call sites that need one
directly (long-lived agents, native tool calling).
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Any, Dict, Optional

DEFAULT_CLIENT = "deepseek"
DEFAULT_MODEL = "deepseek-ai/DeepSeek-V4.1-Flash-1017"
DEFAULT_THINKING = True
DEFAULT_REASONING_EFFORT = "high"

# Endpoint for the DeepSeek client family. Modal serves V4.1 Flash; override
# with DEEPSEEK_BASE_URL.
DEFAULT_BASE_URL = (
    "https://peteromallet--ep-deepseek-v4-1-flash-server.us-west.modal.direct/v1"
)

# Clients whose request layer understands reasoning controls. Others (claude,
# gemini) must not receive these kwargs or their SDKs reject the request.
REASONING_AWARE_CLIENTS = frozenset({"deepseek", "openai", "openrouter"})

# Every place the bot decides "which LLM?". Add a role here to make it
# centrally configurable; an unset role simply inherits the global default.
ROLES = (
    "topic_editor",
    "daily_digest",
    "grants",
    "grants_delivery",
    "intro_review",
    "intro_review_fallback",
    "admin_chat",
    "admin_chat_classifier",
    "feedback",
    "support",
    "live_update_social",
    "dispute",
    "social_copy",
    "image_understanding",
)


def _env_flag(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _clean(value: Optional[str]) -> Optional[str]:
    if value is None:
        return None
    value = value.strip()
    return value or None


def base_url() -> str:
    """Base URL for the DeepSeek / OpenAI-compatible endpoint."""
    return (_clean(os.getenv("DEEPSEEK_BASE_URL")) or DEFAULT_BASE_URL).rstrip("/")


@dataclass(frozen=True)
class LLMRoute:
    """A resolved provider/model/reasoning choice."""

    client: str
    model: str
    thinking: bool = DEFAULT_THINKING
    reasoning_effort: Optional[str] = DEFAULT_REASONING_EFFORT

    @property
    def reasoning_kwargs(self) -> Dict[str, Any]:
        """Request kwargs understood by reasoning-aware clients, else empty."""
        if self.client not in REASONING_AWARE_CLIENTS:
            return {}
        return {
            "thinking_enabled": self.thinking,
            "reasoning_effort": self.reasoning_effort,
        }


def _global_defaults() -> LLMRoute:
    return LLMRoute(
        client=(_clean(os.getenv("LLM_CLIENT")) or DEFAULT_CLIENT).lower(),
        model=_clean(os.getenv("LLM_MODEL")) or DEFAULT_MODEL,
        thinking=_env_flag("LLM_THINKING_ENABLED", DEFAULT_THINKING),
        reasoning_effort=(
            _clean(os.getenv("LLM_REASONING_EFFORT")) or DEFAULT_REASONING_EFFORT
        ).lower(),
    )


def route(role: str) -> LLMRoute:
    """Resolve the route for ``role`` (global default + per-role overrides)."""
    base = _global_defaults()
    prefix = f"LLM_{role.upper()}_"
    client = _clean(os.getenv(f"{prefix}CLIENT"))
    model = _clean(os.getenv(f"{prefix}MODEL"))
    thinking_raw = os.getenv(f"{prefix}THINKING_ENABLED")
    effort = _clean(os.getenv(f"{prefix}REASONING_EFFORT"))
    return LLMRoute(
        client=client.lower() if client else base.client,
        model=model or base.model,
        thinking=(
            _env_flag(f"{prefix}THINKING_ENABLED", base.thinking)
            if thinking_raw is not None
            else base.thinking
        ),
        reasoning_effort=effort.lower() if effort else base.reasoning_effort,
    )


def make_client(role: str):
    """Instantiate the client class for ``role`` (for direct/long-lived use)."""
    from . import SUPPORTED_CLIENTS

    resolved = route(role)
    client_class = SUPPORTED_CLIENTS.get(resolved.client)
    if client_class is None:
        raise ValueError(
            f"Unknown LLM client {resolved.client!r} for role {role!r}. "
            f"Supported: {sorted(SUPPORTED_CLIENTS)}"
        )
    client = client_class()
    # Direct call sites (long-lived agents, editors) invoke the client without
    # per-call reasoning kwargs, so carry the role's defaults on the instance
    # for the client to fall back on.
    client.default_thinking_enabled = resolved.thinking
    client.default_reasoning_effort = resolved.reasoning_effort
    return client


async def get_llm_for(
    role: str,
    *,
    system_prompt: str,
    messages: Any,
    raw_response: bool = False,
    **kwargs: Any,
) -> Any:
    """Route a completion through the dispatcher using ``role``'s config."""
    from . import get_llm_response

    resolved = route(role)
    call_kwargs: Dict[str, Any] = dict(kwargs)
    for key, value in resolved.reasoning_kwargs.items():
        call_kwargs.setdefault(key, value)
    return await get_llm_response(
        client_name=resolved.client,
        model=resolved.model,
        system_prompt=system_prompt,
        messages=messages,
        raw_response=raw_response,
        **call_kwargs,
    )
