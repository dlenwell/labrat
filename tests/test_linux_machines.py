# Copyright 2026 LabRat contributors
# SPDX-License-Identifier: Apache-2.0

"""Check that plain Linux machines show on the Cluster page from exporters alone (linux_machines.py)."""

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import unittest
from unittest.mock import patch

from sqlalchemy import select

import test_step4c as fixture
from labrat import integrations, linux_machines
from labrat.collector import exporter, smartctl
from labrat.collector.exporter_collection import collect_exporters
from labrat.collector.runner import poll_once
from labrat.discovery.models import DiscoveredDevice, DiscoverySource, ExporterTarget

FIXTURES = Path(__file__).parent / "fixtures"
REAL_BATCH = exporter.run_batch
#: Exporter pages by host and port; a missing one cannot be reached.
PAGES = {
    ("192.0.2.10", 9100): "node_exporter/linux_zfs.prom", ("192.0.2.10", 9633): "smartctl_exporter/ata.prom",
    ("192.0.2.20", 9100): "node_exporter/linux_gpu.prom", ("192.0.2.20", 9633): "smartctl_exporter/nvme.prom",
    ("192.0.2.40", 9633): "smartctl_exporter/hdd_and_ssd.prom",
}
CONFIG = {"integrations": {
    "node_exporter": {"lab": {"targets": ["http://192.0.2.10:9100", "http://192.0.2.20:9100", "http://192.0.2.30:9100"],
                              "interval_seconds": 20}},
    "smartctl_exporter": {"lab": {"targets": ["http://192.0.2.10:9633", "http://192.0.2.20:9633", "http://192.0.2.40:9633"],
                                  "interval_seconds": 300}},
}}


def fake_batch(targets, deadline, **kwargs):
    """Run the real batch with fixture pages instead of the network.

    Args:
        targets: The batch's targets.
        deadline: The batch deadline.
        **kwargs: Passed on (the smartctl parser).

    Returns:
        list: Outcomes.
    """
    def fetcher(target, _deadline):
        host, port = target.key.split("//", 1)[1].split("/", 1)[0].rsplit(":", 1)
        name = PAGES.get((host, int(port)))
        return ((FIXTURES / name).read_text(encoding="utf-8"), None) if name else (None, "connection")
    return REAL_BATCH(targets, deadline, fetcher=fetcher, parser=kwargs.get("parser"))


class LinuxMachineTests(unittest.TestCase):
    """Exporter targets become machines, paired by host, with verdicts."""

    setUp = fixture.Step4CTests.setUp

    def collect(self, config=CONFIG):
        """Register the two sources and read every target once.

        Args:
            config: The configuration to collect with.
        """
        with self.factory.begin() as db:
            for kind in ("node_exporter", "smartctl_exporter"):
                if db.scalar(select(DiscoverySource).where(DiscoverySource.kind == kind)) is None:
                    db.add(DiscoverySource(name=f"{kind}:lab", kind=kind, config_name="lab"))
        with patch.object(exporter, "run_batch", fake_batch):
            collect_exporters(self.factory, config, 60)
            smartctl.collect(self.factory, config, 60)

    def source(self):
        """The Linux source from the cluster API.

        Returns:
            dict: The source view.
        """
        response = self.client.get("/api/v1/cluster")
        self.assertEqual(response.status_code, 200)
        sources = [source for source in response.json["sources"] if source.get("kind") == "linux"]
        self.assertEqual(len(sources), 1)
        return sources[0]

    def test_machines_show_without_any_discovery_source(self):
        self.collect()
        source = self.source()
        self.assertEqual((source["id"], source["name"], source["guests"], source["networks"]),
                         ("linux", "Linux machines", [], []))
        nodes = {node["name"]: node for node in source["nodes"]}
        self.assertEqual(sorted(nodes), ["192.0.2.30", "192.0.2.40", "Lab-Store", "lab-gpu-1"])
        store = nodes["Lab-Store"]
        self.assertEqual((store["status"], store["host"], store["remote_id"], store["kind"]),
                         ("online", "192.0.2.10", "Lab-Store", "linux"))
        self.assertEqual(store["health"]["status"], "ok")
        self.assertEqual((store["maxmem"], store["mem"], store["maxcpu"]), (33552736256, 33552736256 - 14985723904, 4))
        self.assertEqual(store["loadavg"], [1.41, 1.93, 2.07])
        self.assertEqual(store["os"], "Ubuntu 24.04.1 LTS")
        self.assertEqual(store["rootfs_total"], 1006451294208)
        # smartctl drives paired by host; the drive holding / is the boot drive.
        disks = {disk["device"]: disk for disk in store["disks"]}
        self.assertEqual(sorted(disks), ["sda", "sdb", "sdc", "sdd"])
        self.assertTrue(disks["sdc"]["boot"])
        self.assertEqual(disks["sdc"]["used"], "/, /boot/efi")
        self.assertEqual(disks["sdb"]["used"], "not mounted")
        self.assertEqual(disks["sdb"]["verdict"]["status"], "ok")
        self.assertEqual(store["zfs"][0]["name"], "tank")
        self.assertEqual(store["zfs"][0]["verdict"]["status"], "ok")
        self.assertEqual(store["zfs"][0]["status"], linux_machines.POOL_NOTE)
        self.assertIn({"storage": "Lab-Store tank", "type": "zfspool", "total": store["zfs"][0]["size"],
                       "used": store["zfs"][0]["alloc"], "shared": False}, store["storage"])
        self.assertNotIn("zfs", {item["type"] for item in store["storage"]})  # Datasets fold into their pool.
        self.assertEqual(store["exporters"]["smart"]["version"], "0.15.0")
        self.assertTrue(store["exporters"]["node"]["current"])
        # A GPU machine: its card, its NVMe drive as boot drive.
        gpu = nodes["lab-gpu-1"]
        self.assertEqual(gpu["gpus"], [{"chip": "0000:01:00_0_0000:02:00_0", "edge": 48.0, "hotspot": 52.0, "memory": 52.0,
                                        "fan_rpm": 0.0, "name": "GPU", "power_w": 25.0, "power_cap_w": 272.0,
                                    "vendor": None}])
        self.assertTrue(gpu["disks"][0]["boot"])
        self.assertEqual(gpu["health"]["status"], "ok")
        # A node_exporter that never answered: no data.
        lost = nodes["192.0.2.30"]
        self.assertEqual((lost["status"], lost["health"]["status"], lost["disks"]), ("unreachable", "unknown", None))
        self.assertIn("no data: never read (connection)", lost["health"]["reasons"][0]["text"])
        # A smartctl_exporter alone is a machine of its own, named by its host.
        drives_only = nodes["192.0.2.40"]
        self.assertEqual((drives_only["status"], len(drives_only["disks"])), ("online", 2))
        self.assertIsNone(drives_only["exporters"]["node"])

    def test_stale_readings_become_no_data_since(self):
        self.collect()
        later = datetime.now(timezone.utc) + timedelta(hours=2)
        with self.factory() as db:
            nodes = {node["name"]: node for node in linux_machines.machines(db, now=later)}
        store = nodes["Lab-Store"]
        self.assertEqual((store["status"], store["health"]["status"]), ("unreachable", "unknown"))
        self.assertTrue(store["health"]["reasons"][0]["text"].startswith("no data since "))
        self.assertIsNone(store["cpu"])

    def test_discovered_machine_name_wins(self):
        self.collect()
        with self.factory.begin() as db:
            other = DiscoverySource(name="unifi:home", kind="unifi", config_name="home")
            db.add(other)
            db.flush()
            db.add(DiscoveredDevice(source_id=other.id, remote_id="gpu", name="LAB-GPU-1", category="server"))
        nodes = {node["name"]: node for node in self.source()["nodes"]}
        self.assertIn("LAB-GPU-1", nodes)
        self.assertEqual(nodes["LAB-GPU-1"]["matched"], {"name": "LAB-GPU-1", "reason": "hostname"})

    def test_duplicate_names_and_disabled_sources(self):
        config = json.loads(json.dumps(CONFIG))
        config["integrations"]["node_exporter"]["lab"]["targets"].append("http://192.0.2.20:9101")
        PAGES[("192.0.2.20", 9101)] = "node_exporter/linux_gpu.prom"
        try:
            self.collect(config)
        finally:
            PAGES.pop(("192.0.2.20", 9101))
        names = [node["name"] for node in self.source()["nodes"]]
        self.assertEqual(names.count("lab-gpu-1"), 1)  # Both URLs read one host: one machine.
        # A turned-off integration's readings drop out; the machine stays while another reads it.
        with self.factory.begin() as db:
            db.scalar(select(DiscoverySource).where(DiscoverySource.kind == "smartctl_exporter")).enabled = False
        nodes = {node["name"]: node for node in self.source()["nodes"]}
        self.assertEqual(sorted(nodes), ["192.0.2.30", "Lab-Store", "lab-gpu-1"])  # The drives-only machine is gone.
        self.assertIsNone(nodes["Lab-Store"]["disks"])
        self.assertIsNone(nodes["Lab-Store"]["exporters"]["smart"])
        with self.factory() as db:
            source = db.scalar(select(DiscoverySource).where(DiscoverySource.kind == "smartctl_exporter"))
            reasons = {row["reason"] for row in integrations._paired_targets(db, source, "smart")}
        self.assertEqual(reasons, {"Not shown: this integration is turned off"})
        with self.factory.begin() as db:
            for source in db.scalars(select(DiscoverySource)):
                source.enabled = False
        self.assertEqual([source for source in self.client.get("/api/v1/cluster").json["sources"]
                          if source.get("kind") == "linux"], [])
        with self.factory() as db:
            source = db.scalar(select(DiscoverySource).where(DiscoverySource.kind == "node_exporter"))
            reasons = {row["target"]: row["reason"] for row in integrations._exporter_targets(db, source)}
        self.assertEqual(reasons["http://192.0.2.10:9100/metrics"], "Not shown: this integration is turned off")
        self.assertEqual(linux_machines.base_device("/dev/nvme0n1p2"), "nvme0")
        self.assertEqual(linux_machines.base_device("mmcblk0p1"), "mmcblk0")
        self.assertEqual(linux_machines.base_device("/dev/sdab3"), "sdab")
        self.assertIsNone(linux_machines.base_device("tank/media"))

    def add_proxmox_node(self, name, enabled=True):
        """Store one node of a Proxmox source, as its collector would.

        Args:
            name: The node's name.
            enabled: Whether the Proxmox source is turned on.

        Returns:
            int: The Proxmox source's ID.
        """
        with self.factory.begin() as db:
            proxmox = DiscoverySource(name="proxmox:lab", kind="proxmox", config_name="lab", enabled=enabled)
            db.add(proxmox)
            db.flush()
            db.add(DiscoveredDevice(source_id=proxmox.id, remote_id="node/pve-a", name=name, category="server",
                                    details_json=json.dumps({"platform": "proxmox"})))
            return proxmox.id

    def test_standalone_target_on_a_proxmox_node_shows_there_only(self):
        self.collect()
        proxmox_id = self.add_proxmox_node("lab-store")
        response = self.client.get("/api/v1/cluster").json["sources"]
        proxmox = next(source for source in response if source.get("kind") == "proxmox")
        self.assertEqual([node["name"] for node in proxmox["nodes"]], ["lab-store"])
        # Its node_exporter readings are on the Proxmox node...
        self.assertEqual([(sensor["mode"], sensor["device_remote_id"]) for sensor in proxmox["nodes"][0]["sensors"]],
                         [("standalone", "http://192.0.2.10:9100/metrics")])
        # ...and the host is not a Linux machine too, drives included.
        linux = self.source()["nodes"]
        self.assertEqual(sorted(node["name"] for node in linux), ["192.0.2.30", "192.0.2.40", "lab-gpu-1"])
        self.assertNotIn("192.0.2.10", [node["host"] for node in linux])
        with self.factory() as db:
            smart = db.scalar(select(DiscoverySource).where(DiscoverySource.kind == "smartctl_exporter"))
            rows = {row["target"]: row for row in integrations._paired_targets(db, smart, "smart")}
        self.assertEqual((rows["http://192.0.2.10:9633/metrics"]["matched"], rows["http://192.0.2.10:9633/metrics"]["reason"]),
                         (False, "Not shown: this host is the Proxmox node lab-store"))
        # With its node_exporter integration off, the node's drives still do not come back as a machine.
        with self.factory.begin() as db:
            db.scalar(select(DiscoverySource).where(DiscoverySource.kind == "node_exporter")).enabled = False
        self.assertNotIn("192.0.2.10", [node["host"] for node in self.source()["nodes"]])
        # With the Proxmox source off, the Cluster page has no such node: the machine is a Linux machine again.
        with self.factory.begin() as db:
            db.scalar(select(DiscoverySource).where(DiscoverySource.kind == "node_exporter")).enabled = True
            db.get(DiscoverySource, proxmox_id).enabled = False
        store = next(node for node in self.source()["nodes"] if node["host"] == "192.0.2.10")
        self.assertEqual((store["name"], len(store["disks"])), ("lab-store", 4))

    def test_duplicate_target_is_left_out(self):
        config = json.loads(json.dumps(CONFIG))
        config["integrations"]["node_exporter"]["lab"]["targets"].append("http://192.0.2.50:9100")
        config["integrations"]["smartctl_exporter"]["lab"]["targets"].append("http://192.0.2.50:9633")
        PAGES[("192.0.2.50", 9100)] = "node_exporter/linux_zfs.prom"
        PAGES[("192.0.2.50", 9633)] = "smartctl_exporter/ata.prom"
        try:
            self.collect(config)
        finally:
            PAGES.pop(("192.0.2.50", 9100))
            PAGES.pop(("192.0.2.50", 9633))
        with self.factory.begin() as db:
            other = DiscoverySource(name="unifi:home", kind="unifi", config_name="home")
            db.add(other)
            db.flush()
            db.add(DiscoveredDevice(source_id=other.id, remote_id="store", name="lab-store", category="server"))
        # Two addresses of one discovered machine: the lowest target key reads it, the other is a duplicate.
        linux = self.source()["nodes"]
        self.assertEqual([node["host"] for node in linux if node["name"].startswith("lab-store")], ["192.0.2.10"])
        self.assertNotIn("192.0.2.50", [node["host"] for node in linux])
        with self.factory() as db:
            node_source = db.scalar(select(DiscoverySource).where(DiscoverySource.kind == "node_exporter"))
            reasons = {row["target"]: row["reason"] for row in integrations._exporter_targets(db, node_source)}
            smart = db.scalar(select(DiscoverySource).where(DiscoverySource.kind == "smartctl_exporter"))
            smart_rows = {row["target"]: row["reason"] for row in integrations._paired_targets(db, smart, "smart")}
        self.assertEqual(reasons["http://192.0.2.50:9100/metrics"], "Not shown: this machine is already read another way")
        self.assertEqual(smart_rows["http://192.0.2.50:9633/metrics"], "Not shown: this machine is already read another way")

    def test_no_targets_no_source_and_health_route(self):
        self.assertEqual([source for source in self.client.get("/api/v1/cluster").json["sources"]
                          if source.get("kind") == "linux"], [])
        self.assertEqual(self.client.get("/cluster/health").status_code, 200)
        self.assertIn(b"machines.js", self.client.get("/cluster/health").data)

    def test_settings_list_where_drives_show(self):
        self.collect()
        with self.factory() as db:
            source = db.scalar(select(DiscoverySource).where(DiscoverySource.kind == "smartctl_exporter"))
            rows = {row["target"]: row for row in integrations._paired_targets(db, source, "smart")}
            node_source = db.scalar(select(DiscoverySource).where(DiscoverySource.kind == "node_exporter"))
            node_rows = {row["target"]: row for row in integrations._exporter_targets(db, node_source)}
        paired = rows["http://192.0.2.10:9633/metrics"]
        self.assertEqual((paired["machine"], paired["matched"]), ("Lab-Store", True))
        self.assertIn("4 drives; paired with the node_exporter", paired["reason"])
        self.assertIn("machine of its own", rows["http://192.0.2.40:9633/metrics"]["reason"])
        self.assertIn("Linux machines", node_rows["http://192.0.2.10:9100/metrics"]["reason"])

    def test_runner_reads_both_exporters_after_the_scan(self):
        with self.factory.begin() as db:
            for kind in ("node_exporter", "smartctl_exporter"):
                db.add(DiscoverySource(name=f"{kind}:lab", kind=kind, config_name="lab"))
        with patch.object(exporter, "run_batch", fake_batch):
            poll_once(self.factory, CONFIG, {}, 60)
        with self.factory() as db:
            self.assertEqual(len(list(db.scalars(select(ExporterTarget)))), 6)


class ConnectionTestTests(unittest.TestCase):
    """The Settings connection test reads the first target once."""

    def run_test(self, settings):
        """Run the smartctl_exporter connection test with fixture pages.

        Args:
            settings: The integration settings.

        Returns:
            tuple[bool, str]: Its result.
        """
        with patch.object(exporter, "run_batch", fake_batch):
            return integrations.test_connection("smartctl_exporter", settings)

    def test_results(self):
        self.assertEqual(self.run_test({"targets": ["http://192.0.2.10:9633"]}),
                         (True, "Connection successful. The first exporter reports 4 drives."))
        self.assertEqual(self.run_test({"targets": ["http://192.0.2.10:9100"]}),
                         (False, "That address did not answer with smartctl_exporter metrics."))
        self.assertEqual(self.run_test({"targets": ["http://192.0.2.99:9633"]}),
                         (False, "The exporter could not be reached."))
        self.assertEqual(self.run_test({"targets": []}), (False, "Add an exporter URL first."))
        self.assertEqual(self.run_test({"targets": ["ftp://x"]}), (False, "Check the exporter URLs first."))

    def test_settings_validation(self):
        integrations._check_exporter("smartctl_exporter", {"targets": ["http://192.0.2.10:9633"], "interval_seconds": 0})
        with self.assertRaises(integrations.IntegrationError):
            integrations._check_exporter("smartctl_exporter", {"targets": ["http://u:p@192.0.2.10:9633"]})


if __name__ == "__main__":
    unittest.main()
