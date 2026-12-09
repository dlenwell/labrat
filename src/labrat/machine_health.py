# Copyright 2026 LabRat contributors
# SPDX-License-Identifier: Apache-2.0

"""Say plainly whether each drive, pool, filesystem, and machine is healthy.

Every verdict is one of ``ok``, ``warning``, ``failing``, or ``unknown``
(no current data), with the reasons that set it, worst first. A reason
is ``{"level", "text", "part"}``; ``note`` reasons are worth knowing but
never raise a verdict. The rules, one place for every page:

Drives (smartctl_exporter, or the Proxmox integration's SMART records):

- failing: SMART overall health failed; smartctl says the disk is failing
  (exit status bit 3); a pre-failure attribute at or below its threshold;
  an NVMe critical warning for degraded reliability or read-only media.
- warning: any reallocated, pending, offline-uncorrectable, or reported
  uncorrectable sectors; NVMe media errors; 80 % or more of rated life
  used; available spare below its threshold (or the spare warning bit);
  another NVMe critical warning; at or over the temperature the drive
  views already use (NVMe 60 °C, SSD 55 °C, hard disk 50 °C); an old-age
  attribute at or below its threshold; failed self-tests (exit bit 7).
- note: 50 % or more of rated life used; interface CRC errors (usually a
  cable); entries in the drive's error log.

Pools: ONLINE ok; DEGRADED warning; any other state failing; 90 % or more
allocated, warning. Where the zfs textfile reports them: data errors,
failing; any member's read, write, or checksum errors, or errors in the
last scrub or resilver, a warning; the last scrub over 35 days ago (or
none on record), a warning. Filesystems: 90 % or more full, read-only, or
unreadable, warning.

NVIDIA graphics cards (nvidia_gpu_exporter, which does not report the
cards' own slowdown or shutdown temperatures):

- warning: at or over 85 °C (memory at or over 95 °C, when reported);
  clocks held down by heat (hardware or software thermal slowdown);
  the hardware power brake engaged.

Machines: unknown when their main exporter (node_exporter, else the drive
or graphics-card exporter) has no current reading ("no data since ...");
otherwise the worst of their drives, pools, filesystems, and graphics
cards, plus: a temperature at or over its hardware critical limit is
failing, at or over its maximum a warning; under 10 % of memory
available, a warning; drive or graphics-card data that is no longer
current, a warning.

Used by: api.cluster, linux_machines.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Iterable

from labrat.collector.exporter import block_current

LEVELS = ("ok", "unknown", "warning", "failing")
_RANK = {"note": 0, "ok": 0, "unknown": 1, "warning": 2, "failing": 3}

#: Thresholds (the drive views' own, ``static/js/cluster-model.js``).
WEAR_NOTE = 50
WEAR_WARN = 80
TEMP_WARN = {"nvme": 60, "ssd": 55, "hdd": 50}
FULL_WARN = 0.9
#: Days after the last scrub before a pool is a warning.
SCRUB_DAYS = 35
MEMORY_LOW = 0.1
#: NVIDIA card limits, °C (nvidia-smi's slowdown point is near 90 °C on
#: consumer cards; the exporter does not report it).
GPU_TEMP_WARN = 85
GPU_MEMORY_TEMP_WARN = 95
#: Sector counters that mean data the drive could not read or had to move.
SECTOR_COUNTERS = (
    ("reallocated_sectors", "reallocated sector"), ("pending_sectors", "pending sector"),
    ("uncorrectable_sectors", "offline-uncorrectable sector"),
    ("reported_uncorrectable", "reported uncorrectable error"), ("media_errors", "media error"),
)
#: smartctl exit status bits (smartctl(8), "Return values").
EXIT_FAILING = 1 << 3
EXIT_PREFAIL = 1 << 4
EXIT_SELF_TEST = 1 << 7
#: NVMe critical warning bits.
NVME_SPARE, NVME_TEMPERATURE, NVME_RELIABILITY, NVME_READ_ONLY, NVME_BACKUP = (1 << bit for bit in range(5))


def reason(level: str, text: str, part: str | None = None) -> dict:
    """One reason for a verdict.

    Args:
        level: ``failing``, ``warning``, ``unknown``, or ``note``.
        text: A short sentence fragment, such as ``3 pending sectors``.
        part: What it is about (a drive, pool, or mount point), or None.

    Returns:
        dict: ``{"level", "text", "part"}``.
    """
    return {"level": level, "text": text, "part": part}


def verdict(reasons: Iterable[dict], *, unknown: bool = False) -> dict:
    """Fold reasons into a verdict.

    Args:
        reasons: Reasons, any order.
        unknown: True when there is no current data to judge by.

    Returns:
        dict: ``{"status", "reasons"}``, reasons worst first.
    """
    found = sorted(reasons, key=lambda item: -_RANK.get(item["level"], 0))
    worst = max((_RANK.get(item["level"], 0) for item in found), default=0)
    status = "failing" if worst == 3 else "warning" if worst == 2 else "unknown" if unknown or worst == 1 else "ok"
    return {"status": status, "reasons": found}


def _plural(count: int, noun: str, plural: str | None = None) -> str:
    """Count a noun.

    Args:
        count: How many.
        noun: The singular noun.
        plural: The plural, when it is not ``noun`` + ``s``.

    Returns:
        str: Such as ``1 pending sector`` or ``3 pending sectors``.
    """
    return f"{count:,} {noun if count == 1 else plural or noun + 's'}"


def _number(value: Any) -> float | None:
    """A stored number, or None.

    Args:
        value: A decoded value.

    Returns:
        float | None: The number (booleans are not numbers).
    """
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def drive_health(disk: dict) -> dict:
    """Judge one drive.

    Args:
        disk: A drive record (``collector/smartctl.py``) or a Proxmox disk
            record; both keep SMART counters in ``smart``.

    Returns:
        dict: The verdict.
    """
    smart = disk.get("smart") if isinstance(disk.get("smart"), dict) else {}
    found = []
    health = disk.get("health")
    if isinstance(health, str) and health and health.upper() not in ("PASSED", "OK"):
        found.append(reason("failing", f"SMART health {health}"))
    exit_status = disk.get("exit_status")
    if isinstance(exit_status, int):
        if exit_status & EXIT_FAILING and not any(item["level"] == "failing" for item in found):
            found.append(reason("failing", "smartctl reports the disk is failing"))
        if exit_status & EXIT_SELF_TEST:
            found.append(reason("warning", "a self-test failed"))
    for attribute in disk.get("failing_attributes") or []:
        if isinstance(attribute, dict) and attribute.get("name"):
            level = "failing" if attribute.get("prefail") else "warning"
            found.append(reason(level, f"{attribute['name']} at or below its threshold"))
    if isinstance(exit_status, int) and exit_status & EXIT_PREFAIL and not disk.get("failing_attributes"):
        found.append(reason("failing", "a pre-failure attribute is at or below its threshold"))
    warning = smart.get("critical_warning")
    if isinstance(warning, int) and warning:
        if warning & (NVME_RELIABILITY | NVME_READ_ONLY):
            found.append(reason("failing", "NVMe reports degraded reliability" if warning & NVME_RELIABILITY
                                else "NVMe media is read-only"))
        if warning & NVME_SPARE:
            found.append(reason("warning", "available spare is below its threshold"))
        if warning & NVME_TEMPERATURE:
            found.append(reason("warning", "NVMe temperature warning"))
        if warning & NVME_BACKUP:
            found.append(reason("warning", "NVMe volatile memory backup failed"))
    for key, noun in SECTOR_COUNTERS:
        count = smart.get(key)
        if isinstance(count, int) and count > 0:
            found.append(reason("warning", _plural(count, noun)))
    worn = _number(disk.get("worn_percent"))
    if worn is not None and worn >= WEAR_WARN:
        found.append(reason("warning", f"{worn:.0f}% of rated life used"))
    elif worn is not None and worn >= WEAR_NOTE:
        found.append(reason("note", f"{worn:.0f}% of rated life used"))
    spare, threshold = _number(smart.get("spare_percent")), _number(smart.get("spare_threshold"))
    if spare is not None and threshold is not None and spare < threshold and not (
            isinstance(warning, int) and warning & NVME_SPARE):
        found.append(reason("warning", f"available spare {spare:.0f}% is below its {threshold:.0f}% threshold"))
    temp = _number(smart.get("temperature_c"))
    kind = disk.get("type") if disk.get("type") in TEMP_WARN else "hdd" if disk.get("rpm") else "ssd"
    if temp is not None and temp >= TEMP_WARN[kind]:
        found.append(reason("warning", f"{temp:.0f} °C (limit {TEMP_WARN[kind]} °C for {'NVMe' if kind == 'nvme' else kind.upper()})"))
    crc = smart.get("crc_errors")
    if isinstance(crc, int) and crc > 0:
        found.append(reason("note", f"{_plural(crc, 'interface CRC error')} (check the cable)"))
    log = smart.get("error_log_entries")
    if isinstance(log, int) and log > 0:
        found.append(reason("note", f"{_plural(log, 'entry', 'entries')} in its error log"))
    return verdict(found)


def pool_health(pool: dict, now: datetime | None = None) -> dict:
    """Judge one ZFS pool.

    Args:
        pool: ``name``, ``state`` (or ``health``), and optionally ``size``
            and ``alloc``; from the zfs textfile (``collector/node_system.py``)
            also ``vdevs``, ``data_errors``, ``scan_errors``, ``scan_end``,
            and ``scan_in_progress``.
        now: The time to judge the last scrub's age at.

    Returns:
        dict: The verdict.
    """
    state = str(pool.get("state") or pool.get("health") or "UNKNOWN").upper()
    found = []
    if state == "DEGRADED":
        found.append(reason("warning", "DEGRADED: a device is missing or faulted"))
    elif state == "UNKNOWN":
        found.append(reason("unknown", "state not reported"))
    elif state != "ONLINE":
        found.append(reason("failing", state))
    size, alloc = _number(pool.get("size")), _number(pool.get("alloc"))
    if size and alloc is not None and alloc / size >= FULL_WARN:
        found.append(reason("warning", f"{alloc / size:.0%} allocated"))
    if pool.get("data_errors") is True:
        found.append(reason("failing", "ZFS reports permanent data errors"))
    if "scan_errors" in pool:  # Only the zfs textfile reports these keys.
        for vdev in pool.get("vdevs") or []:
            counts = [(vdev.get(key) or 0, word) for key, word in (("read", "read"), ("write", "write"),
                                                                    ("cksum", "checksum"))]
            if isinstance(vdev, dict) and vdev.get("leaf") and any(count for count, _ in counts):
                found.append(reason("warning", f"{vdev.get('name')}: " + ", ".join(
                    _plural(count, f"{word} error") for count, word in counts if count)))
        if isinstance(pool.get("scan_errors"), int) and pool["scan_errors"] > 0:
            found.append(reason("warning", f"last {pool.get('scan_kind') or 'scan'} found "
                                + _plural(pool["scan_errors"], "error")))
        if not pool.get("scan_in_progress"):
            try:
                end = datetime.fromisoformat(pool["scan_end"]) if isinstance(pool.get("scan_end"), str) else None
            except ValueError:
                end = None
            days = ((now or datetime.now(timezone.utc)) - end).days if end else None
            if end is None:
                found.append(reason("warning", "no scrub on record"))
            elif days > SCRUB_DAYS:
                found.append(reason("warning", f"no scrub in {days} days"))
    return verdict(found)


def filesystem_health(filesystem: dict) -> dict:
    """Judge one filesystem.

    Args:
        filesystem: ``mount``, ``size``, ``avail``, ``readonly``, ``error``.

    Returns:
        dict: The verdict.
    """
    found = []
    size, avail = _number(filesystem.get("size")), _number(filesystem.get("avail"))
    if size and avail is not None:
        used = 1 - avail / size
        if used >= FULL_WARN:
            found.append(reason("warning", f"{used:.0%} full"))
    if filesystem.get("error"):
        found.append(reason("warning", "could not be read"))
    if filesystem.get("readonly"):
        found.append(reason("warning", "mounted read-only"))
    return verdict(found)


def gpu_health(card: dict) -> dict:
    """Judge one NVIDIA graphics card.

    Args:
        card: A card record (``collector/nvidia.py``).

    Returns:
        dict: The verdict.
    """
    found = []
    temp = _number(card.get("temperature_c"))
    if temp is not None and temp >= GPU_TEMP_WARN:
        found.append(reason("warning", f"{temp:.0f} °C (limit {GPU_TEMP_WARN} °C)"))
    memory = _number(card.get("memory_temperature_c"))
    if memory is not None and memory >= GPU_MEMORY_TEMP_WARN:
        found.append(reason("warning", f"memory {memory:.0f} °C (limit {GPU_MEMORY_TEMP_WARN} °C)"))
    if card.get("thermal_slowdown"):
        found.append(reason("warning", f"clocks held down by heat ({card['thermal_slowdown']} thermal slowdown)"))
    if card.get("power_brake"):
        found.append(reason("warning", "hardware power brake engaged"))
    return verdict(found)


def sensor_reasons(sensors: list[dict], now: datetime | None = None) -> list[dict]:
    """Temperatures at their hardware limits, from a machine's ``sensors``.

    Only current readings count (``static/js/sensors.js`` judges the same
    way): a last-known reading raises nothing.

    Args:
        sensors: Sensor views (``exporter_targets.sensor_view``).
        now: The time to judge currency at.

    Returns:
        list[dict]: Reasons.
    """
    now = now or datetime.now(timezone.utc)
    found = []
    for view in sensors:
        cadence = view.get("cadence_seconds") if isinstance(view.get("cadence_seconds"), int) else None
        for block in (view.get("collectors") or {}).values():
            if not isinstance(block, dict) or not block_current(block, cadence, now):
                continue
            for item in block.get("readings") or []:
                value = _number(item.get("value"))
                if item.get("kind") != "temp" or value is None:
                    continue
                name = item.get("display") or item.get("label") or "sensor"
                crit, maximum = _number(item.get("crit")), _number(item.get("max"))
                if crit is not None and value >= crit:
                    found.append(reason("failing", f"{name} {value:.0f} °C, at its critical limit ({crit:.0f} °C)"))
                elif maximum is not None and value >= maximum:
                    found.append(reason("warning", f"{name} {value:.0f} °C, over its maximum ({maximum:.0f} °C)"))
    return found


def _since(what: str, stamp: Any) -> str:
    """Say since when something has not been read.

    Args:
        what: What is missing, such as ``no data``.
        stamp: When it was last read (ISO), or None.

    Returns:
        str: ``no data since 2026-12-03 14:05 UTC``, or ``no data: never
            read``.
    """
    try:
        when = datetime.fromisoformat(stamp) if isinstance(stamp, str) else None
    except ValueError:
        when = None
    return f"{what} since {when:%Y-%m-%d %H:%M} UTC" if when else f"{what}: never read"


def machine_health(*, current: bool, last_read: Any, drives: list[dict], pools: list[dict],
                   filesystems: list[dict], sensors: list[dict], memory: dict | None = None,
                   drives_current: bool | None = None, drives_read: Any = None, error: str | None = None,
                   now: datetime | None = None, gpus: list[dict] | None = None, gpus_current: bool | None = None,
                   gpus_read: Any = None, source: str = "node_exporter") -> dict:
    """Judge a whole machine from its parts.

    Each part is judged here too and its verdict stored on it
    (``part["verdict"]``), so the pages show the same words.

    Args:
        current: Whether its main exporter's reading is current.
        last_read: When it was last read successfully (ISO), or None.
        drives: Drive records.
        pools: ZFS pool records.
        filesystems: Filesystem records.
        sensors: Sensor views.
        memory: ``{"total", "available"}`` in bytes, or None.
        drives_current: Whether drive data is current; None when the
            machine has no drive exporter.
        drives_read: When the drives were last read (ISO), or None.
        error: The last failure kind (``timeout``, ``http 401``), or None.
        now: The time to judge sensor currency at.
        gpus: NVIDIA card records, or None.
        gpus_current: Whether card data is current; None when the machine
            has no graphics-card exporter (or it is the main one).
        gpus_read: When the cards were last read (ISO), or None.
        source: The main exporter, named in "no data" reasons.

    Returns:
        dict: The verdict.
    """
    found = []
    for disk in drives:
        disk["verdict"] = drive_health(disk)
        name = str(disk.get("path") or disk.get("device") or "drive").removeprefix("/dev/")
        found.extend({**item, "part": name} for item in disk["verdict"]["reasons"])
    for pool in pools:
        pool["verdict"] = pool_health(pool, now)
        found.extend({**item, "part": f"pool {pool.get('name')}"} for item in pool["verdict"]["reasons"])
    for filesystem in filesystems:
        filesystem["verdict"] = filesystem_health(filesystem)
        found.extend({**item, "part": filesystem.get("mount")} for item in filesystem["verdict"]["reasons"])
    for card in gpus or []:
        card["verdict"] = gpu_health(card)
        name = str(card.get("name") or "graphics card")
        # Last-known card readings raise nothing: heat is only news while current.
        if gpus_current is not False:
            found.extend({**item, "part": name} for item in card["verdict"]["reasons"])
    if drives_current is False:
        found.append(reason("warning", _since("no drive data", drives_read), "drives"))
    if gpus_current is False:
        found.append(reason("warning", _since("no graphics-card data", gpus_read), "graphics cards"))
    if not current:
        text = _since("no data", last_read) + (f" ({error})" if error else "")
        # Last known parts stay listed, but a machine that cannot be read is
        # unknown, unless what was last known was already failing.
        stale = [item for item in found if item["level"] == "failing"]
        return verdict([reason("unknown", text, source), *stale], unknown=True)
    found.extend(sensor_reasons(sensors, now))
    if memory and _number(memory.get("total")) and _number(memory.get("available")) is not None:
        left = memory["available"] / memory["total"]
        if left < MEMORY_LOW:
            found.append(reason("warning", f"only {left:.0%} of memory available", "memory"))
    return verdict(found)


def node_view_health(node: dict, now: datetime | None = None) -> dict:
    """Judge a Proxmox node from its Cluster page view.

    Its drives (``disks``), pools (``zfs``), root filesystem, memory, and
    node_exporter temperatures, by the same rules as a Linux machine. An
    offline node is unknown.

    Args:
        node: A node view (``api/cluster.py``), with ``sensors``.
        now: The time to judge sensor currency at.

    Returns:
        dict: The verdict.
    """
    total, used = _number(node.get("rootfs_total")), _number(node.get("rootfs_used"))
    filesystems = [{"mount": "/", "size": total, "avail": total - used}] if total and used is not None else []
    maxmem, mem = _number(node.get("maxmem")), _number(node.get("mem"))
    memory = {"total": maxmem, "available": maxmem - mem} if maxmem and mem is not None else None
    return machine_health(
        current=node.get("status") == "online", last_read=node.get("live_at") or node.get("sampled_at"),
        drives=[disk for disk in node.get("disks") or [] if isinstance(disk, dict)],
        pools=[pool for pool in node.get("zfs") or [] if isinstance(pool, dict)], filesystems=filesystems,
        sensors=node.get("sensors") or [], memory=memory, now=now)
