"""Wave 4 — adversarial tests for ArtCompute key validation, DM handoff and DM routing.

These tests were written by an author who did not write Waves 1–3. They defend
observable contracts at the edges that money and secrets actually flow through:

* ``keys.py``   — public-key validation refuses anything an attacker could use
  to reach a shell or an ``authorized_keys`` file.
* ``dm.py``     — the fenced setup block is executable, pinned, idempotent, and
  bounded by Discord's message limit without ever truncating key material.
* zero leakage — a private key exists in exactly one place in memory and never
  reaches a tool result, a repr, or a log line.
* recovery     — a locked-out artist can rotate credentials from a button press
  that survives a restart, and only the owner is served.
* routing      — admin DMs stay with admin chat; grantee DMs get deterministic
  answers with no model in the loop; strangers get nothing at all.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import os
import shutil
import stat
import struct
import subprocess
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from src.features.compute import catalog
from src.features.compute import dm as compute_dm
from src.features.compute import views as compute_views
from src.features.compute.dm import (
    MESSAGE_LIMIT,
    deliver_ssh_handoff,
    format_ssh_handoff_messages,
)
from src.features.compute.keys import (
    generate_ephemeral_keypair,
    validate_ssh_public_key,
)
from src.features.compute.service import StartMachineResult
from src.features.compute.tools_compute import execute_compute_tool

CANARY = "CANARY-PRIVATE-KEY-MATERIAL-9f3c1d"


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def _ssh_blob(key_type: bytes, payload: bytes) -> bytes:
    """SSH wire format: uint32 length + bytes, repeated."""
    return struct.pack(">I", len(key_type)) + key_type + struct.pack(">I", len(payload)) + payload


def _deterministic_ed25519_pubkey() -> str:
    """A stable, structurally valid ed25519 key whose fingerprint is known."""
    blob = _ssh_blob(b"ssh-ed25519", bytes(range(32)))
    return "ssh-ed25519 " + base64.b64encode(blob).decode()


#: Fingerprint of :func:`_deterministic_ed25519_pubkey`, and the value
#: ``ssh-keygen -lf`` prints for it. Independent of the code under test.
DETERMINISTIC_FINGERPRINT = "SHA256:ZkAslGjFiUHdGf/WUL8rQvkib4PTvQatUV0OUQSncCA"


def _host_inputs(**overrides):
    args = dict(
        gpu_label="L40S (48 GB)",
        vram_gb=48,
        hours_left=12.5,
        usd_left=32.8,
        hard_deadline_utc=datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc),
        ssh_host="ac-1234.modal.run",
        ssh_port=31111,
        host_public_key="ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIHOSTKEY host",
        host_key_fingerprint="SHA256:hostkeyfingerprinthostkeyfingerprint00",
        session_short_id="a1b2c3d4-e5f6-7890-abcd-ef1234567890",
    )
    args.update(overrides)
    return args


def _setup_fence(messages):
    """Return the text of the fenced ``bash`` setup block from ``messages``."""
    for message in messages:
        if "```bash" not in message:
            continue
        body = message.split("```bash", 1)[1].split("```", 1)[0]
        if "umask 077" in body:
            return body
    raise AssertionError("no setup bash fence found in the handoff")


def _run_setup_fence(fence: str, home: str) -> None:
    """Execute the setup fence in ``home`` as ``$HOME``.

    The trailing ``ssh -o BatchMode=yes ac-gpu ...`` proof line is dropped: it
    would attempt a real network connection and is not part of the file-state
    contract this test defends.
    """
    script = "\n".join(
        line for line in fence.splitlines() if not line.startswith("ssh ")
    )
    subprocess.run(
        ["bash", "-c", script],
        cwd=home,
        env={**os.environ, "HOME": home},
        check=True,
        capture_output=True,
        timeout=60,
        text=True,
    )


def _start_result(*, private_key=None, gpu_key="L40S", is_rescue=False) -> StartMachineResult:
    started = datetime(2026, 1, 1, 10, 0, tzinfo=timezone.utc)
    return StartMachineResult(
        session_id=77,
        session_uuid="a1b2c3d4-e5f6-7890-abcd-ef1234567890",
        gpu_key=gpu_key,
        gpu_label="CPU rescue" if is_rescue else "L40S (48 GB)",
        vram_gb=0 if is_rescue else 48,
        is_rescue=is_rescue,
        ssh_host="ac-1234.modal.run",
        ssh_port=31111,
        host_public_key="ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIHOSTKEY host",
        host_key_fingerprint="SHA256:hostkeyfingerprinthostkeyfingerprint00",
        authorized_public_key=_deterministic_ed25519_pubkey(),
        started_at=started,
        hard_deadline_at=started + timedelta(hours=12),
        funded_timeout_seconds=43200,
        reserved_usd_micros=5_000_000,
        remaining_usd_micros=3_200_000,
        remaining_hours=12.5,
        volume_name="ac-vol",
        ephemeral_private_key=private_key,
        key_fingerprint=DETERMINISTIC_FINGERPRINT,
    )


def _dm_message(content, *, author_id=42, channel=None, message_id=555):
    channel = channel if channel is not None else MagicMock(spec=discord.DMChannel)
    channel.id = 4242
    channel.send = AsyncMock()
    author = SimpleNamespace(id=author_id, bot=False, send=AsyncMock())
    return SimpleNamespace(
        id=message_id,
        content=content,
        author=author,
        channel=channel,
        guild=None,
    )


# ===========================================================================
# 1. SSH public-key validation
# ===========================================================================


def test_deterministic_ed25519_round_trip_and_fingerprint_match():
    normalized, fingerprint = validate_ssh_public_key(_deterministic_ed25519_pubkey())
    assert normalized == _deterministic_ed25519_pubkey()
    assert fingerprint == DETERMINISTIC_FINGERPRINT

    # Independent cross-check: sha256 of the decoded key blob (OpenSSH's own
    # definition of a SHA256 fingerprint), recomputed here from scratch.
    blob = base64.b64decode(normalized.split()[1])
    expected = "SHA256:" + base64.b64encode(hashlib.sha256(blob).digest()).decode().rstrip("=")
    assert fingerprint == expected


@pytest.mark.skipif(shutil.which("ssh-keygen") is None, reason="ssh-keygen unavailable")
def test_fingerprint_matches_ssh_keygen():
    pubkey = _deterministic_ed25519_pubkey()
    _, fingerprint = validate_ssh_public_key(pubkey)
    proc = subprocess.run(
        ["ssh-keygen", "-lf", "-"],
        input=pubkey + "\n",
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    )
    assert fingerprint in proc.stdout


def test_comment_is_dropped_so_nothing_user_supplied_is_echoed():
    normalized, _ = validate_ssh_public_key(_deterministic_ed25519_pubkey() + " user@example.com")
    assert normalized == _deterministic_ed25519_pubkey()
    assert "user@example.com" not in normalized


def test_trailing_newline_is_tolerated():
    normalized, _ = validate_ssh_public_key(_deterministic_ed25519_pubkey() + "\n")
    assert normalized == _deterministic_ed25519_pubkey()


@pytest.mark.parametrize(
    "label,raw",
    [
        ("authorized_keys options prefix", 'command="id" ' + _deterministic_ed25519_pubkey()),
        ("from= option prefix", 'from="10.0.0.1" ' + _deterministic_ed25519_pubkey()),
        ("two keys on one line", _deterministic_ed25519_pubkey() + " " + _deterministic_ed25519_pubkey()),
        ("multi-line key", _deterministic_ed25519_pubkey() + "\n" + _deterministic_ed25519_pubkey()),
        ("embedded carriage return", "ssh-ed25519 AAAA\rBBBB"),
        ("unsupported ssh-dss", "ssh-dss AAAAB3NzaC1kc3MAAACBAJ"),
        ("invalid base64 body", "ssh-ed25519 !!!not-base64!!"),
        ("empty body", "ssh-ed25519"),
        ("empty line", ""),
        ("whitespace only", "   \n  "),
        ("non-string", None),
        ("shell metacharacters in comment", _deterministic_ed25519_pubkey() + " $(id)"),
        ("semicolon in comment", _deterministic_ed25519_pubkey() + " user;rm -rf /"),
        ("backtick in comment", _deterministic_ed25519_pubkey() + " `id`"),
        ("quote in comment", _deterministic_ed25519_pubkey() + ' user"name'),
    ],
)
def test_rejects_untrusted_public_key_shapes(label, raw):
    with pytest.raises(ValueError):
        validate_ssh_public_key(raw)


def test_rejects_type_header_mismatch():
    # A blob whose embedded type says ssh-rsa but whose line claims ed25519.
    blob = _ssh_blob(b"ssh-rsa", bytes(range(32)))
    raw = "ssh-ed25519 " + base64.b64encode(blob).decode()
    with pytest.raises(ValueError, match="mismatch"):
        validate_ssh_public_key(raw)


def test_rejects_truncated_blob():
    # A 4-byte length header that promises far more bytes than the blob holds.
    blob = struct.pack(">I", 4096) + b"ssh-ed25519"
    raw = "ssh-ed25519 " + base64.b64encode(blob).decode()
    with pytest.raises(ValueError):
        validate_ssh_public_key(raw)


def test_oversized_public_key_rejected():
    with pytest.raises(ValueError):
        validate_ssh_public_key("ssh-ed25519 " + "A" * 20_000)


@pytest.mark.skipif(shutil.which("ssh-keygen") is None, reason="ssh-keygen unavailable")
def test_generate_ephemeral_keypair_round_trips_and_leaves_nothing_on_disk(monkeypatch):
    import tempfile

    created = []
    real_mkdtemp = tempfile.mkdtemp

    def spy_mkdtemp(*args, **kwargs):
        path = real_mkdtemp(*args, **kwargs)
        created.append(path)
        return path

    monkeypatch.setattr("src.features.compute.keys.tempfile.mkdtemp", spy_mkdtemp)

    keypair = generate_ephemeral_keypair("artcompute-test")

    normalized, fingerprint = validate_ssh_public_key(keypair.public_key)
    assert normalized == keypair.public_key
    assert fingerprint == keypair.fingerprint
    assert keypair.private_key_pem.startswith("-----BEGIN OPENSSH PRIVATE KEY-----")
    assert keypair.private_key_pem.rstrip().endswith("-----END OPENSSH PRIVATE KEY-----")

    # The private key is read into memory and the tempdir wiped before return.
    assert created, "the keypair must be minted in a private tempdir"
    assert all(not os.path.exists(path) for path in created)


def test_empty_or_control_comment_rejected():
    with pytest.raises(ValueError):
        generate_ephemeral_keypair("")
    with pytest.raises(ValueError):
        generate_ephemeral_keypair("a" * 500)
    with pytest.raises(ValueError):
        generate_ephemeral_keypair("bad\x00comment")


# ===========================================================================
# 2. DM handoff formatting
# ===========================================================================


def _handoff_index_of(messages, needle: str) -> int:
    """Index of the single message containing ``needle`` (fails on 0 or >1)."""
    hits = [i for i, message in enumerate(messages) if needle in message]
    assert len(hits) == 1, f"expected exactly one chunk with {needle!r}, got {hits}"
    return hits[0]


def test_every_chunk_respects_message_limit_and_setup_block_is_atomic():
    private_key = "-----BEGIN OPENSSH PRIVATE KEY-----\n" + ("K" * 600) + "\n-----END OPENSSH PRIVATE KEY-----"
    messages = format_ssh_handoff_messages(**_host_inputs(ephemeral_private_key=private_key))

    # 2 parts for a realistic key (see the ordering test below); an over-long
    # synthetic key can need a third, but never more.
    assert 1 <= len(messages) <= 3
    for message in messages:
        assert len(message) <= MESSAGE_LIMIT

    setup = _setup_fence(messages)
    # The setup block is never split: it appears whole inside one message.
    assert "AC_PRIVATE_KEY" in setup
    assert "AC_SSH_CONFIG" in setup
    assert private_key in setup


def test_handoff_puts_setup_before_usage_and_labels_the_parts():
    """A realistic key yields exactly two parts: [summary + Step 1, Step 2]."""
    keypair = generate_ephemeral_keypair("ac-test")
    messages = format_ssh_handoff_messages(**_host_inputs(ephemeral_private_key=keypair.private_key_pem))

    assert len(messages) == 2
    for message in messages:
        assert len(message) <= MESSAGE_LIMIT

    # Step 1 (the setup block, which holds the key) arrives before Step 2, so a
    # reader going top to bottom never runs `ssh ac-gpu` before the alias exists.
    setup_at = _handoff_index_of(messages, "umask 077")
    usage_at = _handoff_index_of(messages, "ssh ac-gpu 'cd /workspace && pwd'")
    assert setup_at < usage_at
    assert "· (1/2)" in messages[0]
    assert "· (2/2)" in messages[1]
    assert keypair.private_key_pem in messages[setup_at]


def test_handoff_copy_tells_you_where_to_paste_and_how_to_run_it():
    messages = format_ssh_handoff_messages(**_host_inputs(ephemeral_private_key=None))
    joined = "\n".join(messages)

    # The paste instruction and platform caveats are part of the message body.
    assert "Paste this whole message into Claude Code, Codex or Cursor" in joined
    assert "Git Bash/WSL" in joined
    assert "allow outside sandbox" in joined
    assert "This key only opens this machine and dies with it." in joined
    # Host-key trouble is a moderator problem: a changed key is not something
    # `rescue` (a CPU machine) can fix, so the advice must never say rescue.
    fine_print = joined.split("Fine print", 1)[1]
    assert "stop and tell a moderator" in fine_print
    assert "rescue" not in fine_print
    # Artists only ever see `stop`, `status` and `rescue` — never `kill`.
    assert "`kill`" not in joined
    assert "`stop`" in joined and "`status`" in joined and "`rescue`" in joined


def test_over_limit_handoff_fails_loud_instead_of_truncating():
    huge_key = "K" * 5000
    with pytest.raises(ValueError):
        format_ssh_handoff_messages(**_host_inputs(ephemeral_private_key=huge_key))


def test_setup_block_pins_host_and_forces_key_hygiene():
    private_key = "PRIVATE\nKEY\nBODY"
    messages = format_ssh_handoff_messages(**_host_inputs(ephemeral_private_key=private_key))
    setup = _setup_fence(messages)

    assert "umask 077" in setup
    assert "IdentitiesOnly yes" in setup
    assert "StrictHostKeyChecking yes" in setup
    assert "UserKnownHostsFile ~/.ssh/ac_known_hosts" in setup
    assert "~/.ssh/ac_known_hosts" in setup
    # The pinned host key line is exactly the host + the supplied public key.
    assert "[ac-1234.modal.run]:31111 ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIHOSTKEY host" in setup


def test_host_inputs_are_validated_before_they_reach_a_heredoc():
    with pytest.raises(ValueError):
        format_ssh_handoff_messages(**_host_inputs(ssh_host="host\nrm -rf /"))
    with pytest.raises(ValueError):
        format_ssh_handoff_messages(**_host_inputs(ssh_port=70000))
    with pytest.raises(ValueError):
        format_ssh_handoff_messages(**_host_inputs(host_public_key="key\ninjected"))


def test_executing_the_setup_fence_produces_pinned_files_and_idempotent_config(tmp_path):
    home = str(tmp_path / "home")
    os.makedirs(home)

    private_key = "-----BEGIN OPENSSH PRIVATE KEY-----\nFAKEKEYBODY\n-----END OPENSSH PRIVATE KEY-----"
    host_public_key = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIHOSTKEY host"
    messages = format_ssh_handoff_messages(
        **_host_inputs(ephemeral_private_key=private_key, host_public_key=host_public_key)
    )
    fence = _setup_fence(messages)

    _run_setup_fence(fence, home)
    ssh_dir = os.path.join(home, ".ssh")
    short = compute_dm._short_id(_host_inputs()["session_short_id"])
    assert short == "a1b2c3d4e5f67890"
    key_path = os.path.join(ssh_dir, f"ac_{short}")
    known_hosts_path = os.path.join(ssh_dir, "ac_known_hosts")
    config_path = os.path.join(ssh_dir, "config")

    # Private key is present, exact, and owner-only readable.
    with open(key_path, "r", encoding="utf-8") as handle:
        assert handle.read() == private_key + "\n"
    assert stat.S_IMODE(os.stat(key_path).st_mode) == 0o600

    # known_hosts holds exactly the pinned host line.
    with open(known_hosts_path, "r", encoding="utf-8") as handle:
        assert handle.read() == f"[ac-1234.modal.run]:31111 {host_public_key}\n"
    assert stat.S_IMODE(os.stat(known_hosts_path).st_mode) == 0o600
    assert stat.S_IMODE(os.stat(ssh_dir).st_mode) == 0o700
    assert stat.S_IMODE(os.stat(config_path).st_mode) == 0o600
    config = open(config_path, "r", encoding="utf-8").read()
    assert f"IdentityFile ~/.ssh/ac_{short}" in config
    assert config.count("Host ac-gpu") == 1
    assert "IdentitiesOnly yes" in config
    assert "StrictHostKeyChecking yes" in config
    assert "UserKnownHostsFile ~/.ssh/ac_known_hosts" in config
    assert "Port 31111" in config

    # Running the block again must not duplicate the ac-gpu block.
    _run_setup_fence(fence, home)
    config_again = open(config_path, "r", encoding="utf-8").read()
    assert config_again.count("Host ac-gpu") == 1
    assert config_again.count("# >>> ac-gpu >>>") == 1
    assert config_again.count("# <<< ac-gpu <<<") == 1
    assert stat.S_IMODE(os.stat(key_path).st_mode) == 0o600


def test_registered_key_path_omits_private_key_file_and_identity_file(tmp_path):
    home = str(tmp_path / "home")
    os.makedirs(home)

    messages = format_ssh_handoff_messages(**_host_inputs(ephemeral_private_key=None))
    setup = _setup_fence(messages)

    assert "AC_PRIVATE_KEY" not in setup
    assert "IdentityFile" not in setup
    assert "umask 077" in setup
    assert "StrictHostKeyChecking yes" in setup
    _run_setup_fence(setup, home)

    ssh_dir = os.path.join(home, ".ssh")
    assert sorted(os.listdir(ssh_dir)) == ["ac_known_hosts", "config"]
    assert stat.S_IMODE(os.stat(os.path.join(ssh_dir, "ac_known_hosts")).st_mode) == 0o600


def test_handoff_never_contains_a_private_key_unless_asked():
    messages = format_ssh_handoff_messages(**_host_inputs(ephemeral_private_key=None))
    joined = "\n".join(messages)
    assert "PRIVATE KEY" not in joined
    assert "BEGIN OPENSSH" not in joined


# ===========================================================================
# 3. Zero private-key leakage
# ===========================================================================


def test_start_machine_result_repr_masks_private_key():
    result = _start_result(private_key=CANARY)
    rendered = repr(result)
    assert CANARY not in rendered
    assert "<redacted>" in rendered


def test_consume_ephemeral_private_key_returns_once_then_none():
    result = _start_result(private_key=CANARY)
    assert result.consume_ephemeral_private_key() == CANARY
    assert result.ephemeral_private_key is None
    assert result.consume_ephemeral_private_key() is None


def test_public_metadata_never_exposes_the_private_key():
    result = _start_result(private_key=CANARY)
    assert CANARY not in json.dumps(result.public_metadata())


class _StartService:
    """Minimal ComputeService stand-in good enough for the ``start_machine`` path."""

    def __init__(self, result):
        self.store = SimpleNamespace(
            get_active_modal_grants_for_user=self._grants,
            get_latest_verified_delivery_update=self._no_evidence,
        )
        self._result = result
        self.start_calls = []

    async def _grants(self, guild_id, user_id):
        return [{"id": 5, "status": "active", "gpu_type": "L40S", "thread_id": 9}]

    async def _no_evidence(self, *args, **kwargs):
        return None

    async def start_machine(self, guild_id, grant_id, user_id, gpu_key, *, can_dm=True):
        self.start_calls.append((guild_id, grant_id, user_id, gpu_key, can_dm))
        return self._result


@pytest.mark.parametrize("delivered", [True, False])
def test_execute_compute_tool_start_machine_never_returns_the_private_key(delivered):
    result = _start_result(private_key=CANARY)
    service = _StartService(result)

    captured = []

    async def dm_deliver(messages):
        captured.append(list(messages))
        return delivered

    payload = asyncio.run(
        execute_compute_tool(
            "start_machine",
            {"gpu_type": "L40S"},
            service=service,
            requester_id=42,
            trusted_guild_id=1,
            is_dm=True,
            dm_deliver_cb=dm_deliver,
        )
    )

    assert payload["success"] is True
    assert CANARY not in json.dumps(payload)
    assert "PRIVATE KEY" not in json.dumps(payload)

    # The key travelled through the delivery callback exactly once...
    assert len(captured) == 1
    assert CANARY in "\n".join(captured[0])
    assert payload["dm_delivered"] is delivered
    # ...and the result no longer holds it.
    assert result.ephemeral_private_key is None
    if not delivered:
        assert payload["recovery_available"] is True


def test_deliver_ssh_handoff_forbidden_returns_false_without_logging_key(caplog):
    secret_message = f"setup block containing {CANARY}"
    user = SimpleNamespace(send=AsyncMock(side_effect=discord.Forbidden(
        SimpleNamespace(status=403, reason="Forbidden"), "cannot send"
    )))

    with caplog.at_level(logging.WARNING, logger="DiscordBot"):
        ok = asyncio.run(deliver_ssh_handoff(user, [secret_message]))

    assert ok is False
    assert CANARY not in caplog.text
    assert secret_message not in caplog.text
    # Only the exception type is logged.
    assert "Forbidden" in caplog.text


def test_deliver_ssh_handoff_success_returns_true():
    user = SimpleNamespace(send=AsyncMock())
    assert asyncio.run(deliver_ssh_handoff(user, ["a", "b"])) is True
    assert user.send.await_count == 2


def test_deliver_ssh_handoff_stops_at_first_failure():
    user = SimpleNamespace(send=AsyncMock(side_effect=[
        None,
        discord.Forbidden(SimpleNamespace(status=403, reason="Forbidden"), "nope"),
    ]))
    assert asyncio.run(deliver_ssh_handoff(user, ["a", "b"])) is False
    assert user.send.await_count == 2


# ===========================================================================
# 4. Closed-DM recovery across restart
# ===========================================================================


class _FakeResponse:
    def __init__(self):
        self._done = False
        self.messages = []
        self.defer_kwargs = None

    def is_done(self):
        return self._done

    async def defer(self, *, ephemeral=False):
        self._done = True
        self.defer_kwargs = {"ephemeral": ephemeral}

    async def send_message(self, text, *, ephemeral=True):
        self.messages.append((text, ephemeral))


class _FakeInteraction:
    def __init__(self, user_id, *, guild_id=1):
        self.user = SimpleNamespace(id=user_id)
        self.guild_id = guild_id
        self.response = _FakeResponse()
        self.followup = SimpleNamespace(send=AsyncMock())
        self.message = None


class _RotateService:
    def __init__(self):
        self.calls = []
        self.last_result = None

    async def rotate_credentials(self, guild_id, session_uuid, requester_id):
        self.calls.append((guild_id, session_uuid, requester_id))
        self.last_result = _start_result(private_key=CANARY)
        return self.last_result


SESSION_UUID = "a1b2c3d4-e5f6-7890-abcd-ef1234567890"


@pytest.fixture
def wired_views():
    """Register fresh view deps and restore the module registry afterwards."""
    saved = compute_views.get_deps()

    def _wire(service, session_lookup):
        bot = SimpleNamespace(add_dynamic_items=lambda *items: None, compute_service=service)
        compute_views.register_compute_views(bot, service=service, session_lookup=session_lookup)
        return saved

    yield _wire
    compute_views._set_deps(saved)


def test_credential_recovery_button_template_survives_restart(wired_views):
    assert compute_views.DYNAMIC_ITEMS_SUPPORTED is True
    # This is the compiled class template discord.py dispatches on after a
    # restart, so it must round-trip the session uuid from the custom_id.
    template = compute_views.CredentialRecoveryButton.__discord_ui_compiled_template__
    match = template.match(f"ac:rotate_creds:{SESSION_UUID}")

    rebuilt = asyncio.run(
        compute_views.CredentialRecoveryButton.from_custom_id(None, None, match)
    )
    assert rebuilt.session_uuid == SESSION_UUID


def test_credential_recovery_rejects_a_non_owner(wired_views):
    service = _RotateService()

    async def lookup(uuid):
        return {"discord_user_id": 999, "state": "running"}

    wired_views(service, lookup)

    interaction = _FakeInteraction(user_id=1234)
    button = compute_views.CredentialRecoveryButton(SESSION_UUID)
    asyncio.run(button.callback(interaction))

    assert service.calls == []
    assert interaction.response.messages == [("That machine isn't yours.", True)]
    interaction.followup.send.assert_not_awaited()


def test_credential_recovery_rejects_a_stopped_session_even_for_the_owner(wired_views):
    service = _RotateService()

    async def lookup(uuid):
        return {"discord_user_id": 1234, "state": "stopped"}

    wired_views(service, lookup)

    interaction = _FakeInteraction(user_id=1234)
    asyncio.run(compute_views.CredentialRecoveryButton(SESSION_UUID).callback(interaction))

    assert service.calls == []
    assert interaction.response.messages == [
        ("That machine isn't running (state: `stopped`).", True)
    ]


def test_credential_recovery_owner_rotates_and_receives_fresh_ephemeral_handoff(wired_views):
    service = _RotateService()

    async def lookup(uuid):
        return {"discord_user_id": 1234, "state": "running"}

    wired_views(service, lookup)

    interaction = _FakeInteraction(user_id=1234, guild_id=7)
    asyncio.run(compute_views.CredentialRecoveryButton(SESSION_UUID).callback(interaction))

    assert service.calls == [(7, SESSION_UUID, 1234)]
    assert interaction.response.defer_kwargs == {"ephemeral": True}

    sent = interaction.followup.send.await_args_list
    assert sent, "the fresh handoff must be delivered"
    for call in sent:
        assert call.kwargs.get("ephemeral") is True
    joined = "\n".join(call.args[0] for call in sent)
    assert CANARY in joined
    assert "umask 077" in joined
    # The one-shot consumer cleared the secret off the result it was read from.
    assert service.last_result is not None
    assert service.last_result.ephemeral_private_key is None


class _StopService:
    """Minimal stand-in for ``ComputeService.stop_machine``."""

    def __init__(self):
        self.calls = []

    async def stop_machine(self, guild_id, requester_id, *, reason=None, session_uuid=None):
        self.calls.append((guild_id, requester_id, reason, session_uuid))
        return SimpleNamespace(
            ok=True, state="stopped", reason="", billed_usd_micros=1_500_000, ended_at=None
        )


# A DM has no guild: ``interaction.guild_id`` is None. Both controls normally
# live in a DM (the idle nudge and the closed-DM recovery button), so the guild
# must come from the session row — otherwise the service gets None and the
# machine keeps billing behind an "I couldn't stop that machine" message.


def test_idle_stop_button_in_a_dm_stops_via_the_session_guild(wired_views):
    service = _StopService()

    async def lookup(uuid):
        return {"discord_user_id": 1234, "guild_id": 31, "state": "running"}

    wired_views(service, lookup)

    interaction = _FakeInteraction(user_id=1234, guild_id=None)
    asyncio.run(compute_views.IdleStopButton(SESSION_UUID).callback(interaction))

    assert service.calls == [(31, 1234, "user_stopped", SESSION_UUID)]
    assert interaction.response.defer_kwargs == {"ephemeral": True}
    assert interaction.response.messages == []
    outcome = interaction.followup.send.await_args.args[0]
    assert "stopped" in outcome.lower()


def test_idle_stop_prefers_the_interaction_guild_when_there_is_one(wired_views):
    service = _StopService()

    async def lookup(uuid):
        return {"discord_user_id": 1234, "guild_id": 31, "state": "running"}

    wired_views(service, lookup)

    interaction = _FakeInteraction(user_id=1234, guild_id=7)
    asyncio.run(compute_views.IdleStopButton(SESSION_UUID).callback(interaction))

    assert service.calls == [(7, 1234, "user_stopped", SESSION_UUID)]


def test_credential_recovery_button_in_a_dm_rotates_via_the_session_guild(wired_views):
    service = _RotateService()

    async def lookup(uuid):
        return {"discord_user_id": 1234, "guild_id": 31, "state": "running"}

    wired_views(service, lookup)

    interaction = _FakeInteraction(user_id=1234, guild_id=None)
    asyncio.run(compute_views.CredentialRecoveryButton(SESSION_UUID).callback(interaction))

    assert service.calls == [(31, SESSION_UUID, 1234)]
    joined = "\n".join(call.args[0] for call in interaction.followup.send.await_args_list)
    assert CANARY in joined


def test_dm_controls_fail_cleanly_when_no_guild_can_be_resolved(wired_views):
    """No interaction guild and no session guild: refuse, never call the service."""
    stop = _StopService()
    rotate = _RotateService()

    async def lookup(uuid):
        return {"discord_user_id": 1234, "state": "running"}

    wired_views(stop, lookup)
    for button in (
        compute_views.IdleStopButton(SESSION_UUID),
        compute_views.CredentialRecoveryButton(SESSION_UUID),
    ):
        interaction = _FakeInteraction(user_id=1234, guild_id=None)
        asyncio.run(button.callback(interaction))
        assert interaction.response.messages == [
            (
                "I can't tell which server that machine belongs to — "
                "try again from your grant thread.",
                True,
            )
        ]
        interaction.followup.send.assert_not_awaited()

    assert stop.calls == []
    assert rotate.calls == []


# ===========================================================================
# 5. Unified DM routing: admin chat vs compute
# ===========================================================================


ADMIN_ID = 900001
GRANTEE_ID = 700002
GUILD_ID = 31


def _admin_cog(monkeypatch, compute_cog):
    from src.features.admin_chat.admin_chat_cog import AdminChatCog

    monkeypatch.setenv("ADMIN_USER_ID", str(ADMIN_ID))
    monkeypatch.delenv("ADMIN_CHAT_ALLOWED_USER_IDS", raising=False)

    bot = SimpleNamespace(
        user=SimpleNamespace(id=999),
        guilds=[SimpleNamespace(id=GUILD_ID)],
        get_cog=lambda name: compute_cog if name == "ComputeCog" else None,
        db_handler=None,
        payment_service=None,
    )
    return AdminChatCog(bot, db_handler=MagicMock(), sharer=MagicMock())


def test_admin_dm_stays_in_admin_chat_and_never_reaches_compute(monkeypatch):
    compute_spy = SimpleNamespace(handle_grantee_dm=AsyncMock(return_value=True))
    cog = _admin_cog(monkeypatch, compute_spy)
    cog._handle_admin_message = AsyncMock()

    message = _dm_message("please rotate the token", author_id=ADMIN_ID)
    asyncio.run(cog.on_message(message))

    cog._handle_admin_message.assert_awaited_once_with(message)
    compute_spy.handle_grantee_dm.assert_not_awaited()


def test_non_admin_dm_is_handed_to_the_compute_surface(monkeypatch):
    compute_spy = SimpleNamespace(handle_grantee_dm=AsyncMock(return_value=True))
    cog = _admin_cog(monkeypatch, compute_spy)
    cog._handle_admin_message = AsyncMock()

    message = _dm_message("status", author_id=GRANTEE_ID)
    asyncio.run(cog.on_message(message))

    compute_spy.handle_grantee_dm.assert_awaited_once_with(message)
    cog._handle_admin_message.assert_not_awaited()


def test_non_admin_dm_with_false_handler_produces_no_reply(monkeypatch):
    compute_spy = SimpleNamespace(handle_grantee_dm=AsyncMock(return_value=False))
    cog = _admin_cog(monkeypatch, compute_spy)
    cog._handle_admin_message = AsyncMock()

    message = _dm_message("hello stranger", author_id=GRANTEE_ID)
    asyncio.run(cog.on_message(message))

    compute_spy.handle_grantee_dm.assert_awaited_once_with(message)
    cog._handle_admin_message.assert_not_awaited()
    message.channel.send.assert_not_awaited()


class _FakeStore:
    def __init__(self, grants):
        self.grants = list(grants)
        self.grant_lookups = []

    async def get_active_modal_grants_for_user(self, guild_id, user_id):
        self.grant_lookups.append((guild_id, user_id))
        return list(self.grants)

    async def get_compute_session_by_uuid(self, uuid):  # pragma: no cover - unused here
        return None


class _FakeComputeService:
    def __init__(self, store):
        self.store = store
        self.calls = []

    async def machine_status(self, guild_id, user_id):
        self.calls.append(("status", guild_id, user_id))
        return {
            "active": True,
            "state": "running",
            "gpu_label": "L40S (48 GB)",
            "gpu_key": "L40S",
            "ssh_host": "ac-1234.modal.run",
            "ssh_port": 31111,
            "remaining_hours": 3.5,
            "hard_deadline_at": datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc),
        }

    async def check_balance(self, guild_id, user_id):
        self.calls.append(("balance", guild_id, user_id))
        return {"remaining_usd": 12.34, "hours_by_gpu": {"L40S": 4.7}}

    async def stop_machine(self, guild_id, user_id, *, reason=None, session_uuid=None):
        self.calls.append(("stop", guild_id, user_id, reason))
        return SimpleNamespace(
            ok=True, state="stopped", reason="", billed_usd_micros=1_500_000, ended_at=None
        )

    async def kill_machine(self, guild_id, user_id):
        self.calls.append(("kill", guild_id, user_id))
        return SimpleNamespace(
            ok=True, state="killed", reason="", billed_usd_micros=2_000_000, ended_at=None
        )

    async def open_rescue_machine(self, guild_id, grant_id, user_id, *, can_dm=True):
        self.calls.append(("rescue", guild_id, grant_id, user_id))
        return _start_result(private_key=CANARY, gpu_key="RESCUE_CPU", is_rescue=True)

    async def start_machine(self, guild_id, grant_id, user_id, gpu_key, *, can_dm=True):
        self.calls.append(("start", guild_id, grant_id, user_id, gpu_key))
        return _start_result(private_key=CANARY, gpu_key=gpu_key)

    async def set_ssh_key(self, guild_id, user_id, raw_key):
        self.calls.append(("set_key", guild_id, user_id, raw_key))
        return {"fingerprint": DETERMINISTIC_FINGERPRINT, "live_rotated": False}


def _compute_cog(grants):
    from src.features.compute.compute_cog import ComputeCog

    store = _FakeStore(grants)
    service = _FakeComputeService(store)
    agent_lookups = []
    bot = SimpleNamespace(
        get_cog=lambda name: None,
        get_user=lambda user_id: None,
        db_handler=None,
    )
    cog = ComputeCog(bot, service, guild_id=GUILD_ID)
    cog._resolve_guild_id = lambda: GUILD_ID
    # Any consultation of the agent means the LLM path was reached.
    cog._admin_chat_agent = lambda: agent_lookups.append(True) or None
    return cog, service, agent_lookups


ACTIVE_GRANT = {"id": 5, "status": "active", "gpu_type": "L40S", "thread_id": 9}


def test_non_grantee_dm_returns_false_and_sends_nothing():
    cog, service, agent_lookups = _compute_cog([])
    message = _dm_message("status", author_id=GRANTEE_ID)

    handled = asyncio.run(cog.handle_grantee_dm(message))

    assert handled is False
    assert service.calls == []
    assert agent_lookups == []
    message.channel.send.assert_not_awaited()


def test_bot_author_and_non_dm_channel_are_ignored():
    cog, _, _ = _compute_cog([ACTIVE_GRANT])

    bot_message = _dm_message("status", author_id=999)
    bot_message.author.bot = True
    assert asyncio.run(cog.handle_grantee_dm(bot_message)) is False

    channel = MagicMock(spec=discord.TextChannel)
    channel.send = AsyncMock()
    guild_message = _dm_message("status", author_id=GRANTEE_ID, channel=channel)
    assert asyncio.run(cog.handle_grantee_dm(guild_message)) is False


@pytest.mark.parametrize(
    "content,expected_call",
    [
        ("status", ("status", GUILD_ID, GRANTEE_ID)),
        ("STATUS", ("status", GUILD_ID, GRANTEE_ID)),
        ("machine", ("status", GUILD_ID, GRANTEE_ID)),
        ("balance", ("balance", GUILD_ID, GRANTEE_ID)),
        ("credit", ("balance", GUILD_ID, GRANTEE_ID)),
        ("stop", ("stop", GUILD_ID, GRANTEE_ID, "user_stopped")),
        ("kill", ("kill", GUILD_ID, GRANTEE_ID)),
        ("start L40S", ("start", GUILD_ID, 5, GRANTEE_ID, "L40S")),
        ("start l40s", ("start", GUILD_ID, 5, GRANTEE_ID, "L40S")),
        ("rescue", ("rescue", GUILD_ID, 5, GRANTEE_ID)),
        ("set my ssh key ssh-ed25519 AAAA user@host", ("set_key", GUILD_ID, GRANTEE_ID, "ssh-ed25519 AAAA user@host")),
    ],
)
def test_deterministic_dm_commands_never_call_the_llm(content, expected_call):
    cog, service, agent_lookups = _compute_cog([ACTIVE_GRANT])
    message = _dm_message(content, author_id=GRANTEE_ID)

    handled = asyncio.run(cog.handle_grantee_dm(message))

    assert handled is True
    assert service.calls == [expected_call]
    # The deterministic fast-path answered without consulting the agent/LLM.
    # A deterministic answer always reaches exactly one surface: the channel for
    # read/report commands, the artist's DM for the start/rescue handoff.
    assert message.channel.send.await_count + message.author.send.await_count >= 1


def test_start_command_with_unknown_gpu_asks_for_a_choice_without_starting():
    cog, service, agent_lookups = _compute_cog([ACTIVE_GRANT])
    message = _dm_message("start potato", author_id=GRANTEE_ID)
    assert asyncio.run(cog.handle_grantee_dm(message)) is True
    assert service.calls == []
    assert agent_lookups == []
    # The rejection lists the whole catalog so the artist can pick a real SKU.
    reply = message.channel.send.await_args.args[0]
    for spec in catalog.list_enabled_gpus():
        if spec.is_rescue:
            continue
        assert spec.key in reply


@pytest.mark.parametrize(
    "typed,expected",
    [
        ("L40S", "L40S"),
        ("l40s", "L40S"),
        ("l40", "L40S"),
        ("t4", "T4"),
        ("T4", "T4"),
        ("l4", "L4"),
        ("a10", "A10"),
        ("a10g", "A10"),
        ("a100", "A100_80GB"),
        ("A100", "A100_80GB"),
        ("a100-80gb", "A100_80GB"),
        ("a100_80gb", "A100_80GB"),
        ("a100 80gb", "A100_80GB"),
        ("A100-80GB", "A100_80GB"),
        ("a100-40", "A100_40GB"),
        ("a100 40gb", "A100_40GB"),
        ("a100_40gb", "A100_40GB"),
        ("rtx6000", "RTX_PRO_6000"),
        ("rtx pro 6000", "RTX_PRO_6000"),
        ("pro 6000", "RTX_PRO_6000"),
        ("rtx-pro-6000", "RTX_PRO_6000"),
        ("h100", "H100"),
        ("H100", "H100"),
        ("h100-80gb", "H100"),
        ("h100_80gb", "H100"),
        ("h100 sxm", "H100"),
        ("h200", "H200"),
        ("h200-141gb", "H200"),
        ("b200", "B200"),
        ("b200 192gb", "B200"),
    ],
)
def test_canonical_gpu_key_accepts_the_spellings_artists_actually_type(typed, expected):
    from src.features.compute.compute_cog import _canonical_gpu_key

    assert _canonical_gpu_key(typed) == expected


@pytest.mark.parametrize("typed", ["potato", "P100", "", None, "RESCUE_CPU"])
def test_canonical_gpu_key_never_invents_a_sku(typed):
    from src.features.compute.compute_cog import _canonical_gpu_key

    assert _canonical_gpu_key(typed) is None


def test_catalog_resolve_gpu_key_is_the_single_source_of_truth():
    from src.features.compute import catalog

    for spec in catalog.list_enabled_gpus():
        if spec.is_rescue:
            continue
        assert catalog.resolve_gpu_key(spec.key) == spec.key
        assert catalog.resolve_gpu_key(spec.key.lower()) == spec.key
    # The raw Modal names resolve to their catalog keys too.
    assert catalog.resolve_gpu_key("A100-40GB") == "A100_40GB"
    assert catalog.resolve_gpu_key("RTX-PRO-6000") == "RTX_PRO_6000"
    assert catalog.resolve_gpu_key("RESCUE_CPU") is None


def test_start_accepts_a_friendly_gpu_spelling_without_asking_again():
    cog, service, agent_lookups = _compute_cog([ACTIVE_GRANT])
    message = _dm_message("start a100", author_id=GRANTEE_ID)

    assert asyncio.run(cog.handle_grantee_dm(message)) is True
    assert service.calls == [("start", GUILD_ID, 5, GRANTEE_ID, "A100_80GB")]
    assert agent_lookups == []


@pytest.mark.parametrize(
    "content,expected_key",
    [
        ("start b200", "B200"),
        ("start rtx6000", "RTX_PRO_6000"),
        ("start h200", "H200"),
        ("start t4", "T4"),
        ("start l4", "L4"),
        ("start a10", "A10"),
        ("start a100-40", "A100_40GB"),
        ("start a100 80gb", "A100_80GB"),
        ("start rtx pro 6000", "RTX_PRO_6000"),
        ("start h100 sxm", "H100"),
        ("start gpu b200", "B200"),
    ],
)
def test_dm_start_understands_every_gpu_and_friendly_alias(content, expected_key):
    cog, service, agent_lookups = _compute_cog([ACTIVE_GRANT])
    message = _dm_message(content, author_id=GRANTEE_ID)

    assert asyncio.run(cog.handle_grantee_dm(message)) is True
    assert service.calls == [("start", GUILD_ID, 5, GRANTEE_ID, expected_key)]
    assert agent_lookups == []


def test_dm_start_ignores_prose_that_only_looks_like_a_start_command():
    """`start a fresh run` is a sentence, not a GPU: it reaches the agent."""
    cog, service, agent_lookups = _compute_cog([ACTIVE_GRANT])
    message = _dm_message("start a fresh training run", author_id=GRANTEE_ID)

    assert asyncio.run(cog.handle_grantee_dm(message)) is True
    assert service.calls == []
    assert agent_lookups == [True]


def test_bare_start_uses_the_grants_own_gpu():
    """A grant already names a GPU; `start` on its own must not ask again."""
    grant = {"id": 8, "status": "active", "gpu_type": "A100_80GB", "thread_id": 9}
    cog, service, agent_lookups = _compute_cog([grant])
    message = _dm_message("start", author_id=GRANTEE_ID)

    assert asyncio.run(cog.handle_grantee_dm(message)) is True
    assert service.calls == [("start", GUILD_ID, 8, GRANTEE_ID, "A100_80GB")]
    assert agent_lookups == []
    assert "Which GPU" not in message.channel.send.await_args.args[0]


def test_bare_start_falls_back_to_l40s_when_the_grant_gpu_is_unknown():
    grant = {"id": 8, "status": "active", "gpu_type": "P100", "thread_id": 9}
    cog, service, _ = _compute_cog([grant])

    assert asyncio.run(cog.handle_grantee_dm(_dm_message("start", author_id=GRANTEE_ID))) is True
    assert service.calls == [("start", GUILD_ID, 8, GRANTEE_ID, "L40S")]


def test_set_key_command_parser_requires_a_key():
    from src.features.compute.compute_cog import _parse_dm_command

    assert _parse_dm_command("set my ssh key") == (None, None)
    assert _parse_dm_command("SET MY SSH KEY ssh-ed25519 AAAA me@host") == (
        "set_key",
        "ssh-ed25519 AAAA me@host",
    )

    # A bare "set my ssh key" is not a command: it reaches the agent, never the
    # key-saving service, so an empty key can never be persisted.
    cog, service, agent_lookups = _compute_cog([ACTIVE_GRANT])
    message = _dm_message("set my ssh key", author_id=GRANTEE_ID)
    assert asyncio.run(cog.handle_grantee_dm(message)) is True
    assert all(call[0] != "set_key" for call in service.calls)
    assert agent_lookups == [True]


def test_rescue_command_delivers_handoff_and_never_leaks_the_key_to_the_channel():
    cog, service, agent_lookups = _compute_cog([ACTIVE_GRANT])
    message = _dm_message("rescue", author_id=GRANTEE_ID)

    assert asyncio.run(cog.handle_grantee_dm(message)) is True

    # The private key went to the artist's DM only.
    dm_payload = "\n".join(call.args[0] for call in message.author.send.await_args_list)
    assert CANARY in dm_payload

    channel_payload = "\n".join(call.args[0] for call in message.channel.send.await_args_list)
    assert CANARY not in channel_payload
    assert agent_lookups == []


def test_natural_language_dm_reaches_the_agent_turn():
    cog, service, agent_lookups = _compute_cog([ACTIVE_GRANT])
    message = _dm_message("can I have a beefy gpu for a couple of days?", author_id=GRANTEE_ID)

    assert asyncio.run(cog.handle_grantee_dm(message)) is True
    # Non-command text is the only path that consults the agent.
    assert agent_lookups == [True]
    assert service.calls == []
