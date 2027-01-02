#!/usr/bin/env bash
# package.sh — build target app and pack dist/androidauto-<version>.g80pkg (spec 90).
set -euo pipefail

D="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
G80_PLATFORM="${G80_PLATFORM:-$D/../g80-platform}"
export G80_PLATFORM

VERSION="$(tr -d '[:space:]' < "$D/VERSION")"
APP_ID="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1], encoding="utf-8"))["id"])' "$D/app.json")"

"$D/build.sh" target

OUT="$D/dist/${APP_ID}-${VERSION}.g80pkg"
mkdir -p "$D/dist"

PYTHONPATH="$G80_PLATFORM/g80card" python3 -m g80card pack-app \
    "$D/build/$APP_ID" "$OUT" \
    --version "$VERSION" \
    --media sd \
    --cars DH.USA.SOP.10.031 \
    --requires-core 1.21.0 \
    --description "Wired Android Auto over USB for the Genesis G80 (Beta). Please report bugs on GitHub Issues." \
    --maintainer "Vladislav Ekimtcov"

PYTHONPATH="$G80_PLATFORM/g80card" python3 -m g80card check "$OUT"
echo "path:   $OUT"
echo "size:   $(wc -c < "$OUT" | tr -d ' ') bytes"
echo "sha256: $(shasum -a 256 "$OUT" | awk '{print $1}')"
