# Copyright 2026 LabRat contributors
# SPDX-License-Identifier: Apache-2.0

"""Read a plain Linux machine's vital signs from the same node_exporter page.

``collector/exporter.py`` reads temperatures, fans, and identity; this module
reads the rest of what a machine page needs, from the same ``/metrics`` text,
in the same pass: memory and swap, load, CPU count and use, uptime, real
filesystems, ZFS pool state, the operating system and board, the drives the
kernel sees, and GPU power. Nothing here contacts anything.

The stored block (``state["system"]``)::

    {"sampled_at", "available", "error", "errors": [collector, ...],
     "memory": {"total", "available", "swap_total", "swap_free"} | None,
     "load": [1 min, 5 min, 15 min] | None, "cpus": int | None,
     "cpu": busy share since the previous read | None,
     "cpu_counters": {"idle", "total"} | None,
     "uptime_seconds", "boot_time", "os": {"name", "kernel", "arch"},
     "board": str | None, "cpu_model", "cores", "sockets" (only with
     node_exporter's ``--collector.cpu.info``), "filesystems": [FS, ...] | None,
     "pools": [POOL, ...] | None, "disks": [{"device", "rotational"}] | None,
     "gpus": [{"chip", "power_w", "power_cap_w"}],
     "disk_counters": {"time", "devices": {DEVICE: {"io", "read", "written"}}},
     "disk_io": {DEVICE: {"busy", "read_bps", "write_bps"}} | None,
     "history": [{"t", "cpu", "mem", "n"}, ...]}
    FS = {"mount", "device", "fstype", "size", "avail", "readonly", "error"}
    POOL = {"name", "state", "health", "size", "alloc", "free", "estimated",
            "datasets"}, plus with the zfs textfile below: "frag" (%),
            "dedup", "vdevs": [{"name", "state", "depth", "leaf", "read",
            "write", "cksum"}], "scan" (zpool's words), "scan_kind",
            "scan_end" (ISO), "scan_repaired", "scan_errors",
            "scan_in_progress", "data_errors", "errors"

node_exporter's own ZFS collector reports only a pool's state. When the
machine also serves a node_exporter textfile with ``zfs_pool_*`` families
(``zfs_pool_info{pool,health}``, ``zfs_pool_size_bytes``,
``allocated_bytes``, ``free_bytes``, ``fragmentation_ratio``,
``dedup_ratio``, ``scan_end_timestamp_seconds{kind}``,
``scan_repaired_bytes{kind}``, ``scan_errors{kind}``,
``scan_in_progress``, ``data_errors``, ``device_info{vdev,device,state}``,
``device_errors{device,kind}``), a pool gets its real size, its member
drives (shaped like the Proxmox integration's ``vdevs``), their error
counters, and its last scrub or resilver.

``disk_io`` is each whole disk's busy share (0..1) and read and write
rates between this read and the last, from the kernel's diskstats counters
on the same page (``node_disk_io_time_seconds_total``,
``read_bytes_total``, ``written_bytes_total``): no request beyond the
usual read. Partitions, loop, zram, ram, and device-mapper or md devices
are left out unless nothing else is listed.

A part whose node_exporter collector did not report success is None
(unknown), never an empty list, and the collector is named in ``errors``.
ZFS is the exception: node_exporter reports its collector as failed on a
machine without ZFS, so a failed ``zfs`` collector means no pools.
"""

from __future__ import annotations

from datetime import datetime, timezone
import re
from typing import Any

#: The node_exporter families this module reads.
FAMILIES = frozenset({
    "node_memory_MemTotal_bytes", "node_memory_MemAvailable_bytes", "node_memory_SwapTotal_bytes",
    "node_memory_SwapFree_bytes", "node_load1", "node_load5", "node_load15", "node_cpu_seconds_total",
    "node_boot_time_seconds", "node_time_seconds", "node_filesystem_size_bytes", "node_filesystem_avail_bytes",
    "node_filesystem_readonly", "node_filesystem_device_error", "node_zfs_zpool_state", "node_os_info",
    "node_uname_info", "node_dmi_info", "node_disk_info", "node_hwmon_chip_names",
    "node_hwmon_power_average_watt", "node_hwmon_power_cap_watt", "node_scrape_collector_success", "node_cpu_info",
    "node_disk_io_time_seconds_total", "node_disk_read_bytes_total", "node_disk_written_bytes_total",
    *(f"zfs_pool_{name}" for name in (
        "info", "size_bytes", "allocated_bytes", "free_bytes", "fragmentation_ratio", "dedup_ratio",
        "scan_end_timestamp_seconds", "scan_repaired_bytes", "scan_errors", "scan_in_progress", "data_errors",
        "device_info", "device_errors")),
})
#: Most member devices kept per pool (textfile ``zfs_pool_device_info``).
MAX_POOL_DEVICES = 64

#: Collectors whose failure leaves a part unknown, with the part they feed.
COLLECTOR_PARTS = {
    "meminfo": "memory", "loadavg": "load", "cpu": "cpus", "stat": "boot_time", "time": "time",
    "filesystem": "filesystems", "diskstats": "disks",
}

#: Filesystem types that hold data; everything else (tmpfs, overlay,
#: squashfs, nsfs, proc, cgroup, fuse mounts) is left out.
DATA_FSTYPES = frozenset({
    "ext2", "ext3", "ext4", "xfs", "btrfs", "zfs", "vfat", "exfat", "f2fs", "bcachefs", "ntfs", "ntfs3",
})

#: Mount points under these are runtime or container plumbing, not storage
#: the owner manages (a pod's volume, a snap's image, a runtime directory).
SKIP_MOUNT_PREFIXES = (
    "/run", "/var/run", "/snap", "/var/snap", "/var/lib/kubelet", "/var/lib/rancher", "/var/lib/docker",
    "/var/lib/containers", "/proc", "/sys", "/dev",
)

#: hwmon chips that are graphics cards.
GPU_CHIPS = frozenset({"amdgpu", "radeon", "nouveau", "i915", "xe"})

#: Disk counter families, by the short name kept.
DISK_COUNTERS = {"node_disk_io_time_seconds_total": "io", "node_disk_read_bytes_total": "read",
                 "node_disk_written_bytes_total": "written"}
#: Block devices that are not whole physical disks.
_NOT_WHOLE = re.compile(r"^(loop|zram|ram|dm-|md|sr|fd)\d*|^nvme\d+n\d+p\d+$|^mmcblk\d+p\d+$|^[shvx]d[a-z]+\d+$")

#: ZFS pool states node_exporter reports, lower case.
POOL_STATES = ("online", "degraded", "faulted", "offline", "removed", "unavail", "suspended")

MAX_FILESYSTEMS = 64
MAX_POOLS = 16
MAX_DISKS = 64
MAX_TEXT = 160
#: Busy-share history: 15-minute buckets for a day, as the Proxmox nodes keep.
HISTORY_BUCKET_SECONDS = 900
HISTORY_BUCKETS = 96


def skipped_mount(mount: str) -> bool:
    """Whether a mount point is plumbing rather than storage.

    Args:
        mount: The mount point.

    Returns:
        bool: True under one of :data:`SKIP_MOUNT_PREFIXES`.
    """
    return any(mount == prefix or mount.startswith(prefix + "/") for prefix in SKIP_MOUNT_PREFIXES)


def _text(value: Any) -> str | None:
    """Bounded label text, or None when blank.

    Args:
        value: A label value.

    Returns:
        str | None: The trimmed text.
    """
    if not isinstance(value, str) or not value.strip():
        return None
    return value.strip()[:MAX_TEXT]


class Accumulator:
    """Collect one page's lines for these families, then shape them.

    ``collector/exporter.py`` hands over every sample of :data:`FAMILIES`
    as it parses the page (``add``), and asks for the result once
    (``finish``).
    """

    def __init__(self) -> None:
        """Start with nothing read."""
        self.status: dict[str, bool] = {}
        self.single: dict[str, float | None] = {}
        self.cpu: dict[str, dict[str, float]] = {}
        self.filesystems: dict[tuple[str, str, str], dict[str, float | None]] = {}
        self.pools: dict[str, str] = {}
        self.os: dict[str, str | None] = {}
        self.board: str | None = None
        self.disks: dict[str, bool | None] = {}
        self.chips: dict[str, str] = {}
        self.power: dict[str, dict[str, float | None]] = {}
        self.cpu_model: str | None = None
        self.cores: set[tuple[str, str]] = set()
        self.zfs: dict[str, dict[str, Any]] = {}
        self.io: dict[str, dict[str, float]] = {}

    def add(self, name: str, labels: dict[str, str], value: float | None) -> None:
        """Take one sample.

        Args:
            name: The family name (one of :data:`FAMILIES`).
            labels: Its labels, unescaped.
            value: Its value, or None when not a finite number.
        """
        if name == "node_scrape_collector_success":
            if labels.get("collector"):
                self.status[labels["collector"]] = value == 1
        elif name == "node_cpu_seconds_total":
            if labels.get("cpu") is not None and labels.get("mode") and value is not None:
                self.cpu.setdefault(labels["cpu"], {})[labels["mode"]] = value
        elif name.startswith("node_filesystem_"):
            key = (labels.get("mountpoint", ""), labels.get("device", ""), labels.get("fstype", ""))
            self.filesystems.setdefault(key, {})[name.removeprefix("node_filesystem_")] = value
        elif name == "node_zfs_zpool_state":
            pool, state = _text(labels.get("zpool")), labels.get("state")
            if pool and (pool in self.pools or len(self.pools) < MAX_POOLS):
                if state in POOL_STATES and value == 1:
                    self.pools[pool] = state
                else:
                    self.pools.setdefault(pool, "")
        elif name == "node_os_info":
            self.os["name"] = _text(labels.get("pretty_name")) or _text(labels.get("name"))
        elif name == "node_uname_info":
            self.os["kernel"] = _text(labels.get("release"))
            self.os["arch"] = _text(labels.get("machine"))
        elif name == "node_dmi_info":
            self.board = _board(labels)
        elif name == "node_disk_info":
            device = _text(labels.get("device"))
            if device and len(self.disks) < MAX_DISKS:
                rotational = labels.get("rotational")
                self.disks[device] = True if rotational == "1" else False if rotational == "0" else None
        elif name == "node_cpu_info":
            # Only with node_exporter's --collector.cpu.info flag.
            self.cpu_model = self.cpu_model or _text(labels.get("model_name"))
            if labels.get("core") is not None and len(self.cores) < 1024:
                self.cores.add((labels.get("package") or "", labels["core"]))
        elif name == "node_hwmon_chip_names":
            if labels.get("chip") and labels.get("chip_name"):
                self.chips[labels["chip"]] = labels["chip_name"]
        elif name in ("node_hwmon_power_average_watt", "node_hwmon_power_cap_watt"):
            if labels.get("chip"):
                part = "power_w" if name.endswith("average_watt") else "power_cap_w"
                self.power.setdefault(labels["chip"], {})[part] = value
        elif name in DISK_COUNTERS:
            device = _text(labels.get("device"))
            if device and value is not None and (device in self.io or len(self.io) < MAX_DISKS):
                self.io.setdefault(device, {})[DISK_COUNTERS[name]] = value
        elif name.startswith("zfs_pool_"):
            self._zfs(name.removeprefix("zfs_pool_"), labels, value)
        else:
            self.single[name] = value

    def _zfs(self, name: str, labels: dict[str, str], value: float | None) -> None:
        """Take one sample of the zfs textfile families.

        Args:
            name: The family name without ``zfs_pool_``.
            labels: Its labels.
            value: Its value.
        """
        pool = _text(labels.get("pool"))
        if not pool or (pool not in self.zfs and len(self.zfs) >= MAX_POOLS):
            return
        record = self.zfs.setdefault(pool, {"devices": {}, "scans": {}})
        if name == "info":
            if value == 1:
                record["health"] = (_text(labels.get("health")) or "").upper() or None
        elif name in ("device_info", "device_errors"):
            device = _text(labels.get("device"))
            if not device or (device not in record["devices"] and len(record["devices"]) >= MAX_POOL_DEVICES):
                return
            entry = record["devices"].setdefault(device, {})
            if name == "device_info":
                entry.update(vdev=_text(labels.get("vdev")), state=(_text(labels.get("state")) or "").upper() or None)
            elif labels.get("kind") in ("read", "write", "checksum"):
                entry[labels["kind"]] = _whole(value)
        elif name.startswith("scan_") and name != "scan_in_progress":
            kind = labels.get("kind") if labels.get("kind") in ("scrub", "resilver") else None
            if kind:
                record["scans"].setdefault(kind, {})[name.removeprefix("scan_")] = value
        else:
            record[name] = value

    def finish(self) -> dict:
        """Shape what was read into a block's parts (without times).

        Returns:
            dict: The parts listed in the module docstring, plus
                ``errors`` (collectors that reported failure) and
                ``cpu_counters``.
        """
        ok = self.status
        errors = sorted(name for name in COLLECTOR_PARTS if ok.get(name) is False)
        memory = None
        if ok.get("meminfo") and self.single.get("node_memory_MemTotal_bytes"):
            memory = {"total": _whole(self.single.get("node_memory_MemTotal_bytes")),
                      "available": _whole(self.single.get("node_memory_MemAvailable_bytes")),
                      "swap_total": _whole(self.single.get("node_memory_SwapTotal_bytes")),
                      "swap_free": _whole(self.single.get("node_memory_SwapFree_bytes"))}
        load = None
        if ok.get("loadavg"):
            values = [self.single.get(f"node_load{span}") for span in (1, 5, 15)]
            load = [round(value, 2) for value in values] if all(value is not None for value in values) else None
        cpus, counters = None, None
        if ok.get("cpu") and self.cpu:
            cpus = len(self.cpu)
            counters = {"idle": round(sum(modes.get("idle", 0.0) + modes.get("iowait", 0.0)
                                          for modes in self.cpu.values()), 2),
                        "total": round(sum(sum(modes.values()) for modes in self.cpu.values()), 2)}
        boot = self.single.get("node_boot_time_seconds") if ok.get("stat") else None
        now = self.single.get("node_time_seconds") if ok.get("time") else None
        uptime = int(now - boot) if boot and now and now >= boot else None
        filesystems = _filesystems(self.filesystems) if ok.get("filesystem") else None
        pools = _pools(self.pools if ok.get("zfs") else {}, filesystems or [], self.zfs)
        gpus = [{"chip": chip, "power_w": _round(parts.get("power_w")), "power_cap_w": _round(parts.get("power_cap_w"))}
                for chip, parts in sorted(self.power.items()) if self.chips.get(chip) in GPU_CHIPS]
        return {
            "errors": errors, "memory": memory, "load": load, "cpus": cpus, "cpu_counters": counters,
            "uptime_seconds": uptime, "boot_time": int(boot) if boot else None,
            "os": {key: self.os.get(key) for key in ("name", "kernel", "arch")}, "board": self.board,
            "cpu_model": self.cpu_model, "cores": len(self.cores) or None,
            "sockets": len({package for package, _core in self.cores}) or None,
            "filesystems": filesystems, "pools": pools,
            "disks": [{"device": device, "rotational": rotational} for device, rotational in sorted(self.disks.items())]
            if ok.get("diskstats") else None,
            "gpus": gpus,
            "disk_counters": _disk_counters(self.io, now) if ok.get("diskstats") is not False else None,
        }


def _disk_counters(io: dict[str, dict[str, float]], clock: float | None) -> dict | None:
    """Keep the whole disks' counters, for the next read's rates.

    Args:
        io: Counters by device.
        clock: ``node_time_seconds``, or None.

    Returns:
        dict | None: ``{"time", "devices"}``, or None without counters.
    """
    devices = {device: values for device, values in io.items() if len(values) == len(DISK_COUNTERS)}
    whole = {device: values for device, values in devices.items() if not _NOT_WHOLE.match(device)}
    chosen = whole or devices
    return {"time": clock, "devices": dict(sorted(chosen.items()))} if chosen else None


def _disk_io(previous: Any, counters: dict | None, seconds: float | None) -> dict | None:
    """Each disk's busy share and rates between two reads.

    Args:
        previous: The last read's ``disk_counters``.
        counters: This read's.
        seconds: Time between the reads, or None.

    Returns:
        dict | None: ``{device: {"busy", "read_bps", "write_bps"}}``, or
            None without two good reads. A device whose counters went
            backwards (a reboot) is left out.
    """
    if not isinstance(previous, dict) or not counters or not isinstance(previous.get("devices"), dict):
        return None
    if isinstance(previous.get("time"), (int, float)) and counters.get("time"):
        seconds = counters["time"] - previous["time"]
    if not seconds or seconds <= 0 or seconds > 3600:
        return None
    found = {}
    for device, now in counters["devices"].items():
        before = previous["devices"].get(device)
        if not isinstance(before, dict):
            continue
        try:
            deltas = {key: now[key] - float(before[key]) for key in ("io", "read", "written")}
        except (KeyError, TypeError, ValueError):
            continue
        if any(value < 0 for value in deltas.values()):
            continue
        found[device] = {"busy": round(min(1.0, deltas["io"] / seconds), 4),
                         "read_bps": int(deltas["read"] / seconds), "write_bps": int(deltas["written"] / seconds)}
    return found or None


def _whole(value: float | None) -> int | None:
    """A byte count as a whole number.

    Args:
        value: The reading.

    Returns:
        int | None: Rounded, or None when missing or negative.
    """
    return int(round(value)) if value is not None and value >= 0 else None


def _round(value: float | None) -> float | None:
    """A reading to one decimal place.

    Args:
        value: The reading.

    Returns:
        float | None: Rounded, or None.
    """
    return round(value, 1) if value is not None else None


def _board(labels: dict[str, str]) -> str | None:
    """Name the machine's board from ``node_dmi_info``, skipping vendor filler.

    Args:
        labels: The DMI labels.

    Returns:
        str | None: Such as ``Example Boards EB-570 Pro``, or None.
    """
    filler = ("default string", "to be filled by o.e.m.", "system product name", "system manufacturer",
              "system version", "not specified", "none", "")
    for vendor_key, name_key in (("system_vendor", "product_name"), ("board_vendor", "board_name")):
        vendor, name = (labels.get(vendor_key) or "").strip(), (labels.get(name_key) or "").strip()
        if name.lower() not in filler:
            if vendor.lower() not in filler:
                return f"{vendor} {name}"[:MAX_TEXT]
            return name[:MAX_TEXT]
    return None


def _filesystems(found: dict[tuple[str, str, str], dict[str, float | None]]) -> list[dict]:
    """Keep the filesystems that hold data, once per device.

    Args:
        found: Readings by ``(mount point, device, type)``.

    Returns:
        list[dict]: Filesystems sorted by mount point. A device mounted in
            several places (a bind mount) is kept at its shortest mount
            point.
    """
    by_device: dict[tuple[str, str], dict] = {}
    for (mount, device, fstype), parts in found.items():
        if fstype not in DATA_FSTYPES or not mount.startswith("/") or skipped_mount(mount):
            continue
        size, avail = parts.get("size_bytes"), parts.get("avail_bytes")
        if size is None or size <= 0:
            continue
        record = {"mount": mount[:MAX_TEXT], "device": device[:MAX_TEXT], "fstype": fstype,
                  "size": int(size), "avail": int(avail) if avail is not None and avail >= 0 else None,
                  "readonly": parts.get("readonly") == 1, "error": parts.get("device_error") == 1}
        key = (device, fstype)
        if key not in by_device or (len(mount), mount) < (len(by_device[key]["mount"]), by_device[key]["mount"]):
            by_device[key] = record
    return sorted(by_device.values(), key=lambda item: item["mount"])[:MAX_FILESYSTEMS]


def _pools(states: dict[str, str], filesystems: list[dict], textfile: dict[str, dict] | None = None) -> list[dict]:
    """Describe each ZFS pool: its state, and its space from mounted datasets.

    A pool the zfs textfile describes gets its real figures instead
    (:func:`_textfile_pool`).

    node_exporter does not report a pool's size. Each mounted dataset's
    filesystem size is what it holds plus the pool's free space, so the
    pool holds at least the sum of what its mounted datasets hold, and has
    their free space left (snapshots and unmounted datasets are not
    counted, hence ``estimated``).

    Args:
        states: State by pool name (blank when no state reads 1).
        filesystems: The machine's data filesystems.
        textfile: The zfs textfile's samples by pool, or None.

    Returns:
        list[dict]: Pools sorted by name.
    """
    pools = []
    textfile = textfile or {}
    for name in textfile:
        if name not in states and len(states) < MAX_POOLS:
            states = {**states, name: ""}
    for name, state in sorted(states.items()):
        datasets = [item for item in filesystems if item["fstype"] == "zfs"
                    and (item["device"] == name or item["device"].startswith(name + "/"))]
        free = max((item["avail"] or 0 for item in datasets), default=None)
        used = sum(max(0, item["size"] - (item["avail"] or 0)) for item in datasets) if datasets else None
        health = state.upper() if state else "UNKNOWN"
        pools.append({"name": name, "state": health, "health": health,
                      "size": used + free if used is not None and free is not None else None,
                      "alloc": used, "free": free, "estimated": True, "datasets": len(datasets)})
        if name in textfile:
            _textfile_pool(pools[-1], textfile[name])
    return pools


def _textfile_pool(pool: dict, record: dict) -> None:
    """Fill a pool from the zfs textfile's samples.

    Args:
        pool: The pool, updated in place.
        record: Its samples (``Accumulator._zfs``).
    """
    if pool["health"] == "UNKNOWN" and record.get("health"):
        pool["health"] = pool["state"] = record["health"]
    size, alloc, free = (_whole(record.get(key)) for key in ("size_bytes", "allocated_bytes", "free_bytes"))
    if size:
        pool.update(size=size, alloc=alloc, free=free if free is not None else size - (alloc or 0), estimated=False)
    frag = record.get("fragmentation_ratio")
    pool["frag"] = int(round(frag * 100)) if frag is not None and 0 <= frag <= 1 else None
    dedup = record.get("dedup_ratio")
    pool["dedup"] = round(dedup, 2) if dedup is not None and dedup > 0 else None
    vdevs, seen = [], set()
    for device, entry in sorted(record["devices"].items(), key=lambda item: (item[1].get("vdev") or "", item[0])):
        vdev = entry.get("vdev")
        grouped = bool(vdev) and vdev != device and vdev != pool["name"]
        if grouped and vdev not in seen:
            seen.add(vdev)
            vdevs.append({"name": vdev, "state": None, "depth": 0, "leaf": False, "read": None, "write": None,
                          "cksum": None})
        vdevs.append({"name": device, "state": entry.get("state"), "depth": 1 if grouped else 0, "leaf": True,
                      "read": entry.get("read"), "write": entry.get("write"), "cksum": entry.get("checksum")})
    for row in vdevs:
        if not row["leaf"]:
            members = [item for item in record["devices"].values() if item.get("vdev") == row["name"]]
            states = {item.get("state") for item in members}
            row["state"] = states.pop() if len(states) == 1 else "DEGRADED"
    pool["vdevs"] = vdevs
    errors = record.get("data_errors")
    pool["data_errors"] = None if errors is None else errors > 0
    if errors is not None:
        pool["errors"] = "Permanent data errors reported (zpool status -v)" if errors > 0 else "No known data errors"
    in_progress = record.get("scan_in_progress")
    pool["scan_in_progress"] = None if in_progress is None else in_progress == 1
    # The latest finished scan, scrub or resilver.
    finished = [(scan.get("end_timestamp_seconds") or 0, kind, scan) for kind, scan in record["scans"].items()]
    finished = [item for item in finished if item[0] > 0]
    pool.update(scan_kind=None, scan_end=None, scan_repaired=None, scan_errors=None)
    if finished:
        end, kind, scan = max(finished)
        when = datetime.fromtimestamp(end, timezone.utc)
        repaired, scan_errors = _whole(scan.get("repaired_bytes")), _whole(scan.get("errors"))
        pool.update(scan_kind=kind, scan_end=_iso(when), scan_repaired=repaired, scan_errors=scan_errors)
        pool["scan"] = (f"{kind} repaired {_short_bytes(repaired)} with {scan_errors if scan_errors is not None else '?'} "
                        f"errors on {when:%a %b %d %H:%M:%S %Y} UTC")
    if pool["scan_in_progress"]:
        pool["scan"] = f"{(pool['scan_kind'] or 'scrub')} in progress"


def _short_bytes(value: int | None) -> str:
    """A byte count the way zpool prints one (``0B``, ``128K``, ``1.50G``).

    Args:
        value: Bytes.

    Returns:
        str: The text (``?`` when unknown).
    """
    if value is None:
        return "?"
    for unit in ("B", "K", "M", "G", "T"):
        if value < 1024 or unit == "T":
            return f"{value}{unit}" if unit == "B" else f"{value:.3g}{unit}"
        value /= 1024
    return "?"


def _iso(now: datetime) -> str:
    """Format a time for storage.

    Args:
        now: An aware time.

    Returns:
        str: ISO 8601 in UTC.
    """
    return now.astimezone(timezone.utc).isoformat()


def _busy(previous: dict | None, counters: dict | None) -> float | None:
    """The CPU's busy share between two reads.

    Args:
        previous: The last read's ``cpu_counters``.
        counters: This read's.

    Returns:
        float | None: 0..1, or None without two good reads (or after a
            reboot reset the counters).
    """
    if not isinstance(previous, dict) or not counters:
        return None
    try:
        idle = counters["idle"] - float(previous["idle"])
        total = counters["total"] - float(previous["total"])
    except (KeyError, TypeError, ValueError):
        return None
    if total <= 0 or idle < 0 or idle > total:
        return None
    return round(1 - idle / total, 4)


def _history(previous: Any, now: datetime, cpu: float | None, memory: dict | None) -> list[dict]:
    """Add this read to the day's 15-minute history.

    Each bucket keeps the running mean of the reads in it (``n`` reads).

    Args:
        previous: The stored history.
        now: When the page was read.
        cpu: This read's busy share.
        memory: This read's memory part.

    Returns:
        list[dict]: At most :data:`HISTORY_BUCKETS` points, oldest first.
    """
    points = [dict(point) for point in previous if isinstance(point, dict) and isinstance(point.get("t"), int)] \
        if isinstance(previous, list) else []
    mem = None
    if memory and memory.get("total") and memory.get("available") is not None:
        mem = round(1 - memory["available"] / memory["total"], 4)
    if cpu is None and mem is None:
        return points[-HISTORY_BUCKETS:]
    stamp = int(now.timestamp())
    bucket = stamp - stamp % HISTORY_BUCKET_SECONDS
    if points and points[-1]["t"] == bucket:
        point = points[-1]
    else:
        point = {"t": bucket, "n": 0}
        points.append(point)
    count = int(point.get("n") or 0)
    for field, value in (("cpu", cpu), ("mem", mem)):
        if value is not None:
            old = point.get(field)
            point[field] = round(value if not isinstance(old, (int, float)) else (old * count + value) / (count + 1), 4)
    point["n"] = count + 1
    cutoff = bucket - (HISTORY_BUCKETS - 1) * HISTORY_BUCKET_SECONDS
    return [item for item in points if item["t"] >= cutoff][-HISTORY_BUCKETS:]


def fold(previous: dict | None, parts: dict, now: datetime) -> dict:
    """Make the stored block from a good page and the last block.

    Args:
        previous: The stored ``system`` block, or None.
        parts: ``Accumulator.finish()``'s result.
        now: When the page was read.

    Returns:
        dict: The new block (the input is not modified).
    """
    previous = previous if isinstance(previous, dict) else {}
    cpu = _busy(previous.get("cpu_counters"), parts.get("cpu_counters"))
    block = {key: value for key, value in parts.items()}
    elapsed = None
    try:
        elapsed = (now - datetime.fromisoformat(previous["sampled_at"])).total_seconds()
    except (KeyError, TypeError, ValueError):
        pass
    block.update(sampled_at=_iso(now), available=True, error=None, cpu=cpu,
                 disk_io=_disk_io(previous.get("disk_counters") if previous.get("available") is not False else None,
                                  parts.get("disk_counters"), elapsed),
                 history=_history(previous.get("history"), now, cpu, parts.get("memory")))
    if block.get("uptime_seconds") is None and block.get("boot_time"):
        # Without the time collector, the read time stands in for the clock.
        block["uptime_seconds"] = max(0, int(now.timestamp()) - block["boot_time"])
    return block


def fail(previous: dict | None, error: str) -> dict:
    """Mark the block unavailable after a failed read, keeping last known.

    Args:
        previous: The stored block, or None.
        error: A short failure kind.

    Returns:
        dict: The block, ``available`` false.
    """
    block = dict(previous) if isinstance(previous, dict) else {"sampled_at": None}
    block.update(available=False, error=error)
    return block
