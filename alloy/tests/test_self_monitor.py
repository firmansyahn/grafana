"""self_monitor sends Alloy's own metrics and logs to the tenant it is given."""

import unittest

from harness import Alloy, Sink, module, wait_until

# The module leaves the interval at Alloy's default of a minute.
FASTER = [
    (
        "targets    = prometheus.exporter.self.alloy.targets",
        'targets = prometheus.exporter.self.alloy.targets\nscrape_interval = "1s"\nscrape_timeout = "1s"',
    ),
]


class SelfMonitor(unittest.TestCase):
    def test_metrics_and_logs_reach_the_tenant(self):
        with Sink() as sink:
            config = f"""
logging {{
	write_to = [self_monitor.default.alloy.logs_receiver]
}}

self_monitor.default "alloy" {{
	tenant_id        = "my-tenant"
	metrics_endpoint = "{sink.url}/api/v1/push"
	logs_endpoint    = "{sink.url}/loki/api/v1/push"
	cluster_name     = "my-cluster"
}}
"""
            with Alloy(config, {"self_monitor": module("self_monitor", FASTER)}):
                build_info = wait_until(
                    lambda: [s for s in sink.samples if s[1]["__name__"] == "alloy_build_info"],
                    "alloy_build_info",
                )
                logs = wait_until(
                    lambda: [w for w in sink.writes if w[1] == "/loki/api/v1/push"],
                    "a push of Alloy's own logs",
                )

        tenant, labels, value = build_info[0]
        self.assertEqual((tenant, value), ("my-tenant", 1))
        self.assertEqual(labels["cluster_name"], "my-cluster")
        self.assertTrue(labels["instance"])

        tenant, _, body = logs[0]
        self.assertEqual(tenant, "my-tenant")
        self.assertIn(b'cluster_name="my-cluster"', body)


if __name__ == "__main__":
    unittest.main()
