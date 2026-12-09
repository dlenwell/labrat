# Copyright 2026 LabRat contributors
# SPDX-License-Identifier: Apache-2.0

"""Build the header's dropdown menus.

Locations lists every location and its rooms. Discovery, Cluster, and
Networks list their pages' tabs (owner: the header is dropdowns whose
entries are the pages' pill menus), and Cluster goes a level deeper:
Storage's sections and each node.
"""

from typing import Any

from flask import request, url_for
from sqlalchemy import func, select

from labrat.api.cluster import node_order
from labrat.discovery.models import DiscoveredDevice, DiscoverySource
from labrat.models import Room, Site

#: Tab labels by key. A tab missing here (one added to a page's views)
#: still shows, under its key capitalized.
CLUSTER_LABELS = {"summary": "Summary", "health": "Health", "compute": "Compute", "networks": "Networks",
                  "storage": "Storage", "nodes": "Nodes"}
NETWORK_LABELS = {"overview": "Overview", "zones": "Zones", "networks": "Networks",
                  "wifi": "Wi-Fi", "devices": "Devices", "clients": "Clients"}


def location_menu(db: Any) -> list[dict[str, Any]]:
    """Return locations with their rooms for the header's Locations menu.

    Names sort the way people read them (case-insensitive), matching the
    Locations page.

    Args:
        db: Open database session.

    Returns:
        list[dict[str, Any]]: One entry per site with ``id``, ``name``, and
            ``rooms`` (each with ``id`` and ``name``).
    """
    sites = list(db.scalars(select(Site).order_by(func.lower(Site.name), Site.id)))
    rooms: dict[int, list[dict[str, Any]]] = {}
    for room in db.scalars(select(Room).order_by(func.lower(Room.name), Room.id)):
        rooms.setdefault(room.site_id, []).append({"id": room.id, "name": room.name})
    return [{"id": site.id, "name": site.name, "rooms": rooms.get(site.id, [])} for site in sites]


def _item(label: str, href: str, current: bool = False, children: list | None = None) -> dict[str, Any]:
    """Return one menu entry.

    Args:
        label: Visible text.
        href: Where it goes.
        current: Whether it is the open page.
        children: Entries one level down, if any.

    Returns:
        dict[str, Any]: ``label``, ``href``, ``current``, and ``children``.
    """
    return {"label": label, "href": href, "current": current, "children": children or []}


def _proxmox_nodes(db: Any) -> tuple[list[tuple[str, str]], bool, bool]:
    """Read the Proxmox nodes' names and whether Ceph or ZFS is in use.

    Only the few JSON fields the menu needs are read, in SQLite, so a page
    does not parse whole telemetry records.

    Args:
        db: Open database session.

    Returns:
        tuple: ``(name, remote_id)`` pairs in node order, whether any
            cluster uses Ceph, and whether any node has a ZFS pool.
    """
    details = DiscoveredDevice.details_json
    rows = db.execute(
        select(DiscoveredDevice.name, DiscoveredDevice.remote_id,
               func.json_extract(details, "$.proxmox_cluster.uses_ceph"),
               func.json_array_length(func.json_extract(details, "$.proxmox_node.zfs")))
        .join(DiscoverySource, DiscoverySource.id == DiscoveredDevice.source_id)
        .where(DiscoverySource.kind == "proxmox", DiscoverySource.enabled.is_(True),
               func.json_extract(details, "$.platform") == "proxmox")
    ).all()
    nodes = sorted({(row[0] or row[1], row[1]) for row in rows}, key=lambda item: node_order(item[0]))
    return nodes, any(row[2] for row in rows), any(row[3] for row in rows)


def section_menus(db: Any) -> list[dict[str, Any]]:
    """Return the Discovery, Cluster, and Networks dropdowns.

    Args:
        db: Open database session.

    Returns:
        list[dict[str, Any]]: One menu per header item, in header order,
            each with ``key``, ``label``, ``href`` (the item's own page),
            ``current``, and ``items`` (see ``_item``).
    """
    from labrat.pages.private import CLUSTER_VIEWS, NETWORK_VIEWS

    endpoint = request.endpoint or ""
    args = request.view_args or {}
    discovery = [
        _item("Infrastructure", url_for("private.topology"), endpoint == "private.topology"),
        _item("Clients", url_for("private.discovery_clients"), endpoint == "private.discovery_clients"),
    ]

    on_cluster = endpoint == "private.cluster"
    view = args.get("view", "summary") if on_cluster else None
    nodes, ceph, zfs = _proxmox_nodes(db)
    sub = request.args.get("sub")
    cluster = []
    for key in CLUSTER_VIEWS:
        href = url_for("private.cluster") if key == "summary" else url_for("private.cluster", view=key)
        children: list[dict[str, Any]] = []
        if key == "storage":
            # The Storage entry itself is the Overview.
            here = view == "storage"
            if ceph:
                children.append(_item("Ceph", f"{href}?sub=ceph", here and sub == "ceph"))
            if zfs:
                children.append(_item("ZFS", f"{href}?sub=zfs", here and sub == "zfs"))
        elif key == "nodes":
            children = [_item(name, url_for("private.cluster", view="nodes", node=remote_id),
                              view == "nodes" and args.get("node") == remote_id) for name, remote_id in nodes]
        cluster.append(_item(CLUSTER_LABELS.get(key, key.capitalize()), href, view == key, children))

    on_networks = endpoint == "private.networks"
    networks = [_item(
        NETWORK_LABELS.get(key, key.capitalize()),
        url_for("private.networks") if key == "overview" else url_for("private.networks", view=key),
        on_networks and args.get("view", "overview") == key,
    ) for key in NETWORK_VIEWS]

    return [
        {"key": "discovery", "label": "Discovery", "href": url_for("private.topology"),
         "current": endpoint in ("private.topology", "private.discovery_clients"), "items": discovery},
        {"key": "cluster", "label": "Cluster", "href": url_for("private.cluster"), "current": on_cluster,
         "items": cluster},
        {"key": "networks", "label": "Networks", "href": url_for("private.networks"), "current": on_networks,
         "items": networks},
    ]
