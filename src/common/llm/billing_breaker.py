"""Shared LLM billing circuit breaker.

Every LLM call in the bot is paid for out of one balance, served by Modal (see
the ``DEFAULT_BASE_URL`` in :mod:`src.common.llm.routing`). When that balance is
gone the provider answers with a 402-style "insufficient credits" error, and the
naive reaction — call again, retry three times, call again next message — burns
rate limits and spams whichever channel triggered the call.

This module is the single place that answers two questions:

``is_billing_error(exc)``
    Is this exception the provider telling us the balance is exhausted?

``billing_paused(scope)``
    Are we inside the cooldown that followed such an error, so callers should
    skip the LLM entirely rather than retrying?

State is process-local, keyed by ``scope`` so unrelated features can pause
independently, and guarded by a lock: the LLM clients are synchronous and are
awaited in an executor, so the breaker is written for both those threads and
asyncio callbacks.

Scope of the breaker: it gates *new* LLM-backed work (grant reviews, admissions
chats). It must never gate compute control paths — ``stop``, ``kill``,
``rescue``, metering and settlement do not depend on LLM credit and have to
keep working while reviews are paused.
"""

from __future__ import annotations

import math
import os
import re
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Iterable, Optional

DEFAULT_SCOPE = "default"

#: Where an operator tops the balance back up. Modal serves the bot's LLM
#: endpoints, so this is the Modal billing page — never a per-model credit page
#: such as OpenRouter's, which cannot fund a Modal-hosted endpoint at all.
BILLING_TOPUP_URL = os.getenv("MODAL_BILLING_URL", "https://modal.com/settings/billing")

#: Cooldown used when a caller does not pass one: long enough to stop the retry
#: storm, short enough that a refill is noticed without a restart.
DEFAULT_COOLDOWN_SECONDS = 3600

_HTTP_PAYMENT_REQUIRED = 402

# Substrings that mean "the balance is gone", matched case-insensitively against
# the exception chain's text. Deliberately specific: a bare "insufficient" also
# matches unrelated validation errors, so the qualifier is always included.
_BILLING_TEXT_MARKERS = (
    "payment required",
    "insufficient balance",
    "insufficient_balance",
    "insufficient credit",
    "insufficient_credits",
    "insufficient funds",
    "insufficient_funds",
    "insufficient quota",
    "insufficient_quota",
    "credit balance is too low",
    "balance is too low",
    "out of credits",
    "no credits remaining",
    "credits exhausted",
    "credit exhausted",
    "credits have been exhausted",
    "billing exhausted",
    "billing hard limit",
    "exceeded your current quota",
    "exceeded your credit",
    "ran out of credit",
    "account is out of credit",
    "spend limit",
    "spend_limit",
    "spending limit",
    "monthly spend cap",
    "billing quota",
    "top up your balance",
    "modal billing",
    "credit limit reached",
    "exceeded your credit limit",
    "workspace credit limit",
)

# ``402`` only as a standalone token: status numbers show up inside ids and
# timestamps ("1402123"), which must not be read as a payment failure.
_HTTP_402_RE = re.compile(r"(?<!\d)402(?!\d)")

# Belt and braces for the security invariant: nothing this module renders may
# carry key material, even if a provider error echoed a request body.
_PRIVATE_KEY_RE = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*?-----END [A-Z0-9 ]*PRIVATE KEY-----",
    re.DOTALL,
)
_WHITESPACE_RE = re.compile(r"\s+")

# Attributes probed for an HTTP status code, and for human-readable detail.
_STATUS_ATTRS = ("status_code", "http_status", "status")
_CODE_ATTR = "code"
_TEXT_ATTRS = ("message", "detail", "reason", "body", "error", "type", "text")

# Descriptive keys read out of a provider's JSON error body (see
# ``_detail_fragments``).
_DETAIL_KEYS = ("error", "message", "detail", "code", "type", "reason")

# Bounds so a pathological exception tree or message cannot blow up a log line.
_MAX_CHAIN_DEPTH = 8
_MAX_EVIDENCE_CHARS = 4000
_MAX_DETAIL_CHARS = 400

_pause_lock = threading.RLock()
#: scope -> monotonic deadline. Entries are dropped lazily once they expire.
_paused_until: dict[str, float] = {}


# ========== Detection ==========


def _iter_causes(exc: BaseException) -> Iterable[BaseException]:
    """Yield ``exc`` and its cause/context chain, cycle-safe and depth-bounded."""
    seen: set[int] = set()
    current: Optional[BaseException] = exc
    while current is not None and id(current) not in seen and len(seen) < _MAX_CHAIN_DEPTH:
        seen.add(id(current))
        yield current
        current = current.__cause__ or current.__context__


def _to_int(value: object) -> Optional[int]:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.strip().isdigit():
        return int(value.strip())
    return None


def _detail_fragments(value: object, depth: int = 0) -> list[str]:
    """Pull just the human-readable fields out of a provider error body.

    OpenAI-compatible SDKs put the JSON body on ``exc.body``; dumping the whole
    document would be unbounded, so only the descriptive keys are read.
    """
    if depth > 2:
        return []
    if isinstance(value, dict):
        fragments: list[str] = []
        for key in _DETAIL_KEYS:
            if key in value:
                fragments.extend(_detail_fragments(value[key], depth + 1))
        return fragments
    if isinstance(value, (str, int, float)) and not isinstance(value, bool):
        return [str(value)]
    return []


def _evidence_text(exc: BaseException) -> str:
    """Flatten one exception into bounded text, for substring matching."""
    parts: list[str] = []
    try:
        parts.append(str(exc))
    except Exception:  # a __str__ that raises must not break the breaker
        pass
    for attr in (_CODE_ATTR, *_TEXT_ATTRS):
        value = getattr(exc, attr, None)
        if isinstance(value, (str, int)) and not isinstance(value, bool):
            parts.append(str(value))
        elif isinstance(value, dict):
            parts.extend(_detail_fragments(value))
    # openai-style errors carry the response body on ``.response``.
    response = getattr(exc, 'response', None)
    if response is not None:
        text = getattr(response, 'text', None)
        if isinstance(text, str):
            parts.append(text)
    return _WHITESPACE_RE.sub(' ', ' '.join(parts))[:_MAX_EVIDENCE_CHARS]


def is_billing_error(exc: Exception) -> bool:
    """True when ``exc`` means the LLM balance is exhausted.

    Recognises HTTP 402 / "payment required" responses, insufficient credit or
    balance messages, spend-limit rejections and the Modal proxy's
    billing-exhaustion errors. The whole ``__cause__``/``__context__`` chain is
    inspected, because callers re-raise a plain ``RuntimeError`` over the
    provider's original 402.
    """
    for error in _iter_causes(exc):
        for attr in _STATUS_ATTRS:
            if _to_int(getattr(error, attr, None)) == _HTTP_PAYMENT_REQUIRED:
                return True
        text = _evidence_text(error).casefold()
        if _HTTP_402_RE.search(text):
            return True
        if any(marker in text for marker in _BILLING_TEXT_MARKERS):
            return True
    return False


# ========== Cooldown state ==========


def _scope_key(scope: Optional[str]) -> str:
    if isinstance(scope, str):
        cleaned = scope.strip()
        if cleaned:
            return cleaned
    return DEFAULT_SCOPE


def _remaining_seconds(scope: Optional[str]) -> float:
    """Seconds left in ``scope``'s cooldown; 0.0 when it is not paused."""
    key = _scope_key(scope)
    with _pause_lock:
        deadline = _paused_until.get(key)
        if deadline is None:
            return 0.0
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            del _paused_until[key]  # expire lazily so the map stays bounded
            return 0.0
        return remaining


def billing_paused(scope: str = DEFAULT_SCOPE) -> bool:
    """True while ``scope`` is inside its post-402 cooldown."""
    return _remaining_seconds(scope) > 0.0


def note_billing_paused(
    cooldown_seconds: float = DEFAULT_COOLDOWN_SECONDS,
    scope: str = DEFAULT_SCOPE,
) -> datetime:
    """Record a billing failure and (re)start ``scope``'s cooldown.

    Returns the UTC instant the cooldown ends, for logs and admin notices. The
    cooldown itself runs on the monotonic clock, so a wall-clock jump cannot
    strand or truncate the pause.

    Non-positive or non-finite ``cooldown_seconds`` fall back to
    :data:`DEFAULT_COOLDOWN_SECONDS` rather than silently disabling the breaker;
    clearing it deliberately is :func:`reset_billing_pause`.
    """
    try:
        seconds = float(cooldown_seconds)
    except (TypeError, ValueError):
        seconds = float(DEFAULT_COOLDOWN_SECONDS)
    if not math.isfinite(seconds) or seconds <= 0:
        seconds = float(DEFAULT_COOLDOWN_SECONDS)

    with _pause_lock:
        _paused_until[_scope_key(scope)] = time.monotonic() + seconds
    return datetime.now(timezone.utc) + timedelta(seconds=seconds)


def reset_billing_pause(scope: str = DEFAULT_SCOPE) -> None:
    """Clear ``scope``'s cooldown (the balance has been topped up)."""
    with _pause_lock:
        _paused_until.pop(_scope_key(scope), None)


# ========== Messages ==========


def _sanitize_detail(error: str, limit: int = _MAX_DETAIL_CHARS) -> str:
    """One-line, bounded, key-free rendering of a provider error."""
    text = error if isinstance(error, str) else str(error)
    text = _PRIVATE_KEY_RE.sub('[redacted private key]', text)
    text = _WHITESPACE_RE.sub(' ', text).strip()
    if not text:
        return 'unknown error'
    if len(text) > limit:
        text = text[: limit - 3].rstrip() + '...'
    return text


def billing_paused_message() -> str:
    """Applicant-facing notice posted while reviews are paused."""
    return (
        "Grants reviews are temporarily paused — the balance that funds them is "
        "exhausted. Your application is saved and will be reviewed automatically "
        "once the balance is topped up, so there is no need to repost."
    )


def admin_billing_alert_message(error: str) -> str:
    """Operator-facing alert: what broke, and where the balance is topped up."""
    remaining = _remaining_seconds(DEFAULT_SCOPE)
    if remaining > 0:
        window = f"~{max(1, math.ceil(remaining / 60))} min"
    else:
        window = f"~{DEFAULT_COOLDOWN_SECONDS // 60} min (default)"
    return (
        f"**LLM billing exhausted** — reviews are paused for {window}.\n"
        f"Trigger: {_sanitize_detail(error)}\n"
        f"Top up the Modal balance that serves the bot's LLM endpoints: {BILLING_TOPUP_URL}"
    )
