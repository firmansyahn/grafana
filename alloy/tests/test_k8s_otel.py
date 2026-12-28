"""k8s_otel files telemetry under the tenant of the pod that sent it."""

import json
import pathlib
import tempfile
import time
import unittest
import urllib.request

from harness import Alloy, Sink, free_address, module, protobuf_fields, wait_until
from kubernetes import Kubernetes, pod

# The test is the sender, so its pod has the address the test connects from.
SENDER = pod("ns-a", "sender", ip="127.0.0.1")
VICTIM = pod("ns-b", "victim", ip="192.0.2.99")

# What a sender in ns-a can say about itself to pass for the pod in ns-b.
CLAIMS = {
    "nothing": [],
    "namespace": [("k8s.namespace.name", "ns-b")],
    "namespace_twice": [("k8s.namespace.name", "ns-b"), ("k8s.namespace.name", "ns-b")],
    "pod_ip": [("k8s.pod.ip", "192.0.2.99")],
    "ip": [("ip", "192.0.2.99")],
    "pod": [("k8s.pod.name", "victim"), ("k8s.pod.uid", "victim-uid")],
}

# What the record should say instead.
REAL = {
    "k8s.namespace.name": "ns-a",
    "k8s.pod.name": "sender",
    "k8s.pod.uid": "sender-uid",
    "k8s.node.name": "node1",
}

# Sent along each time. They say nothing about the tenant, and so are kept.
KEPT = [("k8s.container.name", "my-container"), ("service.name", "my-service")]

SIGNALS = ["logs", "traces", "metrics"]


def otlp(signal, name, attributes):
    """Return an OTLP request with one log record, span or metric called name."""
    now = str(time.time_ns())
    resource = {"attributes": [{"key": k, "value": {"stringValue": v}} for k, v in attributes]}
    if signal == "logs":
        record = {"timeUnixNano": now, "body": {"stringValue": name}}
        scopes = {"scopeLogs": [{"logRecords": [record]}]}
        return {"resourceLogs": [{"resource": resource, **scopes}]}
    if signal == "traces":
        span = {"traceId": 32 * "1", "spanId": 16 * "1", "name": name, "kind": 2}
        span |= {"startTimeUnixNano": now, "endTimeUnixNano": now}
        scopes = {"scopeSpans": [{"spans": [span]}]}
        return {"resourceSpans": [{"resource": resource, **scopes}]}
    metric = {"name": name, "gauge": {"dataPoints": [{"timeUnixNano": now, "asInt": "1"}]}}
    return {"resourceMetrics": [{"resource": resource, "scopeMetrics": [{"metrics": [metric]}]}]}


def resources(body):
    """Yield (attributes, records) for each resource of an OTLP request."""
    # The same numbers for every signal: request.resource_* = 1, with .resource
    # = 1 and the records after it; Resource.attributes = 1; KeyValue.key = 1
    # and .value = 2; AnyValue.string_value = 1.
    for _, entry in protobuf_fields(body):
        attributes, records = {}, b""
        for number, part in protobuf_fields(entry):
            if number != 1:
                records += part
                continue
            for number, attribute in protobuf_fields(part):
                if number == 1:
                    pair = dict(protobuf_fields(attribute))
                    value = dict(protobuf_fields(pair[2]))
                    attributes[pair[1].decode()] = value.get(1, b"").decode()
        yield attributes, records


class TenantIsolation(unittest.TestCase):
    def test_the_connection_decides_the_tenant(self):
        with (
            Kubernetes([SENDER, VICTIM]) as api,
            Sink() as sink,
            tempfile.TemporaryDirectory() as tmp,
        ):
            kubeconfig = pathlib.Path(tmp) / "kubeconfig"
            kubeconfig.write_text(api.kubeconfig, encoding="utf-8")
            receiver = free_address()
            gateway = module(
                "k8s_otel",
                [
                    ("0.0.0.0:4317", free_address()),
                    ("0.0.0.0:4318", receiver),
                    (
                        'otelcol.processor.k8sattributes "default" {',
                        'otelcol.processor.k8sattributes "default" {\n\t\tauth_type = "kubeConfig"\n',
                    ),
                ],
            )
            config = """
k8s_otel.default "otlp" {
	logs_forward_to    = [k8s_otel.tenant_route.a.logs_input, k8s_otel.tenant_route.b.logs_input]
	traces_forward_to  = [k8s_otel.tenant_route.a.traces_input, k8s_otel.tenant_route.b.traces_input]
	metrics_forward_to = [k8s_otel.tenant_route.a.metrics_input, k8s_otel.tenant_route.b.metrics_input]
}
"""
            for tenant in "ab":
                config += f"""
k8s_otel.tenant_route "{tenant}" {{
	tenant_id           = "tenant-{tenant}"
	keep_condition      = `resource.attributes["k8s.namespace.name"] != "ns-{tenant}"`
	logs_endpoint       = "{sink.url}"
	traces_endpoint     = "{sink.url}"
	metrics_endpoint    = "{sink.url}/api/v1/push"
	basic_auth_username = "user"
	basic_auth_password = "pass"
}}
"""

            def send(signal, name, attributes):
                body = json.dumps(otlp(signal, name, attributes)).encode()
                headers = {"Content-Type": "application/json"}
                url = f"http://{receiver}/v1/{signal}"
                urllib.request.urlopen(urllib.request.Request(url, body, headers), timeout=5).close()

            def arrivals(signal, name):
                """Return where the record arrived, as (tenant, attributes or labels)."""
                if signal == "metrics":
                    return [s[:2] for s in list(sink.samples) if s[1]["__name__"] == name]
                exactly = bytes([len(name)]) + name.encode()
                return [
                    (tenant, attributes)
                    for tenant, path, body in list(sink.writes)
                    if path == f"/v1/{signal}"
                    for attributes, records in resources(body)
                    if exactly in records
                ]

            def warmed_up():
                send("logs", "warm_up", [])
                return arrivals("logs", "warm_up")

            with Alloy(config, {"k8s_otel": gateway}, env={"KUBECONFIG": str(kubeconfig)}):
                wait_until(warmed_up, "the gateway to know the sender's pod")
                cases = [(s, f"{s}_claiming_{c}", c) for s in SIGNALS for c in CLAIMS]
                for signal, name, claim in cases:
                    send(signal, name, CLAIMS[claim] + KEPT)
                wait_until(
                    lambda: all(arrivals(signal, name) for signal, name, _ in cases),
                    "every record to reach a tenant",
                )

        for signal, name, claim in cases:
            with self.subTest(signal=signal, claim=claim):
                [(tenant, found)] = arrivals(signal, name)
                self.assertEqual(tenant, "tenant-a")
                if signal == "metrics":
                    self.assertEqual((found["namespace"], found["pod"]), ("ns-a", "sender"))
                else:
                    self.assertEqual(found, found | REAL | dict(KEPT))
                    self.assertNotIn("k8s.pod.ip", found)


if __name__ == "__main__":
    unittest.main()
