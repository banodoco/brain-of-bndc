#!/usr/bin/env python3
"""Build and publish the two ArtCompute sandbox images.

    /tmp/artcompute-venv/bin/python scripts/build_compute_images.py --dry-run
    /tmp/artcompute-venv/bin/python scripts/build_compute_images.py

Publishes ``artcompute-gpu-cu128`` (CUDA 12.8 base) and ``artcompute-cpu-rescue``
(slim Ubuntu) as named Modal images. Both images ship sshd plus **zero** static
SSH host keys: ``modal_provider.SANDBOX_STARTUP_SCRIPT`` mints a fresh Ed25519
host key on every boot, and the build asserts no ``/etc/ssh/ssh_host_*`` file
exists so a baked key can never slip in.

The app and both images are published into one Modal environment:
``--environment-name``, else ``MODAL_ENVIRONMENT``, else ``artcompute``. The
org's shared ``main`` (LLM-proxy) environment is refused unless
``ARTCOMPUTE_ALLOW_MAIN_ENV=true`` — publishing ArtCompute images there would
shadow unrelated production objects.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from src.features.compute.modal_provider import (  # noqa: E402
    CPU_IMAGE_NAME,
    DEFAULT_APP_NAME,
    DEFAULT_ENVIRONMENT_NAME,
    GPU_IMAGE_NAME,
    resolve_environment_name,
)

PYTHON_VERSION = "3.11"

GPU_BASE_IMAGE = "nvidia/cuda:12.8.0-base-ubuntu22.04"
CPU_BASE_IMAGE = "ubuntu:22.04"

APT_PACKAGES = (
    "openssh-server",
    "openssh-client",
    "ca-certificates",
    "curl",
    "wget",
    "git",
    "rsync",
    "tmux",
    "less",
    "nano",
    "procps",
    "iproute2",
    "jq",
    "unzip",
)

# Shared by both images. Kept free of any SSH key material on purpose: sshd is
# configured entirely at boot by SANDBOX_STARTUP_SCRIPT.
COMMON_BUILD_COMMANDS = (
    "mkdir -p /run/sshd /root/.ssh /workspace/projects /workspace/checkpoints /workspace/outputs /workspace/.cache",
    "chmod 700 /root/.ssh",
    "rm -rf /etc/ssh/ssh_host_*",
    'test -x /usr/sbin/sshd || { echo "sshd missing after apt install" >&2; exit 1; }',
    'command -v ssh-keygen >/dev/null || { echo "ssh-keygen missing after apt install" >&2; exit 1; }',
    # The invariant that matters: no static host key is ever published.
    'test -z "$(ls -A /etc/ssh | grep \'^ssh_host_\' || true)" '
    '|| { echo "static ssh host key baked into image" >&2; exit 1; }',
)

GPU_BUILD_COMMANDS = COMMON_BUILD_COMMANDS + (
    'command -v nvidia-smi >/dev/null || '
    'echo "WARN: nvidia-smi not in base image; Modal must supply the GPU driver tooling" >&2',
    'test -f /usr/local/cuda/version.json || test -d /usr/local/cuda || '
    'echo "WARN: /usr/local/cuda missing; verify the CUDA 12.8 base tag" >&2',
)


def _build_gpu_image(modal):
    return (
        modal.Image.from_registry(GPU_BASE_IMAGE, add_python=PYTHON_VERSION)
        .apt_install(*APT_PACKAGES)
        .run_commands(*GPU_BUILD_COMMANDS)
    )


def _build_cpu_image(modal):
    return (
        modal.Image.from_registry(CPU_BASE_IMAGE, add_python=PYTHON_VERSION)
        .apt_install(*APT_PACKAGES)
        .run_commands(*COMMON_BUILD_COMMANDS)
    )


def _describe(name: str, base: str, commands: tuple[str, ...]) -> str:
    lines = [f"image: {name}:latest", f"  base:    {base}", f"  python:  {PYTHON_VERSION}", "  packages:"]
    lines += [f"    - {package}" for package in APT_PACKAGES]
    lines.append("  build commands:")
    lines += [f"    $ {command}" for command in commands]
    return "\n".join(lines)


async def _publish(modal, app, name: str, image, *, environment_name: str) -> None:
    print(f"==> building {name}", flush=True)
    with modal.enable_output():
        built = await image.build.aio(app)
        # ``Image.build`` takes no environment of its own (it builds inside
        # ``app``); ``Image.publish`` does, and must match, or the published
        # name lands in a different environment than the app that owns it.
        await built.publish.aio(name, environment_name=environment_name)
    print(f"==> published {name}:latest", flush=True)


async def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--app-name", default=DEFAULT_APP_NAME, help="Modal app that owns the images")
    parser.add_argument(
        "--environment-name",
        default=os.environ.get("MODAL_ENVIRONMENT") or DEFAULT_ENVIRONMENT_NAME,
        help=(
            "Modal environment that owns the app and the published images "
            f"(default: MODAL_ENVIRONMENT, else {DEFAULT_ENVIRONMENT_NAME})"
        ),
    )
    parser.add_argument("--gpu", action="store_true", help="build only the GPU image")
    parser.add_argument("--cpu", action="store_true", help="build only the CPU rescue image")
    parser.add_argument("--dry-run", action="store_true", help="print the plan and exit (no Modal calls)")
    args = parser.parse_args()

    build_gpu = args.gpu or not args.cpu
    build_cpu = args.cpu or not args.gpu

    try:
        environment_name = resolve_environment_name(args.environment_name)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    if args.dry_run:
        print(f"environment: {environment_name}")
        if build_gpu:
            print(_describe(GPU_IMAGE_NAME, GPU_BASE_IMAGE, GPU_BUILD_COMMANDS))
        if build_cpu:
            print(_describe(CPU_IMAGE_NAME, CPU_BASE_IMAGE, COMMON_BUILD_COMMANDS))
        return 0

    import modal  # imported here so --dry-run works without the SDK installed

    # Modal 1.7.1: App.lookup and Image.publish accept ``environment_name``;
    # Image.build does not (see inspect.signature against the pinned SDK).
    app = await modal.App.lookup.aio(
        args.app_name, create_if_missing=True, environment_name=environment_name
    )
    if build_gpu:
        await _publish(
            modal, app, GPU_IMAGE_NAME, _build_gpu_image(modal), environment_name=environment_name
        )
    if build_cpu:
        await _publish(
            modal, app, CPU_IMAGE_NAME, _build_cpu_image(modal), environment_name=environment_name
        )
    print(f"done: images published in '{environment_name}' with zero baked SSH host keys")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
