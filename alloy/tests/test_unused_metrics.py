"""host_metrics.kubelet and self_monitor leave out what nobody reads, and nothing else."""

import json
import pathlib
import re
import tempfile
import unittest
import urllib.request

from harness import MODULES, Alloy, Server, Sink, module, wait_until

REPOSITORY = MODULES.parents[1]

POD = 'id="/kubepods.slice/a",namespace="ns",pod="p"'
CONTAINER = POD + ',container="c",image="i",name="n"'

# Some of what a kubelet exposes, by path. The first list is what the module
# ships, the second what it drops.
KUBELET = {
    "/metrics": (
        [
            "kubelet_running_pods{}",
            'kubelet_volume_stats_used_bytes{namespace="ns",persistentvolumeclaim="data"}',
            'kubelet_runtime_operations_duration_seconds_bucket{le="0.005"}',
            'storage_operation_duration_seconds_bucket{le="0.5"}',
            'storage_operation_duration_seconds_bucket{le="+Inf"}',
            "workqueue_queue_duration_seconds_count{}",
            "go_goroutines{}",
        ],
        [
            'kubernetes_feature_enabled{name="SomeFeature"}',
            'storage_operation_duration_seconds_bucket{le="0.25"}',
            'storage_operation_duration_seconds_bucket{le="120"}',
            'workqueue_queue_duration_seconds_bucket{le="1"}',
            'rest_client_request_size_bytes_bucket{le="64"}',
            'go_sched_latencies_seconds_bucket{le="1"}',
        ],
    ),
    "/metrics/cadvisor": (
        [
            "machine_cpu_cores{}",
            f"container_cpu_usage_seconds_total{{{CONTAINER}}}",
            f"container_cpu_cfs_throttled_seconds_total{{{CONTAINER}}}",
            f"container_memory_working_set_bytes{{{CONTAINER}}}",
            f"container_memory_swap{{{CONTAINER}}}",
            f"container_spec_memory_limit_bytes{{{CONTAINER}}}",
            f'container_memory_failures_total{{{CONTAINER},scope="container"}}',
            f'container_network_receive_bytes_total{{{POD},interface="eth0"}}',
        ],
        [
            'container_memory_working_set_bytes{id="/"}',
            'container_memory_working_set_bytes{id="/system.slice/kubelet.service"}',
            f"container_cpu_system_seconds_total{{{CONTAINER}}}",
            f"container_spec_cpu_shares{{{CONTAINER}}}",
            f"container_spec_memory_swap_limit_bytes{{{CONTAINER}}}",
            f'container_tasks_state{{{CONTAINER},state="running"}}',
            f'container_memory_failures_total{{{CONTAINER},scope="hierarchy"}}',
            f'container_network_receive_bytes_total{{{POD},interface="cali0123"}}',
        ],
    ),
    "/metrics/probes": (
        ['prober_probe_total{pod="p"}', 'prober_probe_duration_seconds_count{pod="p"}'],
        ['prober_probe_duration_seconds_bucket{pod="p",le="1"}'],
    ),
    "/metrics/resource": (
        [
            "node_memory_working_set_bytes{}",
            'pod_memory_working_set_bytes{namespace="ns",pod="p"}',
            'container_swap_usage_bytes{namespace="ns",pod="p",container="c"}',
        ],
        [
            'container_memory_working_set_bytes{namespace="ns",pod="p",container="c"}',
            'container_cpu_usage_seconds_total{namespace="ns",pod="p",container="c"}',
        ],
    ),
}

# Every series gets a value of its own, which tells what arrived. They start
# well above those of up and scrape_*.
SERIES = [(path, line) for path, lists in KUBELET.items() for lines in lists for line in lines]
VALUES = {series: number for number, series in enumerate(SERIES, 1000)}


class Kubelet(Server):
    def handle(self, request):
        lines = [f"{line} {VALUES[path, line]}\n" for path, line in SERIES if path == request.path]
        self.reply(request, "".join(lines).encode(), content_type="text/plain; version=0.0.4")


def dropped_names(name):
    """Return the module's regexes that drop a metric by its name alone."""
    unused = module(name).split('prometheus.relabel "unused" {')[1].split("\n\t}\n")[0]
    rules = re.findall(r'source_labels = \["__name__"\]\n\s*regex\s*= ("(?:[^"\\]|\\.)*")', unused)
    return [re.compile(json.loads(regex)) for regex in rules]


class UnusedMetrics(unittest.TestCase):
    maxDiff = None

    def test_kubelet(self):
        with Kubelet() as kubelet, Sink() as sink, tempfile.TemporaryDirectory() as tmp:
            token = pathlib.Path(tmp, "token")
            token.write_text("token", encoding="ascii")
            target = {
                "__address__": kubelet.address,
                "__meta_kubernetes_node_name": "node1",
            }
            patches = [
                # This node instead of a Kubernetes API, over plain HTTP.
                ('discovery.kubernetes "nodes" {\n\t\trole = "node"\n\t}', ""),
                (
                    "discovery.kubernetes.nodes.targets",
                    json.dumps([target]).replace('": "', '" = "'),
                ),
                ('scheme       = "https"', 'scheme = "http"'),
                (
                    'ca_file              = "/var/run/secrets/kubernetes.io/serviceaccount/ca.crt"',
                    "",
                ),
                (
                    '"/var/run/secrets/kubernetes.io/serviceaccount/token"',
                    json.dumps(token.as_posix()),
                ),
                ('scrape_interval = "30s"', 'scrape_interval = "1s"'),
                ('scrape_timeout  = "10s"', 'scrape_timeout = "1s"'),
            ]
            config = "".join(
                f"""
host_metrics.kubelet "{tenant}" {{
	tenant_id    = "{tenant}"
	endpoint_url = "{sink.url}/api/v1/push"
	node_name    = "node1"
	drop_unused  = {drop_unused}
}}
"""
                for tenant, drop_unused in (("trimmed", "true"), ("everything", "false"))
            )

            def shipped(tenant):
                """Return the series of the kubelet that arrived, by path."""
                values = {value for t, _, value in list(sink.samples) if t == tenant}
                found = {path: set() for path in KUBELET}
                for (path, line), value in VALUES.items():
                    if value in values:
                        found[path].add(line)
                return found

            def scraped(tenant):
                """Return whether each path was scraped twice, for the first to have arrived."""
                paths = [
                    labels["metrics_path"]
                    for t, labels, _ in list(sink.samples)
                    if t == tenant and labels["__name__"] == "scrape_duration_seconds"
                ]
                return all(paths.count(path) >= 2 for path in KUBELET)

            with Alloy(config, {"host_metrics": module("host_metrics", patches)}):
                wait_until(lambda: scraped("trimmed") and scraped("everything"), "two scrapes")

        self.assertEqual(
            shipped("trimmed"), {path: set(kept) for path, (kept, _) in KUBELET.items()}
        )
        self.assertEqual(
            shipped("everything"),
            {path: set(kept + dropped) for path, (kept, dropped) in KUBELET.items()},
        )

    def test_self_monitor(self):
        config = ""
        with Sink() as sink:
            for tenant, drop_unused in (("trimmed", "true"), ("everything", "false")):
                config += f"""
self_monitor.default "{tenant}" {{
	tenant_id           = "{tenant}"
	metrics_endpoint    = "{sink.url}/api/v1/push"
	metrics_drop_unused = {drop_unused}
}}
"""
            faster = [
                (
                    "targets    = prometheus.exporter.self.alloy.targets",
                    'targets = prometheus.exporter.self.alloy.targets\nscrape_interval = "1s"\nscrape_timeout = "1s"',
                ),
            ]

            def names(tenant):
                return [
                    labels["__name__"] for t, labels, _ in list(sink.samples) if t == tenant
                ]

            def scraped_since(before):
                return all(
                    names(tenant).count("alloy_build_info") >= before[tenant] + 3 for tenant in before
                )

            with Alloy(config, {"self_monitor": module("self_monitor", faster)}) as alloy:
                with urllib.request.urlopen(f"{alloy.url}/metrics", timeout=10) as response:
                    text = response.read().decode()
                exposed = set(re.findall(r"^([a-zA-Z_:][a-zA-Z0-9_:]*)", text, re.MULTILINE))
                before = {t: names(t).count("alloy_build_info") for t in ("trimmed", "everything")}
                wait_until(lambda: scraped_since(before), "three more scrapes")

        self.assertEqual(exposed - set(names("everything")), set())

        dropped = exposed - set(names("trimmed"))
        self.assertGreater(len(dropped), 50)
        regexes = dropped_names("self_monitor")
        for name in exposed:
            with self.subTest(name=name):
                self.assertEqual(name in dropped, any(r.fullmatch(name) for r in regexes))

    def test_nothing_that_is_read_here_is_dropped(self):
        files = [*REPOSITORY.glob("rules/**/*.yaml"), *REPOSITORY.glob("dashboards/*.json")]
        words = set()
        for file in files:
            words.update(re.findall(r"[a-zA-Z_:][a-zA-Z0-9_:]*", file.read_text(encoding="utf-8")))
        self.assertIn("up", words)
        for name in ("host_metrics", "self_monitor"):
            regexes = dropped_names(name)
            self.assertGreater(len(regexes), 1)
            self.assertEqual({w for w in words for r in regexes if r.fullmatch(w)}, set(), name)


if __name__ == "__main__":
    unittest.main()
