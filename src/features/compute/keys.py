"""Ephemeral SSH keypair generation and public-key validation for ArtCompute.

Artists hand the bot a public key; the bot mints per-session keys and pins the
sandbox host key. Everything user-supplied is validated here before it can ever
reach a shell or an ``authorized_keys`` file, and private keys exist only in
memory (they are never logged, and never returned through a tool result).
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import os
import re
import shutil
import stat
import struct
import subprocess
import tempfile
from dataclasses import dataclass

#: Key types we accept on an ``authorized_keys`` line (no options prefix allowed).
SUPPORTED_KEY_TYPES: tuple[str, ...] = (
    "ssh-ed25519",
    "ssh-rsa",
    "ecdsa-sha2-nistp256",
    "sk-ssh-ed25519@openssh.com",
)

#: OpenSSH's own default cap for an authorized_keys line is well under this.
MAX_PUBLIC_KEY_CHARS = 8192
MAX_COMMENT_CHARS = 200

_BASE64_RE = re.compile(r"^[A-Za-z0-9+/]+={0,2}$")
# Comment characters we tolerate on an accepted key line. Deliberately narrow:
# no whitespace, no quotes, no shell metacharacters.
_COMMENT_RE = re.compile(r"^[A-Za-z0-9@._+:=/,-]*$")
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")


@dataclass(frozen=True, repr=False)
class EphemeralKeypair:
    """A freshly minted keypair. ``private_key_pem`` is memory-only."""

    private_key_pem: str
    public_key: str
    fingerprint: str

    def __repr__(self) -> str:  # never leak key material into logs or traces
        return (
            f"EphemeralKeypair(private_key_pem=<redacted {len(self.private_key_pem)} chars>, "
            f"public_key={self.public_key!r}, fingerprint={self.fingerprint!r})"
        )


def _read_ssh_string(blob: bytes) -> str:
    """Read the leading length-prefixed string of an SSH wire-format blob."""
    if len(blob) < 4:
        raise ValueError("ssh public key blob is truncated")
    (length,) = struct.unpack(">I", blob[:4])
    if length == 0 or 4 + length > len(blob):
        raise ValueError("ssh public key blob is malformed")
    try:
        return blob[4 : 4 + length].decode("ascii")
    except UnicodeDecodeError as exc:
        raise ValueError("ssh public key blob is not ASCII") from exc


def _parse_public_key(raw: str) -> tuple[str, bytes]:
    """Validate ``raw`` and return ``(normalized_key, key_blob)``.

    The normalized key is ``"<type> <base64>"`` with the comment (if any)
    dropped, so nothing user-supplied is ever echoed back into shell text.

    Raises:
        ValueError: the line is not a single, well-formed public key we accept.
    """
    if not isinstance(raw, str):
        raise ValueError("ssh public key must be a string")
    line = raw.strip()
    if not line:
        raise ValueError("ssh public key is empty")
    if len(line) > MAX_PUBLIC_KEY_CHARS:
        raise ValueError("ssh public key is too long")
    if "\n" in line or "\r" in line:
        raise ValueError("ssh public key must be a single line")

    fields = line.split()
    if len(fields) not in (2, 3):
        raise ValueError("ssh public key must be '<type> <base64> [comment]'")

    key_type, b64_blob = fields[0], fields[1]
    comment = fields[2] if len(fields) == 3 else ""

    # Rejecting anything but a bare key type also rejects an authorized_keys
    # options prefix (`command="..." ssh-ed25519 AAAA...`, `from=...`, ...).
    if key_type not in SUPPORTED_KEY_TYPES:
        supported = ", ".join(SUPPORTED_KEY_TYPES)
        raise ValueError(f"unsupported ssh key type {key_type!r}; supported: {supported}")
    if not _BASE64_RE.match(b64_blob):
        raise ValueError("ssh public key body is not valid base64")
    try:
        blob = base64.b64decode(b64_blob, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ValueError("ssh public key body is not valid base64") from exc

    embedded_type = _read_ssh_string(blob)
    if embedded_type != key_type:
        raise ValueError(f"ssh public key type mismatch: header {key_type!r}, body {embedded_type!r}")
    if len(blob) <= 4 + len(embedded_type):
        raise ValueError("ssh public key body is truncated")
    if comment and not _COMMENT_RE.match(comment):
        raise ValueError("ssh public key comment contains unsupported characters")

    return f"{key_type} {b64_blob}", blob


def fingerprint_public_key(pubkey: str) -> str:
    """Return the OpenSSH ``SHA256:`` fingerprint of ``pubkey``.

    Computed locally from the decoded key blob — no ``ssh-keygen`` subprocess
    needed, so this works in the bot's event loop without fork cost.
    """
    _, blob = _parse_public_key(pubkey)
    digest = hashlib.sha256(blob).digest()
    return "SHA256:" + base64.b64encode(digest).decode("ascii").rstrip("=")


def validate_ssh_public_key(raw: str) -> tuple[str, str]:
    """Validate a user-supplied public key.

    Returns:
        ``(normalized_key, sha256_fingerprint)`` where ``normalized_key`` is
        ``"<type> <base64>"`` (comment dropped).

    Raises:
        ValueError: the input is not a single, supported, well-formed public key.
    """
    normalized, _ = _parse_public_key(raw)
    return normalized, fingerprint_public_key(normalized)


def generate_ephemeral_keypair(comment: str) -> EphemeralKeypair:
    """Mint a fresh Ed25519 keypair in a ``0700`` tempdir, then wipe the tempdir.

    The private key is read into memory before the directory is removed, so no
    key material is left on disk. ``comment`` is passed to ``ssh-keygen`` as an
    argv entry (never through a shell) and must stay a single line.
    """
    cleaned = " ".join(str(comment).split())
    if not cleaned:
        raise ValueError("comment must not be empty")
    if len(cleaned) > MAX_COMMENT_CHARS:
        raise ValueError(f"comment must be at most {MAX_COMMENT_CHARS} characters")
    if _CONTROL_RE.search(cleaned):
        raise ValueError("comment must not contain control characters")

    tmpdir = tempfile.mkdtemp(prefix="artcompute-sshkey-")
    try:
        os.chmod(tmpdir, stat.S_IRWXU)  # 0700: owner-only, no group/other access
        key_path = os.path.join(tmpdir, "id_ed25519")
        try:
            subprocess.run(
                ["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", cleaned, "-f", key_path],
                check=True,
                capture_output=True,
                timeout=30,
            )
        except FileNotFoundError as exc:
            raise RuntimeError("ssh-keygen is required to mint ArtCompute session keys") from exc
        except subprocess.CalledProcessError as exc:
            stderr = exc.stderr.decode("utf-8", "replace").strip() if exc.stderr else ""
            raise RuntimeError(f"ssh-keygen failed: {stderr or exc.returncode}") from exc
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError("ssh-keygen timed out") from exc

        with open(key_path, "r", encoding="utf-8") as handle:
            private_key_pem = handle.read()
        with open(f"{key_path}.pub", "r", encoding="utf-8") as handle:
            public_key_raw = handle.read()
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)

    public_key, fingerprint = validate_ssh_public_key(public_key_raw)
    return EphemeralKeypair(private_key_pem=private_key_pem, public_key=public_key, fingerprint=fingerprint)


__all__ = [
    "EphemeralKeypair",
    "MAX_PUBLIC_KEY_CHARS",
    "SUPPORTED_KEY_TYPES",
    "fingerprint_public_key",
    "generate_ephemeral_keypair",
    "validate_ssh_public_key",
]
