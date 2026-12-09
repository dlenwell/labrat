# Copyright 2026 LabRat contributors
# SPDX-License-Identifier: Apache-2.0

"""Read NVIDIA graphics cards from Prometheus ``nvidia_gpu_exporter``.

NVIDIA's driver reports nothing through hwmon, so node_exporter cannot see
these cards (``collector/exporter.py`` labels AMD cards' hwmon readings).
utkuozdemir/nvidia_gpu_exporter runs ``nvidia-smi`` and serves its answers
as ``nvidia_smi_*`` metrics. Optional, read-only, and direct, like the
smartctl_exporter integration (``collector/smartctl.py``), whose batch,
settings, and storage this reuses: the same limits (a bounded body, no
redirects, short timeouts, Basic auth and certificate settings), only
ever ``GET``, read during full scans. A target's cards show on the machine
whose node_exporter has the same host (``labrat/linux_machines.py``).

The metric names are those of nvidia_gpu_exporter 1.19 (its default
query fields). The exporter labels every sample with the card's UUID;
LabRat joins on it but never stores it, nor the serial number. A card
record::

    {"index", "name", "driver", "cuda", "vbios", "temperature_c",
     "memory_temperature_c", "fan_percent", "power_w", "power_limit_w",
     "power_max_w", "utilization", "memory_utilization", "memory_used",
     "memory_total", "clock_graphics_mhz", "clock_graphics_max_mhz",
     "clock_memory_mhz", "pstate", "pcie_gen", "pcie_width",
     "thermal_slowdown" ("hardware", "software", or None),
     "power_brake" (bool or None)}

nvidia_gpu_exporter 1.19 does not report the cards' slowdown or shutdown
temperatures, so ``machine_health.py`` uses a fixed limit and the
thermal-slowdown flags instead. A target's stored state::

    {"requested_at", "cadence_seconds", "url_host",
     "gpus": {"sampled_at", "available", "error", "cards": [...],
              "exporter": {"version"}}}

Used by: collector.runner, integrations, linux_machines.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Mapping
from urllib.parse import urlsplit

from sqlalchemy.orm import sessionmaker

from labrat.collector import exporter, smartctl
from labrat.collector.exporter_collection import basic_auth
from labrat.collector.http import tls_verification

KIND = "nvidia_gpu_exporter"
DEFAULT_PORT = 9835
#: Temperatures change by the second, but cards are read with full scans:
#: every one by default (60 s).
DEFAULT_INTERVAL_SECONDS = 60
MIN_INTERVAL_SECONDS = 30
MAX_INTERVAL_SECONDS = 3600
MAX_TARGETS = 64
MAX_CARDS = 16
MAX_TEXT = 120
#: nvidia-smi answers in well under a second; the exporter runs it per request.
READ_SECONDS = 10.0
DEADLINE_SECONDS = 20.0

#: Plain values kept per card, by metric name.
_VALUES = {
    "nvidia_smi_temperature_gpu": "temperature", "nvidia_smi_temperature_memory": "memory_temperature",
    "nvidia_smi_fan_speed_ratio": "fan", "nvidia_smi_power_draw_watts": "power",
    "nvidia_smi_power_draw_instant_watts": "power_instant", "nvidia_smi_enforced_power_limit_watts": "enforced_limit",
    "nvidia_smi_power_limit_watts": "power_limit", "nvidia_smi_power_max_limit_watts": "power_max",
    "nvidia_smi_utilization_gpu_ratio": "utilization", "nvidia_smi_utilization_memory_ratio": "memory_utilization",
    "nvidia_smi_memory_used_bytes": "memory_used", "nvidia_smi_memory_total_bytes": "memory_total",
    "nvidia_smi_clocks_current_graphics_clock_hz": "clock_graphics",
    "nvidia_smi_clocks_max_graphics_clock_hz": "clock_graphics_max",
    "nvidia_smi_clocks_current_memory_clock_hz": "clock_memory", "nvidia_smi_pstate": "pstate",
    "nvidia_smi_pcie_link_gen_current": "pcie_gen", "nvidia_smi_pcie_link_width_current": "pcie_width",
    "nvidia_smi_clocks_event_reasons_hw_thermal_slowdown": "hw_thermal",
    "nvidia_smi_clocks_event_reasons_sw_thermal_slowdown": "sw_thermal",
    "nvidia_smi_clocks_event_reasons_hw_power_brake_slowdown": "power_brake",
}
FAMILIES = frozenset({*_VALUES, "nvidia_smi_gpu_info", "nvidia_gpu_exporter_build_info",
                      "nvidia_smi_command_exit_code", "nvidia_smi_last_collect_success"})


def _text(value: Any) -> str | None:
    """Bounded label text, or None when blank or ``[N/A]``.

    Args:
        value: A label value.

    Returns:
        str | None: The trimmed text.
    """
    if not isinstance(value, str) or value.strip().lower() in ("", "[n/a]", "n/a", "unknown"):
        return None
    return value.strip()[:MAX_TEXT]


def _whole(value: float | None) -> int | None:
    """A non-negative whole number, or None.

    Args:
        value: A reading.

    Returns:
        int | None: Rounded.
    """
    return int(round(value)) if value is not None and value >= 0 else None


def _ratio_percent(value: float | None) -> int | None:
    """A 0..1 ratio as a whole percentage.

    Args:
        value: The ratio.

    Returns:
        int | None: 0..100, or None when missing or out of range.
    """
    return int(round(value * 100)) if value is not None and 0 <= value <= 1 else None


def _watts(value: float | None) -> float | None:
    """A power reading, rounded.

    Args:
        value: Watts.

    Returns:
        float | None: One decimal, or None when missing or not positive.
    """
    return round(value, 1) if value is not None and 0 <= value < 10000 else None


def _mhz(value: float | None) -> int | None:
    """A clock in MHz.

    Args:
        value: Hertz.

    Returns:
        int | None: Whole MHz, or None.
    """
    return int(round(value / 1e6)) if value is not None and value > 0 else None


def parse(text: str) -> dict | None:
    """Parse an nvidia_gpu_exporter page into card records.

    A page whose ``nvidia-smi`` run failed (``nvidia_smi_command_exit_code``
    not 0, or ``nvidia_smi_last_collect_success`` 0) has no current cards
    and counts as a failed read.

    Args:
        text: The response body.

    Returns:
        dict | None: ``{"cards": [...], "exporter": {...}, "error"}``
            (``error`` is ``nvidia-smi failed`` or None), or None when the
            page is not nvidia_gpu_exporter's.
    """
    cards: dict[str, dict[str, Any]] = {}
    seen = False
    failed = False
    info: dict[str, str | None] = {"version": None}
    for name, labels, value in exporter.iter_samples(text, FAMILIES):
        if name == "nvidia_gpu_exporter_build_info":
            seen = True
            info["version"] = _text(labels.get("version"))
            continue
        if name in ("nvidia_smi_command_exit_code", "nvidia_smi_last_collect_success"):
            seen = True
            failed = failed or value is None or (value != 0 if name == "nvidia_smi_command_exit_code" else value == 0)
            continue
        uuid = labels.get("uuid")
        if not uuid or (uuid not in cards and len(cards) >= MAX_CARDS):
            continue
        record = cards.setdefault(uuid, {})
        if name == "nvidia_smi_gpu_info":
            seen = True
            for key, label in (("name", "name"), ("driver", "driver_version"), ("cuda", "cuda_version"),
                               ("vbios", "vbios_version"), ("index_text", "index")):
                record[key] = _text(labels.get(label))
        else:
            record[_VALUES[name]] = value
    if not seen:
        return None
    found = [_card(record) for record in cards.values() if record.get("name") or record.get("temperature") is not None]
    found.sort(key=lambda card: (card["index"] is None, card["index"] or 0, card["name"] or ""))
    return {"cards": [] if failed else found, "exporter": info, "error": "nvidia-smi failed" if failed else None}


def _card(record: dict[str, Any]) -> dict:
    """Shape one card's samples into a card record.

    Args:
        record: Its samples by short name, and its ``gpu_info`` labels.

    Returns:
        dict: The card record (see the module docstring).
    """
    index_text = record.get("index_text")
    temperature = record.get("temperature")
    memory_temperature = record.get("memory_temperature")
    power = record.get("power") if record.get("power") is not None else record.get("power_instant")
    limit = record.get("enforced_limit") if record.get("enforced_limit") is not None else record.get("power_limit")
    used, total = _whole(record.get("memory_used")), _whole(record.get("memory_total"))
    thermal = "hardware" if record.get("hw_thermal") == 1 else "software" if record.get("sw_thermal") == 1 else None
    brake = record.get("power_brake")
    return {
        "index": int(index_text) if index_text and index_text.isdigit() else None,
        "name": record.get("name"), "driver": record.get("driver"), "cuda": record.get("cuda"),
        "vbios": record.get("vbios"),
        "temperature_c": round(temperature, 1) if temperature is not None and -40 <= temperature <= 150 else None,
        "memory_temperature_c": round(memory_temperature, 1)
        if memory_temperature is not None and 0 < memory_temperature <= 150 else None,
        "fan_percent": _ratio_percent(record.get("fan")),
        "power_w": _watts(power), "power_limit_w": _watts(limit), "power_max_w": _watts(record.get("power_max")),
        "utilization": _ratio_percent(record.get("utilization")),
        "memory_utilization": _ratio_percent(record.get("memory_utilization")),
        "memory_used": used, "memory_total": total or None,
        "clock_graphics_mhz": _mhz(record.get("clock_graphics")),
        "clock_graphics_max_mhz": _mhz(record.get("clock_graphics_max")),
        "clock_memory_mhz": _mhz(record.get("clock_memory")),
        "pstate": _whole(record.get("pstate")),
        "pcie_gen": _whole(record.get("pcie_gen")) or None, "pcie_width": _whole(record.get("pcie_width")) or None,
        "thermal_slowdown": thermal, "power_brake": None if brake is None else brake == 1,
    }


def options(settings: Mapping[str, Any]) -> dict:
    """Read an ``nvidia_gpu_exporter`` integration's settings.

    Args:
        settings: The source's private settings.

    Returns:
        dict: ``targets`` (keys), ``auth``, ``verify``, and ``interval``
            (0: every full scan).

    Raises:
        ValueError: A target or setting is invalid.
    """
    raw = settings.get("targets") or []
    lines = raw.splitlines() if isinstance(raw, str) else raw
    if not isinstance(lines, list):
        raise ValueError("targets must be a list of URLs")
    keys = []
    for line in lines:
        if isinstance(line, str) and line.strip():
            key = exporter.target_key(line)
            if key not in keys:
                keys.append(key)
    if len(keys) > MAX_TARGETS:
        raise ValueError("too many nvidia_gpu_exporter targets")
    interval = settings.get("interval_seconds")
    interval = DEFAULT_INTERVAL_SECONDS if interval is None else interval
    if type(interval) is not int or not (MIN_INTERVAL_SECONDS <= interval <= MAX_INTERVAL_SECONDS or interval == 0):
        raise ValueError("nvidia_gpu_exporter interval out of range")
    return {"targets": keys, "auth": basic_auth(settings, "username", "password"),
            "verify": tls_verification(settings), "interval": interval}


def settle(state: dict | None, outcome: exporter.Outcome, cadence_seconds: int) -> dict | None:
    """Apply a batch outcome to a target's stored state.

    A good page replaces the cards. A failed read, or a page whose
    ``nvidia-smi`` run failed, keeps the last cards, marked unavailable
    with the failure kind, so pages show them as last known.

    Args:
        state: The stored state, or None.
        outcome: The target's outcome.
        cadence_seconds: Its effective cadence, stored for freshness.

    Returns:
        dict | None: The new state, or None for a deferred target.
    """
    if outcome.status == "deferred":
        return None
    new = dict(state or {})
    when = outcome.requested_at or datetime.now(timezone.utc)
    previous = new.get("gpus") if isinstance(new.get("gpus"), dict) else {"sampled_at": None, "cards": []}
    page = outcome.snapshot if outcome.status == "read" and isinstance(outcome.snapshot, dict) else None
    if page is not None and not page.get("error"):
        new["gpus"] = {"sampled_at": when.astimezone(timezone.utc).isoformat(), "available": True, "error": None,
                       "cards": page["cards"], "exporter": page["exporter"]}
    else:
        error = (page or {}).get("error") or outcome.error or "error"
        new["gpus"] = {**previous, "available": False, "error": error}
    new["requested_at"] = when.astimezone(timezone.utc).isoformat()
    new["cadence_seconds"] = cadence_seconds
    new["url_host"] = urlsplit(outcome.target.key).hostname
    return new


def collect(sessions: sessionmaker, config: Mapping[str, Any], scan_interval: int) -> int:
    """Read every due nvidia_gpu_exporter target in one bounded batch.

    Runs once per full scan, after the smartctl_exporter batch.

    Args:
        sessions: Factory for short-lived database transactions.
        config: Parsed local configuration (never log it).
        scan_interval: The collector's full-scan interval in seconds.

    Returns:
        int: Targets read successfully.
    """
    return smartctl.collect(sessions, config, scan_interval, kind=KIND, read_options=options, parser=parse,
                            settle_state=settle, deadline_seconds=DEADLINE_SECONDS, read_seconds=READ_SECONDS)
