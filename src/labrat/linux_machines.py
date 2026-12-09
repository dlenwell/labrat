# Copyright 2026 LabRat contributors
# SPDX-License-Identifier: Apache-2.0

"""Show plain Linux machines on the Cluster page from their exporters alone.

A machine here is one host read by a standalone ``node_exporter`` target,
a ``smartctl_exporter`` target, an ``nvidia_gpu_exporter`` target, or any
of them together: targets pair by the host in their URLs
(``http://192.0.2.10:9100``, ``http://192.0.2.10:9633``, and
``http://192.0.2.10:9835`` are one machine). No discovery source is needed. A machine is named after the
machine discovery already knows it as when its node_exporter evidence
matches one (``labrat/exporter_targets.py``), otherwise by its
node_exporter hostname, otherwise by its host.

Each machine is shaped like a Proxmox node view (``api/cluster.py``), so the
Cluster page's node cards, node screen, drive shelves, and ZFS cards draw it,
and carries the Linux-only parts (filesystems, GPUs, the operating system)
and its health verdict (``labrat/machine_health.py``). The machines form one
extra source, ``{"kind": "linux"}``, after the Proxmox ones.

Every machine shows once. A host whose node_exporter reads a node of an
enabled Proxmox source, or a machine another target already reads
(``duplicate``), is left out with its drive and graphics-card exporters: the
node_exporter readings are already on that machine. A turned-off integration
shows nothing.

Used by: api.cluster, integrations.
"""

from __future__ import annotations

from datetime import datetime, timezone
import re
from typing import Any
from urllib.parse import urlsplit

from sqlalchemy import select
from sqlalchemy.orm import Session

from labrat.coerce import json_object
from labrat.collector import exporter
from labrat.collector.nvidia import KIND as GPU_KIND
from labrat.collector.smartctl import KIND as SMART_KIND
from labrat.discovery.models import DiscoverySource, ExporterTarget
from labrat.exporter_targets import attach, sensor_view
from labrat.machine_health import machine_health

SOURCE_ID = "linux"
SOURCE_NAME = "Linux machines"
#: What node_exporter cannot say about a ZFS pool.
POOL_NOTE = ("State from node_exporter; space estimated from the mounted datasets. "
             "node_exporter does not report the pool's drives, errors, or scrubs.")
#: Mount points that make the drive they live on the boot drive.
BOOT_MOUNTS = ("/", "/boot", "/boot/efi")
_PARTITION = re.compile(r"^(?:/dev/)?(nvme\d+)n\d+(?:p\d+)?$|^(?:/dev/)?(mmcblk\d+)(?:p\d+)?$|"
                        r"^(?:/dev/)?([shvx]d[a-z]+)\d*$")


def base_device(name: str) -> str | None:
    """The drive a block device or partition belongs to, as smartctl names it.

    Args:
        name: Such as ``/dev/sdc2``, ``nvme0n1p2``, or ``mmcblk0p1``.

    Returns:
        str | None: ``sdc``, ``nvme0``, ``mmcblk0``; None for anything else
            (a ZFS dataset, an LVM volume).
    """
    match = _PARTITION.match(name or "")
    return next((group for group in match.groups() if group), None) if match else None


def _host(key: str) -> str:
    """The host a target key reads.

    Args:
        key: A target key (``exporter.target_key``).

    Returns:
        str: The lower-case host name or address.
    """
    return (urlsplit(key).hostname or key).lower()


def _current(block: Any, cadence: Any, now: datetime) -> bool:
    """Whether a stored block is current.

    Args:
        block: The block (``sampled_at``, ``available``).
        cadence: The target's cadence in seconds.
        now: The time to judge at.

    Returns:
        bool: As ``exporter.block_current``.
    """
    return isinstance(block, dict) and exporter.block_current(
        block, cadence if isinstance(cadence, int) else None, now)


def _drives(state: dict | None, system: dict, filesystems: list[dict], pools: list[dict] | None = None) -> list[dict]:
    """A machine's drives from smartctl_exporter, with their roles.

    A drive holding ``/``, ``/boot``, or ``/boot/efi`` is the boot drive;
    ``used`` names the mount points on it, or the ZFS pool (and vdev) it is
    a member of, matched by device name (the zfs textfile's
    ``zfs_pool_device_info``). When smartctl could not tell a
    drive's kind, the kernel's rotational flag (node_exporter) does.

    Args:
        state: The smartctl target's stored state, or None.
        system: The node_exporter ``system`` block (may be empty).
        filesystems: The machine's filesystems.
        pools: Its ZFS pools (``vdevs``), or None.

    Returns:
        list[dict]: Drive records, the shape of Proxmox disk records.
    """
    smart = (state or {}).get("smart")
    if not isinstance(smart, dict):
        return []
    mounts: dict[str, list[str]] = {}
    for item in filesystems:
        drive = base_device(item.get("device") or "")
        if drive:
            mounts.setdefault(drive, []).append(item["mount"])
    members: dict[str, str] = {}
    for pool in pools or []:
        group = None
        for vdev in pool.get("vdevs") or []:
            if not vdev.get("leaf"):
                group = vdev.get("name") if vdev.get("depth") == 0 else group
                continue
            drive = base_device(str(vdev.get("name") or "").removesuffix("-part1"))
            if drive:
                where = f"in pool {pool['name']}" + (f" ({group})" if group and vdev.get("depth") else "")
                members.setdefault(drive, where)
    # Live I/O (node_exporter diskstats), by the drive smartctl names.
    current_io = system.get("available") is True
    io = {base_device(name) or name: value for name, value in (system.get("disk_io") or {}).items()
          if isinstance(value, dict)}
    rotational = {base_device(disk.get("device") or ""): disk.get("rotational")
                  for disk in system.get("disks") or [] if isinstance(disk, dict)}
    drives = []
    for raw in smart.get("drives") or []:
        if not isinstance(raw, dict) or not raw.get("device"):
            continue
        disk = {**raw, "smart": dict(raw.get("smart") or {}), "osds": []}
        on = mounts.get(disk["device"], [])
        disk["boot"] = any(mount in BOOT_MOUNTS for mount in on)
        disk["used"] = ", ".join([*([members[disk["device"]]] if disk["device"] in members else []), *on]) \
            or "not mounted"
        disk["io"] = io.get(disk["device"]) if current_io else None
        if not disk.get("type") and rotational.get(disk["device"]) is not None:
            disk["type"] = "hdd" if rotational[disk["device"]] else "ssd"
        drives.append(disk)
    return drives


def _io_total(system: dict) -> dict | None:
    """The machine's whole-disk I/O between its last two reads.

    Args:
        system: The node_exporter ``system`` block.

    Returns:
        dict | None: ``busy`` (the busiest disk's share), ``read_bps``,
            ``write_bps`` (summed), and ``disks``; None without rates.
    """
    rates = [value for value in (system.get("disk_io") or {}).values() if isinstance(value, dict)]
    if not rates:
        return None
    return {"busy": max(item.get("busy") or 0 for item in rates),
            "read_bps": sum(item.get("read_bps") or 0 for item in rates),
            "write_bps": sum(item.get("write_bps") or 0 for item in rates), "disks": len(rates)}


def _gpus(sensors: list[dict], system: dict, nvidia: list[dict] | None = None, nvidia_current: bool = False) -> list[dict]:
    """Each graphics card: hwmon chips (AMD and others), then NVIDIA cards.

    Cards are numbered together (``GPU 1``, ``GPU 2``) when there are
    several. hwmon cards carry ``vendor`` None; NVIDIA cards (from
    nvidia_gpu_exporter) carry ``vendor`` ``nvidia``, ``model``,
    ``temperature``, and the card record's other keys, with ``current``
    saying whether their reading is current.

    Args:
        sensors: The machine's sensor views.
        system: The ``system`` block (GPU power by chip).
        nvidia: Card records (``collector/nvidia.py``), or None.
        nvidia_current: Whether those records are current.

    Returns:
        list[dict]: ``name``, ``chip``, ``edge``, ``hotspot``, ``memory``
            (°C), ``fan_rpm``, ``power_w``, ``power_cap_w`` (hwmon); NVIDIA
            cards add their own keys.
    """
    found: dict[str, dict] = {}
    for view in sensors:
        hwmon = (view.get("collectors") or {}).get("hwmon") or {}
        for reading in hwmon.get("readings") or []:
            if reading.get("role") != "gpu":
                continue
            gpu = found.setdefault(reading["chip"], {"chip": reading["chip"], "edge": None, "hotspot": None,
                                                     "memory": None, "fan_rpm": None})
            raw = str(reading.get("label") or "")
            label = raw.split(" ", 2)[-1] if raw.startswith("GPU") else raw
            if reading.get("kind") == "fan":
                gpu["fan_rpm"] = reading.get("value")
            elif label in ("edge", "junction", "mem"):
                gpu[{"edge": "edge", "junction": "hotspot", "mem": "memory"}[label]] = reading.get("value")
    power = {item.get("chip"): item for item in system.get("gpus") or [] if isinstance(item, dict)}
    gpus = []
    for chip in sorted(set(found) | set(power)):
        gpu = found.get(chip) or {"chip": chip, "edge": None, "hotspot": None, "memory": None, "fan_rpm": None}
        gpu.update(vendor=None, power_w=(power.get(chip) or {}).get("power_w"),
                   power_cap_w=(power.get(chip) or {}).get("power_cap_w"))
        gpus.append(gpu)
    for card in nvidia or []:
        if isinstance(card, dict):
            gpus.append({**card, "vendor": "nvidia", "chip": f"nvidia{card.get('index') if card.get('index') is not None else len(gpus)}",
                         "model": card.get("name"), "temperature": card.get("temperature_c"),
                         "memory": card.get("memory_temperature_c"), "edge": None, "hotspot": None,
                         "power_cap_w": card.get("power_limit_w"), "current": nvidia_current})
    for index, gpu in enumerate(gpus):
        gpu["name"] = f"GPU {index + 1}" if len(gpus) > 1 else "GPU"
    return gpus


def _storage(name: str, filesystems: list[dict], pools: list[dict]) -> list[dict]:
    """The machine's storage as the Cluster page's pool rows.

    Each non-ZFS filesystem is one row and each ZFS pool one row (its
    datasets share the pool's free space, so they are not counted apart).
    Rows are named after the machine, so two machines' ``/`` stay apart.

    Args:
        name: The machine's name.
        filesystems: The machine's filesystems.
        pools: Its ZFS pools.

    Returns:
        list[dict]: ``storage``, ``type``, ``total``, ``used``, ``shared``.
    """
    rows = [{"storage": f"{name} {item['mount']}", "type": item["fstype"], "total": item["size"],
             "used": item["size"] - (item["avail"] or 0), "shared": False}
            for item in filesystems if item.get("fstype") != "zfs" and item.get("size")]
    rows += [{"storage": f"{name} {pool['name']}", "type": "zfspool", "total": pool["size"], "used": pool["alloc"] or 0,
              "shared": False} for pool in pools if pool.get("size")]
    return rows


def machine_view(name: str, host: str, node: tuple[DiscoverySource, ExporterTarget] | None,
                 smart: tuple[DiscoverySource, ExporterTarget] | None, now: datetime,
                 matched: dict | None = None, gpu: tuple[DiscoverySource, ExporterTarget] | None = None) -> dict:
    """Build one machine's node view.

    Without a node_exporter, the machine's status follows its drive
    exporter, else its graphics-card exporter.

    Args:
        name: The machine's name.
        host: The host its exporters share.
        node: Its node_exporter source and target row, or None.
        smart: Its smartctl_exporter source and target row, or None.
        now: The time to judge freshness at.
        matched: ``{"name", "reason"}`` when its node_exporter evidence
            matched a machine discovery knows, else None.
        gpu: Its nvidia_gpu_exporter source and target row, or None.

    Returns:
        dict: The view (Proxmox node keys, plus ``kind``, ``host``, ``os``,
            ``board``, ``filesystems``, ``gpus``, ``exporters``, ``health``).
    """
    state = json_object(node[1].state_json) if node else {}
    smart_state = json_object(smart[1].state_json) if smart else None
    enabled = bool(node and node[0].enabled)
    system = state.get("system") if isinstance(state.get("system"), dict) else {}
    current = enabled and _current(system, state.get("cadence_seconds"), now)
    sensors = [sensor_view(state, mode="standalone", source=node[0], device_remote_id=node[1].target_key)] if node else []
    filesystems = [dict(item) for item in system.get("filesystems") or [] if isinstance(item, dict)]
    # node_exporter reports a pool's state only: say so where the pool views
    # would show `zpool status` text.
    pools = [{**item, "status": item.get("status") or (POOL_NOTE if item.get("estimated", True) else None)}
             for item in system.get("pools") or [] if isinstance(item, dict)]
    drives = _drives(smart_state, system, filesystems, pools)
    smart_block = (smart_state or {}).get("smart") if isinstance((smart_state or {}).get("smart"), dict) else {}
    drives_current = None
    if smart:
        drives_current = bool(smart[0].enabled) and _current(smart_block, smart_state.get("cadence_seconds"), now)
    gpu_state = json_object(gpu[1].state_json) if gpu else None
    gpu_block = (gpu_state or {}).get("gpus") if isinstance((gpu_state or {}).get("gpus"), dict) else {}
    gpus_current = None
    if gpu:
        gpus_current = bool(gpu[0].enabled) and _current(gpu_block, gpu_state.get("cadence_seconds"), now)
    cards = [dict(card) for card in gpu_block.get("cards") or [] if isinstance(card, dict)]
    # Without node_exporter, the first other exporter stands for the machine.
    lead = "node" if node else "smart" if smart else "gpu"
    lead_block = {"node": system, "smart": smart_block, "gpu": gpu_block}[lead]
    lead_current = {"node": current, "smart": bool(drives_current), "gpu": bool(gpus_current)}[lead]
    memory = system.get("memory") if isinstance(system.get("memory"), dict) else None
    health = machine_health(
        current=lead_current, last_read=lead_block.get("sampled_at"),
        drives=drives, pools=pools, filesystems=filesystems, sensors=sensors, memory=memory if current else None,
        drives_current=drives_current if lead != "smart" else None, drives_read=smart_block.get("sampled_at"),
        gpus=cards, gpus_current=gpus_current if lead != "gpu" else None, gpus_read=gpu_block.get("sampled_at"),
        error=lead_block.get("error") or None, now=now, source={"node": "node_exporter", "smart": "smartctl_exporter",
                                                                "gpu": "nvidia_gpu_exporter"}[lead])
    root = next((item for item in filesystems if item["mount"] == "/"), None)
    os_info = system.get("os") if isinstance(system.get("os"), dict) else {}
    total = (memory or {}).get("total")
    available = (memory or {}).get("available")
    swap_total = (memory or {}).get("swap_total")
    swap_free = (memory or {}).get("swap_free")
    sampled = system.get("sampled_at") or smart_block.get("sampled_at") or gpu_block.get("sampled_at")
    tried = sampled or lead_block.get("error")
    status = "online" if lead_current else "unreachable" if tried else "unknown"
    return {
        "id": f"{SOURCE_ID}:{host}", "kind": "linux", "name": name, "remote_id": name, "host": host,
        "status": status, "available": current, "sampled_at": sampled, "live_at": None,
        "cpu": system.get("cpu") if current else None, "maxcpu": system.get("cpus"), "threads": system.get("cpus"),
        "cores": system.get("cores"), "sockets": system.get("sockets"), "cpu_model": system.get("cpu_model"),
        "mem": total - available if total and available is not None else None, "maxmem": total,
        "swap_used": swap_total - swap_free if swap_total and swap_free is not None else 0, "swap_total": swap_total,
        "rootfs_used": root["size"] - (root["avail"] or 0) if root else None, "rootfs_total": root["size"] if root else None,
        "uptime": system.get("uptime_seconds") if current else None, "loadavg": system.get("load") if current else None,
        "history": [{"t": point["t"], "cpu": point.get("cpu"), "mem": point.get("mem")}
                    for point in system.get("history") or [] if isinstance(point, dict) and "t" in point],
        "disk_io": _io_total(system) if current else None,
        "storage": _storage(name, filesystems, pools), "zfs": pools, "disks": drives if smart else None,
        "os": os_info.get("name"), "kernel": os_info.get("kernel"), "arch": os_info.get("arch"),
        "board": system.get("board"), "filesystems": filesystems,
        "gpus": _gpus(sensors, system, cards, bool(gpus_current)),
        "pve_version": None, "pci": None, "certificates": None, "services": None, "versions": None,
        "errors": system.get("errors") or [], "nics": [], "bonds": [], "sensors": sensors,
        "matched": matched,
        "exporters": {
            "node": {"target": node[1].target_key, "source": node[0].name, "current": current,
                     "read_at": system.get("sampled_at"), "error": system.get("error"),
                     "requested_at": state.get("requested_at")} if node else None,
            "smart": {"target": smart[1].target_key, "source": smart[0].name, "current": drives_current,
                      "read_at": smart_block.get("sampled_at"), "error": smart_block.get("error"),
                      "requested_at": smart_state.get("requested_at"),
                      "version": (smart_block.get("exporter") or {}).get("version")} if smart else None,
            "gpu": {"target": gpu[1].target_key, "source": gpu[0].name, "current": gpus_current,
                    "read_at": gpu_block.get("sampled_at"), "error": gpu_block.get("error"),
                    "requested_at": gpu_state.get("requested_at"),
                    "version": (gpu_block.get("exporter") or {}).get("version")} if gpu else None,
        },
        "health": health,
    }


def _matches(db: Session) -> tuple[dict[tuple[int, str], dict], set[str]]:
    """Match the node_exporter targets, and find the machines Proxmox reads.

    Args:
        db: Open read session.

    Returns:
        tuple: Each node_exporter target's report (``exporter_targets.attach``)
            by source ID and target key, and the topology node IDs of the
            nodes an enabled Proxmox source reads (the Cluster page's Proxmox
            nodes).
    """
    from labrat.api.topology import _TopologyGraph
    graph = _TopologyGraph(db)
    graph.group_nodes()
    graph.attach_ports()
    reports = attach(db, graph.grouped_nodes, graph.node_by_observation, graph.observations)
    proxmox = set(db.scalars(select(DiscoverySource.id).where(
        DiscoverySource.kind == "proxmox", DiscoverySource.enabled.is_(True))))
    nodes = {graph.node_by_observation[observed.id] for observed in graph.observations
             if observed.source_id in proxmox and json_object(observed.details_json).get("platform") == "proxmox"}
    return {(report["source_id"], report["target_key"]): report for report in reports}, nodes


def machines(db: Session, now: datetime | None = None, left_out: dict[str, str] | None = None) -> list[dict]:
    """Every plain Linux machine an enabled exporter integration reads.

    Args:
        db: Open read session.
        now: The time to judge freshness at (tests).
        left_out: When given, filled with why a target's machine is not
            among them (safe text for Settings), by target key, for every
            target of a left-out host.

    Returns:
        list[dict]: Machine views, in node order (``api.cluster.node_order``).
    """
    from labrat.api.cluster import node_order
    now = now or datetime.now(timezone.utc)
    sources = {source.id: source for source in db.scalars(select(DiscoverySource).where(
        DiscoverySource.kind.in_(("node_exporter", SMART_KIND, GPU_KIND))))}
    if not any(source.enabled for source in sources.values()):
        return []
    # Enabled sources first, then the lowest target key: the order in which
    # exporter_targets.attach lets targets claim machines.
    rows = sorted(db.scalars(select(ExporterTarget).where(ExporterTarget.source_id.in_(sources))),
                  key=lambda row: (not sources[row.source_id].enabled, row.target_key, row.source_id))
    if not rows:
        return []
    reports, proxmox = _matches(db)
    hosts: dict[str, dict[str, Any]] = {}
    for row in rows:
        source = sources[row.source_id]
        slot = {"node_exporter": "node", SMART_KIND: "smart", GPU_KIND: "gpu"}[source.kind]
        entry = hosts.setdefault(_host(row.target_key), {"targets": []})
        entry["targets"].append(row.target_key)
        if slot == "node":
            # Which machine the host is, even by a turned-off source's last
            # reading: a Proxmox node's drives must not come back as a machine
            # of their own when its node_exporter integration is turned off.
            entry.setdefault("identity", reports.get((source.id, row.target_key)))
        if source.enabled:
            entry.setdefault(slot, (source, row))
    views, names = [], set()
    for host, entry in hosts.items():
        identity = entry.get("identity") or {}
        reason = ("Not shown: this machine is already read another way" if identity.get("reason") == "duplicate"
                  else f"Not shown: this host is the Proxmox node {identity.get('node_name')}"
                  if identity.get("node_id") in proxmox else None)
        if reason is not None:
            if left_out is not None:
                left_out.update(dict.fromkeys(entry["targets"], reason))
            continue
        node = entry.get("node")
        if not (node or entry.get("smart") or entry.get("gpu")):
            continue  # Every integration reading this host is turned off.
        state = json_object(node[1].state_json) if node else {}
        report = identity if node else None
        matched = {"name": report["node_name"], "reason": report["reason"]} \
            if report and report.get("node_id") and report.get("node_name") else None
        nodename = ((state.get("identity") or {}).get("nodename") if isinstance(state.get("identity"), dict) else None)
        name = (matched or {}).get("name") or (nodename if isinstance(nodename, str) and nodename.strip() else None) or host
        if name.lower() in names:
            name = f"{name} ({host})"
        names.add(name.lower())
        views.append(machine_view(name, host, node, entry.get("smart"), now, matched, entry.get("gpu")))
    return sorted(views, key=lambda view: node_order(view["name"]))


def source_view(db: Session, now: datetime | None = None) -> dict | None:
    """The Linux machines as one Cluster page source.

    Args:
        db: Open read session.
        now: The time to judge freshness at (tests).

    Returns:
        dict | None: A source view (``api/cluster.py``'s shape, no guests or
            networks), or None when no exporter target is stored.
    """
    nodes = machines(db, now)
    if not nodes:
        return None
    stamps = [node["sampled_at"] for node in nodes if node["sampled_at"]]
    return {"id": SOURCE_ID, "kind": "linux", "name": SOURCE_NAME, "last_success_at": max(stamps) if stamps else None,
            "cluster": None, "nodes": nodes, "guests": [], "networks": []}
