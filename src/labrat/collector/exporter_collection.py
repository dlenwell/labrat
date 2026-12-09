# Copyright 2026 LabRat contributors
# SPDX-License-Identifier: Apache-2.0

"""Collect node_exporter readings for both ways in, in one fair batch per poll.

- *Proxmox mode*: a Proxmox integration with ``exporter_enabled`` reads each
  online node at the address ``/cluster/status`` reported (stored as
  ``proxmox_node.ip`` by the cluster refresh). Readings are the
  ``node_sensors`` telemetry on the node's observation.
- *Standalone mode*: a ``node_exporter`` integration reads its ``targets``.
  Readings and identity evidence go to ``ExporterTarget`` rows, never to an
  observation; the API attaches them to a machine (``labrat/exporter_targets.py``).

Every target due in a poll goes into one batch with one deadline
(``collector/exporter.py``). Full scans read every target; fast polls read
those whose own cadence has come round. See ``planning/specs/node-exporter.md``.

Used by: collector.__main__, collector.nvidia, collector.runner,
collector.smartctl, integrations.
"""

from __future__ import annotations

from datetime import datetime, timezone
import json
import logging
from typing import Any, Mapping

from sqlalchemy import select
from sqlalchemy.orm import sessionmaker

from labrat.coerce import json_object
from labrat.collector import exporter
from labrat.collector.http import tls_verification
from labrat.collector.proxmox_live import live_interval
from labrat.collector.sources import effective_sources
from labrat.collector.store import record_telemetry
from labrat.discovery.models import DiscoveredDevice, DiscoverySource, ExporterTarget

_LOGGER = logging.getLogger(__name__)

DEFAULT_PORT = 9100
DEFAULT_INTERVAL_SECONDS = 20
MIN_INTERVAL_SECONDS = 10
MAX_INTERVAL_SECONDS = 300
MAX_TARGETS = 64
#: The fast-poll loop never wakes the exporter batch sooner than this.
MIN_DELAY_SECONDS = 1.0


def _number(value: Any, default: int, low: int, high: int, *, zero: bool = False) -> int:
    """Read a whole-number setting within bounds.

    Args:
        value: The configured value, or None.
        default: Used when it is missing.
        low: Lowest allowed value.
        high: Highest allowed value.
        zero: Whether 0 is also allowed.

    Returns:
        int: The value.

    Raises:
        ValueError: Out of bounds or not a whole number.
    """
    value = default if value is None else value
    if type(value) is not int or not (low <= value <= high or (zero and value == 0)):
        raise ValueError("node_exporter setting out of range")
    return value


def proxmox_exporter(settings: Mapping[str, Any]) -> dict | None:
    """Read a Proxmox integration's exporter settings.

    Args:
        settings: The Proxmox source's private settings.

    Returns:
        dict | None: ``scheme``, ``port``, ``auth``, and ``verify``, or None
            when the exporter is off.

    Raises:
        ValueError: An exporter setting is invalid.
    """
    if settings.get("exporter_enabled") is not True:
        return None
    scheme = settings.get("exporter_scheme", "http")
    if scheme not in ("http", "https"):
        raise ValueError("exporter_scheme must be http or https")
    tls = {"verify_tls": settings.get("exporter_tls", "verify") != "accept_self_signed"}
    if settings.get("exporter_ca_bundle") and tls["verify_tls"]:
        tls["ca_bundle"] = settings["exporter_ca_bundle"]
    return {"scheme": scheme, "port": _number(settings.get("exporter_port"), DEFAULT_PORT, 1, 65535),
            "auth": basic_auth(settings, "exporter_username", "exporter_password"), "verify": tls_verification(tls)}


def standalone_exporter(settings: Mapping[str, Any]) -> dict:
    """Read a standalone ``node_exporter`` integration's settings.

    Args:
        settings: The source's private settings.

    Returns:
        dict: ``targets`` (keys), ``auth``, ``verify``, and ``interval``.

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
        raise ValueError("too many node_exporter targets")
    return {"targets": keys, "auth": basic_auth(settings, "username", "password"), "verify": tls_verification(settings),
            "interval": _number(settings.get("interval_seconds"), DEFAULT_INTERVAL_SECONDS,
                                MIN_INTERVAL_SECONDS, MAX_INTERVAL_SECONDS, zero=True)}


def basic_auth(settings: Mapping[str, Any], user_key: str, password_key: str) -> tuple[str, str] | None:
    """Return a Basic auth pair when a username is set.

    Args:
        settings: Private settings.
        user_key: The username setting.
        password_key: The password setting.

    Returns:
        tuple[str, str] | None: ``(username, password)``, or None.
    """
    user = settings.get(user_key)
    if not isinstance(user, str) or not user.strip():
        return None
    password = settings.get(password_key)
    return user.strip(), password if isinstance(password, str) else ""


def _due(requested_at: str | None, cadence: int, now: datetime) -> bool:
    """Whether a target's own cadence has come round.

    Args:
        requested_at: Its last request time, or None.
        cadence: Its cadence in seconds.
        now: Current time.

    Returns:
        bool: True when it has never been requested or a cadence has passed.
    """
    if not requested_at:
        return True
    try:
        return (now - datetime.fromisoformat(requested_at)).total_seconds() >= cadence - 1
    except (TypeError, ValueError):
        return True


def _plan(db, config: Mapping[str, Any], scan_interval: int, fast: bool, now: datetime, *,
          due_only: bool = True) -> list[exporter.Target]:
    """List the targets to read in this poll.

    Args:
        db: Open session.
        config: Parsed local configuration.
        scan_interval: The collector's full-scan interval in seconds.
        fast: True for a poll between scans (only targets read between scans).
        now: Current time.
        due_only: Between scans, list only targets whose cadence came round;
            False lists every target read between scans (for scheduling).

    Returns:
        list[exporter.Target]: Targets, each with ``ref`` = ``(mode, source_id,
            remote id or target key, cadence)``.
    """
    sources_config = effective_sources(config)
    targets = []
    for source in db.scalars(select(DiscoverySource).where(DiscoverySource.enabled.is_(True),
                                                           DiscoverySource.kind.in_(("proxmox", "node_exporter")))):
        settings = sources_config.get(source.kind, {}).get(source.config_name)
        if not isinstance(settings, dict):
            continue
        try:
            if source.kind == "proxmox":
                options = proxmox_exporter(settings)
                if options is None:
                    continue
                try:
                    cadence = live_interval(settings) or scan_interval
                except ValueError:
                    cadence = scan_interval
                if fast and cadence == scan_interval:
                    continue
                for node in db.scalars(select(DiscoveredDevice).where(DiscoveredDevice.source_id == source.id,
                                                                      DiscoveredDevice.category == "server")):
                    details = json_object(node.details_json)
                    telemetry = details.get("proxmox_node") if isinstance(details.get("proxmox_node"), dict) else {}
                    address = telemetry.get("ip")
                    if (telemetry.get("status") or details.get("status")) != "online" or not isinstance(address, str):
                        continue
                    host = f"[{address}]" if ":" in address else address
                    state = details.get("node_sensors") if isinstance(details.get("node_sensors"), dict) else {}
                    if fast and due_only and not _due(state.get("requested_at"), cadence, now):
                        continue
                    targets.append(exporter.Target(
                        exporter.target_key(f"{options['scheme']}://{host}:{options['port']}/metrics"),
                        options["auth"], options["verify"], state.get("requested_at"),
                        ("proxmox", source.id, node.remote_id, cadence)))
            else:
                options = standalone_exporter(settings)
                cadence = options["interval"] or scan_interval
                if fast and not options["interval"]:
                    continue
                rows = {row.target_key: json_object(row.state_json) for row in db.scalars(
                    select(ExporterTarget).where(ExporterTarget.source_id == source.id))}
                for key in options["targets"]:
                    requested = (rows.get(key) or {}).get("requested_at")
                    if fast and due_only and not _due(requested, cadence, now):
                        continue
                    targets.append(exporter.Target(key, options["auth"], options["verify"], requested,
                                                   ("standalone", source.id, key, cadence)))
        except ValueError:
            _LOGGER.warning("Invalid node_exporter settings for %s; its exporters are skipped", source.name)
    return targets


def _housekeep(db, config: Mapping[str, Any]) -> None:
    """Drop readings whose way in was turned off or removed (full scans only).

    Proxmox nodes lose ``node_sensors`` when their source's exporter is off;
    standalone rows go when their target or source is no longer configured.
    A disabled standalone source keeps its rows (shown stale).

    Args:
        db: Open transaction session.
        config: Parsed local configuration.
    """
    sources_config = effective_sources(config)
    for source in db.scalars(select(DiscoverySource).where(DiscoverySource.kind.in_(("proxmox", "node_exporter")))):
        settings = sources_config.get(source.kind, {}).get(source.config_name)
        if source.kind == "proxmox":
            try:
                enabled = isinstance(settings, dict) and proxmox_exporter(settings) is not None
            except ValueError:
                enabled = True  # Keep last known until the settings are fixed.
            if enabled:
                continue
            for node in db.scalars(select(DiscoveredDevice).where(DiscoveredDevice.source_id == source.id)):
                details = json_object(node.details_json)
                if "node_sensors" in details:
                    details.pop("node_sensors")
                    node.details_json = json.dumps(details, sort_keys=True, separators=(",", ":"))
        else:
            if not isinstance(settings, dict):
                continue  # Removing an integration deletes its source and, by cascade, its rows.
            try:
                keep = set(standalone_exporter(settings)["targets"])
            except ValueError:
                continue
            for row in db.scalars(select(ExporterTarget).where(ExporterTarget.source_id == source.id)):
                if row.target_key not in keep:
                    db.delete(row)


def collect_exporters(sessions: sessionmaker, config: Mapping[str, Any], scan_interval: int, *,
                      fast: bool = False) -> int:
    """Read every due node_exporter target in one bounded, fair batch.

    Args:
        sessions: Factory for short-lived database transactions.
        config: Parsed local configuration (never log it).
        scan_interval: The collector's full-scan interval in seconds.
        fast: True between scans: a shorter deadline, and only targets whose
            cadence has come round.

    Returns:
        int: Targets read successfully.
    """
    now = datetime.now(timezone.utc)
    with sessions.begin() as db:
        if not fast:
            _housekeep(db, config)
        targets = _plan(db, config, scan_interval, fast, now)
    if not targets:
        return 0
    outcomes = exporter.run_batch(targets, exporter.FAST_DEADLINE_SECONDS if fast else exporter.SCAN_DEADLINE_SECONDS)
    read = 0
    tally: dict[int, list[int]] = {}
    with sessions.begin() as db:
        for outcome in outcomes:
            mode, source_id, ident, cadence = outcome.target.ref
            if outcome.status == "deferred":
                continue
            counts = tally.setdefault(source_id, [0, 0])
            counts[0] += 1
            if outcome.status == "read":
                read += 1
                counts[1] += 1
            source = db.get(DiscoverySource, source_id)
            if source is None or not source.enabled:
                continue
            if mode == "proxmox":
                node = db.scalar(select(DiscoveredDevice).where(DiscoveredDevice.source_id == source_id,
                                                                DiscoveredDevice.remote_id == ident))
                previous = json_object(node.details_json).get("node_sensors") if node is not None else None
                state = exporter.settle(previous if isinstance(previous, dict) else None, outcome, cadence)
                if state is not None and _newer(state, previous):
                    record_telemetry(db, source, ident, "node_sensors", state)
            else:
                row = db.scalar(select(ExporterTarget).where(ExporterTarget.source_id == source_id,
                                                             ExporterTarget.target_key == ident))
                previous = json_object(row.state_json) if row is not None else None
                state = exporter.settle(previous, outcome, cadence)
                if state is None or not _newer(state, previous):
                    continue
                if row is None:
                    row = ExporterTarget(source_id=source_id, target_key=ident)
                    db.add(row)
                row.state_json = json.dumps(state, sort_keys=True, separators=(",", ":"))
                row.updated_at = now
        for source_id, (attempted, succeeded) in tally.items():
            source = db.get(DiscoverySource, source_id)
            if source is None or source.kind != "node_exporter":
                continue
            source.last_attempt_at = now
            if succeeded:
                source.last_success_at = now
            source.last_error = None if succeeded == attempted else \
                f"{attempted - succeeded} of {attempted} exporter(s) could not be read"
    return read


def _newer(state: dict, previous: Any) -> bool:
    """Never let an older request replace a newer one.

    Args:
        state: The state about to be written.
        previous: The stored state, if any.

    Returns:
        bool: True when ``state`` is not older than what is stored.
    """
    if not isinstance(previous, dict) or not previous.get("requested_at"):
        return True
    return str(state.get("requested_at") or "") >= str(previous["requested_at"])


def fast_interval(sessions: sessionmaker, config: Mapping[str, Any], scan_interval: int) -> int | None:
    """The fast-poll loop's period for exporters: the shortest cadence in use.

    Args:
        sessions: Factory for short-lived database transactions.
        config: Parsed local configuration.
        scan_interval: The collector's full-scan interval.

    Returns:
        int | None: Seconds, or None when no exporter reads between scans.
    """
    sources_config = effective_sources(config)
    found = []
    with sessions() as db:
        sources = list(db.scalars(select(DiscoverySource).where(
            DiscoverySource.enabled.is_(True), DiscoverySource.kind.in_(("proxmox", "node_exporter")))))
    for source in sources:
        settings = sources_config.get(source.kind, {}).get(source.config_name)
        if not isinstance(settings, dict):
            continue
        try:
            if source.kind == "proxmox":
                if proxmox_exporter(settings) is not None and (cadence := live_interval(settings)):
                    found.append(cadence)
            elif (cadence := standalone_exporter(settings)["interval"]):
                found.append(cadence)
        except ValueError:
            continue
    return min(found) if found and min(found) < scan_interval else None


def next_delay(sessions: sessionmaker, config: Mapping[str, Any], scan_interval: int,
               now: datetime | None = None) -> float:
    """Seconds until the next target read between scans falls due.

    The fast-poll loop sleeps this long, so each target is read on its own
    cadence (a 30 s target beside a 20 s one is read at 30 s, not 40 s). A
    target the last batch deferred is due at once and is retried at the next
    tick, at least ``MIN_DELAY_SECONDS`` later.

    Args:
        sessions: Factory for short-lived database transactions.
        config: Parsed local configuration.
        scan_interval: The collector's full-scan interval.
        now: Current time (tests).

    Returns:
        float: Seconds, at least ``MIN_DELAY_SECONDS``; the scan interval
            when nothing is read between scans.
    """
    now = now or datetime.now(timezone.utc)
    with sessions() as db:
        targets = _plan(db, config, scan_interval, True, now, due_only=False)
    delays = []
    for target in targets:
        cadence = target.ref[3]
        try:
            elapsed = (now - datetime.fromisoformat(target.requested_at)).total_seconds() if target.requested_at else cadence
        except (TypeError, ValueError):
            elapsed = cadence
        delays.append(cadence - elapsed)
    return max(MIN_DELAY_SECONDS, min(delays)) if delays else float(scan_interval)
