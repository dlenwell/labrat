# Copyright 2026 LabRat contributors
# SPDX-License-Identifier: Apache-2.0

"""Read drive health from Prometheus ``smartctl_exporter``.

Optional, read-only, and direct, like the node_exporter integration
(``collector/exporter.py``): LabRat requests each exporter's ``/metrics``
itself, with the same limits (a bounded body, no redirects, short
timeouts, a few requests at a time, Basic auth and certificate settings),
and only ever sends ``GET``. A ``smartctl_exporter`` integration lists the
exporter URLs; each target's drives are stored on its ``ExporterTarget``
row and shown on the machine whose node_exporter has the same host
(``labrat/linux_machines.py``).

The metric names are those of smartctl_exporter 0.15 (prometheus-community).
A drive record uses the same keys as the Proxmox integration's disk records
(``collector/proxmox_cluster.py``), so the disk and shelf views draw both::

    {"device", "path", "type" ("nvme", "ssd", "hdd"), "model", "family",
     "firmware", "interface", "protocol", "form_factor", "size", "rpm",
     "link_gbps", "health" ("PASSED", "FAILED", or None), "exit_status",
     "worn_percent", "failing_attributes": [{"name", "prefail"}],
     "smart": {"temperature_c", "power_on_hours", "power_cycles",
               "reallocated_sectors", "pending_sectors",
               "uncorrectable_sectors", "reported_uncorrectable", "crc_errors",
               "wear_leveling", "media_errors", "spare_percent",
               "spare_threshold", "critical_warning", "error_log_entries",
               "written_bytes", "read_bytes", "lbas_written",
               "temperature_warn_c", "temperature_crit_c"}}

Serial numbers are never stored. A target's stored state::

    {"requested_at", "cadence_seconds", "url_host",
     "smart": {"sampled_at", "available", "error", "drives": [...],
               "exporter": {"version", "smartctl"}}}

Used by: collector.nvidia, collector.runner, integrations, linux_machines.
"""

from __future__ import annotations

from datetime import datetime, timezone
import json
import logging
from typing import Any, Callable, Mapping
from urllib.parse import urlsplit

from sqlalchemy import select
from sqlalchemy.orm import sessionmaker

from labrat.coerce import json_object
from labrat.collector import exporter
from labrat.collector.exporter_collection import basic_auth
from labrat.collector.http import tls_verification
from labrat.collector.sources import effective_sources
from labrat.discovery.models import DiscoverySource, ExporterTarget

_LOGGER = logging.getLogger(__name__)

KIND = "smartctl_exporter"
DEFAULT_PORT = 9633
#: Drive health changes slowly, and smartctl_exporter caches its own reads
#: (60 s by default): read every 5 minutes unless told otherwise.
DEFAULT_INTERVAL_SECONDS = 300
MIN_INTERVAL_SECONDS = 60
MAX_INTERVAL_SECONDS = 3600
MAX_TARGETS = 64
MAX_DRIVES = 64
MAX_TEXT = 120
#: smartctl_exporter runs smartctl while it answers when its cache is old,
#: which can take a few seconds per drive: a longer read timeout and batch
#: deadline than node_exporter's (still bounded).
READ_SECONDS = 15.0
DEADLINE_SECONDS = 30.0

FAMILIES = frozenset({
    "smartctl_device", "smartctl_device_capacity_bytes", "smartctl_device_smart_status",
    "smartctl_device_smartctl_exit_status", "smartctl_device_temperature", "smartctl_device_power_on_seconds",
    "smartctl_device_power_cycle_count", "smartctl_device_percentage_used", "smartctl_device_available_spare",
    "smartctl_device_available_spare_threshold", "smartctl_device_critical_warning", "smartctl_device_media_errors",
    "smartctl_device_num_err_log_entries", "smartctl_device_bytes_written", "smartctl_device_bytes_read",
    "smartctl_device_rotation_rate", "smartctl_device_interface_speed", "smartctl_device_attribute",
    "smartctl_device_error_log_count", "smartctl_devices", "smartctl_version", "smartctl_exporter_build_info",
})
#: Any of these marks a page as smartctl_exporter's.
_MARKERS = frozenset({"smartctl_devices", "smartctl_version", "smartctl_exporter_build_info"})

#: ATA counters kept from each attribute's raw value, by attribute name (the
#: ones the Proxmox integration keeps, plus two that point at cabling or
#: unreadable data). Only the low 32 bits count: some drives pack other
#: fields into the upper bytes of a raw value.
ATA_COUNTERS = {
    "Reallocated_Sector_Ct": "reallocated_sectors", "Current_Pending_Sector": "pending_sectors",
    "Offline_Uncorrectable": "uncorrectable_sectors", "Reported_Uncorrect": "reported_uncorrectable",
    "UDMA_CRC_Error_Count": "crc_errors", "Total_LBAs_Written": "lbas_written",
}
#: ATA attributes whose normalized value is the share of rated life left,
#: in the order Proxmox VE tries them (smartmontools' drivedb names).
WEAR_REMAINING = (
    "Media_Wearout_Indicator", "SSD_Life_Left", "Wear_Leveling_Count", "Perc_Write/Erase_Ct_BC",
    "Perc_Rated_Life_Remain", "Remaining_Lifetime_Perc", "Percent_Lifetime_Remain", "Lifetime_Left",
    "PCT_Life_Remaining", "Lifetime_Remaining", "Percent_Life_Remaining",
)
#: ATA attributes that count written data in GiB.
WRITES_GIB = ("Lifetime_Writes_GiB", "Host_Writes_GiB")


def _text(value: Any) -> str | None:
    """Bounded label text, or None when blank or a placeholder.

    Args:
        value: A label value.

    Returns:
        str | None: The trimmed text.
    """
    if not isinstance(value, str) or value.strip().lower() in ("", "unknown"):
        return None
    return value.strip()[:MAX_TEXT]


def _whole(value: float | None) -> int | None:
    """A non-negative whole number.

    Args:
        value: A reading.

    Returns:
        int | None: Rounded, or None when missing or negative.
    """
    return int(round(value)) if value is not None and value >= 0 else None


def _counter(value: float | None) -> int | None:
    """An ATA raw counter, from its low 32 bits.

    Args:
        value: The raw value.

    Returns:
        int | None: The count, or None.
    """
    whole = _whole(value)
    return whole & 0xFFFFFFFF if whole is not None else None


def parse(text: str) -> dict | None:
    """Parse a smartctl_exporter page into drive records.

    Args:
        text: The response body.

    Returns:
        dict | None: ``{"drives": [...], "exporter": {...}}``, or None when
            the page is not smartctl_exporter's (an HTML login page, or
            node_exporter at the wrong port).
    """
    devices: dict[str, dict[str, Any]] = {}
    attributes: dict[str, dict[str, dict[str, Any]]] = {}
    seen = False
    exporter_info: dict[str, str | None] = {"version": None, "smartctl": None}

    def device(labels: dict[str, str]) -> dict[str, Any] | None:
        """The record being built for a sample's device, or None without one."""
        name = _text(labels.get("device"))
        if name is None or (name not in devices and len(devices) >= MAX_DRIVES):
            return None
        return devices.setdefault(name, {"device": name})

    for name, labels, value in exporter.iter_samples(text, FAMILIES):
        if name in _MARKERS:
            seen = True
            if name == "smartctl_version":
                exporter_info["smartctl"] = _text(labels.get("smartctl_version"))
            elif name == "smartctl_exporter_build_info":
                exporter_info["version"] = _text(labels.get("version"))
            continue
        record = device(labels)
        if record is None:
            continue
        if name == "smartctl_device":
            for key, label in (("model", "model_name"), ("family", "model_family"), ("firmware", "firmware_version"),
                               ("interface", "interface"), ("protocol", "protocol"), ("form_factor", "form_factor")):
                record[key] = _text(labels.get(label))
            if record["model"] is None:
                vendor, product = _text(labels.get("scsi_vendor")), _text(labels.get("scsi_product"))
                record["model"] = " ".join(part for part in (vendor, product) if part) or None
        elif name == "smartctl_device_temperature":
            kind = labels.get("temperature_type")
            key = {"current": "temperature", "op_limit_max": "temperature_warn",
                   "critical_limit_max": "temperature_crit"}.get(kind or "")
            if key:
                record[key] = value
        elif name == "smartctl_device_interface_speed":
            if labels.get("speed_type") == "current":
                record["link_bits"] = value
        elif name == "smartctl_device_attribute":
            attribute = _text(labels.get("attribute_name"))
            kind = labels.get("attribute_value_type")
            if attribute and kind in ("raw", "value", "thresh", "worst"):
                entry = attributes.setdefault(record["device"], {}).setdefault(
                    attribute, {"prefail": "P" in (labels.get("attribute_flags_short") or "")})
                entry[kind] = value
        elif name == "smartctl_device_error_log_count":
            if labels.get("error_log_type") == "summary":
                record["error_log"] = value
        else:
            record[name.removeprefix("smartctl_device_")] = value
    if not seen:
        return None
    drives = [_drive(record, attributes.get(name, {})) for name, record in sorted(devices.items())]
    return {"drives": drives, "exporter": exporter_info}


def _drive(record: dict[str, Any], attributes: dict[str, dict[str, Any]]) -> dict:
    """Shape one device's samples into a drive record.

    Args:
        record: The device's samples by short name.
        attributes: Its ATA attributes by name (``raw``, ``value``,
            ``thresh``, ``worst``, ``prefail``).

    Returns:
        dict: The drive record (see the module docstring).
    """
    protocol = (record.get("protocol") or "").lower()
    interface = (record.get("interface") or "").lower()
    rpm = _whole(record.get("rotation_rate")) or None
    nvme = protocol == "nvme" or interface == "nvme"
    if nvme:
        kind: str | None = "nvme"
    elif rpm:
        kind = "hdd"
    elif protocol == "ata":
        kind = "ssd" if _looks_solid(attributes) else "hdd"
    else:
        kind = None
    status = record.get("smart_status")
    smart: dict[str, Any] = {
        "temperature_c": _whole(record.get("temperature")),
        "temperature_warn_c": _whole(record.get("temperature_warn")) or None,
        "temperature_crit_c": _whole(record.get("temperature_crit")) or None,
        "power_on_hours": int(record["power_on_seconds"] // 3600) if record.get("power_on_seconds") is not None
        and record["power_on_seconds"] >= 0 else None,
        "power_cycles": _whole(record.get("power_cycle_count")),
        "error_log_entries": _whole(record.get("num_err_log_entries"))
        if record.get("num_err_log_entries") is not None else _whole(record.get("error_log")),
    }
    worn = None
    if nvme:
        smart.update(
            spare_percent=_whole(record.get("available_spare")),
            spare_threshold=_whole(record.get("available_spare_threshold")),
            critical_warning=_whole(record.get("critical_warning")),
            media_errors=_whole(record.get("media_errors")),
            written_bytes=_whole(record.get("bytes_written")), read_bytes=_whole(record.get("bytes_read")),
        )
        worn = _whole(record.get("percentage_used"))
    for name, key in ATA_COUNTERS.items():
        if name in attributes and attributes[name].get("raw") is not None:
            smart[key] = _counter(attributes[name]["raw"])
    for name in WRITES_GIB:
        raw = (attributes.get(name) or {}).get("raw")
        if raw is not None and raw >= 0 and smart.get("written_bytes") is None:
            smart["written_bytes"] = int(raw) * 1024 ** 3
    if "Wear_Leveling_Count" in attributes and attributes["Wear_Leveling_Count"].get("value") is not None:
        smart["wear_leveling"] = _whole(attributes["Wear_Leveling_Count"]["value"])
    if worn is None:
        for name in WEAR_REMAINING:
            left = (attributes.get(name) or {}).get("value")
            if left is not None and 0 <= left <= 100:
                worn = 100 - int(left)
                break
    failing = [{"name": name, "prefail": bool(entry.get("prefail"))} for name, entry in sorted(attributes.items())
               if entry.get("thresh") and entry.get("value") is not None and entry["value"] <= entry["thresh"]]
    link = record.get("link_bits")
    exit_status = _whole(record.get("smartctl_exit_status"))
    return {
        "device": record["device"], "path": f"/dev/{record['device']}", "type": kind,
        **{key: record.get(key) for key in ("model", "family", "firmware", "interface", "protocol", "form_factor")},
        "size": _whole(record.get("capacity_bytes")), "rpm": rpm,
        "link_gbps": round(link / 1e9, 1) if link else None,
        "health": "PASSED" if status == 1 else "FAILED" if status == 0 else None,
        "exit_status": exit_status, "worn_percent": worn if worn is None or 0 <= worn <= 255 else None,
        "failing_attributes": failing,
        "smart": {key: value for key, value in smart.items() if value is not None},
    }


def _looks_solid(attributes: dict[str, dict[str, Any]]) -> bool:
    """Whether an ATA drive without a rotation rate is solid state.

    smartctl_exporter leaves the rotation rate out for SSDs; a spinning
    drive reports spin-up, seek, or head attributes.

    Args:
        attributes: Its ATA attributes.

    Returns:
        bool: True unless it reports spinning-drive attributes.
    """
    spinning = {"Spin_Up_Time", "Spin_Retry_Count", "Seek_Error_Rate", "Load_Cycle_Count", "Head_Flying_Hours"}
    return not spinning & set(attributes)


def options(settings: Mapping[str, Any]) -> dict:
    """Read a ``smartctl_exporter`` integration's settings.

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
        raise ValueError("too many smartctl_exporter targets")
    interval = settings.get("interval_seconds")
    interval = DEFAULT_INTERVAL_SECONDS if interval is None else interval
    if type(interval) is not int or not (MIN_INTERVAL_SECONDS <= interval <= MAX_INTERVAL_SECONDS or interval == 0):
        raise ValueError("smartctl_exporter interval out of range")
    return {"targets": keys, "auth": basic_auth(settings, "username", "password"),
            "verify": tls_verification(settings), "interval": interval}


def _iso(now: datetime) -> str:
    """Format a time for storage.

    Args:
        now: An aware time.

    Returns:
        str: ISO 8601 in UTC.
    """
    return now.astimezone(timezone.utc).isoformat()


def settle(state: dict | None, outcome: exporter.Outcome, cadence_seconds: int) -> dict | None:
    """Apply a batch outcome to a target's stored state.

    A good page replaces the drives. A failed read keeps the last drives,
    marked unavailable with the failure kind, so pages show them as last
    known.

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
    previous = new.get("smart") if isinstance(new.get("smart"), dict) else {"sampled_at": None, "drives": []}
    if outcome.status == "read" and isinstance(outcome.snapshot, dict):
        new["smart"] = {"sampled_at": _iso(when), "available": True, "error": None,
                        "drives": outcome.snapshot["drives"], "exporter": outcome.snapshot["exporter"]}
    else:
        new["smart"] = {**previous, "available": False, "error": outcome.error or "error"}
    new["requested_at"] = _iso(when)
    new["cadence_seconds"] = cadence_seconds
    new["url_host"] = urlsplit(outcome.target.key).hostname
    return new


def _due(requested_at: Any, interval: int, now: datetime) -> bool:
    """Whether a target's interval has come round (0: every scan).

    Args:
        requested_at: Its last request time, or None.
        interval: Its interval in seconds.
        now: Current time.

    Returns:
        bool: True when never requested, or the interval has passed.
    """
    if not interval or not isinstance(requested_at, str):
        return True
    try:
        return (now - datetime.fromisoformat(requested_at)).total_seconds() >= interval - 1
    except ValueError:
        return True


def _plan(db: Any, config: Mapping[str, Any], scan_interval: int, now: datetime, kind: str = KIND,
          read_options: Callable[[Mapping[str, Any]], dict] | None = None) -> list[exporter.Target]:
    """List the targets of one exporter kind due in this scan.

    Args:
        db: Open session.
        config: Parsed local configuration.
        scan_interval: The collector's full-scan interval.
        now: Current time.
        kind: The integration kind (``collector/nvidia.py`` reuses this).
        read_options: Its settings reader (default: :func:`options`).

    Returns:
        list[exporter.Target]: Targets, each with ``ref`` = ``(source_id,
            target key, cadence)``.
    """
    sources_config = effective_sources(config)
    targets = []
    for source in db.scalars(select(DiscoverySource).where(DiscoverySource.enabled.is_(True),
                                                           DiscoverySource.kind == kind)):
        settings = sources_config.get(kind, {}).get(source.config_name)
        if not isinstance(settings, dict):
            continue
        try:
            found = (read_options or options)(settings)
        except ValueError:
            _LOGGER.warning("Invalid %s settings for %s; its exporters are skipped", kind, source.name)
            continue
        cadence = found["interval"] or scan_interval
        rows = {row.target_key: json_object(row.state_json) for row in db.scalars(
            select(ExporterTarget).where(ExporterTarget.source_id == source.id))}
        for key in found["targets"]:
            requested = (rows.get(key) or {}).get("requested_at")
            if _due(requested, found["interval"], now):
                targets.append(exporter.Target(key, found["auth"], found["verify"],
                                               requested if isinstance(requested, str) else None,
                                               (source.id, key, cadence)))
    return targets


def _housekeep(db: Any, config: Mapping[str, Any], kind: str = KIND,
               read_options: Callable[[Mapping[str, Any]], dict] | None = None) -> None:
    """Drop stored targets that are no longer configured.

    Args:
        db: Open transaction session.
        config: Parsed local configuration.
        kind: The integration kind.
        read_options: Its settings reader (default: :func:`options`).
    """
    sources_config = effective_sources(config)
    for source in db.scalars(select(DiscoverySource).where(DiscoverySource.kind == kind)):
        settings = sources_config.get(kind, {}).get(source.config_name)
        if not isinstance(settings, dict):
            continue  # Removing an integration deletes its source and, by cascade, its rows.
        try:
            keep = set((read_options or options)(settings)["targets"])
        except ValueError:
            continue  # Keep last known until the settings are fixed.
        for row in db.scalars(select(ExporterTarget).where(ExporterTarget.source_id == source.id)):
            if row.target_key not in keep:
                db.delete(row)


def collect(sessions: sessionmaker, config: Mapping[str, Any], scan_interval: int, *, kind: str = KIND,
            read_options: Callable[[Mapping[str, Any]], dict] | None = None,
            parser: Callable[[str], Any] | None = None,
            settle_state: Callable[[dict | None, exporter.Outcome, int], dict | None] | None = None,
            deadline_seconds: float = DEADLINE_SECONDS, read_seconds: float = READ_SECONDS) -> int:
    """Read every due target of one exporter kind in one bounded batch.

    Runs once per full scan, after the node_exporter batch. The defaults
    read smartctl_exporter; ``collector/nvidia.py`` passes its own kind,
    settings reader, parser, and state update.

    Args:
        sessions: Factory for short-lived database transactions.
        config: Parsed local configuration (never log it).
        scan_interval: The collector's full-scan interval in seconds.
        kind: The integration kind.
        read_options: Its settings reader (default: :func:`options`).
        parser: Its page parser (default: :func:`parse`).
        settle_state: Its state update (default: :func:`settle`).
        deadline_seconds: The batch deadline.
        read_seconds: The read timeout per request.

    Returns:
        int: Targets read successfully.
    """
    now = datetime.now(timezone.utc)
    with sessions.begin() as db:
        _housekeep(db, config, kind, read_options)
        targets = _plan(db, config, scan_interval, now, kind, read_options)
    if not targets:
        return 0
    outcomes = exporter.run_batch(targets, deadline_seconds, parser=parser or parse, read_seconds=read_seconds)
    read = 0
    tally: dict[int, list[int]] = {}
    cadences: dict[int, int] = {}
    with sessions.begin() as db:
        for outcome in outcomes:
            source_id, key, cadence = outcome.target.ref
            if outcome.status == "deferred":
                continue
            cadences[source_id] = cadence
            counts = tally.setdefault(source_id, [0, 0])
            counts[0] += 1
            # A page that says its own reading failed (nvidia-smi) is not a good read.
            if outcome.status == "read" and not (isinstance(outcome.snapshot, dict) and outcome.snapshot.get("error")):
                read += 1
                counts[1] += 1
            source = db.get(DiscoverySource, source_id)
            if source is None or not source.enabled:
                continue
            row = db.scalar(select(ExporterTarget).where(ExporterTarget.source_id == source_id,
                                                         ExporterTarget.target_key == key))
            previous = json_object(row.state_json) if row is not None else None
            state = (settle_state or settle)(previous, outcome, cadence)
            if state is None:
                continue
            if previous and str(previous.get("requested_at") or "") > state["requested_at"]:
                continue  # Never let an older request replace a newer one.
            if row is None:
                row = ExporterTarget(source_id=source_id, target_key=key)
                db.add(row)
            row.state_json = json.dumps(state, sort_keys=True, separators=(",", ":"))
            row.updated_at = now
        for source_id, (attempted, succeeded) in tally.items():
            source = db.get(DiscoverySource, source_id)
            if source is None:
                continue
            source.last_attempt_at = now
            # Settings judges "overdue" by this: drives are read less often than scans.
            source.poll_interval_seconds = cadences[source_id]
            if succeeded:
                source.last_success_at = now
            source.last_error = None if succeeded == attempted else \
                f"{attempted - succeeded} of {attempted} exporter(s) could not be read"
    return read
