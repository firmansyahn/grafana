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
set -eu

PYTHON=${PYTHON:-python3}

cd "$(dirname "$0")/tests"
exec "$PYTHON" -m unittest -v "$@"
