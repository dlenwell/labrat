# Copyright 2026 LabRat contributors
# SPDX-License-Identifier: Apache-2.0

"""Check NVIDIA graphics cards from nvidia_gpu_exporter: parsing, settings, collection, machines, and verdicts."""

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import unittest
from unittest.mock import patch

from sqlalchemy import select

import test_step4c as fixture
from labrat import integrations, linux_machines
from labrat.collector import exporter, nvidia, smartctl
from labrat.collector.exporter_collection import collect_exporters
from labrat.collector.runner import poll_once
from labrat.discovery.models import DiscoverySource, ExporterTarget
from labrat.machine_health import gpu_health

FIXTURES = Path(__file__).parent / "fixtures"
REAL_BATCH = exporter.run_batch
PAGES = {
    ("192.0.2.20", 9100): "node_exporter/linux_gpu.prom", ("192.0.2.20", 9835): "nvidia_gpu_exporter/two_cards.prom",
    ("192.0.2.50", 9835): "nvidia_gpu_exporter/hot.prom", ("192.0.2.60", 9835): "nvidia_gpu_exporter/failed.prom",
    ("192.0.2.70", 9835): "node_exporter/linux_gpu.prom",
}
CONFIG = {"integrations": {
    "node_exporter": {"lab": {"targets": ["http://192.0.2.20:9100"], "interval_seconds": 20}},
    "nvidia_gpu_exporter": {"lab": {"targets": ["http://192.0.2.20:9835", "http://192.0.2.50:9835",
                                                "http://192.0.2.60:9835"], "interval_seconds": 60}},
}}


def page(name):
    """Read a fixture page.

    Args:
        name: Its path under ``tests/fixtures``.

    Returns:
        str: The page.
    """
    return (FIXTURES / name).read_text(encoding="utf-8")


def fake_batch(targets, deadline, **kwargs):
    """Run the real batch with fixture pages instead of the network.

    Args:
        targets: The batch's targets.
        deadline: The batch deadline.
        **kwargs: Passed on (the parser).

    Returns:
        list: Outcomes.
    """
    def fetcher(target, _deadline):
        host, port = target.key.split("//", 1)[1].split("/", 1)[0].rsplit(":", 1)
        name = PAGES.get((host, int(port)))
        return (page(name), None) if name else (None, "connection")
    return REAL_BATCH(targets, deadline, fetcher=fetcher, parser=kwargs.get("parser"))


class ParseTests(unittest.TestCase):
    """Card records from a real (anonymised) page and invented ones."""

    def test_two_cards(self):
        found = nvidia.parse(page("nvidia_gpu_exporter/two_cards.prom"))
        self.assertEqual((found["error"], found["exporter"]), (None, {"version": "1.19.0"}))
        big, small = found["cards"]
        self.assertEqual((big["index"], big["name"], big["driver"], big["cuda"]),
                         (0, "NVIDIA EXAMPLE GPU A", "580.00.01", "13.0"))
        self.assertEqual((big["temperature_c"], big["fan_percent"], big["power_w"], big["power_limit_w"],
                          big["utilization"], big["memory_used"], big["memory_total"]),
                         (43.0, 0, 20.1, 320.0, 0, 284164096, 17171480576))
        self.assertEqual((small["index"], small["name"], small["temperature_c"], small["fan_percent"],
                          small["power_w"], small["power_limit_w"], small["power_max_w"]),
                         (1, "NVIDIA EXAMPLE GPU B", 40.0, 40, 16.9, 215.0, 260.0))
        self.assertEqual((small["clock_graphics_mhz"], small["clock_graphics_max_mhz"], small["pcie_width"]),
                         (975, 2100, 16))
        self.assertEqual((big["thermal_slowdown"], big["power_brake"], big["memory_temperature_c"]), (None, False, None))
        # The UUID and serial number are joined on, never kept.
        text = json.dumps(found)
        self.assertNotIn("GPU-0000", text)
        self.assertNotIn("serial", text)

    def test_hot_card_and_failed_run(self):
        hot = nvidia.parse(page("nvidia_gpu_exporter/hot.prom"))["cards"][1]
        self.assertEqual((hot["temperature_c"], hot["thermal_slowdown"], hot["power_brake"]), (88.0, "hardware", True))
        failed = nvidia.parse(page("nvidia_gpu_exporter/failed.prom"))
        self.assertEqual((failed["cards"], failed["error"]), ([], "nvidia-smi failed"))

    def test_other_pages_are_not_nvidia(self):
        self.assertIsNone(nvidia.parse(page("node_exporter/linux_gpu.prom")))
        self.assertIsNone(nvidia.parse("<html>sign in</html>"))
        self.assertIsNone(nvidia.parse(""))

    def test_odd_values(self):
        text = "\n".join([
            'nvidia_smi_gpu_info{uuid="a",name="[N/A]",index="x",driver_version=""} 1',
            'nvidia_smi_temperature_gpu{uuid="a"} 900',
            'nvidia_smi_fan_speed_ratio{uuid="a"} 3',
            'nvidia_smi_power_draw_instant_watts{uuid="a"} 12.34',
            'nvidia_smi_power_limit_watts{uuid="a"} 100',
            'nvidia_smi_clocks_event_reasons_sw_thermal_slowdown{uuid="a"} 1',
            'nvidia_smi_temperature_gpu{uuid="b"} 30',
            'nvidia_smi_temperature_gpu{uuid="c"} NaN',
        ])
        cards = nvidia.parse(text)["cards"]
        self.assertEqual(len(cards), 2)
        odd = next(card for card in cards if card["temperature_c"] is None)
        self.assertEqual((odd["name"], odd["index"], odd["driver"], odd["fan_percent"], odd["power_w"],
                          odd["power_limit_w"], odd["thermal_slowdown"]), (None, None, None, None, 12.3, 100.0, "software"))


class OptionsTests(unittest.TestCase):
    """Settings are read the way the other exporter integrations read theirs."""

    def test_options(self):
        found = nvidia.options({"targets": "http://192.0.2.20:9835\n\nhttp://192.0.2.20:9835/metrics\n",
                                "username": "labrat", "password": "secret"})
        self.assertEqual((found["targets"], found["auth"], found["interval"]),
                         (["http://192.0.2.20:9835/metrics"], ("labrat", "secret"), 60))
        self.assertEqual(nvidia.options({"targets": [], "interval_seconds": 0})["interval"], 0)
        for bad in ({"targets": ["http://u:p@192.0.2.20:9835"]}, {"targets": "x", "interval_seconds": 10},
                    {"targets": {"a": 1}}, {"targets": [f"http://192.0.2.{n}:9835" for n in range(65)]},
                    {"targets": [], "interval_seconds": "60"}):
            with self.assertRaises(ValueError):
                nvidia.options(bad)

    def test_settle_keeps_last_cards_on_failure(self):
        target = exporter.Target("http://192.0.2.20:9835/metrics", None, True, None)
        when = datetime(2026, 12, 3, 12, tzinfo=timezone.utc)
        good = exporter.Outcome(target, "read", snapshot=nvidia.parse(page("nvidia_gpu_exporter/two_cards.prom")),
                                requested_at=when)
        state = nvidia.settle(None, good, 60)
        self.assertEqual((len(state["gpus"]["cards"]), state["gpus"]["available"], state["url_host"]),
                         (2, True, "192.0.2.20"))
        failed = exporter.Outcome(target, "read", snapshot=nvidia.parse(page("nvidia_gpu_exporter/failed.prom")),
                                  requested_at=when + timedelta(minutes=1))
        later = nvidia.settle(state, failed, 60)
        self.assertEqual((len(later["gpus"]["cards"]), later["gpus"]["available"], later["gpus"]["error"],
                          later["gpus"]["sampled_at"]), (2, False, "nvidia-smi failed", state["gpus"]["sampled_at"]))
        gone = nvidia.settle(later, exporter.Outcome(target, "failed", error="timeout", requested_at=when), 60)
        self.assertEqual(gone["gpus"]["error"], "timeout")
        self.assertIsNone(nvidia.settle(state, exporter.Outcome(target, "deferred"), 60))


class HealthTests(unittest.TestCase):
    """Card verdicts."""

    def test_verdicts(self):
        self.assertEqual(gpu_health({"temperature_c": 84.9}), {"status": "ok", "reasons": []})
        hot = gpu_health({"temperature_c": 85, "memory_temperature_c": 96, "thermal_slowdown": "software",
                          "power_brake": True})
        self.assertEqual(hot["status"], "warning")
        self.assertEqual([item["text"] for item in hot["reasons"]], [
            "85 °C (limit 85 °C)", "memory 96 °C (limit 95 °C)",
            "clocks held down by heat (software thermal slowdown)", "hardware power brake engaged"])


class MachineTests(unittest.TestCase):
    """Cards show on the machine whose node_exporter shares their host."""

    setUp = fixture.Step4CTests.setUp

    def collect(self, config=CONFIG):
        """Register the sources and read every target once.

        Args:
            config: The configuration to collect with.

        Returns:
            int: Card targets read successfully.
        """
        with self.factory.begin() as db:
            for kind in ("node_exporter", "nvidia_gpu_exporter"):
                if db.scalar(select(DiscoverySource).where(DiscoverySource.kind == kind)) is None:
                    db.add(DiscoverySource(name=f"{kind}:lab", kind=kind, config_name="lab"))
        with patch.object(exporter, "run_batch", fake_batch):
            collect_exporters(self.factory, config, 60)
            return nvidia.collect(self.factory, config, 60)

    def machines(self, now=None):
        """The Linux machines by host.

        Args:
            now: The time to judge at.

        Returns:
            dict: Machine views by host.
        """
        with self.factory() as db:
            return {machine["host"]: machine for machine in linux_machines.machines(db, now)}

    def test_cards_pair_with_node_exporter(self):
        self.assertEqual(self.collect(), 2)  # The failed nvidia-smi page still answered.
        machine = self.machines()["192.0.2.20"]
        self.assertEqual(machine["health"]["status"], "ok")
        names = [(gpu["name"], gpu["vendor"], gpu.get("model")) for gpu in machine["gpus"]]
        self.assertEqual(names, [("GPU 1", None, None), ("GPU 2", "nvidia", "NVIDIA EXAMPLE GPU A"),
                                 ("GPU 3", "nvidia", "NVIDIA EXAMPLE GPU B")])
        card = machine["gpus"][1]
        self.assertEqual((card["temperature"], card["fan_percent"], card["power_w"], card["power_cap_w"],
                          card["current"], card["verdict"]["status"]), (43.0, 0, 20.1, 320.0, True, "ok"))
        gpu = machine["exporters"]["gpu"]
        self.assertEqual((gpu["target"], gpu["current"], gpu["version"]),
                         ("http://192.0.2.20:9835/metrics", True, "1.19.0"))

    def test_cards_alone_hot_and_failed(self):
        self.collect()
        machines = self.machines()
        hot = machines["192.0.2.50"]
        self.assertEqual((hot["name"], hot["status"], hot["health"]["status"]), ("192.0.2.50", "online", "warning"))
        self.assertEqual({(item["part"], item["text"]) for item in hot["health"]["reasons"]}, {
            ("NVIDIA EXAMPLE GPU B", "88 °C (limit 85 °C)"),
            ("NVIDIA EXAMPLE GPU B", "clocks held down by heat (hardware thermal slowdown)"),
            ("NVIDIA EXAMPLE GPU B", "hardware power brake engaged")})
        failed = machines["192.0.2.60"]
        self.assertEqual((failed["status"], failed["health"]["status"]), ("unreachable", "unknown"))
        self.assertEqual(failed["health"]["reasons"][0]["text"], "no data: never read (nvidia-smi failed)")
        self.assertEqual(failed["health"]["reasons"][0]["part"], "nvidia_gpu_exporter")

    def test_unreachable_exporter_means_no_card_data(self):
        self.collect()
        config = json.loads(json.dumps(CONFIG))
        PAGES_BACKUP = dict(PAGES)
        try:
            del PAGES[("192.0.2.20", 9835)]
            with self.factory.begin() as db:
                for row in db.scalars(select(ExporterTarget)):
                    state = json.loads(row.state_json)
                    state.pop("requested_at", None)  # Due again now.
                    row.state_json = json.dumps(state)
            self.collect(config)
        finally:
            PAGES.clear()
            PAGES.update(PAGES_BACKUP)
        machine = self.machines(datetime.now(timezone.utc) + timedelta(minutes=10))["192.0.2.20"]
        # node_exporter is stale too by then; its card data still says so.
        self.assertEqual(machine["health"]["status"], "unknown")
        machine = self.machines()["192.0.2.20"]
        self.assertEqual(machine["health"]["status"], "warning")
        self.assertEqual(machine["health"]["reasons"][0]["part"], "graphics cards")
        self.assertTrue(machine["health"]["reasons"][0]["text"].startswith("no graphics-card data since "))
        self.assertEqual(machine["exporters"]["gpu"]["error"], "connection")
        self.assertFalse(machine["gpus"][1]["current"])

    def test_settings_list_where_cards_show(self):
        self.collect()
        with self.factory() as db:
            source = db.scalar(select(DiscoverySource).where(DiscoverySource.kind == "nvidia_gpu_exporter"))
            rows = {row["target"]: row for row in integrations._paired_targets(db, source, "gpu")}
        self.assertEqual(rows["http://192.0.2.20:9835/metrics"]["reason"],
                         "2 graphics cards; paired with the node_exporter on the same host")
        self.assertEqual(rows["http://192.0.2.60:9835/metrics"]["error"], "nvidia-smi failed")
        self.assertIn("machine of its own", rows["http://192.0.2.50:9835/metrics"]["reason"])

    def test_housekeeping_drops_removed_targets(self):
        self.collect()
        config = json.loads(json.dumps(CONFIG))
        config["integrations"]["nvidia_gpu_exporter"]["lab"]["targets"] = ["http://192.0.2.20:9835"]
        self.collect(config)
        with self.factory() as db:
            keys = sorted(row.target_key for row in db.scalars(select(ExporterTarget)))
        self.assertEqual(keys, ["http://192.0.2.20:9100/metrics", "http://192.0.2.20:9835/metrics"])

    def test_runner_reads_cards_after_the_scan(self):
        with self.factory.begin() as db:
            db.add(DiscoverySource(name="nvidia_gpu_exporter:lab", kind="nvidia_gpu_exporter", config_name="lab"))
        with patch.object(exporter, "run_batch", fake_batch), patch.object(smartctl, "collect", wraps=smartctl.collect) as spy:
            poll_once(self.factory, CONFIG, adapters={})
        self.assertIn("nvidia_gpu_exporter", [call.kwargs.get("kind") for call in spy.call_args_list])
        with self.factory() as db:
            source = db.scalar(select(DiscoverySource).where(DiscoverySource.kind == "nvidia_gpu_exporter"))
            self.assertEqual(source.last_error, "1 of 3 exporter(s) could not be read")  # nvidia-smi failed on one.
            self.assertIsNotNone(source.last_success_at)


class ConnectionTests(unittest.TestCase):
    """The Settings connection test."""

    def run_test(self, settings):
        """Run the nvidia_gpu_exporter connection test with fixture pages.

        Args:
            settings: The settings to test.

        Returns:
            tuple[bool, str]: The result.
        """
        with patch.object(exporter, "run_batch", fake_batch):
            return integrations.test_connection("nvidia_gpu_exporter", settings)

    def test_results(self):
        self.assertEqual(self.run_test({"targets": ["http://192.0.2.20:9835"]}), (True,
                         "Connection successful. The first exporter reports 2 graphics cards: "
                         "NVIDIA EXAMPLE GPU A, NVIDIA EXAMPLE GPU B."))
        self.assertFalse(self.run_test({"targets": ["http://192.0.2.60:9835"]})[0])
        self.assertEqual(self.run_test({"targets": ["http://192.0.2.70:9835"]}),
                         (False, "That address did not answer with nvidia_gpu_exporter metrics."))
        self.assertEqual(self.run_test({"targets": ["http://192.0.2.99:9835"]}),
                         (False, "The exporter could not be reached."))
        self.assertEqual(self.run_test({"targets": []}), (False, "Add an exporter URL first."))
        self.assertEqual(self.run_test({"targets": ["ftp://x"]}), (False, "Check the exporter URLs first."))

    def test_settings_validation(self):
        integrations._check_exporter("nvidia_gpu_exporter", {"targets": ["http://192.0.2.20:9835"], "interval_seconds": 0})
        with self.assertRaises(integrations.IntegrationError):
            integrations._check_exporter("nvidia_gpu_exporter", {"targets": ["http://u:p@192.0.2.20:9835"]})


if __name__ == "__main__":
    unittest.main()
