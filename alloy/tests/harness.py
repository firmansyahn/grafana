"""Runs modules on a real Alloy, against fakes on 127.0.0.1.

For the tests in this directory; alloy/test.sh runs them. Standard library
only, from Python 3.11. Set ALLOY for an Alloy that is not on PATH.
"""

import gzip
import http.server
import json
import os
import pathlib
import re
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request

ALLOY = os.environ.get("ALLOY", "alloy")
MODULES = pathlib.Path(__file__).resolve().parents[1] / "modules"


def module(name, patches=()):
    """Return a module's text with each (old, new) patch applied.

    Patches point a module at the test's ports and files, and shorten its
    intervals. One that no longer matches fails the test, rather than leaving
    it to pass against something other than the module.
    """
    text = (MODULES / f"{name}.alloy").read_text(encoding="utf-8")
    for old, new in patches:
        if old not in text:
            raise AssertionError(f"{name}.alloy has nothing to patch: {old}")
        text = text.replace(old, new)
    return text


def wait_until(condition, what, timeout=60):
    """Poll condition until it returns something true, and return that."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        result = condition()
        if result:
            return result
        time.sleep(0.2)
    raise AssertionError(f"gave up after {timeout}s waiting for {what}")


def free_address():
    """Return a 127.0.0.1 address with a port that nothing listens on."""
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return "127.0.0.1:%d" % s.getsockname()[1]


class Alloy:
    """An Alloy that runs `config` for as long as the with block does.

    `modules` maps each module name the config uses to the module's text. `url`
    is where Alloy serves its own HTTP API.
    """

    def __init__(self, config, modules, env=None):
        self._config = config
        self._modules = modules
        self._env = env or {}

    def __enter__(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        tmp = pathlib.Path(self._tmp.name)
        config = self._config
        for name, text in self._modules.items():
            path = tmp / f"{name}.alloy"
            path.write_text(text, encoding="utf-8", newline="\n")
            config += f'\nimport.file "{name}" {{\n\tfilename = {json.dumps(str(path))}\n}}\n'
        (tmp / "config.alloy").write_text(config, encoding="utf-8", newline="\n")

        address = free_address()
        self.url = f"http://{address}"
        self._log_path = tmp / "alloy.log"
        self._log = open(self._log_path, "wb")
        self._process = subprocess.Popen(
            [
                ALLOY,
                "run",
                "--disable-reporting",
                f"--server.http.listen-addr={address}",
                f"--storage.path={tmp / 'data'}",
                str(tmp / "config.alloy"),
            ],
            stdout=self._log,
            stderr=subprocess.STDOUT,
            env={**os.environ, **self._env},
        )
        try:
            wait_until(self._ready, "Alloy to load the configuration")
        except BaseException:
            self.__exit__()
            raise
        return self

    def __exit__(self, *_):
        self._process.terminate()
        try:
            self._process.wait(10)
        except subprocess.TimeoutExpired:
            self._process.kill()
            self._process.wait()
        self._log.close()
        self._tmp.cleanup()

    def _ready(self):
        if self._process.poll() is not None:
            raise AssertionError(f"Alloy did not start:\n{self.log()}")
        try:
            with urllib.request.urlopen(f"{self.url}/-/ready", timeout=1):
                return True
        except OSError:
            return False

    def log(self):
        return self._log_path.read_text(encoding="utf-8", errors="replace")

    def echoed(self):
        """Return what reached a loki.echo so far, as (line, labels) pairs."""
        entries = []
        for logged in self.log().splitlines():
            if " component_id=loki.echo." not in logged:
                continue
            entry = re.search(r' entry=("(?:[^"\\]|\\.)*"|\S*)', logged)
            labels = re.search(r' labels=("(?:[^"\\]|\\.)*"|\S*)', logged)
            if entry and labels:
                pairs = re.findall(r'(\w+)="([^"]*)"', _unquote(labels[1]))
                entries.append((_unquote(entry[1]), dict(pairs)))
        return entries


def _unquote(value):
    return json.loads(value) if value.startswith('"') else value


class Server:
    """An HTTP server on a free port, for as long as the with block runs.

    Leaving the block raises the first error a request ran into.
    """

    def __init__(self):
        server = self
        self._errors = []

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *_):
                pass

            def do_GET(self):
                server.handle(self)

            def do_POST(self):
                server.handle(self)

        class HTTPServer(http.server.ThreadingHTTPServer):
            daemon_threads = True

            def handle_error(self, *_):
                error = sys.exception()
                # Alloy closes its idle connections when it stops.
                if not isinstance(error, ConnectionError):
                    server._errors.append(error)

        self._http = HTTPServer(("127.0.0.1", 0), Handler)
        self.address = "127.0.0.1:%d" % self._http.server_port
        self.url = f"http://{self.address}"

    def __enter__(self):
        threading.Thread(target=self._http.serve_forever, daemon=True).start()
        return self

    def __exit__(self, *_):
        self._http.shutdown()
        self._http.server_close()
        if self._errors:
            raise self._errors[0]

    def handle(self, request):
        raise NotImplementedError

    @staticmethod
    def reply(request, body=b"", status=200, content_type="application/json"):
        request.send_response(status)
        request.send_header("Content-Type", content_type)
        request.send_header("Content-Length", str(len(body)))
        request.end_headers()
        request.wfile.write(body)


class Sink(Server):
    """Takes what Alloy pushes to Mimir, Loki and Tempo.

    writes   every request, as (tenant, path, decompressed body)
    samples  every remote_write sample, as (tenant, labels, value)
    """

    def __init__(self):
        super().__init__()
        self.writes = []
        self.samples = []

    def handle(self, request):
        body = request.rfile.read(int(request.headers["Content-Length"]))
        encoding = request.headers.get("Content-Encoding")
        if encoding == "snappy":
            body = _unsnappy(body)
        elif encoding == "gzip":
            body = gzip.decompress(body)
        tenant = request.headers.get("X-Scope-OrgID")
        self.writes.append((tenant, request.path, body))
        if "X-Prometheus-Remote-Write-Version" in request.headers:
            self.samples += [(tenant, *s) for s in _remote_write_samples(body)]
        self.reply(request)


def _remote_write_samples(body):
    """Yield (labels, value) for each sample of a remote_write request."""
    # WriteRequest.timeseries = 1; TimeSeries.labels = 1 and .samples = 2;
    # Label.name = 1 and .value = 2; Sample.value = 1.
    for number, series in protobuf_fields(body):
        if number != 1:
            continue
        series = list(protobuf_fields(series))
        labels = {}
        for number, label in series:
            if number == 1:
                label = dict(protobuf_fields(label))
                labels[label[1].decode()] = label.get(2, b"").decode()
        for number, sample in series:
            if number == 2:
                value = dict(protobuf_fields(sample)).get(1, bytes(8))
                yield labels, struct.unpack("<d", value)[0]


def protobuf_fields(message):
    """Yield (number, value) for each field of a protobuf message."""
    pos = 0
    while pos < len(message):
        key, pos = _varint(message, pos)
        wire_type = key & 7
        if wire_type == 0:
            value, pos = _varint(message, pos)
        else:
            if wire_type == 2:
                size, pos = _varint(message, pos)
            else:
                size = {1: 8, 5: 4}[wire_type]
            value = message[pos : pos + size]
            pos += size
        yield key >> 3, value


def _varint(data, pos):
    value = shift = 0
    while True:
        byte = data[pos]
        pos += 1
        value |= (byte & 0x7F) << shift
        if byte < 0x80:
            return value, pos
        shift += 7


def _unsnappy(data):
    """Decompress a snappy block."""
    size, pos = _varint(data, 0)
    out = bytearray()
    while pos < len(data):
        tag = data[pos]
        pos += 1
        if tag & 3 == 0:  # a literal; long ones spell out their length
            length = tag >> 2
            if length >= 60:
                extra = length - 59
                length = int.from_bytes(data[pos : pos + extra], "little")
                pos += extra
            length += 1
            out += data[pos : pos + length]
            pos += length
            continue
        if tag & 3 == 1:  # a copy of earlier output, which it may overlap
            length = (tag >> 2 & 7) + 4
            offset = tag >> 5 << 8 | data[pos]
            pos += 1
        else:
            length = (tag >> 2) + 1
            width = 2 if tag & 3 == 2 else 4
            offset = int.from_bytes(data[pos : pos + width], "little")
            pos += width
        for _ in range(length):
            out.append(out[-offset])
    if len(out) != size:
        raise ValueError(f"snappy block holds {len(out)} bytes, not {size}")
    return bytes(out)
