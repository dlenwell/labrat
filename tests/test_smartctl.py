# Copyright 2026 LabRat contributors
# SPDX-License-Identifier: Apache-2.0

"""Check the smartctl_exporter reader: parsing, settings, and collection (collector/smartctl.py)."""

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import unittest
from unittest.mock import patch

from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session, sessionmaker

import labrat.models  # noqa: F401  # Register canonical models referenced by discovery tables.
from labrat.collector import exporter, smartctl
from labrat.database import Base
from labrat.discovery.models import DiscoverySource, ExporterTarget

FIXTURES = Path(__file__).parent / "fixtures" / "smartctl_exporter"
NODE_FIXTURES = Path(__file__).parent / "fixtures" / "node_exporter"
REAL_BATCH = exporter.run_batch
PAGES = {"store.example": "ata.prom", "gpu.example": "nvme.prom", "bad.example": "failing.prom",
         "node.example": "../node_exporter/linux_gpu.prom"}


def drives(name):
    """Parse a fixture page's drives by device.

    Args:
        name: The fixture's file name.

    Returns:
        dict: Drive records by device.
    """
    found = smartctl.parse((FIXTURES / name).read_text(encoding="utf-8"))
    return {drive["device"]: drive for drive in found["drives"]}


def fake_batch(targets, deadline, **kwargs):
    """Run the real batch with fixture pages instead of the network.

    Args:
        targets: The batch's targets.
        deadline: The batch deadline.
        **kwargs: ``parser`` and ``read_seconds``, as the collector passes them.

    Returns:
        list: Outcomes.
    """
    fake_batch.calls.append(kwargs)

    def fetcher(target, _deadline):
        host = target.key.split("//", 1)[1].rsplit(":", 1)[0]
        if host not in PAGES:
            return None, "connection"
        return (FIXTURES / PAGES[host]).read_text(encoding="utf-8"), None
    return REAL_BATCH(targets, deadline, fetcher=fetcher, parser=kwargs.get("parser"))


fake_batch.calls = []


class ParseTests(unittest.TestCase):
    """Drive records from real (anonymised) and invented pages."""

    def test_ata_ssds_and_hard_disks(self):
        found = drives("ata.prom")
        self.assertEqual(sorted(found), ["sda", "sdb", "sdc", "sdd"])
        ssd = found["sda"]
        self.assertEqual((ssd["type"], ssd["model"], ssd["family"], ssd["size"], ssd["health"]),
                         ("ssd", "EXAMPLE SSD 120GB", "Example Flash SSDs", 120034123776, "PASSED"))
        self.assertEqual(ssd["smart"]["power_on_hours"], 57423)
        self.assertEqual(ssd["smart"]["written_bytes"], 24773 * 1024 ** 3)  # Lifetime_Writes_GiB
        self.assertEqual(ssd["worn_percent"], 0)  # Media_Wearout_Indicator 100 left
        self.assertEqual(ssd["link_gbps"], 6.0)
        self.assertNotIn("serial", ssd)
        hdd = found["sdb"]
        self.assertEqual((hdd["type"], hdd["rpm"], hdd["path"]), ("hdd", 7200, "/dev/sdb"))
        self.assertEqual({key: hdd["smart"][key] for key in ("reallocated_sectors", "pending_sectors", "uncorrectable_sectors",
                                                             "temperature_c", "power_cycles")},
                         {"reallocated_sectors": 0, "pending_sectors": 0, "uncorrectable_sectors": 0,
                          "temperature_c": 47, "power_cycles": 45})
        self.assertIsNone(hdd["worn_percent"])
        self.assertEqual(found["sdc"]["smart"]["wear_leveling"], 100)
        self.assertEqual(found["sdc"]["failing_attributes"], [])

    def test_nvme(self):
        nvme = drives("nvme.prom")["nvme0"]
        self.assertEqual((nvme["type"], nvme["protocol"], nvme["worn_percent"]), ("nvme", "NVMe", 0))
        smart = nvme["smart"]
        self.assertEqual((smart["spare_percent"], smart["spare_threshold"], smart["critical_warning"],
                          smart["media_errors"], smart["error_log_entries"]), (100, 10, 0, 0, 2))
        self.assertEqual((smart["temperature_c"], smart["temperature_warn_c"], smart["temperature_crit_c"]), (46, 83, 84))
        self.assertEqual(smart["power_on_hours"], 3962)

    def test_packed_raw_values_are_not_trusted(self):
        found = drives("hdd_and_ssd.prom")
        smr = found["sda"]
        # Power_On_Hours' raw value is packed on this drive; the exporter's
        # power-on seconds are what count.
        self.assertEqual(smr["smart"]["power_on_hours"], 52654)
        self.assertEqual((smr["type"], smr["rpm"], smr["family"]), ("hdd", 5425, "Example Spinners 3.5 (SMR)"))
        self.assertEqual(found["sdb"]["type"], "ssd")
        failing = drives("failing.prom")["sda"]
        self.assertEqual(failing["smart"]["reallocated_sectors"], 3)  # The upper bytes are dropped.

    def test_failing_drives(self):
        found = drives("failing.prom")
        hdd, nvme = found["sda"], found["nvme0"]
        self.assertEqual((hdd["health"], hdd["exit_status"]), ("FAILED", 216))
        self.assertEqual(hdd["failing_attributes"], [{"name": "Airflow_Temperature_Cel", "prefail": False},
                                                     {"name": "Reallocated_Sector_Ct", "prefail": True}])
        self.assertEqual((hdd["smart"]["pending_sectors"], hdd["smart"]["uncorrectable_sectors"],
                          hdd["smart"]["crc_errors"], hdd["smart"]["error_log_entries"]), (8, 1, 12, 3))
        self.assertEqual((nvme["worn_percent"], nvme["smart"]["spare_percent"], nvme["smart"]["critical_warning"]), (85, 5, 1))

    def test_other_pages_are_not_smartctl(self):
        self.assertIsNone(smartctl.parse((NODE_FIXTURES / "linux_gpu.prom").read_text(encoding="utf-8")))
        self.assertIsNone(smartctl.parse("<html>Sign in</html>"))
        empty = smartctl.parse("smartctl_devices 0\n")
        self.assertEqual(empty["drives"], [])

    def test_scsi_and_unknown_devices(self):
        text = "\n".join([
            "smartctl_devices 1",
            'smartctl_device{device="sdz",interface="scsi",protocol="SCSI",model_name="",scsi_vendor="EXAMPLE",'
            'scsi_product="DISK",serial_number=""} 1',
            'smartctl_device_capacity_bytes{device="sdz"} -1',
            'smartctl_device_temperature{device="sdz",temperature_type="drive_trip"} 60',
            'smartctl_device_interface_speed{device="sdz",speed_type="max"} 1.2e+10',
            'smartctl_device_attribute{attribute_name="Odd",attribute_value_type="other",device="sdz"} 1',
            'smartctl_device{device="",model_name="nameless"} 1',
        ])
        drive = smartctl.parse(text)["drives"][0]
        self.assertEqual((drive["model"], drive["type"], drive["size"], drive["link_gbps"]), ("EXAMPLE DISK", None, None, None))
        self.assertEqual(drive["smart"], {})


class OptionsTests(unittest.TestCase):
    """Settings are read with the node_exporter integration's rules."""

    def test_defaults_and_bounds(self):
        found = smartctl.options({"targets": ["http://a.example:9633", "http://a.example:9633/metrics", " "]})
        self.assertEqual(found["targets"], ["http://a.example:9633/metrics"])
        self.assertEqual(found["interval"], 300)
        self.assertIsNone(found["auth"])
        self.assertEqual(smartctl.options({"targets": "http://a.example:9633", "username": "u", "password": "p",
                                           "interval_seconds": 0})["auth"], ("u", "p"))
        for bad in ({"targets": ["ftp://a.example"]}, {"targets": 5}, {"interval_seconds": 30},
                    {"interval_seconds": 4000}, {"interval_seconds": True},
                    {"targets": [f"http://h{index}.example:9633" for index in range(65)]}):
            with self.assertRaises(ValueError, msg=bad):
                smartctl.options(bad)


class CollectionTests(unittest.TestCase):
    """A full scan reads due targets, stores drives, and keeps last known on failure."""

    def setUp(self):
        """Create a schema with one smartctl_exporter source."""
        engine = create_engine("sqlite://")
        Base.metadata.create_all(engine)
        self.sessions = sessionmaker(engine)
        with self.sessions.begin() as db:
            source = DiscoverySource(name="smartctl_exporter:lab", kind="smartctl_exporter", config_name="lab")
            db.add(source)
            db.flush()
            self.source_id = source.id
        self.config = {"integrations": {"smartctl_exporter": {"lab": {
            "targets": ["http://store.example:9633", "http://gpu.example:9633", "http://gone.example:9633",
                        "http://node.example:9100"], "interval_seconds": 300}}}}
        fake_batch.calls.clear()

    def collect(self):
        """Run one collection with fixture pages.

        Returns:
            int: Targets read.
        """
        with patch.object(exporter, "run_batch", fake_batch):
            return smartctl.collect(self.sessions, self.config, 60)

    def rows(self):
        """Stored states by target key.

        Returns:
            dict: States.
        """
        with Session(self.sessions.kw["bind"]) as db:
            return {row.target_key: json.loads(row.state_json) for row in db.scalars(select(ExporterTarget))}

    def test_collect_stores_drives_and_errors(self):
        self.assertEqual(self.collect(), 2)
        self.assertIs(fake_batch.calls[0]["parser"], smartctl.parse)
        self.assertEqual(fake_batch.calls[0]["read_seconds"], smartctl.READ_SECONDS)
        rows = self.rows()
        store = rows["http://store.example:9633/metrics"]
        self.assertEqual(len(store["smart"]["drives"]), 4)
        self.assertTrue(store["smart"]["available"])
        self.assertEqual(store["smart"]["exporter"], {"version": "0.15.0", "smartctl": "7.5"})
        self.assertEqual((store["url_host"], store["cadence_seconds"]), ("store.example", 300))
        self.assertEqual(rows["http://gone.example:9633/metrics"]["smart"]["error"], "connection")
        self.assertEqual(rows["http://node.example:9100/metrics"]["smart"]["error"], "not metrics")
        with Session(self.sessions.kw["bind"]) as db:
            source = db.get(DiscoverySource, self.source_id)
            self.assertEqual(source.last_error, "2 of 4 exporter(s) could not be read")
            self.assertIsNotNone(source.last_success_at)
            self.assertEqual(source.poll_interval_seconds, 300)

    def test_interval_and_last_known(self):
        self.collect()
        self.assertEqual(self.collect(), 0)  # Not due again within the interval.
        with self.sessions.begin() as db:
            for row in db.scalars(select(ExporterTarget)):
                state = json.loads(row.state_json)
                state["requested_at"] = (datetime.now(timezone.utc) - timedelta(seconds=400)).isoformat()
                row.state_json = json.dumps(state)
        page = PAGES.pop("store.example")
        try:
            self.assertEqual(self.collect(), 1)
        finally:
            PAGES["store.example"] = page
        store = self.rows()["http://store.example:9633/metrics"]
        self.assertFalse(store["smart"]["available"])
        self.assertEqual(store["smart"]["error"], "connection")
        self.assertEqual(len(store["smart"]["drives"]), 4)  # Last known kept.

    def test_removed_targets_and_disabled_sources(self):
        self.collect()
        self.config["integrations"]["smartctl_exporter"]["lab"]["targets"] = ["http://store.example:9633"]
        self.config["integrations"]["smartctl_exporter"]["lab"]["interval_seconds"] = 0
        self.collect()
        self.assertEqual(list(self.rows()), ["http://store.example:9633/metrics"])
        with self.sessions.begin() as db:
            db.get(DiscoverySource, self.source_id).enabled = False
        self.assertEqual(self.collect(), 0)
        self.config["integrations"]["smartctl_exporter"]["lab"]["interval_seconds"] = 5  # Invalid: skipped, kept.
        with self.sessions.begin() as db:
            db.get(DiscoverySource, self.source_id).enabled = True
        with patch.object(smartctl, "_LOGGER") as logger:
            self.assertEqual(self.collect(), 0)
        logger.warning.assert_called_once()
        self.assertEqual(list(self.rows()), ["http://store.example:9633/metrics"])

    def test_settle_rules(self):
        target = exporter.Target("http://a.example:9633/metrics", None, True, None)
        self.assertIsNone(smartctl.settle({}, exporter.Outcome(target, "deferred"), 300))
        failed = smartctl.settle(None, exporter.Outcome(target, "failed", error="timeout"), 300)
        self.assertEqual(failed["smart"], {"sampled_at": None, "drives": [], "available": False, "error": "timeout"})
        self.assertTrue(smartctl._due("not a time", 300, datetime.now(timezone.utc)))
        self.assertTrue(smartctl._due(None, 300, datetime.now(timezone.utc)))


if __name__ == "__main__":
    unittest.main()
