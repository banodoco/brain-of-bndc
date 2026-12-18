"""Versioned GPU catalog and billing math for ArtCompute Modal compute grants.

This module is the single source of truth for the launch SKUs, the bounded
sandbox resources they run with, and the rates grants are priced at.

``CATALOG_VERSION`` is part of the frozen cross-slice contract: rates and SKUs
are versioned rather than mutated, so a rate change ships as a new version
string instead of silently re-pricing grants that were already issued.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

CATALOG_VERSION = "modal-2026-12-v1"

MICROS_PER_USD = 1_000_000
SECONDS_PER_HOUR = 3600

#: Hard ceiling on a single funded sandbox lifetime (Modal caps sandboxes at 24h).
MAX_FUNDED_SECONDS = 86_400

#: Minimum sandbox lifetime a paid balance must buy outright. A balance worth
#: less than this funds nothing (0s): we never round a sub-minute balance up to
#: a minute the artist cannot actually pay for. Kept equal to the settlement
#: RPC's clamp so Python and SQL never disagree about how long a balance buys.
MIN_FUNDED_SECONDS = 60

#: Default rescue window, in minutes, matching
#: ``server_config.compute_rescue_minutes``. Rescue CPU is unmetered for the
#: artist, so its lifetime comes from this window rather than from a balance.
DEFAULT_RESCUE_MINUTES = 30

#: Canonical grant bounds, in hours.
MIN_GRANT_HOURS = 10
MAX_GRANT_HOURS = 80
FIRST_TIMER_MAX_HOURS = 10


@dataclass(frozen=True)
class GpuSpec:
    """One launch SKU: billing rate plus the bounded resources it runs with."""

    key: str
    modal_gpu: Optional[str]
    vram_gb: int
    cpu_cores: int
    memory_mib: int
    rate_usd_micros_per_sec: int
    rate_usd_per_hour: float
    enabled: bool = True

    @property
    def is_rescue(self) -> bool:
        """True only for the CPU rescue SKU (no GPU attached)."""
        return self.modal_gpu is None

    @property
    def cpu_bounds(self) -> tuple[float, float]:
        """Equal ``(request, limit)`` CPU tuple — Modal bills the limit, so equal is mandatory."""
        return (float(self.cpu_cores), float(self.cpu_cores))

    @property
    def memory_bounds(self) -> tuple[int, int]:
        """Equal ``(request, limit)`` memory tuple, in MiB."""
        return (self.memory_mib, self.memory_mib)


# Launch SKUs. Order is the order artists see in the bot (`list_enabled_gpus`).
GPU_CATALOG: dict[str, GpuSpec] = {
    "L40S": GpuSpec(
        key="L40S",
        modal_gpu="L40S",
        vram_gb=48,
        cpu_cores=8,
        memory_mib=32768,
        rate_usd_micros_per_sec=729,
        rate_usd_per_hour=2.6244,
    ),
    "A100_80GB": GpuSpec(
        key="A100_80GB",
        modal_gpu="A100-80GB",
        vram_gb=80,
        cpu_cores=12,
        memory_mib=65536,
        rate_usd_micros_per_sec=1046,
        rate_usd_per_hour=3.7656,
    ),
    "H100": GpuSpec(
        key="H100",
        modal_gpu="H100",
        vram_gb=80,
        cpu_cores=16,
        memory_mib=98304,
        rate_usd_micros_per_sec=1615,
        rate_usd_per_hour=5.8140,
    ),
    # Rescue-only CPU SKU: the artist is not billed (rate 0); the org still pays
    # Modal's CPU cost (~35 micro-USD/s), which is why rescue time is capped
    # separately via server_config.compute_rescue_max_minutes_per_window.
    "RESCUE_CPU": GpuSpec(
        key="RESCUE_CPU",
        modal_gpu=None,
        vram_gb=0,
        cpu_cores=2,
        memory_mib=4096,
        rate_usd_micros_per_sec=0,
        rate_usd_per_hour=0.0,
    ),
}


def get_gpu_spec(key: str) -> GpuSpec:
    """Return the catalog entry for ``key``.

    Raises:
        KeyError: ``key`` is not a launch SKU.
    """
    try:
        return GPU_CATALOG[key]
    except KeyError:
        known = ", ".join(GPU_CATALOG)
        raise KeyError(f"unknown GPU key {key!r}; known keys: {known}") from None


def list_enabled_gpus() -> list[GpuSpec]:
    """Return the enabled launch SKUs in catalog order."""
    return [spec for spec in GPU_CATALOG.values() if spec.enabled]


def usd_micros_for_hours(gpu_key: str, hours: float) -> int:
    """Cost in micro-USD of ``hours`` on ``gpu_key``."""
    spec = get_gpu_spec(gpu_key)
    if hours < 0:
        raise ValueError(f"hours must be >= 0, got {hours!r}")
    return int(round(spec.rate_usd_micros_per_sec * hours * SECONDS_PER_HOUR))


def hours_for_usd_micros(gpu_key: str, usd_micros: int) -> float:
    """Hours of compute ``usd_micros`` buys on ``gpu_key``.

    Raises:
        ValueError: ``usd_micros`` is negative, or the SKU is not metered
            (a zero-rate rescue SKU has no dollar-to-hours conversion; rescue
            time is bounded by its own window config instead).
    """
    spec = get_gpu_spec(gpu_key)
    if usd_micros < 0:
        raise ValueError(f"usd_micros must be >= 0, got {usd_micros!r}")
    if spec.rate_usd_micros_per_sec <= 0:
        raise ValueError(f"{gpu_key} is not metered (rate 0); hours cannot be derived from a balance")
    return usd_micros / (spec.rate_usd_micros_per_sec * SECONDS_PER_HOUR)


def funded_seconds_for_usd_micros(
    gpu_key: str, usd_micros: int, *, rescue_minutes: int = DEFAULT_RESCUE_MINUTES
) -> int:
    """Seconds of sandbox lifetime a balance funds.

    Mirrors the settlement RPC's
    ``LEAST(86400, floor(reservable_micros / rate))`` so the two layers never
    disagree about how long a balance buys: a paid SKU funds exactly what the
    balance covers, a balance that buys less than ``MIN_FUNDED_SECONDS`` funds
    **nothing** (0s — never a rounded-up minute the artist cannot pay for), and
    nothing ever exceeds ``MAX_FUNDED_SECONDS``.

    A zero-rate SKU (rescue CPU) is unmetered for the artist, so its lifetime
    is the explicit ``rescue_minutes`` window — never a fabricated 24 hours.

    Raises:
        ValueError: ``rescue_minutes`` is negative.
    """
    if rescue_minutes < 0:
        raise ValueError(f"rescue_minutes must be >= 0, got {rescue_minutes!r}")
    spec = get_gpu_spec(gpu_key)
    if spec.rate_usd_micros_per_sec <= 0:
        return int(min(MAX_FUNDED_SECONDS, rescue_minutes * 60))
    if usd_micros <= 0:
        return 0
    metered = usd_micros // spec.rate_usd_micros_per_sec
    if metered < MIN_FUNDED_SECONDS:
        return 0
    return int(min(MAX_FUNDED_SECONDS, metered))


__all__ = [
    "CATALOG_VERSION",
    "DEFAULT_RESCUE_MINUTES",
    "FIRST_TIMER_MAX_HOURS",
    "GPU_CATALOG",
    "GpuSpec",
    "MAX_FUNDED_SECONDS",
    "MAX_GRANT_HOURS",
    "MICROS_PER_USD",
    "MIN_FUNDED_SECONDS",
    "MIN_GRANT_HOURS",
    "SECONDS_PER_HOUR",
    "funded_seconds_for_usd_micros",
    "get_gpu_spec",
    "hours_for_usd_micros",
    "list_enabled_gpus",
    "usd_micros_for_hours",
]
