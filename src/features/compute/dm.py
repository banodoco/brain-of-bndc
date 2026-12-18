"""Direct-message handoff formatting for ArtCompute compute sessions.

``format_ssh_handoff_messages`` turns a freshly-provisioned (or rotated)
machine into one or two Discord messages that a human can paste into a shell
and an agent can drive non-interactively.

SECURITY INVARIANT — the ephemeral SSH private key may appear in exactly one
place: the fenced ``bash`` setup block below. It is never logged, never
returned from an LLM tool result, and never written to a database table. The
caller is responsible for passing the returned strings straight to
``discord.User.send`` (see :func:`deliver_ssh_handoff`, which never logs
message contents — not even on delivery failure).

Layout (three clean sections):

1. Human summary — GPU/VRAM (or CPU-only rescue), exact remaining hours/USD,
   hard deadline, persistence rule, raw-TCP-port note, and controls.
2. Setup block — pure executable ``bash`` in one fence, no prose mixed in:
   ``umask 077`` + scoped private key + pinned ``known_hosts`` + an ``ac-gpu``
   SSH-config alias with ``IdentitiesOnly yes`` / ``StrictHostKeyChecking yes``.
3. Agent usage — non-interactive ``ssh ac-gpu '...'`` pattern, ``tmux`` for long
   runs, keep code/checkpoints in ``/workspace``, ``scp``/``rsync`` transfers.

When ``ephemeral_private_key`` is ``None`` the machine is authorised against a
SSH public key the artist registered out-of-band, so the setup block skips the
private-key write entirely and only pins ``known_hosts`` + the ``ac-gpu`` alias.
"""

from __future__ import annotations

import logging
import re
from datetime import timezone
from typing import List, Optional

import discord

logger = logging.getLogger("DiscordBot")

# Discord's hard cap is 2000; leave headroom so prefix/suffix edits can never
# push a message over the line.
MESSAGE_LIMIT = 1900

#: Step 1 of the handoff (setup) precedes Step 2 (usage) so a reader going top
#: to bottom can never hit `ssh ac-gpu` before the alias exists.
_CONNECT_INSTRUCTION = (
    "**Step 1 \u2014 connect.** Paste this whole message into Claude Code, Codex or "
    "Cursor and say *\"run the setup block and connect\"*, or run it in a terminal "
    "(Windows: Git Bash/WSL; sandboxed agents: allow outside sandbox). This key only "
    "opens this machine and dies with it."
)

#: Step 2 header. The usage commands land *after* the setup block, never before.
_WORK_INSTRUCTION = "**Step 2 \u2014 work.**"

# Session IDs are UUIDs; keep only safe filename characters for ~/.ssh/ac_<id>.
_SHORT_ID_SAFE = re.compile(r"[^0-9A-Za-z]")
# A pinned known_hosts host + key must be single tokens with no newlines.
_HOST_SAFE = re.compile(r"^[^\s#'\"]+$")


def _short_id(session_short_id: object) -> str:
    """Return a shell/filename-safe short id (never empty)."""
    cleaned = _SHORT_ID_SAFE.sub("", str(session_short_id or ""))
    return (cleaned or "session")[:16]


def _fmt_hours(hours: object) -> str:
    try:
        value = float(hours)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return str(hours)
    return f"{value:.1f}" if abs(value) >= 10 else f"{value:.2f}"


def _fmt_usd(usd: object) -> str:
    try:
        return f"{float(usd):.2f}"  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return str(usd)


def _fmt_deadline(deadline: object) -> str:
    if deadline is None:
        return "unknown"
    if hasattr(deadline, "astimezone"):
        try:
            aware = deadline.astimezone(timezone.utc)  # type: ignore[union-attr]
            return aware.strftime("%Y-%m-%d %H:%M:%S UTC")
        except (ValueError, OSError, OverflowError):
            return deadline.strftime("%Y-%m-%d %H:%M:%S UTC")  # type: ignore[union-attr]
    return str(deadline)


def _validate_host_inputs(ssh_host: str, ssh_port: object, host_public_key: str) -> None:
    """Reject values that would break out of the ``known_hosts``/config heredocs."""
    if not isinstance(ssh_host, str) or not _HOST_SAFE.match(ssh_host):
        raise ValueError("ssh_host must be a single shell-safe token")
    try:
        port = int(ssh_port)
    except (TypeError, ValueError):
        raise ValueError("ssh_port must be an integer") from None
    if not (0 < port < 65536):
        raise ValueError("ssh_port out of range")
    if not isinstance(host_public_key, str) or "\n" in host_public_key or "\r" in host_public_key:
        raise ValueError("host_public_key must be a single line")


def _build_human_summary(
    *,
    gpu_label: str,
    vram_gb: object,
    hours_left: object,
    usd_left: object,
    is_rescue: bool,
) -> str:
    """The top of the handoff: what is ready and how much credit is left.

    Deliberately terse: it shares a message with the setup block whenever one
    exists, so every character here is one the private key cannot use.
    """
    if is_rescue:
        try:
            minutes = max(1, round(float(hours_left) * 60))  # type: ignore[arg-type]
        except (TypeError, ValueError):
            minutes = 0
        header = "\U0001F6DF **Your rescue machine is ready** \u2014 CPU-only, no GPU"
        credit = f"\u23F3 **{minutes or _fmt_hours(hours_left)} min rescue window** \u2014 free"
    else:
        header = (
            f"\U0001F5A5\uFE0F **Your {gpu_label} machine is ready** \u2014 "
            f"{int(vram_gb)} GB VRAM"
        )
        credit = (
            f"\u23F3 **{_fmt_hours(hours_left)}h of credit left** "
            f"(\u2248${_fmt_usd(usd_left)})"
        )
    return "\n".join(
        [
            header,
            credit,
            "\U0001F4BE Only `/workspace` survives a stop or a new machine.",
        ]
    )


def _build_orientation(
    *,
    hard_deadline_utc: object,
    ssh_host: str,
    ssh_port: object,
    host_key_fingerprint: str,
    is_rescue: bool,
) -> str:
    """Closing lines: when it stops, the artist-facing controls, fine print.

    ``kill`` still works in code, but artists never need to choose between it
    and ``stop`` (``/workspace`` survives either way), so it is left out here.
    """
    if is_rescue:
        stops = (
            "Rescue machines are short-lived: copy what you need into `/workspace`, "
            "then reply `rescue` again for another window."
        )
    else:
        stops = (
            f"\U0001F6D1 Stops itself at **{_fmt_deadline(hard_deadline_utc)}** "
            "(24h limit) or when the credit runs out. Reply `stop` when you're done "
            "\u2014 the meter runs until then. Also: `status`, `rescue`."
        )
    return "\n".join(
        [
            stops,
            "",
            f"*Fine print: SSH uses port `{ssh_port}` on `{ssh_host}`; some VPNs or "
            "HTTP-only corporate proxies block it. Host key "
            f"`{host_key_fingerprint}` is pinned \u2014 if SSH warns the key changed, "
            "stop and tell a moderator.*",
        ]
    )


def _part_tag(index: int, total: int) -> str:
    """The part mark (middle dot + ``(i/n)``) appended to a split first line."""
    return f" \u00B7 ({index}/{total})"


def _tag_part(text: str, *, index: int, total: int) -> str:
    """Mark one part of a split handoff ``\u00b7 (i/n)`` on its first line."""
    if total <= 1:
        return text
    head, sep, rest = text.partition("\n")
    return f"{head}{_part_tag(index, total)}{sep}{rest}"


def _pack(parts: List[str], *, limit: int) -> List[str]:
    """Greedily group already-ordered ``parts`` into ``<= limit`` messages.

    A part is never split — the setup block is atomic and carries the private
    key — so grouping only ever *joins* whole parts, preserving their order.
    """
    packed: List[str] = []
    current = ""
    for part in parts:
        candidate = f"{current}\n\n{part}" if current else part
        if len(candidate) <= limit:
            current = candidate
            continue
        if current:
            packed.append(current)
        current = part
    if current:
        packed.append(current)
    return packed


def _build_setup_block(
    *,
    ssh_host: str,
    ssh_port: object,
    host_public_key: str,
    host_key_fingerprint: str,
    session_short_id: str,
    ephemeral_private_key: Optional[str],
) -> str:
    """Return the single fenced ``bash`` block. Pure executable code, no prose."""
    short = _short_id(session_short_id)
    port = int(ssh_port)  # type: ignore[arg-type]
    lines: List[str] = [
        "```bash",
        "umask 077",
        "mkdir -p ~/.ssh && chmod 700 ~/.ssh",
        "",
        # 1) Pin the host key (defeats MITM on first connect).
        "cat >> ~/.ssh/ac_known_hosts <<'AC_KNOWN_HOSTS'",
        f"[{ssh_host}]:{port} {host_public_key}",
        "AC_KNOWN_HOSTS",
        "chmod 600 ~/.ssh/ac_known_hosts",
    ]

    if ephemeral_private_key is not None:
        key_blob = ephemeral_private_key if ephemeral_private_key.endswith("\n") else ephemeral_private_key + "\n"
        lines += [
            "",
            # 2) Install the scoped session private key (private-key path only).
            f"cat > ~/.ssh/ac_{short} <<'AC_PRIVATE_KEY'",
            key_blob.rstrip("\n"),
            "AC_PRIVATE_KEY",
            f"chmod 600 ~/.ssh/ac_{short}",
        ]

    identity_line = f"    IdentityFile ~/.ssh/ac_{short}" if ephemeral_private_key is not None else None
    alias_block = [
        "    HostName " + ssh_host,
        f"    Port {port}",
        "    User root",
    ]
    if identity_line is not None:
        alias_block.append(identity_line)
    alias_block += [
        "    IdentitiesOnly yes",
        "    UserKnownHostsFile ~/.ssh/ac_known_hosts",
        "    StrictHostKeyChecking yes",
        "    ServerAliveInterval 30",
        "    ServerAliveCountMax 3",
    ]

    lines += [
        "",
        # 3) Refresh the ac-gpu alias idempotently, then append a fresh block.
        "touch ~/.ssh/config && chmod 600 ~/.ssh/config",
        "awk '/^# >>> ac-gpu >>>$/{skip=1} /^# <<< ac-gpu <<</{skip=0;next} !skip' "
        "~/.ssh/config > ~/.ssh/config.ac_tmp",
        "mv ~/.ssh/config.ac_tmp ~/.ssh/config",
        "cat >> ~/.ssh/config <<'AC_SSH_CONFIG'",
        "# >>> ac-gpu >>>",
        "Host ac-gpu",
        *alias_block,
        "# <<< ac-gpu <<<",
        "AC_SSH_CONFIG",
        "chmod 600 ~/.ssh/config",
        "",
        # 4) Prove the alias resolves non-interactively.
        "ssh -o BatchMode=yes ac-gpu 'echo connected as $(whoami) on $(hostname)'",
        "```",
    ]
    return "\n".join(lines)


def _build_agent_usage(*, is_rescue: bool) -> str:
    what = "rescue machine" if is_rescue else "machine"
    return "\n".join(
        [
            f"\U0001F916 **Everything below runs from an agent (Claude Code / Codex / "
            f"OMP / Cursor) or a terminal** \u2014 {what} reachable as `ac-gpu`.",
            "",
            "Non-interactive one-shot \u2014 the safe default:",
            "```bash",
            "ssh ac-gpu 'cd /workspace && pwd'",
            "```",
            "",
            "Long runs must survive your session \u2014 start them inside `tmux`:",
            "```bash",
            "ssh ac-gpu \"tmux new-session -d -s job 'python train.py > /workspace/job.log 2>&1'\"",
            "ssh ac-gpu 'tmux ls'",
            "```",
            "",
            "Move files against `ac-gpu:/workspace/` \u2014 nothing outside `/workspace` "
            "survives a stop:",
            "```bash",
            "rsync -av ./local/ ac-gpu:/workspace/project/",
            "scp ac-gpu:/workspace/results.tar.gz .",
            "```",
        ]
    )


def format_ssh_handoff_messages(
    *,
    gpu_label: str,
    vram_gb: int,
    hours_left: float,
    usd_left: float,
    hard_deadline_utc,
    ssh_host: str,
    ssh_port: int,
    host_public_key: str,
    host_key_fingerprint: str,
    session_short_id: str,
    ephemeral_private_key: Optional[str] = None,
    is_rescue: bool = False,
) -> List[str]:
    """Render 1-3 Discord messages describing how to reach a session.

    Every returned message is guaranteed ``<= 1900`` characters and the setup
    block (which carries the private key) is never split or truncated: parts
    are ordered summary -> setup -> usage, so it always arrives *before* any
    ``ssh ac-gpu`` command. A handoff that needs more than one message is
    labelled ``(1/n)``, ``(2/n)``, ... When ``ephemeral_private_key`` is
    ``None`` the artist's registered public key is already authorised, so no
    private key is written.
    """
    _validate_host_inputs(ssh_host, ssh_port, host_public_key)

    summary = _build_human_summary(
        gpu_label=gpu_label,
        vram_gb=vram_gb,
        hours_left=hours_left,
        usd_left=usd_left,
        is_rescue=is_rescue,
    )
    setup = _build_setup_block(
        ssh_host=ssh_host,
        ssh_port=ssh_port,
        host_public_key=host_public_key,
        host_key_fingerprint=host_key_fingerprint,
        session_short_id=session_short_id,
        ephemeral_private_key=ephemeral_private_key,
    )
    usage = _build_agent_usage(is_rescue=is_rescue)
    orientation = _build_orientation(
        hard_deadline_utc=hard_deadline_utc,
        ssh_host=ssh_host,
        ssh_port=ssh_port,
        host_key_fingerprint=host_key_fingerprint,
        is_rescue=is_rescue,
    )

    work = f"{_WORK_INSTRUCTION}\n\n{usage}\n\n{orientation}"
    # Order is the contract: summary -> Step 1 (instruction, then setup) ->
    # Step 2 (usage). A top-to-bottom reader must create the `ac-gpu` alias
    # before running any `ssh ac-gpu` command.
    parts = [summary, _CONNECT_INSTRUCTION, setup, work]

    combined = "\n\n".join(parts)
    if len(combined) <= MESSAGE_LIMIT:
        messages = [combined]
    else:
        # Split only on part boundaries: the setup block is atomic (it carries
        # the private key) and stays in front of every usage command. The part
        # labels need a little headroom of their own.
        headroom = len(_part_tag(99, 99))
        packed = _pack(parts, limit=MESSAGE_LIMIT - headroom)
        total = len(packed)
        messages = [
            _tag_part(part, index=index, total=total)
            for index, part in enumerate(packed, start=1)
        ]

    for message in messages:
        if len(message) > MESSAGE_LIMIT:
            # Fail loud: never truncate a setup block that contains key material.
            raise ValueError(
                f"compute handoff message exceeds {MESSAGE_LIMIT} characters "
                f"({len(message)}) — refusing to truncate"
            )
    return messages


async def deliver_ssh_handoff(user, messages: List[str]) -> bool:
    """DM ``messages`` to ``user`` in order. Returns ``False`` on any failure.

    Deliberately logs only the exception *type*: message bodies contain SSH key
    material and must never reach the logs.
    """
    for message in messages:
        try:
            await user.send(message)
        except (discord.Forbidden, discord.HTTPException) as exc:
            logger.warning("ArtCompute SSH handoff DM failed: %s", type(exc).__name__)
            return False
    return True


__all__ = ["format_ssh_handoff_messages", "deliver_ssh_handoff", "MESSAGE_LIMIT"]
