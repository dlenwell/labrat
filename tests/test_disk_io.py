# Copyright 2026 LabRat contributors
# SPDX-License-Identifier: Apache-2.0

"""Check each drive's live I/O from node_exporter's diskstats counters (collector/node_system.py, linux_machines.py)."""

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import unittest
from unittest.mock import patch

import test_step4c as fixture
from labrat import linux_machines
from labrat.collector import exporter, node_system, smartctl
from labrat.collector.exporter_collection import collect_exporters
from labrat.discovery.models import DiscoverySource, ExporterTarget

FIXTURES = Path(__file__).parent / "fixtures"
REAL_BATCH = exporter.run_batch
T0 = datetime(2026, 12, 3, 12, tzinfo=timezone.utc)


def system(name):
    """The parsed ``system`` parts of a fixture page.

    Args:
        name: The page under ``tests/fixtures/node_exporter``.

    Returns:
        dict: ``Accumulator.finish()``'s result.
    """
    return exporter.parse((FIXTURES / "node_exporter" / name).read_text(encoding="utf-8")).system


class CounterTests(unittest.TestCase):
    """Rates between two real reads of the same machine."""

    def test_two_reads(self):
        first = node_system.fold(None, system("diskstats_read1.prom"), T0)
        self.assertIsNone(first["disk_io"])  # One read has no rates.
        self.assertEqual(sorted(first["disk_counters"]["devices"]), ["sda", "sdb", "sdc", "sdd"])
        second = node_system.fold(first, system("diskstats_read2.prom"), T0 + timedelta(seconds=30))
        io = second["disk_io"]
        seconds = second["disk_counters"]["time"] - first["disk_counters"]["time"]  # The machine's own clock wins.
        self.assertAlmostEqual(io["sdb"]["busy"], round((2472.748 - 2470.991) / seconds, 4))
        self.assertEqual(io["sdb"]["read_bps"], int((4.1393987584e10 - 4.1363054592e10) / seconds))
        self.assertEqual(io["sda"], {"busy": 0.0, "read_bps": 0, "write_bps": 0})
        self.assertTrue(0 < io["sdc"]["busy"] < io["sdb"]["busy"] <= 1)

    def test_whole_disks_resets_and_failures(self):
        lines = [
            'node_scrape_collector_success{collector="diskstats"} 1',
            *(f'node_disk_{family}{{device="{device}"}} {value}' for device in ("nvme0n1", "nvme0n1p1", "loop0", "dm-0")
              for family, value in (("io_time_seconds_total", 10), ("read_bytes_total", 100), ("written_bytes_total", 5))),
            'node_disk_io_time_seconds_total{device="sdz"} 1',  # Incomplete: left out.
        ]
        parts = exporter.parse("\n".join(lines)).system
        self.assertEqual(list(parts["disk_counters"]["devices"]), ["nvme0n1"])
        only_dm = exporter.parse("\n".join(line for line in lines if "nvme" not in line)).system
        self.assertEqual(sorted(only_dm["disk_counters"]["devices"]), ["dm-0", "loop0"])
        first = node_system.fold(None, parts, T0)
        reset = {"time": None, "devices": {"nvme0n1": {"io": 1, "read": 1, "written": 1}}}
        self.assertIsNone(node_system.fold(first, {**parts, "disk_counters": reset}, T0 + timedelta(seconds=20))["disk_io"])
        failed = node_system.fail(first, "timeout")
        self.assertIsNone(node_system.fold(failed, parts, T0 + timedelta(seconds=20))["disk_io"])
        self.assertIsNone(node_system.fold(first, parts, T0 + timedelta(hours=2))["disk_io"])  # Too far apart.
        steady = node_system.fold(first, parts, T0 + timedelta(seconds=20))["disk_io"]
        self.assertEqual(steady, {"nvme0n1": {"busy": 0.0, "read_bps": 0, "write_bps": 0}})
        self.assertIsNone(exporter.parse('node_scrape_collector_success{collector="diskstats"} 0').system["disk_counters"])


class MachineTests(unittest.TestCase):
    """smartctl drives carry their own I/O; the machine carries the total."""

    setUp = fixture.Step4CTests.setUp

    def test_drives_get_their_rates(self):
        config = {"integrations": {
            "node_exporter": {"lab": {"targets": ["http://192.0.2.10:9100"], "interval_seconds": 20}},
            "smartctl_exporter": {"lab": {"targets": ["http://192.0.2.10:9633"], "interval_seconds": 300}}}}
        with self.factory.begin() as db:
            for kind in ("node_exporter", "smartctl_exporter"):
                db.add(DiscoverySource(name=f"{kind}:lab", kind=kind, config_name="lab"))
        node_page = (FIXTURES / "node_exporter/linux_zfs.prom").read_text(encoding="utf-8")
        pages = iter(["diskstats_read1.prom", "diskstats_read2.prom"])

        def fake_batch(targets, deadline, **kwargs):
            def fetcher(target, _deadline):
                if ":9100" in target.key:
                    extra = (FIXTURES / "node_exporter" / next(pages)).read_text(encoding="utf-8")
                    return node_page + extra, None
                return (FIXTURES / "smartctl_exporter/ata.prom").read_text(encoding="utf-8"), None
            return REAL_BATCH(targets, deadline, fetcher=fetcher, parser=kwargs.get("parser"))

        with patch.object(exporter, "run_batch", fake_batch):
            collect_exporters(self.factory, config, 60)
            smartctl.collect(self.factory, config, 60)
            with self.factory.begin() as db:
                for row in db.query(ExporterTarget):
                    if ":9100" in row.target_key:
                        state = json.loads(row.state_json)
                        state.pop("requested_at", None)  # Due again.
                        row.state_json = json.dumps(state)
            collect_exporters(self.factory, config, 60)
        with self.factory() as db:
            machine, = linux_machines.machines(db)
        disks = {disk["device"]: disk for disk in machine["disks"]}
        self.assertGreater(disks["sdb"]["io"]["busy"], 0)
        self.assertEqual(disks["sda"]["io"]["read_bps"], 0)
        total = machine["disk_io"]
        self.assertEqual(total["disks"], 4)
        self.assertEqual(total["busy"], max(disk["io"]["busy"] for disk in disks.values()))
        self.assertEqual(total["read_bps"], sum(disk["io"]["read_bps"] for disk in disks.values()))


if __name__ == "__main__":
    unittest.main()
