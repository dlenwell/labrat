# Copyright 2026 LabRat contributors
# SPDX-License-Identifier: Apache-2.0

"""Check ZFS pool details from a node_exporter zfs textfile (collector/node_system.py, machine_health.py)."""

from datetime import datetime, timezone
from pathlib import Path
import unittest
from unittest.mock import patch

from sqlalchemy import select

import test_step4c as fixture
from labrat import linux_machines
from labrat.collector import exporter, smartctl
from labrat.collector.exporter_collection import collect_exporters
from labrat.discovery.models import DiscoverySource
from labrat.machine_health import pool_health

FIXTURES = Path(__file__).parent / "fixtures"
REAL_BATCH = exporter.run_batch
NOW = datetime(2026, 12, 3, 12, tzinfo=timezone.utc)


def node_page(extra=""):
    """The ZFS machine's node_exporter page with the textfile families.

    Args:
        extra: Lines added at the end (later samples win).

    Returns:
        str: The page.
    """
    return ((FIXTURES / "node_exporter/linux_zfs.prom").read_text(encoding="utf-8")
            + (FIXTURES / "zfs_textfile/mirror.prom").read_text(encoding="utf-8") + extra)


def pools(extra=""):
    """Parse the page's pools.

    Args:
        extra: Lines added at the end.

    Returns:
        list[dict]: Pools.
    """
    return exporter.parse(node_page(extra)).system["pools"]


class ParseTests(unittest.TestCase):
    """Real pool figures replace the estimate."""

    def test_mirror(self):
        pool, = pools()
        self.assertEqual((pool["name"], pool["health"], pool["estimated"], pool["size"], pool["alloc"], pool["free"],
                          pool["frag"], pool["dedup"]),
                         ("tank", "ONLINE", False, 23983097380864, 12413605273600, 11569492107264, 7, 1.0))
        self.assertEqual([(vdev["name"], vdev["depth"], vdev["leaf"], vdev["state"], vdev["cksum"]) for vdev in pool["vdevs"]],
                         [("mirror-0", 0, False, "ONLINE", None), ("sdb", 1, True, "ONLINE", 0), ("sdd", 1, True, "ONLINE", 0)])
        self.assertEqual((pool["scan_kind"], pool["scan_end"], pool["scan_repaired"], pool["scan_errors"],
                          pool["scan_in_progress"], pool["data_errors"], pool["errors"]),
                         ("scrub", "2026-11-09T13:56:30+00:00", 131072, 0, False, False, "No known data errors"))
        self.assertEqual(pool["scan"], "scrub repaired 128K with 0 errors on Mon Nov 09 13:56:30 2026 UTC")

    def test_without_textfile_the_estimate_stays(self):
        pool, = exporter.parse((FIXTURES / "node_exporter/linux_zfs.prom").read_text(encoding="utf-8")).system["pools"]
        self.assertTrue(pool["estimated"])
        self.assertNotIn("vdevs", pool)

    def test_textfile_alone_and_odd_values(self):
        text = "\n".join([
            'zfs_pool_info{pool="solo",health="degraded"} 1',
            'zfs_pool_device_info{pool="solo",vdev="nvme0n1",device="nvme0n1",state="FAULTED"} 1',
            'zfs_pool_device_info{pool="solo",vdev="mirror-1",device="sda",state="ONLINE"} 1',
            'zfs_pool_device_info{pool="solo",vdev="mirror-1",device="sdb",state="FAULTED"} 1',
            'zfs_pool_device_errors{pool="solo",device="sdb",kind="read"} 4',
            'zfs_pool_device_errors{pool="solo",device="sdb",kind="bogus"} 9',
            'zfs_pool_fragmentation_ratio{pool="solo"} 7',
            'zfs_pool_scan_in_progress{pool="solo"} 1',
            'zfs_pool_scan_end_timestamp_seconds{pool="solo",kind="other"} 5',
            'zfs_pool_data_errors{pool="solo"} 1',
            'zfs_pool_info{health="ONLINE"} 1',
            'node_scrape_collector_success{collector="hwmon"} 1',
        ])
        pool, = exporter.parse(text).system["pools"]
        self.assertEqual((pool["health"], pool["estimated"], pool["frag"], pool["scan"], pool["data_errors"]),
                         ("DEGRADED", True, None, "scrub in progress", True))
        self.assertEqual([(vdev["name"], vdev["depth"], vdev["state"], vdev["read"]) for vdev in pool["vdevs"]],
                         [("mirror-1", 0, "DEGRADED", None), ("sda", 1, "ONLINE", None), ("sdb", 1, "FAULTED", 4),
                          ("nvme0n1", 0, "FAULTED", None)])
        self.assertEqual({item["text"] for item in pool_health(pool, NOW)["reasons"]},
                         {"DEGRADED: a device is missing or faulted", "ZFS reports permanent data errors",
                          "sdb: 4 read errors"})


class HealthTests(unittest.TestCase):
    """Pool verdicts from the textfile's details."""

    def test_verdicts(self):
        pool, = pools()
        self.assertEqual(pool_health(pool, NOW), {"status": "ok", "reasons": []})
        self.assertEqual([item["text"] for item in pool_health(pool, datetime(2027, 1, 20, tzinfo=timezone.utc))["reasons"]],
                         ["no scrub in 71 days"])
        bad, = pools('zfs_pool_device_errors{device="sdd",kind="checksum",pool="tank"} 3\n'
                     'zfs_pool_scan_errors{kind="scrub",pool="tank"} 2\n')
        verdict = pool_health(bad, NOW)
        self.assertEqual((verdict["status"], [item["text"] for item in verdict["reasons"]]),
                         ("warning", ["sdd: 3 checksum errors", "last scrub found 2 errors"]))
        never = {**pool, "scan_end": None, "scan_kind": None}
        self.assertEqual(pool_health(never, NOW)["reasons"][0]["text"], "no scrub on record")
        self.assertEqual(pool_health({**pool, "data_errors": True}, NOW)["status"], "failing")


class MachineTests(unittest.TestCase):
    """The pool's mirror drives show as its members, not as unmounted."""

    setUp = fixture.Step4CTests.setUp

    def test_pool_members(self):
        config = {"integrations": {
            "node_exporter": {"lab": {"targets": ["http://192.0.2.10:9100"], "interval_seconds": 20}},
            "smartctl_exporter": {"lab": {"targets": ["http://192.0.2.10:9633"], "interval_seconds": 300}}}}
        with self.factory.begin() as db:
            for kind in ("node_exporter", "smartctl_exporter"):
                db.add(DiscoverySource(name=f"{kind}:lab", kind=kind, config_name="lab"))

        def fake_batch(targets, deadline, **kwargs):
            def fetcher(target, _deadline):
                if ":9100" in target.key:
                    return node_page(), None
                return (FIXTURES / "smartctl_exporter/ata.prom").read_text(encoding="utf-8"), None
            return REAL_BATCH(targets, deadline, fetcher=fetcher, parser=kwargs.get("parser"))

        with patch.object(exporter, "run_batch", fake_batch):
            collect_exporters(self.factory, config, 60)
            smartctl.collect(self.factory, config, 60)
        with self.factory() as db:
            machine, = linux_machines.machines(db)
            self.assertIsNotNone(db.scalar(select(DiscoverySource)))
        disks = {disk["device"]: disk for disk in machine["disks"]}
        self.assertEqual((disks["sdb"]["used"], disks["sdd"]["used"]), ("in pool tank (mirror-0)", "in pool tank (mirror-0)"))
        pool = machine["zfs"][0]
        self.assertIsNone(pool["status"])  # The estimate note is for pools without the textfile.
        self.assertEqual(machine["storage"][-1]["total"], 23983097380864)


if __name__ == "__main__":
    unittest.main()
