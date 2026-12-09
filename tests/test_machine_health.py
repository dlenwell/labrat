# Copyright 2026 LabRat contributors
# SPDX-License-Identifier: Apache-2.0

"""Check the health verdicts for drives, pools, filesystems, and machines (machine_health.py)."""

from datetime import datetime, timedelta, timezone
from pathlib import Path
import unittest

from labrat import machine_health as mh
from labrat.collector import smartctl

FIXTURES = Path(__file__).parent / "fixtures" / "smartctl_exporter"
NOW = datetime(2026, 12, 3, 12, 0, tzinfo=timezone.utc)


def drives(name):
    """Parse a fixture page's drives by device.

    Args:
        name: The fixture's file name.

    Returns:
        dict: Drive records by device.
    """
    return {drive["device"]: drive for drive in smartctl.parse((FIXTURES / name).read_text(encoding="utf-8"))["drives"]}


def texts(verdict):
    """A verdict's reasons as (level, text) pairs.

    Args:
        verdict: The verdict.

    Returns:
        list[tuple[str, str]]: Its reasons in order.
    """
    return [(item["level"], item["text"]) for item in verdict["reasons"]]


class DriveTests(unittest.TestCase):
    """Drive rules, from the parsed pages."""

    def test_healthy_drives_are_ok(self):
        for name in ("ata.prom", "hdd_and_ssd.prom"):
            for drive in drives(name).values():
                self.assertEqual(mh.drive_health(drive), {"status": "ok", "reasons": []}, drive["device"])
        nvme = mh.drive_health(drives("nvme.prom")["nvme0"])
        self.assertEqual(nvme["status"], "ok")
        self.assertEqual(texts(nvme), [("note", "2 entries in its error log")])

    def test_failing_hard_disk(self):
        verdict = mh.drive_health(drives("failing.prom")["sda"])
        self.assertEqual(verdict["status"], "failing")
        found = texts(verdict)
        self.assertEqual(found[0], ("failing", "SMART health FAILED"))
        for expected in (("failing", "Reallocated_Sector_Ct at or below its threshold"),
                         ("warning", "Airflow_Temperature_Cel at or below its threshold"),
                         ("warning", "a self-test failed"), ("warning", "3 reallocated sectors"),
                         ("warning", "8 pending sectors"), ("warning", "1 offline-uncorrectable sector"),
                         ("warning", "52 °C (limit 50 °C for HDD)"),
                         ("note", "12 interface CRC errors (check the cable)"), ("note", "3 entries in its error log")):
            self.assertIn(expected, found)
        # Failing reasons come first, then warnings, then notes.
        levels = [level for level, _text in found]
        self.assertEqual(levels, sorted(levels, key=lambda level: {"failing": 0, "warning": 1, "note": 2}[level]))

    def test_worn_nvme(self):
        verdict = mh.drive_health(drives("failing.prom")["nvme0"])
        self.assertEqual(verdict["status"], "warning")
        found = texts(verdict)
        for expected in (("warning", "available spare is below its threshold"), ("warning", "2 media errors"),
                         ("warning", "85% of rated life used"), ("warning", "71 °C (limit 60 °C for NVMe)")):
            self.assertIn(expected, found)
        # The spare warning bit already says it: no second spare reason.
        self.assertEqual(sum("spare" in text for _level, text in found), 1)

    def test_rules_one_by_one(self):
        base = {"type": "ssd", "health": "PASSED", "smart": {}}
        self.assertEqual(mh.drive_health({**base, "worn_percent": 60})["reasons"],
                         [{"level": "note", "text": "60% of rated life used", "part": None}])
        self.assertEqual(mh.drive_health({**base, "smart": {"spare_percent": 3, "spare_threshold": 10}})["status"], "warning")
        self.assertEqual(texts(mh.drive_health({**base, "smart": {"critical_warning": 4}})),
                         [("failing", "NVMe reports degraded reliability")])
        self.assertEqual(texts(mh.drive_health({**base, "smart": {"critical_warning": 8}})), [("failing", "NVMe media is read-only")])
        self.assertEqual(texts(mh.drive_health({**base, "smart": {"critical_warning": 2 | 16}})),
                         [("warning", "NVMe temperature warning"), ("warning", "NVMe volatile memory backup failed")])
        self.assertEqual(texts(mh.drive_health({**base, "exit_status": 8})), [("failing", "smartctl reports the disk is failing")])
        self.assertEqual(texts(mh.drive_health({**base, "exit_status": 16})),
                         [("failing", "a pre-failure attribute is at or below its threshold")])
        self.assertEqual(texts(mh.drive_health({**base, "smart": {"temperature_c": 55}})), [("warning", "55 °C (limit 55 °C for SSD)")])
        # A Proxmox record: health "OK", hard disk known by its rpm.
        self.assertEqual(mh.drive_health({"health": "OK", "rpm": 7200, "smart": {"temperature_c": 49}})["status"], "ok")
        self.assertEqual(mh.drive_health({"health": "OK", "rpm": 7200, "smart": {"temperature_c": 50}})["status"], "warning")


class PartTests(unittest.TestCase):
    """Pools and filesystems."""

    def test_pools(self):
        self.assertEqual(mh.pool_health({"name": "tank", "state": "ONLINE", "size": 100, "alloc": 50})["status"], "ok")
        self.assertEqual(mh.pool_health({"name": "tank", "health": "DEGRADED"})["status"], "warning")
        self.assertEqual(texts(mh.pool_health({"name": "tank", "state": "FAULTED"})), [("failing", "FAULTED")])
        self.assertEqual(mh.pool_health({"name": "tank", "state": "SUSPENDED"})["status"], "failing")
        self.assertEqual(mh.pool_health({"name": "tank"})["status"], "unknown")
        self.assertEqual(texts(mh.pool_health({"name": "tank", "state": "ONLINE", "size": 100, "alloc": 95})),
                         [("warning", "95% allocated")])

    def test_filesystems(self):
        self.assertEqual(mh.filesystem_health({"mount": "/", "size": 100, "avail": 11})["status"], "ok")
        self.assertEqual(texts(mh.filesystem_health({"mount": "/", "size": 100, "avail": 10})), [("warning", "90% full")])
        self.assertEqual(texts(mh.filesystem_health({"mount": "/", "size": 100, "avail": 50, "readonly": True, "error": True})),
                         [("warning", "could not be read"), ("warning", "mounted read-only")])


class MachineTests(unittest.TestCase):
    """A machine's verdict is its worst part, or no data."""

    def sensors(self, value, sampled=NOW):
        """One sensor view with a CPU reading.

        Args:
            value: The temperature.
            sampled: When it was read.

        Returns:
            list[dict]: The sensor views.
        """
        return [{"cadence_seconds": 20, "collectors": {"hwmon": {
            "available": True, "sampled_at": sampled.isoformat(), "readings": [
                {"kind": "temp", "display": "Tctl", "value": value, "max": 80, "crit": 95},
                {"kind": "fan", "display": "fan1", "value": 900}]}}}]

    def test_worst_part_wins_and_parts_carry_verdicts(self):
        disk = drives("failing.prom")["nvme0"]
        pool = {"name": "tank", "state": "ONLINE"}
        filesystem = {"mount": "/", "size": 100, "avail": 5}
        verdict = mh.machine_health(current=True, last_read=NOW.isoformat(), drives=[disk], pools=[pool],
                                    filesystems=[filesystem], sensors=self.sensors(50), memory={"total": 100, "available": 50},
                                    now=NOW)
        self.assertEqual(verdict["status"], "warning")
        self.assertEqual(disk["verdict"]["status"], "warning")
        self.assertEqual(pool["verdict"]["status"], "ok")
        self.assertIn({"level": "warning", "text": "95% full", "part": "/"}, verdict["reasons"])
        self.assertIn("nvme0", {item["part"] for item in verdict["reasons"]})

    def test_temperatures_memory_and_drive_freshness(self):
        hot = mh.machine_health(current=True, last_read=None, drives=[], pools=[], filesystems=[],
                                sensors=self.sensors(96), memory={"total": 100, "available": 5}, now=NOW)
        self.assertEqual(hot["status"], "failing")
        self.assertEqual(texts(hot), [("failing", "Tctl 96 °C, at its critical limit (95 °C)"),
                                      ("warning", "only 5% of memory available")])
        warm = mh.machine_health(current=True, last_read=None, drives=[], pools=[], filesystems=[],
                                 sensors=self.sensors(85), now=NOW)
        self.assertEqual(texts(warm), [("warning", "Tctl 85 °C, over its maximum (80 °C)")])
        old = mh.machine_health(current=True, last_read=None, drives=[], pools=[], filesystems=[],
                                sensors=self.sensors(99, NOW - timedelta(hours=1)), now=NOW)
        self.assertEqual(old["status"], "ok")  # A last-known reading raises nothing.
        stale = mh.machine_health(current=True, last_read=None, drives=[], pools=[], filesystems=[], sensors=[],
                                  drives_current=False, drives_read="2026-12-03T11:00:00+00:00", now=NOW)
        self.assertEqual(texts(stale), [("warning", "no drive data since 2026-12-03 11:00 UTC")])

    def test_no_data(self):
        verdict = mh.machine_health(current=False, last_read="2026-12-03T10:30:00+00:00", drives=[], pools=[],
                                    filesystems=[], sensors=[], error="timeout", now=NOW)
        self.assertEqual(verdict, {"status": "unknown", "reasons": [
            {"level": "unknown", "text": "no data since 2026-12-03 10:30 UTC (timeout)", "part": "node_exporter"}]})
        never = mh.machine_health(current=False, last_read="garbage", drives=[], pools=[], filesystems=[], sensors=[])
        self.assertEqual(texts(never), [("unknown", "no data: never read")])
        # What was last known to be failing still says so.
        failing = mh.machine_health(current=False, last_read=None, drives=[drives("failing.prom")["sda"]], pools=[],
                                    filesystems=[], sensors=[])
        self.assertEqual(failing["status"], "failing")

    def test_proxmox_node_view(self):
        node = {"status": "online", "rootfs_total": 100, "rootfs_used": 95, "maxmem": 100, "mem": 50,
                "disks": [{"path": "/dev/sda", "health": "PASSED", "smart": {"pending_sectors": 2}}],
                "zfs": [{"name": "rpool", "health": "ONLINE"}], "sensors": []}
        verdict = mh.node_view_health(node, NOW)
        self.assertEqual(verdict["status"], "warning")
        self.assertEqual({item["part"] for item in verdict["reasons"]}, {"sda", "/"})
        self.assertEqual(mh.node_view_health({"status": "offline", "sampled_at": None})["status"], "unknown")


if __name__ == "__main__":
    unittest.main()
