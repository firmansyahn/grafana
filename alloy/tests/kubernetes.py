"""A Kubernetes API with a fixed set of pods, for the modules that watch them."""

import json
import threading
import urllib.parse

from harness import Server


def pod(namespace, name, ip="192.0.2.1", container="app", node="node1"):
    """Return a running pod with one container. Its uid is `<name>-uid`."""
    return {
        "metadata": {"namespace": namespace, "name": name, "uid": f"{name}-uid"},
        "spec": {"nodeName": node, "containers": [{"name": container}]},
        "status": {
            "phase": "Running",
            "podIP": ip,
            "podIPs": [{"ip": ip}],
            "containerStatuses": [
                {
                    "name": container,
                    "containerID": "containerd://" + 64 * "a",
                    "state": {"running": {}},
                }
            ],
        },
    }


class Kubernetes(Server):
    """Serves the pods, and `logs` as what each of their containers logged."""

    def __init__(self, pods, logs=()):
        super().__init__()
        self._pods = pods
        self._logs = logs
        self._stopped = threading.Event()

    def __exit__(self, *exc):
        self._stopped.set()
        super().__exit__(*exc)

    @property
    def kubeconfig(self):
        return json.dumps(
            {
                "apiVersion": "v1",
                "kind": "Config",
                "clusters": [{"name": "fake", "cluster": {"server": self.url}}],
                "users": [{"name": "fake", "user": {}}],
                "contexts": [{"name": "fake", "context": {"cluster": "fake", "user": "fake"}}],
                "current-context": "fake",
            }
        )

    def handle(self, request):
        url = urllib.parse.urlsplit(request.path)
        query = dict(urllib.parse.parse_qsl(url.query))
        resource = url.path.rsplit("/", 1)[-1]
        if resource == "log":
            stamp = "2026-01-02T03:04:05.000000000Z"
            self._stream(request, "".join(f"{stamp} {line}\n" for line in self._logs))
        elif "sendInitialEvents" in query:
            # An API server without streaming lists; clients then list and watch.
            status = {"kind": "Status", "apiVersion": "v1", "status": "Failure", "code": 422}
            self.reply(request, json.dumps(status).encode(), status=422)
        elif "watch" in query:
            self._stream(request, "")  # nothing ever changes
        elif resource == "version":
            self.reply(request, b'{"major": "1", "minor": "34", "gitVersion": "v1.34.0"}')
        else:
            kind = {"pods": "Pod", "namespaces": "Namespace", "replicasets": "ReplicaSet"}[resource]
            items = {
                "kind": f"{kind}List",
                "apiVersion": "apps/v1" if kind == "ReplicaSet" else "v1",
                "metadata": {"resourceVersion": "1"},
                "items": self._pods if kind == "Pod" else [],
            }
            self.reply(request, json.dumps(items).encode())

    def _stream(self, request, text):
        """Send text, then leave the response open like a watch or a followed log."""
        request.send_response(200)
        request.send_header("Content-Type", "application/json")
        request.send_header("Connection", "close")
        request.end_headers()
        request.wfile.write(text.encode())
        request.wfile.flush()
        self._stopped.wait()
