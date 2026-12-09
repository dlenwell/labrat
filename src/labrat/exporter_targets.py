# Copyright 2026 LabRat contributors
# SPDX-License-Identifier: Apache-2.0

"""Attach node_exporter readings to machines, for both ways in.

Proxmox-mode readings are already on their node's observation
(``node_sensors``). Standalone targets carry only identity evidence, so they
are matched here, when a page asks, against the topology's own machines
(``api/topology.py`` groups observations of one machine into one node):

- Eligible MACs (``collector/exporter.py`` ``eligible_mac``) that resolve to
  discovered physical ports: *positive* when every one that resolves points
  at the same single machine, *conflicting* when any points at two machines
  or two point at different ones.
- With no MAC evidence at all, the hostname, when exactly one machine has
  that (short, case-insensitive) name.
- A machine already read through Proxmox mode keeps those readings; of two
  standalone targets on one machine, an enabled source's wins, then the
  lowest target key.
- A disabled source's readings show as last known (unavailable), so they
  raise nothing.

Unmatched, ambiguous, and duplicate targets attach nothing and raise nothing;
Settings lists them with the reason (``target_report``). See
``planning/specs/node-exporter.md``.

Used by: api.cluster, api.topology, integrations, linux_machines.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from labrat.coerce import json_object, mac_address
from labrat.collector.exporter import cpu_temperature
from labrat.discovery.models import DiscoverySource, ExporterTarget


def _last_known(collectors: dict) -> dict:
    """Mark every collector block unavailable, keeping its readings and time.

    Args:
        collectors: A target's collector blocks.

    Returns:
        dict: Copies, ``available`` false, so pages show them as last known
            and raise nothing from them.
    """
    return {name: {**block, "available": False, "error": "collection disabled"}
            for name, block in collectors.items() if isinstance(block, dict)}


def sensor_view(state: dict, *, mode: str, source: DiscoverySource, device_remote_id: str) -> dict:
    """Shape one target's stored state for the pages.

    Args:
        state: The stored target state (``collector/exporter.py``).
        mode: ``proxmox`` or ``standalone``.
        source: The source that read it.
        device_remote_id: The ignore-rule identity: the node observation's
            remote ID (Proxmox mode) or the target key (standalone).

    Returns:
        dict: Collector blocks, cadence, the CPU reading, and identity.
    """
    collectors = state.get("collectors") if isinstance(state.get("collectors"), dict) else {}
    if not source.enabled:
        collectors = _last_known(collectors)
    return {
        "mode": mode, "source_id": source.id, "source": source.name, "device_remote_id": device_remote_id,
        "host": state.get("url_host"), "cadence_seconds": state.get("cadence_seconds"),
        "requested_at": state.get("requested_at"), "collectors": collectors, "cpu": cpu_temperature(collectors),
    }


def _short(name: Any) -> str | None:
    """A host or device name's short, lower-case form.

    Args:
        name: A name.

    Returns:
        str | None: Up to the first dot, lower-cased; None when blank.
    """
    if not isinstance(name, str) or not name.strip():
        return None
    return name.strip().split(".", 1)[0].lower()


def _match(identity: dict, macs: dict[str, set[str]], names: dict[str, set[str]]) -> tuple[str | None, str]:
    """Match a target's identity evidence to one machine.

    Args:
        identity: ``{"macs": [...], "nodename": ...}`` from the target's state.
        macs: Machines (topology node IDs) by normalized port MAC.
        names: Machines by short, lower-case name.

    Returns:
        tuple[str | None, str]: The machine's node ID or None, and the
            evidence kind or reason (``mac``, ``hostname``, ``ambiguous``,
            ``unmatched``).
    """
    found: set[str] = set()
    for raw in identity.get("macs") or []:
        owners = macs.get(mac_address(raw) or "", set())
        if len(owners) > 1:
            return None, "ambiguous"
        found |= owners
    if len(found) > 1:
        return None, "ambiguous"
    if found:
        return next(iter(found)), "mac"
    candidates = names.get(_short(identity.get("nodename")) or "", set())
    if len(candidates) == 1:
        return next(iter(candidates)), "hostname"
    return None, "ambiguous" if candidates else "unmatched"


def attach(db: Session, nodes: dict[str, dict], node_by_observation: dict[int, str],
           observations: list) -> list[dict]:
    """Give each machine its ``sensors``, and report every standalone target.

    Args:
        db: Open read session.
        nodes: Topology nodes by node ID (with ``ports``, ``name``).
        node_by_observation: Node ID by observation ID.
        observations: The topology's ``DiscoveredDevice`` rows.

    Returns:
        list[dict]: One report per standalone target: source, target key,
            matched node ID or None, and the evidence or reason.
    """
    sources = {source.id: source for source in db.scalars(select(DiscoverySource))}
    for node in nodes.values():
        node["sensors"] = []
    covered: set[str] = set()
    for observed in observations:
        state = json_object(observed.details_json).get("node_sensors")
        node_id = node_by_observation.get(observed.id)
        source = sources.get(observed.source_id)
        if isinstance(state, dict) and node_id in nodes and source is not None:
            nodes[node_id]["sensors"].append(
                sensor_view(state, mode="proxmox", source=source, device_remote_id=observed.remote_id))
            if source.enabled:
                covered.add(node_id)
    macs: dict[str, set[str]] = {}
    names: dict[str, set[str]] = {}
    for node_id, node in nodes.items():
        for port in node.get("ports") or []:
            if (mac := mac_address(port.get("mac"))) is not None:
                macs.setdefault(mac, set()).add(node_id)
        if (short := _short(node.get("name"))) is not None:
            names.setdefault(short, set()).add(node_id)
    reports, claimed = [], {}
    # Enabled sources claim machines first; then the lowest target key.
    rows = sorted(db.scalars(select(ExporterTarget)), key=lambda row: (
        not getattr(sources.get(row.source_id), "enabled", False), row.target_key, row.source_id))
    for row in rows:
        source = sources.get(row.source_id)
        if source is None or source.kind != "node_exporter":
            continue  # smartctl_exporter targets carry no identity (linux_machines.py pairs them by host).
        state = json_object(row.state_json)
        node_id, reason = _match(state.get("identity") or {}, macs, names)
        if node_id is not None and (node_id in covered or node_id in claimed):
            reason = "duplicate"
        elif node_id is not None:
            claimed[node_id] = row.target_key
            nodes[node_id]["sensors"].append(
                sensor_view(state, mode="standalone", source=source, device_remote_id=row.target_key))
        reports.append({"source_id": row.source_id, "target_key": row.target_key,
                        "node_id": node_id if reason in ("mac", "hostname") else None,
                        "node_name": nodes[node_id]["name"] if node_id in nodes else None,
                        "reason": reason, "state": state})
    return reports


def target_report(db: Session) -> list[dict]:
    """Match every standalone target against the current topology.

    Args:
        db: Open read session.

    Returns:
        list[dict]: As ``attach`` returns.
    """
    from labrat.api.topology import _TopologyGraph
    graph = _TopologyGraph(db)
    graph.group_nodes()
    graph.attach_ports()
    return attach(db, graph.grouped_nodes, graph.node_by_observation, graph.observations)
