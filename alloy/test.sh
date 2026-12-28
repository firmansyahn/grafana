#!/bin/sh
# Runs modules on a real Alloy, against fakes on 127.0.0.1, and checks what
# comes out:
#
#   alloy/test.sh
#
# alloy validate only checks that a module loads. Whether it still drops,
# redacts and routes the right data is what the tests in tests/ are for. Needs
# Alloy and Python 3.11 or later; set ALLOY or PYTHON for binaries that are not
# on PATH.
#
# As root on Linux, the tests get a network namespace of their own, as a pod
# has. host_metrics has to report the node's network from in there. That test
# is skipped otherwise.
set -eu

PYTHON=${PYTHON:-python3}

cd "$(dirname "$0")/tests"
set -- "$PYTHON" -m unittest -v "$@"
if [ "$(id -u)" = 0 ]; then
	set -- unshare --net sh -c 'ip link set lo up && exec "$@"' sh "$@"
fi
exec "$@"
