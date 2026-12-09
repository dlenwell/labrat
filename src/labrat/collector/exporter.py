# Copyright 2026 LabRat contributors
# SPDX-License-Identifier: Apache-2.0

"""Read machine temperatures and fans from Prometheus ``node_exporter``.

Optional, read-only, and direct: LabRat requests ``/metrics`` itself, with no
Prometheus server (``planning/specs/node-exporter.md``). This module holds the
parts both ways in share: the text-format parser, the per-collector state
rules, the CPU reading choice, and the bounded, fair batch fetch.

A target's stored state::

    {"requested_at", "cadence_seconds", "url_host",
     "collectors": {"hwmon": BLOCK, "thermal_zone": BLOCK},
     "identity": {"macs": [...], "nodename": ...}}
    BLOCK = {"sampled_at", "available", "error", "readings": [READING, ...]}
    READING = {"key", "chip", "chip_name", "sensor", "label", "display",
               "kind" ("temp" or "fan"), "value", "max", "crit"}

Each collector keeps its own time and state, so a good read of one never makes
the other's old readings current. The same pass also hands the families
``collector/node_system.py`` reads (memory, load, filesystems, ZFS pools) to
it; their block is ``state["system"]``. GPU readings (``amdgpu`` and other
graphics chips) are labelled ``GPU``.

Used by: collector.exporter_collection, collector.nvidia,
collector.smartctl, exporter_targets, integrations, linux_machines,
machine_health.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, wait
from dataclasses import dataclass, field
from datetime import datetime, timezone
import math
import re
import threading
import time
from typing import Any, Callable, Container, Iterable, Iterator
from urllib.parse import urlsplit, urlunsplit

import requests

from labrat.coerce import mac_address
from labrat.collector import node_system

COLLECTORS = ("hwmon", "thermal_zone")
MAX_BODY_BYTES = 4 * 1024 * 1024
CONNECT_SECONDS = 3.0
READ_SECONDS = 5.0
WORKERS = 4
#: At most this many exporter requests run at once, across polls.
_IN_FLIGHT = threading.BoundedSemaphore(WORKERS)
#: Whole-batch deadlines: a full scan, and a fast poll between scans.
SCAN_DEADLINE_SECONDS = 20.0
FAST_DEADLINE_SECONDS = 8.0
#: Readings are current for this many cadences, and at least MIN_CURRENT_SECONDS.
CURRENT_CADENCES = 3
MIN_CURRENT_SECONDS = 90
TEMP_RANGE = (-40.0, 150.0)
FAN_RANGE = (0.0, 30000.0)
#: CPU evidence (``cpu_temperature``).
CPU_THERMAL_ZONES = {"x86_pkg_temp", "cpu-thermal", "cpu_thermal"}
#: What a hwmon chip measures, for grouping readings (graphics chips are
#: ``node_system.GPU_CHIPS``).
_CHIP_ROLES = {"coretemp": "cpu", "k10temp": "cpu", "zenpower": "cpu", "cpu_thermal": "cpu",
               "nvme": "drive", "drivetemp": "drive"}

_FAMILIES = {
    "node_hwmon_temp_celsius", "node_hwmon_temp_max_celsius", "node_hwmon_temp_crit_celsius",
    "node_hwmon_sensor_label", "node_hwmon_chip_names", "node_hwmon_fan_rpm",
    "node_thermal_zone_temp", "node_scrape_collector_success", "node_network_info", "node_uname_info",
}
_LINE = re.compile(r"^(?P<name>[a-zA-Z_:][a-zA-Z0-9_:]*)(?:\{(?P<labels>.*)\})?\s+(?P<value>\S+)(?:\s+\S+)?$")
_LABEL = re.compile(r'\s*([a-zA-Z_][a-zA-Z0-9_]*)\s*=\s*"((?:[^"\\]|\\.)*)"\s*,?')


@dataclass
class Snapshot:
    """What one successful ``/metrics`` page says.

    Attributes:
        collectors: ``node_scrape_collector_success`` per collector we use:
            True, False, or None when the collector is not listed.
        readings: Parsed readings by collector.
        macs: Eligible MAC addresses (``eligible_mac``), normalized.
        nodename: ``node_uname_info`` ``nodename``, or None.
        incomplete: Collectors with a sensor line that did not parse
            (reported as failed, so their last readings are kept).
        system: The machine's vital signs (``node_system.Accumulator.finish``),
            or None when not parsed.
    """

    collectors: dict[str, bool | None]
    readings: dict[str, list[dict]] = field(default_factory=dict)
    macs: list[str] = field(default_factory=list)
    nodename: str | None = None
    incomplete: set[str] = field(default_factory=set)
    system: dict | None = None


def _labels(text: str | None) -> dict[str, str] | None:
    """Parse a label set, unescaping values.

    Args:
        text: The text between the braces, or None.

    Returns:
        dict[str, str] | None: Labels, or None when the text is malformed.
    """
    if not text:
        return {}
    labels, position = {}, 0
    while position < len(text):
        match = _LABEL.match(text, position)
        if not match:
            return None
        labels[match[1]] = re.sub(r"\\(.)", lambda item: "\n" if item[1] == "n" else item[1], match[2])
        position = match.end()
    return labels


#: Which collector each sensor family belongs to.
_COLLECTOR_OF = {name: "hwmon" for name in (
    "node_hwmon_temp_celsius", "node_hwmon_temp_max_celsius", "node_hwmon_temp_crit_celsius",
    "node_hwmon_sensor_label", "node_hwmon_chip_names", "node_hwmon_fan_rpm")} | {"node_thermal_zone_temp": "thermal_zone"}


def _number_text(raw: str) -> bool:
    """Whether a sample value is a number in the text format (NaN and Inf included).

    Args:
        raw: The sample's value text.

    Returns:
        bool: True when it parses as a float.
    """
    try:
        float(raw)
    except ValueError:
        return False
    return True


def _finite(raw: str) -> float | None:
    """Read a sample value; None when it is not a finite number.

    Args:
        raw: The sample's value text.

    Returns:
        float | None: The value.
    """
    try:
        value = float(raw)
    except ValueError:
        return None
    return value if math.isfinite(value) else None


def eligible_mac(address: str, device: str) -> str | None:
    """Return a MAC that can identify a machine, normalized, or None.

    Unicast, not all-zero, not locally administered (veth, tap, random bridge
    and most container MACs are), and not on ``lo``.

    Args:
        address: ``node_network_info`` ``address``.
        device: Its interface name.

    Returns:
        str | None: Twelve lowercase hex digits, or None.
    """
    mac = mac_address(address)
    if mac is None or device == "lo" or mac == "0" * 12:
        return None
    first = int(mac[:2], 16)
    return None if first & 0x01 or first & 0x02 else mac


def _in_range(value: float | None, bounds: tuple[float, float]) -> float | None:
    """Keep a value inside plausible bounds.

    Args:
        value: The value.
        bounds: Inclusive lower and upper bounds.

    Returns:
        float | None: The value, or None outside the bounds.
    """
    return value if value is not None and bounds[0] <= value <= bounds[1] else None


def _threshold(value: float | None) -> float | None:
    """A hardware limit; chips that report 0 (or less) mean "none".

    Some NVMe sensors report an unset limit as 65261.85 °C (an all-ones
    register), so a limit past the plausible temperature range is none too.

    Args:
        value: The reported limit.

    Returns:
        float | None: The limit, or None.
    """
    return value if value is not None and 0 < value <= TEMP_RANGE[1] else None


def iter_samples(text: str, families: Container[str]) -> Iterator[tuple[str, dict[str, str], float | None]]:
    """Yield each well-formed sample of some families from a text-format page.

    Lines of other families, comments, and malformed lines are skipped.

    Args:
        text: The response body.
        families: The metric names wanted.

    Yields:
        tuple[str, dict[str, str], float | None]: The name, its unescaped
            labels, and its value (None when not a finite number).
    """
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line[0] == "#":
            continue
        name = re.split(r"[{\s]", line, maxsplit=1)[0]
        if name not in families:
            continue
        match = _LINE.match(line)
        labels = _labels(match["labels"]) if match else None
        if labels is None or not _number_text(match["value"]):
            continue
        yield name, labels, _finite(match["value"])


def parse(text: str) -> Snapshot | None:
    """Parse a node_exporter page, keeping only the families LabRat uses.

    Args:
        text: The response body.

    Returns:
        Snapshot | None: The snapshot, or None when the page carries no
            ``node_scrape_collector_success`` lines (so it is not a metrics
            page LabRat can trust, such as an HTML login page).
    """
    collectors: dict[str, bool | None] = {name: None for name in COLLECTORS}
    seen_status = False
    temps: dict[tuple[str, str], dict[str, float | None]] = {}
    fans: dict[tuple[str, str], float | None] = {}
    sensor_labels: dict[tuple[str, str], str] = {}
    chip_names: dict[str, str] = {}
    zones: list[dict] = []
    macs: list[str] = []
    nodename = None
    incomplete: set[str] = set()
    system = node_system.Accumulator()
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line[0] == "#":
            continue
        name = re.split(r"[{\s]", line, maxsplit=1)[0]
        if name not in _FAMILIES and name not in node_system.FAMILIES:
            continue
        match = _LINE.match(line)
        labels = _labels(match["labels"]) if match else None
        if labels is None or not _number_text(match["value"]):
            # A sensor line that does not parse makes its collector's page
            # incomplete: keep the last good readings rather than trust it.
            if name in _COLLECTOR_OF:
                incomplete.add(_COLLECTOR_OF[name])
            continue
        value = _finite(match["value"])
        if name in node_system.FAMILIES:
            system.add(name, labels, value)
            if name not in _FAMILIES:
                continue
        if name == "node_scrape_collector_success":
            seen_status = True
            if labels.get("collector") in collectors:
                collectors[labels["collector"]] = value == 1
        elif name == "node_network_info":
            mac = eligible_mac(labels.get("address", ""), labels.get("device", ""))
            if mac and mac not in macs:
                macs.append(mac)
        elif name == "node_uname_info":
            nodename = labels.get("nodename") or None
        elif name == "node_hwmon_chip_names":
            if labels.get("chip") and labels.get("chip_name"):
                chip_names[labels["chip"]] = labels["chip_name"]
        elif name == "node_thermal_zone_temp":
            zones.append({"zone": labels.get("zone", ""), "type": labels.get("type", ""), "value": value})
        elif "chip" in labels and "sensor" in labels:
            key = (labels["chip"], labels["sensor"])
            if name == "node_hwmon_sensor_label":
                if labels.get("label"):
                    sensor_labels[key] = labels["label"]
            elif name == "node_hwmon_fan_rpm":
                fans[key] = value
            else:
                part = {"node_hwmon_temp_celsius": "value", "node_hwmon_temp_max_celsius": "max",
                        "node_hwmon_temp_crit_celsius": "crit"}[name]
                temps.setdefault(key, {})[part] = value
    if not seen_status:
        return None
    for name in incomplete:
        if collectors.get(name):
            collectors[name] = False
    hwmon = []
    for (chip, sensor), parts in sorted(temps.items()):
        value = _in_range(parts.get("value"), TEMP_RANGE)
        if value is not None:
            hwmon.append(_reading(chip, sensor, "temp", value, chip_names, sensor_labels,
                                  _threshold(parts.get("max")), _threshold(parts.get("crit"))))
    for (chip, sensor), raw in sorted(fans.items()):
        value = _in_range(raw, FAN_RANGE)
        if value is not None:
            hwmon.append(_reading(chip, sensor, "fan", value, chip_names, sensor_labels, None, None))
    thermal = [
        {"key": f"thermal_zone/{zone['zone']}", "chip": "thermal_zone", "chip_name": zone["type"] or "thermal zone",
         "sensor": zone["zone"], "label": zone["type"] or f"zone {zone['zone']}", "kind": "temp",
         "value": value, "max": None, "crit": None}
        for zone in sorted(zones, key=lambda item: item["zone"])
        if (value := _in_range(zone["value"], TEMP_RANGE)) is not None
    ]
    for readings in (hwmon, thermal):
        _set_display(readings)
    return Snapshot(collectors, {"hwmon": hwmon, "thermal_zone": thermal}, macs, nodename, incomplete,
                    system.finish())


def _reading(chip: str, sensor: str, kind: str, value: float, chip_names: dict[str, str],
             sensor_labels: dict[tuple[str, str], str], maximum: float | None, critical: float | None) -> dict:
    """Build one stored reading.

    Args:
        chip: The raw ``chip`` label.
        sensor: The raw ``sensor`` label (``temp1``, ``fan2``).
        kind: ``temp`` or ``fan``.
        value: The reading.
        chip_names: Readable chip names by chip.
        sensor_labels: Sensor labels by ``(chip, sensor)``.
        maximum: The hardware's ``max``, or None.
        critical: The hardware's ``crit``, or None.

    Returns:
        dict: The reading.
    """
    reading = {"key": f"{chip}/{sensor}", "chip": chip, "chip_name": chip_names.get(chip, chip), "sensor": sensor,
               "label": sensor_labels.get((chip, sensor), sensor), "kind": kind, "value": round(value, 1),
               "max": maximum, "crit": critical}
    role = _CHIP_ROLES.get(reading["chip_name"]) or ("gpu" if reading["chip_name"] in node_system.GPU_CHIPS else None)
    if role:
        reading["role"] = role
    return reading


def _set_display(readings: list[dict]) -> None:
    """Name each reading; repeated labels get their chip name added.

    A graphics chip's readings read ``GPU edge`` (``GPU 2 edge`` when the
    machine has several), so a GPU's ``edge`` is never mistaken for another
    chip's.

    Args:
        readings: Readings of one collector, updated in place.
    """
    gpus = sorted({reading["chip"] for reading in readings if reading.get("role") == "gpu"})
    for reading in readings:
        if reading.get("role") == "gpu":
            number = f" {gpus.index(reading['chip']) + 1}" if len(gpus) > 1 else ""
            reading["label"] = f"GPU{number} {reading['label']}"
    counts: dict[str, int] = {}
    for reading in readings:
        counts[reading["label"]] = counts.get(reading["label"], 0) + 1
    for reading in readings:
        label = reading["label"]
        reading["display"] = f"{label} · {reading['chip_name']}" if counts[label] > 1 else label


def cpu_temperature(collectors: dict[str, dict]) -> dict | None:
    """Choose the reading that stands for the CPU, or None without CPU evidence.

    ``coretemp``: the hottest ``Package id N``, else the chip's hottest.
    ``k10temp``/``zenpower``: the hottest ``Tdie``, else the hottest ``Tctl``
    (several sockets), else the chip's hottest.
    ``cpu_thermal``: its hottest. A thermal zone of a CPU type: its value.
    Never another chip's reading.

    Args:
        collectors: A target's collector blocks.

    Returns:
        dict | None: ``{"collector", "reading"}``, or None.
    """
    hwmon = [item for item in (collectors.get("hwmon") or {}).get("readings") or [] if item.get("kind") == "temp"]
    by_chip: dict[str, list[dict]] = {}
    for reading in hwmon:
        by_chip.setdefault(reading.get("chip_name") or "", []).append(reading)
    hottest = lambda items: max(items, key=lambda item: item["value"])  # noqa: E731
    if by_chip.get("coretemp"):
        packages = [item for item in by_chip["coretemp"] if str(item.get("label", "")).startswith("Package id")]
        return {"collector": "hwmon", "reading": hottest(packages or by_chip["coretemp"])}
    for chip in ("k10temp", "zenpower"):
        if by_chip.get(chip):
            # Several sockets each report their own Tdie/Tctl: the hottest at
            # the best available level.
            for label in ("Tdie", "Tctl"):
                if named := [item for item in by_chip[chip] if item.get("label") == label]:
                    return {"collector": "hwmon", "reading": hottest(named)}
            return {"collector": "hwmon", "reading": hottest(by_chip[chip])}
    if by_chip.get("cpu_thermal"):
        return {"collector": "hwmon", "reading": hottest(by_chip["cpu_thermal"])}
    if hwmon:
        return None
    zones = [item for item in (collectors.get("thermal_zone") or {}).get("readings") or []
             if item.get("chip_name") in CPU_THERMAL_ZONES]
    return {"collector": "thermal_zone", "reading": hottest(zones)} if zones else None


def _now_iso(now: datetime) -> str:
    """Format a time for storage.

    Args:
        now: An aware time.

    Returns:
        str: ISO 8601.
    """
    return now.astimezone(timezone.utc).isoformat()


def _empty_block() -> dict:
    """A collector block before any read.

    Returns:
        dict: An unavailable block with no readings.
    """
    return {"sampled_at": None, "available": False, "error": None, "readings": []}


def apply_snapshot(state: dict | None, snapshot: Snapshot, now: datetime) -> dict:
    """Fold a successful page into a target's state, collector by collector.

    A collector that reported success replaces its readings (possibly with
    none). One that reported failure, or is missing, keeps its last readings
    and time, marked unavailable: its cause is unknown, so nothing new is
    shown as current.

    Args:
        state: The stored state, or None for a new target.
        snapshot: The parsed page.
        now: When the page was read.

    Returns:
        dict: The new state (the input is not modified).
    """
    new = dict(state or {})
    blocks = {name: dict((new.get("collectors") or {}).get(name) or _empty_block()) for name in COLLECTORS}
    for name in COLLECTORS:
        if snapshot.collectors.get(name):
            blocks[name] = {"sampled_at": _now_iso(now), "available": True, "error": None,
                            "readings": snapshot.readings.get(name, [])}
        else:
            reason = "incomplete" if name in snapshot.incomplete else "not collected"
            blocks[name].update(available=False, error=f"{name} {reason}")
    new["collectors"] = blocks
    new["identity"] = {"macs": snapshot.macs, "nodename": snapshot.nodename}
    if snapshot.system is not None:
        new["system"] = node_system.fold(new.get("system"), snapshot.system, now)
    return new


def apply_failure(state: dict | None, error: str) -> dict:
    """Mark every collector unavailable after a failed read, keeping last known.

    Args:
        state: The stored state, or None for a new target.
        error: A short failure kind, such as ``timeout`` or ``http 401``.

    Returns:
        dict: The new state (the input is not modified).
    """
    new = dict(state or {})
    blocks = {name: dict((new.get("collectors") or {}).get(name) or _empty_block()) for name in COLLECTORS}
    for block in blocks.values():
        block.update(available=False, error=error)
    new["collectors"] = blocks
    new["system"] = node_system.fail(new.get("system"), error)
    return new


def target_key(url: str) -> str:
    """Normalize an exporter URL into the key a target is stored under.

    Args:
        url: ``http(s)://host[:port][/path]``.

    Returns:
        str: Scheme, lower-case host, explicit port, and path (``/metrics``
            when none).

    Raises:
        ValueError: Not an accepted exporter URL (user info, query, fragment,
            another scheme, or no host).
    """
    parts = urlsplit(url.strip())
    if parts.scheme not in ("http", "https") or not parts.hostname or parts.username or parts.password \
            or parts.query or parts.fragment or "@" in parts.netloc:
        raise ValueError("Use http(s)://host[:port][/path] without credentials, query, or fragment.")
    port = parts.port or (443 if parts.scheme == "https" else 80)
    host = parts.hostname.lower()
    host = f"[{host}]" if ":" in host else host
    return urlunsplit((parts.scheme, f"{host}:{port}", parts.path or "/metrics", "", ""))


@dataclass
class Target:
    """One exporter to read.

    Attributes:
        key: The target key (``target_key``), also the request URL.
        auth: Basic auth ``(username, password)``, or None.
        verify: TLS verification: True, False, or a CA bundle path.
        requested_at: When its last request started (for fair order), or None.
        ref: The caller's handle for storing the outcome.
    """

    key: str
    auth: tuple[str, str] | None
    verify: bool | str
    requested_at: str | None
    ref: Any = None


@dataclass
class Outcome:
    """What happened to one target in a batch.

    Attributes:
        target: The target.
        status: ``read`` (a page; see ``snapshot``), ``failed``, or ``deferred``.
        snapshot: The parsed page for ``read``.
        error: The failure kind for ``failed``.
        requested_at: When the request started (None when deferred).
    """

    target: Target
    status: str
    snapshot: Snapshot | None = None
    error: str | None = None
    requested_at: datetime | None = None


def _error_kind(exc: BaseException) -> str:
    """Name a failure briefly, never with its text (it may carry secrets).

    Args:
        exc: The exception.

    Returns:
        str: A short kind.
    """
    if isinstance(exc, requests.exceptions.SSLError):
        return "tls"
    if isinstance(exc, requests.exceptions.Timeout):
        return "timeout"
    if isinstance(exc, requests.exceptions.ConnectionError):
        return "connection"
    return "error"


def fetch(target: Target, deadline: float, session: requests.Session | None = None,
          clock: Callable[[], float] = time.monotonic,
          read_seconds: float = READ_SECONDS) -> tuple[str | None, str | None]:
    """Request one ``/metrics`` page within the batch deadline.

    Args:
        target: The target.
        deadline: ``clock()`` time the batch must finish by.
        session: HTTP session to use (one per thread).
        clock: Monotonic clock.
        read_seconds: The read timeout (never past the deadline).

    Returns:
        tuple[str | None, str | None]: ``(body, None)`` or ``(None, error kind)``.
    """
    remaining = deadline - clock()
    if remaining <= 0:
        return None, "deadline"
    client = session or requests.Session()
    try:
        with client.get(target.key, auth=target.auth, verify=target.verify, stream=True, allow_redirects=False,
                        timeout=(min(CONNECT_SECONDS, remaining), min(read_seconds, remaining)),
                        headers={"Accept": "text/plain"}) as response:
            if response.status_code != 200:
                return None, f"http {response.status_code}"
            chunks, size = [], 0
            for chunk in response.iter_content(65536):
                size += len(chunk)
                if size > MAX_BODY_BYTES:
                    return None, "too large"
                if clock() > deadline:
                    return None, "deadline"
                chunks.append(chunk)
            return b"".join(chunks).decode("utf-8", "replace"), None
    except requests.RequestException as exc:
        return None, _error_kind(exc)


def run_batch(targets: Iterable[Target], deadline_seconds: float,
              fetcher: Callable[[Target, float], tuple[str | None, str | None]] | None = None,
              clock: Callable[[], float] = time.monotonic,
              now: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
              parser: Callable[[str], Any] | None = None,
              read_seconds: float = READ_SECONDS) -> list[Outcome]:
    """Read targets fairly within one deadline, a few at a time.

    The least recently requested go first (never-requested first), so a
    target the deadline left out this time leads the next batch. One the
    deadline left unstarted is ``deferred``: nothing about it changes.

    Args:
        targets: Every target due in this poll, across sources.
        deadline_seconds: The batch's deadline.
        fetcher: ``fetch``-compatible function (tests replace it).
        clock: Monotonic clock.
        now: Wall clock for ``requested_at``.
        parser: Reads a page into the outcome's ``snapshot``, None when it
            is not the expected page (default: :func:`parse`, node_exporter;
            ``collector/smartctl.py`` passes its own).
        read_seconds: The read timeout per request (smartctl_exporter runs
            smartctl while it answers, so it may be slower to start).

    Returns:
        list[Outcome]: One per target, in the order they were tried.
    """
    ordered = sorted(targets, key=lambda item: (item.requested_at is not None, item.requested_at or "", item.key))
    deadline = clock() + deadline_seconds
    wall_end = time.monotonic() + deadline_seconds
    started: dict[int, datetime] = {}
    local = threading.local()

    def read(index: int, target: Target) -> Outcome:
        remaining = deadline - clock()
        # One shared limit across polls: a slow request from an earlier poll
        # still holds its slot until its own timeouts end it.
        if remaining <= 0 or not _IN_FLIGHT.acquire(timeout=max(0.0, min(remaining, wall_end - time.monotonic()))):
            return Outcome(target, "deferred")
        try:
            if clock() >= deadline:
                return Outcome(target, "deferred")
            started[index] = now()
            try:
                if fetcher is None:
                    local.session = getattr(local, "session", None) or requests.Session()
                    body, error = fetch(target, deadline, local.session, clock, read_seconds)
                else:
                    body, error = fetcher(target, deadline)
                snapshot = (parser or parse)(body or "") if error is None else None
                if error is None and clock() > deadline:
                    # Fetched or parsed too late to count as this poll's reading.
                    error, snapshot = "deadline", None
            except Exception:  # noqa: BLE001  # One target's failure never stops the batch.
                body, error, snapshot = None, "error", None
            if error is not None:
                return Outcome(target, "failed", error=error, requested_at=started[index])
            if snapshot is None:
                return Outcome(target, "failed", error="not metrics", requested_at=started[index])
            return Outcome(target, "read", snapshot=snapshot, requested_at=started[index])
        finally:
            _IN_FLIGHT.release()

    pool = ThreadPoolExecutor(max_workers=WORKERS, thread_name_prefix="labrat-exporter")
    futures = [pool.submit(read, index, target) for index, target in enumerate(ordered)]
    # Only what finished inside the wait counts; anything completing after it
    # is treated as cut off, even if it is done by the time we look.
    done, _pending = wait(futures, timeout=max(0.0, wall_end - time.monotonic()))
    # Never wait past the deadline: requests still running finish on their
    # own timeouts, and their results are discarded.
    pool.shutdown(wait=False, cancel_futures=True)
    outcomes = []
    for index, (target, future) in enumerate(zip(ordered, futures)):
        if future in done and not future.cancelled():
            outcomes.append(future.result())
        elif index in started:
            outcomes.append(Outcome(target, "failed", error="deadline", requested_at=started[index]))
        else:
            outcomes.append(Outcome(target, "deferred"))
    return outcomes


def settle(state: dict | None, outcome: Outcome, cadence_seconds: int) -> dict | None:
    """Apply a batch outcome to a stored state.

    Args:
        state: The stored state, or None.
        outcome: The target's outcome.
        cadence_seconds: The target's effective cadence, stored for freshness.

    Returns:
        dict | None: The new state, or None for a deferred target (store
            nothing).
    """
    if outcome.status == "deferred":
        return None
    if outcome.status == "read" and outcome.snapshot is not None:
        new = apply_snapshot(state, outcome.snapshot, outcome.requested_at or datetime.now(timezone.utc))
    else:
        new = apply_failure(state, outcome.error or "error")
    new["requested_at"] = _now_iso(outcome.requested_at or datetime.now(timezone.utc))
    new["cadence_seconds"] = cadence_seconds
    new["url_host"] = urlsplit(outcome.target.key).hostname
    return new


def block_current(block: dict | None, cadence_seconds: int | None, now: datetime) -> bool:
    """Whether a collector block's readings are current.

    Args:
        block: The collector block.
        cadence_seconds: The target's effective cadence.
        now: The time to judge at.

    Returns:
        bool: Available and read within ``CURRENT_CADENCES`` cadences (at
            least ``MIN_CURRENT_SECONDS``).
    """
    if not block or not block.get("available") or not block.get("sampled_at"):
        return False
    try:
        sampled = datetime.fromisoformat(block["sampled_at"])
    except (TypeError, ValueError):
        return False
    window = max(MIN_CURRENT_SECONDS, CURRENT_CADENCES * (cadence_seconds or 0))
    return 0 <= (now - sampled).total_seconds() <= window
