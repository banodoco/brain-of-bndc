"""Modal-backed ``ComputeProvider`` for ArtCompute GPU grants.

Importing this module never imports Modal: the SDK is pulled in lazily inside
the first call that needs it, so the Discord bot, unit tests, and dev tooling
run with ``modal`` absent (or mocked). Modal 1.7.1 async idioms are used
throughout — every blocking SDK call is reached through its ``.aio`` form
because the bot runs a single asyncio loop.

Sandboxes are bounded (equal request/limit CPU + memory tuples), never receive
Modal/Supabase/Solana secrets, and boot into an sshd with a **fresh per-boot**
Ed25519 host key — images ship zero static host keys, so the fingerprint the bot
pins can only have come from this boot.

Every object this provider touches is resolved inside one Modal *environment*
(``MODAL_ENVIRONMENT``, default ``artcompute``). ``main`` is the org's shared
LLM-proxy environment and is refused outright — see
:func:`resolve_environment_name`.
"""

from __future__ import annotations

import base64
import logging
import os
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any, Optional, Protocol, Sequence

from src.features.compute.catalog import GpuSpec
from src.features.compute.keys import validate_ssh_public_key

logger = logging.getLogger("DiscordBot")

#: Modal app that owns every ArtCompute sandbox.
DEFAULT_APP_NAME = "artcompute"
#: Modal *environment* that owns every ArtCompute object. ``main`` is the org's
#: shared LLM-proxy environment: launching billable sandboxes there would mix
#: ArtCompute work into unrelated production objects, so it is refused outright.
DEFAULT_ENVIRONMENT_NAME = "artcompute"
#: Deliberate, audited escape hatch for the day ``main`` really is intended.
ALLOW_MAIN_ENV_VAR = "ARTCOMPUTE_ALLOW_MAIN_ENV"
#: Pre-built images (see scripts/build_compute_images.py).
GPU_IMAGE_NAME = "artcompute-gpu-cu128"
CPU_IMAGE_NAME = "artcompute-cpu-rescue"
#: Sandbox tag marking ownership; used to filter listings and group spend stats.
PROVIDER_TAG_KEY = "artcompute"
PROVIDER_TAG_VALUE = "true"
#: SSH is tunnelled unencrypted on port 22; anything else stays closed.
SSH_PORT = 22
#: Where the artist's persistent Volume is mounted.
VOLUME_MOUNT_PATH = "/workspace"
#: Modal's own ceiling on a sandbox lifetime.
MAX_SANDBOX_TIMEOUT_SECONDS = 86_400
#: app.sandboxes.stats only accepts a range of up to 7 days.
MAX_STATS_WINDOW = timedelta(days=7)

#: Cemented by Modal's own name limit. The SQL reservation RPC derives names as
#: ``ac-<uuid_hex>`` (35 chars), so any name it produces always fits.
_OBJECT_NAME_RE = re.compile(r"^[A-Za-z0-9._-]{1,63}$")

#: Startup script for every ArtCompute sandbox. Runs as PID 1 and execs sshd.
SANDBOX_STARTUP_SCRIPT = r"""
set -euo pipefail

# The artist's public key arrives only through the environment (never baked into
# an image, never on the command line).
if [ -z "${ARTCOMPUTE_SSH_PUBKEY:-}" ]; then
  echo "ARTCOMPUTE_SSH_PUBKEY is not set" >&2
  exit 1
fi

# Fresh host key on every boot: images contain ZERO ssh_host_* files, so the
# fingerprint handed to the artist can only be from this sandbox's boot.
mkdir -p /etc/ssh /run/sshd /root/.ssh
rm -f /etc/ssh/ssh_host_*
ssh-keygen -q -t ed25519 -f /etc/ssh/ssh_host_ed25519_key -N ''

mkdir -p /workspace/projects /workspace/checkpoints /workspace/outputs /workspace/.cache
chmod 700 /root/.ssh
umask 077
printf '%s\n' "$ARTCOMPUTE_SSH_PUBKEY" > /root/.ssh/authorized_keys
chmod 600 /root/.ssh/authorized_keys

cat > /etc/ssh/sshd_config <<'SSHD_CONFIG_EOF'
Port 22
AddressFamily any
ListenAddress 0.0.0.0
PasswordAuthentication no
KbdInteractiveAuthentication no
ChallengeResponseAuthentication no
PubkeyAuthentication yes
PermitRootLogin prohibit-password
PermitEmptyPasswords no
Subsystem sftp internal-sftp
MaxAuthTries 3
MaxStartups 10:30:60
LoginGraceTime 30
X11Forwarding no
UseDNS no
ClientAliveInterval 60
ClientAliveCountMax 3
AllowTcpForwarding yes
AllowAgentForwarding no
UsePAM no
PrintMotd yes
SSHD_CONFIG_EOF

# Drop the env var before sshd starts so neither sshd nor its children (and thus
# no artist process) can read the key from the process environment.
unset ARTCOMPUTE_SSH_PUBKEY

cat > /etc/motd <<'MOTD_EOF'

  ArtCompute sandbox (Modal) — sshd is up on port 22.

  Persistent:  /workspace/projects  /workspace/checkpoints  /workspace/outputs
  Scratch:     /workspace/.cache  (safe to delete)

  This machine is metered against your grant and stops at the funded deadline.
  Download anything you want to keep before then.
MOTD_EOF

exec /usr/sbin/sshd -D -e
"""

#: Samples GPU utilisation, VRAM use, and the number of compute processes.
#: ``set -euo pipefail`` plus the absence of any ``|| echo 0`` fallback means a
#: missing or failing ``nvidia-smi`` aborts the script with a non-zero status
#: instead of printing fabricated zeros — a failed probe must never be readable
#: as "0% idle".
GPU_IDLE_SAMPLE_SCRIPT = r"""
set -euo pipefail
util=$(nvidia-smi --query-gpu=utilization.gpu --format=csv,noheader,nounits -i 0 | awk 'NR==1 {gsub(/ /, ""); print}')
mem=$(nvidia-smi --query-gpu=memory.used --format=csv,noheader,nounits -i 0 | awk 'NR==1 {gsub(/ /, ""); print}')
pids=$(nvidia-smi --query-compute-apps=pid --format=csv,noheader,nounits | awk 'NF' | wc -l | tr -d '[:space:]')
printf '%s %s %s\n' "$util" "$mem" "$pids"
"""


@dataclass(frozen=True)
class SandboxConnection:
    """Everything needed to hand an artist an SSH session."""

    sandbox_id: str
    ssh_host: str
    ssh_port: int
    host_public_key: str
    host_key_fingerprint: str


@dataclass(frozen=True)
class ProviderSandboxStatus:
    """Normalized view of ``modal.types.SandboxStatus``."""

    state: str
    termination_reason: Optional[str]
    since: datetime
    is_running: bool
    terminated_with_error: Optional[bool]


@dataclass(frozen=True)
class ListedSandbox:
    """A sandbox we own, as returned by ``list_artcompute_sandboxes``."""

    sandbox_id: str
    tags: dict[str, str]


@dataclass(frozen=True)
class GpuIdleSample:
    """One idle-check sample for a running GPU sandbox."""

    gpu_util_pct: int
    vram_used_mib: int
    compute_pids: int


class ComputeProvider(Protocol):
    """Interface the grant flows program against (implemented by Modal)."""

    async def create_sandbox(
        self,
        spec: GpuSpec,
        *,
        sandbox_name: str,
        volume_name: str,
        public_key: str,
        timeout_seconds: int,
        tags: dict[str, str],
        is_rescue: bool,
    ) -> str: ...

    async def wait_ready_and_connect(self, sandbox_id: str, *, ready_timeout: int = 300) -> SandboxConnection: ...

    async def get_status(self, sandbox_id: str) -> ProviderSandboxStatus: ...

    async def exec_command(self, sandbox_id: str, cmd: str, *, timeout: int = 15) -> tuple[int, str, str]: ...

    async def rotate_authorized_key(self, sandbox_id: str, new_public_key: str) -> None: ...

    async def terminate_sandbox(self, sandbox_id: str, *, wait: bool = True) -> None: ...

    async def list_artcompute_sandboxes(self) -> list[ListedSandbox]: ...

    async def get_gpu_idle_sample(self, sandbox_id: str) -> GpuIdleSample: ...

    async def get_hourly_stats(self, since_utc: datetime) -> list[dict]: ...


def _truncate_to_hour(value: datetime) -> datetime:
    """Truncate to an exact UTC hour boundary (required by ``sandboxes.stats``)."""
    if value.tzinfo is None:
        # Modal interprets naive datetimes in *local* time; we never want that.
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).replace(minute=0, second=0, microsecond=0)


def _enum_name(value: Any) -> str:
    """Best-effort enum -> name, tolerating raw strings and None."""
    if value is None:
        return "UNKNOWN"
    name = getattr(value, "name", None)
    if isinstance(name, str):
        return name
    return str(value).rsplit(".", 1)[-1]


def resolve_environment_name(environment_name: str | None = None) -> str:
    """Resolve the Modal environment ArtCompute objects live in, failing closed.

    ``environment_name`` wins, then ``MODAL_ENVIRONMENT``, then
    :data:`DEFAULT_ENVIRONMENT_NAME`. ``main`` is the org's shared LLM-proxy
    environment: a sandbox launched there would sit next to unrelated
    production objects, so it is refused unless ``ARTCOMPUTE_ALLOW_MAIN_ENV``
    is exactly ``true``. A blank name (``""`` or whitespace) falls back to the
    default rather than asking Modal for an environment called ``""``.
    """
    requested = (environment_name or os.environ.get("MODAL_ENVIRONMENT") or "").strip()
    resolved = requested or DEFAULT_ENVIRONMENT_NAME
    if resolved.lower() == "main" and os.environ.get(ALLOW_MAIN_ENV_VAR, "").strip().lower() != "true":
        raise ValueError(
            "refusing to run ArtCompute in the 'main' Modal environment (the org's shared "
            f"LLM-proxy environment); use '{DEFAULT_ENVIRONMENT_NAME}', or set "
            f"{ALLOW_MAIN_ENV_VAR}=true to override deliberately"
        )
    return resolved


class ModalComputeProvider:
    """``ComputeProvider`` backed by Modal Sandboxes running per-boot sshd."""

    def __init__(
        self,
        app_name: str | None = None,
        *,
        environment_name: str | None = None,
        gpu_image_name: str | None = None,
        cpu_image_name: str | None = None,
        stats_group_by_tags: Sequence[str] = (PROVIDER_TAG_KEY,),
    ) -> None:
        self._app_name = app_name or os.environ.get("ARTCOMPUTE_MODAL_APP_NAME") or DEFAULT_APP_NAME
        self._environment_name = resolve_environment_name(environment_name)
        self._gpu_image_name = gpu_image_name or os.environ.get("ARTCOMPUTE_GPU_IMAGE") or GPU_IMAGE_NAME
        self._cpu_image_name = cpu_image_name or os.environ.get("ARTCOMPUTE_CPU_IMAGE") or CPU_IMAGE_NAME
        self._stats_group_by_tags = tuple(stats_group_by_tags)
        self._app: Any | None = None
        # Handle cache: lets us operate on sandboxes created in this process
        # without an extra lookup round trip per call.
        self._sandboxes: dict[str, Any] = {}

    # ------------------------------------------------------------------ plumbing

    @staticmethod
    def _import_modal() -> Any:
        """Import Modal lazily so bot tests and dev tools run without the SDK."""
        import modal  # noqa: PLC0415 - deliberately deferred to call time

        return modal

    async def _get_app(self) -> Any:
        if self._app is None:
            modal = self._import_modal()
            self._app = await modal.App.lookup.aio(
                self._app_name, create_if_missing=True, environment_name=self._environment_name
            )
        return self._app

    async def _get_sandbox(self, sandbox_id: str) -> Any:
        cached = self._sandboxes.get(sandbox_id)
        if cached is not None:
            return cached
        modal = self._import_modal()
        sandbox = await modal.Sandbox.from_id.aio(sandbox_id)
        self._sandboxes[sandbox_id] = sandbox
        return sandbox

    def _image_name(self, is_rescue: bool) -> str:
        return self._cpu_image_name if is_rescue else self._gpu_image_name

    @staticmethod
    def _tunnel_endpoint(tunnel: Any) -> tuple[str, int]:
        """Public ``(host, port)`` for the unencrypted SSH tunnel."""
        socket_pair = getattr(tunnel, "tcp_socket", None)
        if not socket_pair:
            raise RuntimeError(f"sandbox has no unencrypted TCP tunnel on port {SSH_PORT}")
        host, port = socket_pair
        return str(host), int(port)

    # ------------------------------------------------------------------- provider

    async def create_sandbox(
        self,
        spec: GpuSpec,
        *,
        sandbox_name: str,
        volume_name: str,
        public_key: str,
        timeout_seconds: int,
        tags: dict[str, str],
        is_rescue: bool,
    ) -> str:
        """Create a sandbox and return its id immediately (no readiness wait).

        The caller binds the returned id to its session row *before* waiting, so
        a crash mid-provision still leaves a sandbox we can find and terminate.
        """
        if not _OBJECT_NAME_RE.match(sandbox_name):
            raise ValueError(f"invalid sandbox name {sandbox_name!r}")
        # The flag and the SKU must agree: a rescue call may never be handed a
        # GPU spec (that would allocate a free GPU billed to the org), and a
        # metered call may never be handed the unmetered CPU rescue SKU.
        if is_rescue != spec.is_rescue:
            raise ValueError(
                f"is_rescue={is_rescue!r} does not match the {spec.key!r} SKU (is_rescue={spec.is_rescue!r})"
            )
        if is_rescue and spec.modal_gpu is not None:
            raise ValueError(f"rescue sandbox must not allocate a GPU, got {spec.modal_gpu!r}")
        if not 0 < timeout_seconds <= MAX_SANDBOX_TIMEOUT_SECONDS:
            raise ValueError(f"timeout_seconds must be 1..{MAX_SANDBOX_TIMEOUT_SECONDS}, got {timeout_seconds!r}")

        normalized_key, _ = validate_ssh_public_key(public_key)

        modal = self._import_modal()
        app = await self._get_app()
        # Volume.from_name is synchronous/lazy in Modal 1.7.1 — there is no .aio.
        volume = modal.Volume.from_name(
            volume_name, create_if_missing=True, environment_name=self._environment_name
        )

        sandbox_tags = {
            # Caller tags first; the reserved ownership tags below are applied
            # LAST so a caller can never overwrite ``artcompute=true`` and hide a
            # billable sandbox from reconciliation.
            **tags,
            PROVIDER_TAG_KEY: PROVIDER_TAG_VALUE,
            "rescue": "true" if is_rescue else "false",
            "gpu": spec.key,
            "volume": volume_name,
        }

        # ``Sandbox.create`` takes no environment of its own (Modal 1.7.1 marks
        # its ``environment_name`` argument deprecated): the sandbox is created
        # inside the environment of ``app``, which ``_get_app`` resolved above.
        sandbox = await modal.Sandbox.create.aio(
            "/bin/bash",
            "-c",
            SANDBOX_STARTUP_SCRIPT,
            app=app,
            name=sandbox_name,
            tags=sandbox_tags,
            image=modal.Image.from_name(self._image_name(is_rescue), environment_name=self._environment_name),
            env={"ARTCOMPUTE_SSH_PUBKEY": normalized_key},
            secrets=[],
            volumes={VOLUME_MOUNT_PATH: volume},
            cpu=spec.cpu_bounds,
            memory=spec.memory_bounds,
            gpu=spec.modal_gpu,
            timeout=timeout_seconds,
            unencrypted_ports=[SSH_PORT],
            include_oidc_identity_token=False,
            readiness_probe=modal.Probe.with_tcp(SSH_PORT, interval_ms=250),
        )
        self._sandboxes[sandbox.object_id] = sandbox
        logger.info(
            "created modal sandbox %s (%s, rescue=%s, timeout=%ss)",
            sandbox.object_id,
            spec.key,
            is_rescue,
            timeout_seconds,
        )
        return sandbox.object_id

    async def wait_ready_and_connect(self, sandbox_id: str, *, ready_timeout: int = 300) -> SandboxConnection:
        """Wait for sshd, then read the per-boot host key so callers can pin it."""
        sandbox = await self._get_sandbox(sandbox_id)
        await sandbox.wait_until_ready.aio(timeout=ready_timeout)

        tunnels = await sandbox.tunnels.aio()
        tunnel = tunnels.get(SSH_PORT)
        if tunnel is None:
            raise RuntimeError(f"sandbox {sandbox_id} exposes no tunnel on port {SSH_PORT}")
        ssh_host, ssh_port = self._tunnel_endpoint(tunnel)

        process = await sandbox.exec.aio("cat", "/etc/ssh/ssh_host_ed25519_key.pub", timeout=15)
        stdout = await process.stdout.read()
        stderr = await process.stderr.read()
        returncode = await process.wait.aio()
        if returncode != 0:
            raise RuntimeError(f"could not read host key from {sandbox_id} (rc={returncode}): {stderr.strip()}")

        host_public_key, host_key_fingerprint = validate_ssh_public_key(stdout)
        return SandboxConnection(
            sandbox_id=sandbox_id,
            ssh_host=ssh_host,
            ssh_port=ssh_port,
            host_public_key=host_public_key,
            host_key_fingerprint=host_key_fingerprint,
        )

    async def get_status(self, sandbox_id: str) -> ProviderSandboxStatus:
        sandbox = await self._get_sandbox(sandbox_id)
        status = await sandbox.status.aio()
        reason = getattr(status, "termination_reason_name", None)
        if reason is None and getattr(status, "termination_reason", None) is not None:
            reason = _enum_name(status.termination_reason)
        return ProviderSandboxStatus(
            state=getattr(status, "state_name", None) or _enum_name(status.state),
            termination_reason=reason,
            since=status.since,
            is_running=bool(status.is_running),
            terminated_with_error=status.terminated_with_error,
        )

    async def exec_command(self, sandbox_id: str, cmd: str, *, timeout: int = 15) -> tuple[int, str, str]:
        """Run ``cmd`` in the sandbox and return ``(returncode, stdout, stderr)``."""
        sandbox = await self._get_sandbox(sandbox_id)
        process = await sandbox.exec.aio("/bin/bash", "-c", cmd, timeout=timeout)
        stdout = await process.stdout.read()
        stderr = await process.stderr.read()
        returncode = await process.wait.aio()
        return returncode, stdout, stderr

    async def rotate_authorized_key(self, sandbox_id: str, new_public_key: str) -> None:
        """Replace ``/root/.ssh/authorized_keys`` with ``new_public_key``.

        The key is base64-encoded into the remote command so raw key text is
        never interpolated into a shell, and the write is atomic (temp file +
        ``mv``) so a mid-write failure cannot lock the artist out of a
        half-written, world-readable file.
        """
        normalized_key, _ = validate_ssh_public_key(new_public_key)
        encoded = base64.b64encode(normalized_key.encode("utf-8")).decode("ascii")
        script = (
            "set -euo pipefail\n"
            "umask 077\n"
            "mkdir -p /root/.ssh\n"
            f"printf '%s' '{encoded}' | base64 -d > /root/.ssh/authorized_keys.new\n"
            "chmod 600 /root/.ssh/authorized_keys.new\n"
            "mv -f /root/.ssh/authorized_keys.new /root/.ssh/authorized_keys\n"
        )
        returncode, _, stderr = await self.exec_command(sandbox_id, script, timeout=15)
        if returncode != 0:
            raise RuntimeError(f"failed to rotate authorized_keys on {sandbox_id} (rc={returncode}): {stderr.strip()}")
        logger.info("rotated authorized_keys on modal sandbox %s", sandbox_id)

    async def terminate_sandbox(self, sandbox_id: str, *, wait: bool = True) -> None:
        sandbox = await self._get_sandbox(sandbox_id)
        await sandbox.terminate.aio(wait=wait)
        # Only forget the handle once termination succeeded, so a failed attempt
        # can be retried with the same object.
        self._sandboxes.pop(sandbox_id, None)
        logger.info("terminated modal sandbox %s (wait=%s)", sandbox_id, wait)

    async def list_artcompute_sandboxes(self) -> list[ListedSandbox]:
        modal = self._import_modal()
        app = await self._get_app()
        found: list[ListedSandbox] = []
        async for sandbox in modal.Sandbox.list.aio(
            app_id=app.app_id, tags={PROVIDER_TAG_KEY: PROVIDER_TAG_VALUE}
        ):
            sandbox_id = sandbox.object_id
            try:
                tags = await sandbox.get_tags.aio()
            except Exception:  # noqa: BLE001 - a sandbox may terminate mid-listing
                logger.warning("could not read tags for sandbox %s", sandbox_id, exc_info=True)
                tags = {}
            self._sandboxes.setdefault(sandbox_id, sandbox)
            found.append(ListedSandbox(sandbox_id=sandbox_id, tags=dict(tags or {})))
        return found

    async def get_gpu_idle_sample(self, sandbox_id: str) -> GpuIdleSample:
        """Sample GPU utilisation/VRAM/compute process count for idle detection.

        Fails loudly rather than reporting a fabricated idle machine: a missing
        or failing ``nvidia-smi`` raises, so callers can skip the sample instead
        of stopping a sandbox that may be mid-training.
        """
        returncode, stdout, stderr = await self.exec_command(sandbox_id, GPU_IDLE_SAMPLE_SCRIPT, timeout=15)
        if returncode != 0:
            raise RuntimeError(f"nvidia-smi sample failed on {sandbox_id} (rc={returncode}): {stderr.strip()}")
        fields = stdout.split()
        if len(fields) != 3:
            raise RuntimeError(f"unexpected nvidia-smi output from {sandbox_id}: {stdout.strip()!r}")
        try:
            util_pct, vram_mib, pids = (int(field) for field in fields)
        except ValueError:
            raise RuntimeError(f"unparseable nvidia-smi output from {sandbox_id}: {stdout.strip()!r}") from None
        if util_pct < 0 or util_pct > 100 or vram_mib < 0 or pids < 0:
            raise RuntimeError(f"invalid nvidia-smi sample from {sandbox_id}: {stdout.strip()!r}")
        return GpuIdleSample(gpu_util_pct=util_pct, vram_used_mib=vram_mib, compute_pids=pids)

    async def get_hourly_stats(self, since_utc: datetime) -> list[dict]:
        """Modal-side spend for our sandboxes since ``since_utc``.

        ``since_utc`` is truncated to an exact UTC hour boundary (Modal rejects
        anything else) and the range is capped at Modal's 7-day maximum.
        """
        app = await self._get_app()
        since = _truncate_to_hour(since_utc)
        window_start = _truncate_to_hour(datetime.now(timezone.utc)) - MAX_STATS_WINDOW
        if since < window_start:
            raise ValueError(f"modal sandbox stats only cover the last {MAX_STATS_WINDOW.days} days")

        groups: list[dict] = []
        async for group in app.sandboxes.stats.aio(since=since, group_by_tags=list(self._stats_group_by_tags)):
            cost_by_resource = {
                str(resource): float(cost)
                for resource, cost in (getattr(group, "cost_by_resource", None) or {}).items()
            }
            groups.append(
                {
                    "tags": dict(getattr(group, "tags", None) or {}),
                    "cost_usd": float(group.cost),
                    "cost_by_resource": cost_by_resource,
                }
            )
        return groups


if TYPE_CHECKING:  # pragma: no cover - structural conformance check
    _conforms: ComputeProvider = ModalComputeProvider()


__all__ = [
    "ALLOW_MAIN_ENV_VAR",
    "CPU_IMAGE_NAME",
    "ComputeProvider",
    "DEFAULT_APP_NAME",
    "DEFAULT_ENVIRONMENT_NAME",
    "GPU_IMAGE_NAME",
    "GPU_IDLE_SAMPLE_SCRIPT",
    "GpuIdleSample",
    "ListedSandbox",
    "MAX_SANDBOX_TIMEOUT_SECONDS",
    "ModalComputeProvider",
    "PROVIDER_TAG_KEY",
    "PROVIDER_TAG_VALUE",
    "ProviderSandboxStatus",
    "SANDBOX_STARTUP_SCRIPT",
    "SSH_PORT",
    "SandboxConnection",
    "VOLUME_MOUNT_PATH",
    "resolve_environment_name",
]
