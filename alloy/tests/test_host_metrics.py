"""host_metrics.unix reports the network of the node, not of the pod it runs in."""

import os
import re
import socket
import unittest

from harness import Alloy, Sink, module, wait_until

# This machine is the node: its own directories instead of the mounts, and
# shorter intervals.
THIS_NODE = [
    ('"/host/root/', '"/'),
    ('"/host/root"', '"/"'),
    ('"/host/proc', '"/proc'),
    ('"/host/sys"', '"/sys"'),
    ('scrape_interval = "30s"', 'scrape_interval = "1s"'),
    ('scrape_timeout  = "10s"', 'scrape_timeout = "1s"'),
]

# The node's side of a pod or container, which has no place in node metrics.
PER_POD = re.compile(r"veth.*|cali.*|[a-f0-9]{15}")


def has_own_network():
    """Return whether this process is in a network namespace of its own."""
    try:
        return os.readlink("/proc/self/ns/net") != os.readlink("/proc/1/ns/net")
    except OSError:
        return False


def received(pid):
    """Return the bytes each device received, as the process sees them."""
    with open(f"/proc/{pid}/net/dev", encoding="ascii") as f:
        lines = f.readlines()[2:]
    devices = (line.split(":") for line in lines)
    return {name.strip(): int(counters.split()[0]) for name, counters in devices}


@unittest.skipUnless(has_own_network(), "needs alloy/test.sh to run as root on Linux")
class HostMetricsInAPod(unittest.TestCase):
    def collect(self, env):
        """Return {metric name: [(labels, value), ...]} for a few scrapes."""
        with Sink() as sink:
            config = f"""
host_metrics.unix "node" {{
	tenant_id    = "my-tenant"
	endpoint_url = "{sink.url}/api/v1/push"
	node_name    = "node1"
}}
"""

            def metrics():
                found = {}
                for _, labels, value in list(sink.samples):
                    found.setdefault(labels.pop("__name__"), []).append((labels, value))
                return found

            def scraped():
                found = {labels["__name__"] for _, labels, _ in list(sink.samples)}
                return {"node_load1", "node_network_receive_bytes_total"} <= found

            with Alloy(config, {"host_metrics": module("host_metrics", THIS_NODE)}, env=env):
                wait_until(scraped, "the first scrapes")
            return metrics()

    def test_reports_the_nodes_network(self):
        # Sockets that only this pod has.
        ours = [socket.socket(socket.AF_INET, socket.SOCK_DGRAM) for _ in range(100)]
        for s in ours:
            self.addCleanup(s.close)
            s.bind(("127.0.0.1", 0))
        node = received(pid=1)

        metrics = self.collect(env={"KUBERNETES_SERVICE_HOST": "192.0.2.1"})

        reported = {}
        for labels, value in metrics["node_network_receive_bytes_total"]:
            self.assertEqual(labels["node"], "node1")
            self.assertEqual(labels["instance"], "node1")
            self.assertEqual(labels["job"], "integrations/unix")
            reported.setdefault(labels["device"], value)
        self.assertEqual(set(reported), {d for d in node if not PER_POD.fullmatch(d)})
        for device, value in reported.items():
            self.assertGreaterEqual(value, node[device], device)

        self.assertLess(metrics["node_sockstat_UDP_inuse"][0][1], len(ours))
        octets = metrics["node_netstat_IpExt_InOctets"][0][1]
        self.assertGreater(octets, max(received(pid="self").values()))

        success = {labels["collector"]: v for labels, v in metrics["node_scrape_collector_success"]}
        for collector in ("arp", "netdev", "netstat", "sockstat", "udp_queues", "netclass"):
            self.assertEqual(success.get(collector), 1, collector)

        # A pod can only read its own of these, which say nothing about the node.
        self.assertEqual([m for m in metrics if m.startswith(("node_nf_conntrack", "node_ipvs"))], [])

    def test_a_node_is_up_once(self):
        metrics = self.collect(env={})
        # One sample per scrape, however many exporters the module scrapes.
        self.assertAlmostEqual(len(metrics["up"]), len(metrics["node_load1"]), delta=1)
        self.assertEqual(len({tuple(sorted(labels.items())) for labels, _ in metrics["up"]}), 1)

    @unittest.skipUnless(
        os.path.exists("/proc/sys/net/netfilter/nf_conntrack_count"), "no conntrack here"
    )
    def test_keeps_conntrack_outside_kubernetes(self):
        self.assertIn("node_nf_conntrack_entries", self.collect(env={"KUBERNETES_SERVICE_HOST": ""}))


if __name__ == "__main__":
    unittest.main()
