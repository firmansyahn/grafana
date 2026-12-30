"""host_metrics.control_plane reports when a node's certificates expire.

Needs openssl, for certificates with dates of its own choosing.
"""

import calendar
import json
import pathlib
import shutil
import socket
import ssl
import subprocess
import tempfile
import threading
import time
import unittest

from harness import Alloy, Sink, free_address, module, wait_until

OPENSSL = shutil.which("openssl")

# An openssl CA that signs whatever it is given.
CA = """
[ca]
default_ca = test
[test]
database = index.txt
new_certs_dir = .
serial = serial
default_md = sha256
policy = any
[any]
commonName = supplied
[req]
distinguished_name = any
"""


def node(name, *labels):
    """Return a node at 127.0.0.1 the way discovery.kubernetes describes it."""
    target = {
        "__address__": "127.0.0.1:10250",
        "__meta_kubernetes_node_name": name,
        "__meta_kubernetes_node_address_InternalIP": "127.0.0.1",
    }
    return target | {f"__meta_kubernetes_node_labelpresent_{label}": "true" for label in labels}


# When the certificates expire.
IN_2099 = calendar.timegm((2099, 12, 31, 0, 0, 0))
IN_2021 = calendar.timegm((2021, 1, 1, 0, 0, 0))

CONTROL_PLANE = "node_role_kubernetes_io_control_plane"
NODES = [node("cp1", CONTROL_PLANE), node("cp2", CONTROL_PLANE), node("worker1")]

# A fixed set of nodes instead of a Kubernetes API, and shorter intervals.
PATCHES = [
    ('discovery.kubernetes "nodes" {\n\t\trole = "node"\n\t}', ""),
    ("discovery.kubernetes.nodes.targets", json.dumps(NODES).replace('": "', '" = "')),
    ('scrape_interval = "30s"', 'scrape_interval = "1s"'),
    ('scrape_interval = "2m"', 'scrape_interval = "1s"'),
    ('scrape_timeout  = "10s"', 'scrape_timeout = "1s"'),
]


def certificate(directory, name, not_after):
    """Create a self-signed certificate, and return the file with it and its key."""
    directory = pathlib.Path(directory, name)
    directory.mkdir()
    (directory / "ca.cnf").write_text(CA, encoding="ascii")
    (directory / "index.txt").touch()
    (directory / "serial").write_text("01\n", encoding="ascii")

    def openssl(*args):
        command = [OPENSSL, args[0], "-config", "ca.cnf", *args[1:]]
        subprocess.run(command, cwd=directory, check=True, capture_output=True)

    openssl(
        *("req", "-new", "-newkey", "rsa:2048", "-nodes", "-subj", f"/CN={name}"),
        *("-keyout", "key.pem", "-out", "request.pem"),
    )
    dates = [time.strftime("%Y%m%d%H%M%SZ", time.gmtime(when)) for when in (0, not_after)]
    openssl(
        *("ca", "-batch", "-notext", "-selfsign", "-keyfile", "key.pem", "-in", "request.pem"),
        *("-startdate", dates[0], "-enddate", dates[1], "-out", "cert.pem"),
    )
    both = directory / "both.pem"
    both.write_bytes((directory / "cert.pem").read_bytes() + (directory / "key.pem").read_bytes())
    return both


class TLSServer:
    """Presents a certificate on a free port, for as long as the with block runs."""

    def __init__(self, certificate, wants_client_certificate=False):
        self._context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self._context.load_cert_chain(certificate)
        if wants_client_certificate:
            self._context.verify_mode = ssl.CERT_REQUIRED
            self._context.load_verify_locations(certificate)
        self._listener = socket.create_server(("127.0.0.1", 0))
        self.port = str(self._listener.getsockname()[1])

    def __enter__(self):
        threading.Thread(target=self._serve, daemon=True).start()
        return self

    def __exit__(self, *_):
        self._listener.close()

    def _serve(self):
        while True:
            try:
                connection, _ = self._listener.accept()
            except OSError:  # closed
                return
            try:
                with self._context.wrap_socket(connection, server_side=True) as tls:
                    tls.recv(1)
            except OSError:  # no client certificate, or gone already
                connection.close()


@unittest.skipUnless(OPENSSL, "needs openssl")
class ControlPlane(unittest.TestCase):
    def test_certificates_and_ports_left_out(self):
        closed = free_address().split(":")[1]
        with (
            tempfile.TemporaryDirectory() as tmp,
            # etcd turns away a client without a certificate, as the probe is.
            TLSServer(certificate(tmp, "apiserver", IN_2099)) as apiserver,
            TLSServer(certificate(tmp, "etcd", IN_2021), wants_client_certificate=True) as etcd,
            Sink() as sink,
        ):
            account = pathlib.Path(tmp)
            shutil.copy(account / "apiserver" / "cert.pem", account / "ca.crt")
            (account / "token").write_text("token", encoding="ascii")
            patches = PATCHES + [
                ("/var/run/secrets/kubernetes.io/serviceaccount", account.as_posix()),
            ]
            config = ""
            # The module, as it runs on each of these nodes.
            for name, ports in {
                "cp1": {
                    "controller_manager_port": "",
                    "scheduler_port": closed,
                    "etcd_port": closed,
                    "apiserver_port": apiserver.port,
                    "etcd_client_port": etcd.port,
                },
                "cp2": {
                    "controller_manager_port": closed,
                    "scheduler_port": "",
                    "etcd_port": "",
                    "apiserver_port": closed,
                    "etcd_client_port": "",
                },
                "worker1": {"apiserver_port": apiserver.port, "etcd_client_port": etcd.port},
            }.items():
                arguments = "\n\t".join(f'{port} = "{value}"' for port, value in ports.items())
                config += f"""
host_metrics.control_plane "{name}" {{
	tenant_id    = "{name}"
	endpoint_url = "{sink.url}/api/v1/push"
	node_name    = "{name}"
	cluster_name = "my-cluster"
	{arguments}
}}
"""

            def reported(node):
                """Return {(metric, component): value} of what the node reported."""
                return {
                    (labels["__name__"], labels.get("certificate", labels["job"])): value
                    for tenant, labels, value in list(sink.samples)
                    if tenant == node and not labels["__name__"].startswith("scrape_")
                }

            with Alloy(config, {"host_metrics": module("host_metrics", patches)}) as alloy:
                wait_until(lambda: len(reported("cp1")) >= 6, "cp1's certificates")
                wait_until(lambda: len(reported("cp2")) >= 2, "cp2's probe")
                time.sleep(3)  # for anything that should not be there
                log = alloy.log()

        # Neither certificate is trusted, and etcd's has expired. The components
        # whose port is "" are missing here and below.
        self.assertEqual(
            reported("cp1"),
            {
                ("up", "kube-scheduler"): 0,
                ("up", "kube-etcd"): 0,
                ("probe_success", "kube-apiserver"): 1,
                ("probe_success", "etcd"): 1,
                ("probe_ssl_earliest_cert_expiry", "kube-apiserver"): IN_2099,
                ("probe_ssl_earliest_cert_expiry", "etcd"): IN_2021,
            },
        )
        # An API server that does not answer.
        self.assertEqual(
            reported("cp2"),
            {("up", "kube-controller-manager"): 0, ("probe_success", "kube-apiserver"): 0},
        )
        # Not a control-plane node.
        self.assertEqual(reported("worker1"), {})
        self.assertNotIn("level=error", log)

        for node, labels, _ in sink.samples:
            self.assertEqual((labels["instance"], labels["node"]), (node, node))
            self.assertEqual(labels["cluster_name"], "my-cluster")
            if "certificate" in labels:
                self.assertEqual(labels["job"], "kube-certificates")


if __name__ == "__main__":
    unittest.main()
