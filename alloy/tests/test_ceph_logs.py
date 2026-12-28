"""ceph_logs drops and labels lines the way its header says."""

import json
import pathlib
import tempfile
import unittest

from harness import Alloy, module, wait_until

DROPPED = "dropped"

# How a daemon line starts: its date and thread id, before the priority.
DAEMON = "debug 2026-10-03T06:12:01.123+0000 7f2a4c5d6700"
REQUEST = "beast: 0x7f: 192.0.2.3 - user [03/Oct/2026:06:12:01.123 +0000]"

# What each app logs, and the level each line should come out with.
LINES = {
    "rook-ceph-mgr": [
        (f"{DAEMON}  0 log_channel(cluster) log [DBG] : pgmap v123: 177 pgs", DROPPED),
        (f"{DAEMON} -1 mgr load failed", "error"),
        (f"{DAEMON}  0 mgr starting", "info"),
        (f"{DAEMON}  4 mgr chatter", "debug"),
    ],
    "rook-ceph-mon": [
        (f"{DAEMON}  0 log_channel(audit) log [DBG] : from='client.1' cmd=status", DROPPED),
        (f"{DAEMON}  0 log_channel(audit) log [INF] : from='client.1' cmd=osd out", "info"),
        (f"{DAEMON}  0 log_channel(cluster) log [WRN] : Health check failed", "warn"),
        (
            "cluster 2026-10-03T06:12:01.123+0000 mon.a (mon.0) 12 : cluster [ERR] Health",
            "error",
        ),
    ],
    "rook-ceph-rgw": [
        (f"{DAEMON}  1 ====== starting new request req=0x7f =====", DROPPED),
        (f'{DAEMON}  1 {REQUEST} "GET /b/o HTTP/1.1" 200 12 - "sdk" -', DROPPED),
        (f'{DAEMON}  1 {REQUEST} "GET /b/o HTTP/1.1" 503 12 - "sdk" -', "debug"),
    ],
    "rook-ceph-exporter": [
        ("system:0", DROPPED),
    ],
    "rook-ceph-operator": [
        ("2026-10-03 06:12:01.123456 E | op-osd: failed", "error"),
        ("2026-10-03 06:12:01.123456 I | op-osd: fine", "info"),
    ],
}

# Written after each app's lines: once it arrives, so has everything before it.
LAST = "the last line"


class CephLogs(unittest.TestCase):
    def test_drops_and_levels(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            targets = ""
            for app, lines in LINES.items():
                path = pathlib.Path(tmp) / f"{app}.log"
                text = "\n".join([line for line, _ in lines] + [LAST]) + "\n"
                path.write_text(text, encoding="utf-8", newline="\n")
                targets += (
                    f'\t\t{{"__path__" = {json.dumps(str(path))}, '
                    f'"app" = "{app}", "level" = "unknown"}},\n'
                )
            config = f"""
loki.source.file "ceph" {{
	targets = [
{targets}	]
	forward_to = [ceph_logs.process.default.receiver]
}}

ceph_logs.process "default" {{
	forward_to = [loki.echo.out.receiver]
}}

loki.echo "out" {{ }}
"""
            with Alloy(config, {"ceph_logs": module("ceph_logs")}) as alloy:
                wait_until(
                    lambda: sum(line == LAST for line, _ in alloy.echoed()) == len(LINES),
                    "the last line of every app",
                )
                level = {(labels["app"], line): labels["level"] for line, labels in alloy.echoed()}

        for app, lines in LINES.items():
            for line, expected in lines:
                with self.subTest(app=app, line=line):
                    self.assertEqual(level.get((app, line), DROPPED), expected)


if __name__ == "__main__":
    unittest.main()
