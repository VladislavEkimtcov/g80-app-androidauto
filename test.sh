#!/usr/bin/env bash
# test.sh — build target + host binaries and run all Android Auto host tests.
set -euo pipefail

D="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
export G80_PLATFORM="${G80_PLATFORM:-$D/../g80-platform}"

"$D/build.sh" target
"$D/lib/build_native.sh" host "$D/build/native-host"

echo "=== Python 3 host tests ==="
python3 "$D/test_aa_wire.py"
python3 "$D/test_androidauto.py"

PY2="$HOME/.pyenv/versions/2.7.18/bin/python2.7"
if [ -x "$PY2" ]; then
    echo "=== Python 2.7 compatibility tests ==="
    "$PY2" "$D/test_aa_wire.py"
    "$PY2" "$D/test_androidauto.py"
fi

echo "ALL TESTS PASS"
