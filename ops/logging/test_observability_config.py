import json
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).parent


class ObservabilityConfigTests(unittest.TestCase):
    def load_yaml(self, name):
        return yaml.safe_load((ROOT / name).read_text(encoding="utf-8"))

    def test_compose_has_single_shared_name_and_private_bounded_services(self):
        compose = self.load_yaml("compose.observability.yaml")
        self.assertEqual(compose["name"], "anylist-observability")
        self.assertEqual({"grafana", "otel-collector", "prometheus", "loki", "tempo"}, set(compose["services"]))
        for service in compose["services"].values():
            self.assertIn("mem_limit", service)
            self.assertTrue(str(service["mem_limit"]).endswith("m"))
        self.assertTrue(str(compose["services"]["grafana"]["ports"][0]).startswith("127.0.0.1:"))
        self.assertTrue(str(compose["services"]["otel-collector"]["ports"][0]).startswith("127.0.0.1:"))
        self.assertNotIn("ports", compose["services"]["prometheus"])
        self.assertIn("--web.enable-otlp-receiver", compose["services"]["prometheus"]["command"])

    def test_collector_pipelines_are_bounded_and_complete(self):
        config = self.load_yaml("otel-collector.yaml")
        self.assertIn("memory_limiter", config["processors"])
        self.assertIn("batch", config["processors"])
        self.assertEqual(set(config["service"]["pipelines"]), {"logs", "traces", "metrics"})
        self.assertEqual(config["service"]["pipelines"]["logs"]["exporters"], ["otlphttp/loki"])
        self.assertEqual(config["service"]["pipelines"]["traces"]["exporters"], ["otlp/tempo"])
        self.assertEqual(config["service"]["pipelines"]["metrics"]["exporters"], ["otlphttp/prometheus"])

    def test_retention_and_grafana_provisioning(self):
        loki = self.load_yaml("loki.yaml")
        tempo = self.load_yaml("tempo.yaml")
        prometheus = self.load_yaml("prometheus.yaml")
        self.assertEqual(loki["limits_config"]["retention_period"], "720h")
        self.assertEqual(tempo["compactor"]["compaction"]["block_retention"], "720h")
        self.assertIn("deployment.environment", prometheus["otlp"]["promote_resource_attributes"])

        datasources = self.load_yaml("grafana/provisioning/datasources/datasources.yaml")
        self.assertEqual(
            {source["uid"] for source in datasources["datasources"]},
            {"anylist-prometheus", "anylist-loki", "anylist-tempo"},
        )
        dashboards = self.load_yaml("grafana/provisioning/dashboards/dashboards.yaml")
        self.assertEqual(dashboards["providers"][0]["options"]["path"], "/var/lib/grafana/dashboards")

        dashboard = json.loads((ROOT / "grafana/dashboards/anylist-operations.json").read_text(encoding="utf-8"))
        self.assertEqual(dashboard["uid"], "anylist-operations")
        var_names = {var["name"] for var in dashboard["templating"]["list"]}
        self.assertIn("environment", var_names)
        panel_types = {panel["type"] for panel in dashboard["panels"]}
        self.assertTrue({"geomap", "stat", "timeseries", "bargauge", "logs"}.issubset(panel_types))


if __name__ == "__main__":
    unittest.main()
