# Copyright 2026 LabRat contributors
# SPDX-License-Identifier: Apache-2.0

"""Check the machine vital signs read from node_exporter pages (collector/node_system.py)."""

from datetime import datetime, timedelta, timezone
from pathlib import Path
import unittest

from labrat.collector import exporter, node_system

FIXTURES = Path(__file__).parent / "fixtures" / "node_exporter"
NOW = datetime(2026, 12, 3, 12, 0, 7, tzinfo=timezone.utc)


def page(name):
    """Read a fixture page.

    Args:
        name: The fixture's file name.

    Returns:
        str: Its text.
    """
    return (FIXTURES / name).read_text(encoding="utf-8")


def system(text, previous=None, now=NOW):
    """Parse a page and fold it into a stored system block.

    Args:
        text: The page.
        previous: The last stored state, or None.
        now: When it was read.

    Returns:
        dict: The new state.
    """
    snapshot = exporter.parse(text)
    return exporter.apply_snapshot(previous, snapshot, now)


class ParseTests(unittest.TestCase):
    """Each family lands in the right part, from real (anonymised) pages."""

    def test_storage_server_page(self):
        block = system(page("linux_zfs.prom"))["system"]
        self.assertTrue(block["available"])
        self.assertEqual(block["errors"], [])
        self.assertEqual(block["memory"], {"total": 33552736256, "available": 14985723904,
                                           "swap_total": 2147479552, "swap_free": 2147479552})
        self.assertEqual(block["load"], [1.41, 1.93, 2.07])
        self.assertEqual(block["cpus"], 4)  # The fixture keeps four CPUs' counters.
        self.assertEqual(block["uptime_seconds"], 5901)
        self.assertEqual(block["os"], {"name": "Ubuntu 24.04.1 LTS", "kernel": "6.8.0-1-generic", "arch": "x86_64"})
        self.assertEqual(block["board"], "Example Computer Inc. EB-570 Wi-Fi")
        self.assertIsNone(block["cpu"])  # Busy share needs two reads.
        self.assertEqual([disk["device"] for disk in block["disks"]], ["sda", "sdb", "sdc", "sdd"])
        self.assertEqual([disk["rotational"] for disk in block["disks"]], [False, True, False, True])

    def test_filesystems_keep_real_storage_only(self):
        mounts = [item["mount"] for item in system(page("linux_zfs.prom"))["system"]["filesystems"]]
        self.assertIn("/", mounts)
        self.assertIn("/boot/efi", mounts)
        self.assertIn("/mnt/media", mounts)
        self.assertIn("/srv/backups", mounts)
        for left_out in ("/run", "/run/netns/cni-1", "/snap/core22/1234", "/var/lib/kubelet/pods/x/volumes/y",
                         "/srv/bound/root"):
            self.assertNotIn(left_out, mounts)
        self.assertNotIn("/var/lib/rancher/k3s/agent/containerd/x/rootfs", mounts)
        root = next(item for item in system(page("linux_zfs.prom"))["system"]["filesystems"] if item["mount"] == "/")
        self.assertEqual(root, {"mount": "/", "device": "/dev/sdc2", "fstype": "ext4", "size": 1006451294208,
                                "avail": 871104385024, "readonly": False, "error": False})

    def test_zfs_pool_state_and_space_from_datasets(self):
        pools = system(page("linux_zfs.prom"))["system"]["pools"]
        self.assertEqual(len(pools), 1)
        pool = pools[0]
        self.assertEqual((pool["name"], pool["state"], pool["health"], pool["estimated"]), ("tank", "ONLINE", "ONLINE", True))
        self.assertEqual(pool["datasets"], 7)
        self.assertEqual(pool["free"], 11432474705920)
        self.assertEqual(pool["size"], pool["alloc"] + pool["free"])
        self.assertGreater(pool["alloc"], 12 * 10 ** 12)

    def test_gpu_machine_without_zfs(self):
        state = system(page("linux_gpu.prom"))
        block = state["system"]
        self.assertEqual(block["pools"], [])  # A failed zfs collector means no ZFS here.
        self.assertEqual(block["memory"]["swap_total"], 0)
        self.assertEqual(block["gpus"], [{"chip": "0000:01:00_0_0000:02:00_0", "power_w": 25.0, "power_cap_w": 272.0}])
        hwmon = state["collectors"]["hwmon"]["readings"]
        gpu = [item for item in hwmon if item.get("role") == "gpu"]
        self.assertEqual(sorted(item["label"] for item in gpu), ["GPU edge", "GPU fan1", "GPU junction", "GPU mem"])
        self.assertEqual({item.get("role") for item in hwmon if item["chip_name"] == "k10temp"}, {"cpu"})
        self.assertEqual({item.get("role") for item in hwmon if item["chip_name"] == "nvme"}, {"drive"})
        # An unset NVMe limit (65261.85 °C) is no limit at all.
        sensors = {item["label"]: item for item in hwmon if item["chip_name"] == "nvme"}
        self.assertIsNone(sensors["Sensor 1"]["max"])
        self.assertAlmostEqual(sensors["Composite"]["max"], 82.85, places=2)

    def test_gpu_machine_with_two_drives_and_swap(self):
        block = system(page("linux_two_drives.prom"))["system"]
        self.assertEqual([item["mount"] for item in block["filesystems"]], ["/", "/boot/efi"])
        self.assertEqual(block["filesystems"][0]["device"], "/dev/sdb2")
        self.assertEqual((block["memory"]["swap_total"], block["memory"]["swap_free"]), (8589930496, 8272207872))
        self.assertEqual(block["gpus"][0]["power_cap_w"], 330.0)
        self.assertEqual(block["board"], "Example Boards EB-570 Pro")

    def test_two_gpus_are_numbered(self):
        text = page("linux_gpu.prom")
        extra = "\n".join(line.replace("0000:01:00_0_0000:02:00_0", "0000:0a:00_0_0000:0b:00_0")
                          for line in text.splitlines() if "0000:01:00_0_0000:02:00_0" in line)
        hwmon = system(text + extra + "\n")["collectors"]["hwmon"]["readings"]
        labels = {item["label"] for item in hwmon if item.get("role") == "gpu"}
        self.assertIn("GPU 1 edge", labels)
        self.assertIn("GPU 2 edge", labels)

    def test_failed_collectors_leave_parts_unknown(self):
        text = page("linux_gpu.prom").replace('node_scrape_collector_success{collector="meminfo"} 1',
                                              'node_scrape_collector_success{collector="meminfo"} 0').replace(
            'node_scrape_collector_success{collector="filesystem"} 1', 'node_scrape_collector_success{collector="filesystem"} 0')
        block = system(text)["system"]
        self.assertIsNone(block["memory"])
        self.assertIsNone(block["filesystems"])
        self.assertEqual(block["errors"], ["filesystem", "meminfo"])
        self.assertIsNotNone(block["load"])

    def test_uptime_without_the_time_collector(self):
        lines = page("linux_gpu.prom").splitlines()
        boot = float(next(line for line in lines if line.startswith("node_boot_time_seconds")).split()[1])
        text = "\n".join(line for line in lines if not line.startswith("node_time_seconds") and 'collector="time"' not in line)
        block = system(text, now=datetime.fromtimestamp(boot + 3600, timezone.utc))["system"]
        self.assertEqual(block["uptime_seconds"], 3600)

    def test_cpu_info_when_node_exporter_reports_it(self):
        info = "\n".join(
            f'node_cpu_info{{cachesize="512 KB",core="{core}",cpu="{cpu}",family="25",microcode="0x1",model="33",'
            f'model_name="Example 8-Core Processor",package="0",stepping="0",vendor="AuthenticAMD"}} 1'
            for cpu, core in ((0, 0), (1, 0), (2, 1), (3, 1)))
        block = system(page("linux_gpu.prom") + info + "\n")["system"]
        self.assertEqual((block["cpu_model"], block["cores"], block["sockets"]), ("Example 8-Core Processor", 2, 1))

    def test_pool_without_a_true_state_is_unknown(self):
        text = "\n".join([
            'node_scrape_collector_success{collector="zfs"} 1',
            'node_zfs_zpool_state{state="online",zpool="cold"} 0',
            'node_zfs_zpool_state{state="degraded",zpool="warm"} 1',
            'node_zfs_zpool_state{state="mystery",zpool="warm"} 1',
        ])
        pools = system(text)["system"]["pools"]
        self.assertEqual([(pool["name"], pool["state"]) for pool in pools], [("cold", "UNKNOWN"), ("warm", "DEGRADED")])
        self.assertIsNone(pools[0]["size"])

    def test_board_skips_vendor_filler(self):
        self.assertEqual(node_system._board({"system_vendor": "To Be Filled By O.E.M.", "product_name": "To Be Filled By O.E.M.",
                                             "board_vendor": "Example Boards", "board_name": "EB-570 Pro"}), "Example Boards EB-570 Pro")
        self.assertEqual(node_system._board({"system_vendor": "Default string", "product_name": "Mini PC"}), "Mini PC")
        self.assertIsNone(node_system._board({"product_name": "Default string", "board_name": ""}))

    def test_skipped_mounts(self):
        self.assertTrue(node_system.skipped_mount("/run"))
        self.assertTrue(node_system.skipped_mount("/var/lib/kubelet/pods/x"))
        self.assertFalse(node_system.skipped_mount("/running"))
        self.assertFalse(node_system.skipped_mount("/boot/efi"))

    def test_iter_samples_skips_malformed_lines(self):
        text = 'node_load1 0.5\nnode_load5{bad 1\nnode_load15 NaN\n# comment\nother 1\n'
        found = list(exporter.iter_samples(text, {"node_load1", "node_load5", "node_load15"}))
        self.assertEqual(found, [("node_load1", {}, 0.5), ("node_load15", {}, None)])


class FoldTests(unittest.TestCase):
    """Two reads give the CPU's busy share and a day's history; failures keep last known."""

    def counters(self, idle, total):
        """A page with only CPU counters and memory.

        Args:
            idle: Idle seconds of the one CPU.
            total: All its seconds.

        Returns:
            str: The page.
        """
        return "\n".join([
            'node_scrape_collector_success{collector="cpu"} 1', 'node_scrape_collector_success{collector="meminfo"} 1',
            f'node_cpu_seconds_total{{cpu="0",mode="idle"}} {idle}',
            f'node_cpu_seconds_total{{cpu="0",mode="user"}} {total - idle}',
            "node_memory_MemTotal_bytes 1000", "node_memory_MemAvailable_bytes 250",
        ]) + "\n"

    def test_busy_share_and_history(self):
        first = system(self.counters(100, 200))
        self.assertIsNone(first["system"]["cpu"])
        bucket = int(NOW.timestamp()) - int(NOW.timestamp()) % node_system.HISTORY_BUCKET_SECONDS
        self.assertEqual(first["system"]["history"], [{"t": bucket, "n": 1, "mem": 0.75}])
        second = system(self.counters(130, 300), first, NOW + timedelta(seconds=20))
        self.assertEqual(second["system"]["cpu"], 0.7)
        point = second["system"]["history"][-1]
        self.assertEqual((point["n"], point["cpu"], point["mem"]), (2, 0.7, 0.75))
        # A reboot resets the counters: no share for that read.
        third = system(self.counters(5, 10), second, NOW + timedelta(seconds=40))
        self.assertIsNone(third["system"]["cpu"])

    def test_history_keeps_one_day_of_buckets(self):
        state = None
        for index in range(node_system.HISTORY_BUCKETS + 5):
            state = system(self.counters(100 + index * 10, 200 + index * 20), state,
                           NOW + timedelta(seconds=index * node_system.HISTORY_BUCKET_SECONDS))
        history = state["system"]["history"]
        self.assertEqual(len(history), node_system.HISTORY_BUCKETS)
        self.assertEqual(history[-1]["cpu"], 0.5)

    def test_failure_keeps_last_known_unavailable(self):
        good = system(self.counters(100, 200))
        failed = exporter.apply_failure(good, "timeout")
        self.assertFalse(failed["system"]["available"])
        self.assertEqual(failed["system"]["error"], "timeout")
        self.assertEqual(failed["system"]["memory"], good["system"]["memory"])
        self.assertEqual(exporter.apply_failure(None, "connection")["system"],
                         {"sampled_at": None, "available": False, "error": "connection"})

    def test_bad_previous_values_are_ignored(self):
        self.assertIsNone(node_system._busy({"idle": "x", "total": 1}, {"idle": 1, "total": 2}))
        self.assertIsNone(node_system._busy(None, {"idle": 1, "total": 2}))
        self.assertEqual(node_system._history("junk", NOW, None, None), [])


if __name__ == "__main__":
    unittest.main()
