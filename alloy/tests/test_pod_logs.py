"""The pod log modules redact what their headers say, and nothing else."""

import pathlib
import tempfile
import unittest

from harness import Alloy, module, wait_until
from kubernetes import Kubernetes, pod

IMAGE = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk"
BMP = "Qk1GAAAAAAAAADYAAAAoAAAA"
# Made up, in the shape of AWS's. Anything that looks random sets off secret
# scanners.
KEY_ID = "AKIA" + 16 * "X"
SECRET_KEY = 40 * "x"

# What both modules do.
COMMON = {
    "an ordinary line": "an ordinary line",
    f"key {KEY_ID} in use": "key [REDACTED_AWS_KEY_ID] in use",
    f"aws_secret_access_key={SECRET_KEY}": (
        "aws_secret_[REDACTED_AWS_SECRET]_key=[REDACTED_AWS_SECRET]"
    ),
    "x-envoy-peer-metadata: ChoKCkNMVVNURVJfSUQ": "x-envoy-peer-metadata: [REDACTED]",
}

# access-token and signature stay visible in k8s_pod_logs_file on purpose.
FILE = COMMON | {
    f"photo data:image/png;base64,{IMAGE}== end": "photo [REDUCED_IMAGE] end",
    f'{{"imageBase64":"{IMAGE}==","id":7}}': '{"imageBase64":"[REDUCED_IMAGE]","id":7}',
    f'{{"avatar": "{IMAGE}"}}': '{"avatar": "[REDUCED_IMAGE]"}',
    f'{{"image":"{BMP}"}}': '{"image":"[REDUCED_IMAGE]"}',
    "access-token: abc123": "access-token: abc123",
    "signature: abc123": "signature: abc123",
    # Starts like a BMP, but isn't one.
    '{"signature":"QkM2Zm9vYmFyYmF6cXV4"}': '{"signature":"QkM2Zm9vYmFyYmF6cXV4"}',
}

API = COMMON | {
    f"photo data:image/png;base64,{IMAGE}== end": (
        "photo data:image/[REDUCED];base64,[REDUCED] end"
    ),
    "access-token: abc123": "access-token: [REDACTED]",
    '{"signature":"QkM2Zm9vYmFyYmF6cXV4"}': '{"signature":"[REDACTED]"}',
}

# Starts a new record in k8s_pod_logs_file, which joins multi-line ones.
STAMP = "2026-01-02 03:04:05 "


class PodLogs(unittest.TestCase):
    maxDiff = None

    def check(self, name, expected, api, patches):
        config = f"""
{name}.kubernetes "test" {{
	tenant_id    = "my-tenant"
	node_name    = "node1"
	cluster_name = "my-cluster"
	forward_to   = [loki.echo.out.receiver]
}}

loki.echo "out" {{ }}
"""
        discovery = 'discovery.kubernetes "pods" {'
        patches = [(discovery, f'{discovery}\n\t\tapi_server = "{api.url}"'), *patches]
        with Alloy(config, {name: module(name, patches)}) as alloy:
            entries = wait_until(
                lambda: len(alloy.echoed()) >= len(expected) and alloy.echoed(),
                f"{len(expected)} log lines",
            )
        lines = [line.removeprefix(STAMP) for line, _ in entries]
        self.assertEqual(sorted(lines), sorted(expected.values()))

    def test_k8s_pod_logs_file(self):
        my_pod = pod("my-namespace", "my-pod")
        with (
            Kubernetes([my_pod]) as api,
            tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp,
        ):
            log = pathlib.Path(tmp) / "my-namespace_my-pod_my-pod-uid" / "app" / "0.log"
            log.parent.mkdir(parents=True)
            stamp = "2026-01-02T03:04:05.000000000Z stdout F "
            lines = "".join(f"{stamp}{STAMP}{line}\n" for line in FILE)
            log.write_text(lines, encoding="utf-8", newline="\n")
            logs = [("/var/log/pods/", pathlib.Path(tmp).as_posix() + "/")]
            self.check("k8s_pod_logs_file", FILE, api, logs)

    def test_k8s_pod_logs_api(self):
        with Kubernetes([pod("my-namespace", "my-pod")], logs=list(API)) as api:
            source = 'loki.source.kubernetes "pods" {'
            client = f'\n\t\tclient {{\n\t\t\tapi_server = "{api.url}"\n\t\t}}\n'
            self.check("k8s_pod_logs_api", API, api, [(source, source + client)])


if __name__ == "__main__":
    unittest.main()
