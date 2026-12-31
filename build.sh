#!/usr/bin/env bash
# build.sh — Android Auto cartridge app for the Genesis G80 Apps launcher (g80app/1).
#   ./build.sh              -> build/androidauto/{app.json,bin/,lib/,data/}
#   G80_AA_CERTS=/path/dir  -> directory containing hu_cert.pem and hu_key.pem
set -euo pipefail

D="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
G80_PLATFORM="${G80_PLATFORM:-$D/../g80-platform}"
OUT="$D/build/androidauto"
GUIDE="$G80_PLATFORM/sdk/python/g80guide"

case "${1:-target}" in
    target) ;;
    *) echo "usage: build.sh [target]" >&2; exit 2 ;;
esac

rm -rf "$OUT"
mkdir -p "$OUT/bin" "$OUT/lib" "$OUT/data"

cp "$D/app.json" "$OUT/app.json"
cp "$D/androidauto.sh" "$OUT/bin/androidauto"
cp "$D/androidauto_service.sh" "$OUT/bin/androidauto-service"
cp "$D/aa_root.sh" "$OUT/bin/aa_root.sh"
chmod 755 "$OUT/bin/androidauto" "$OUT/bin/androidauto-service" "$OUT/bin/aa_root.sh"
bash -n "$OUT/bin/aa_root.sh"
sh -n "$OUT/bin/androidauto"
sh -n "$OUT/bin/androidauto-service"

PY_FILES=(
    "$D/lib/aa_proto.py"
    "$D/aa_app.py"
    "$D/aa_engine.py"
    "$D/aa_view.py"
    "$D/aa_service.py"
    "$D/aa_hud.py"
    "$D/aa_music.py"
    "$D/aa_share.py"
    "$D/aa_snd.py"
    "$D/lib/aa_clock.py"
    "$D/lib/aa_wire.py"
    "$D/lib/xraise.py"
)
for f in "${PY_FILES[@]}"; do
    cp "$f" "$OUT/lib/"
done

if [ -f "$GUIDE/py26_lint.py" ]; then
    python3 "$GUIDE/py26_lint.py" "${PY_FILES[@]}" | tail -1 | grep -q 'py26_lint PASS' \
        || { echo "py26_lint failed on androidauto" >&2; exit 1; }
fi

"$D/lib/build_native.sh" target "$D/build/native-target"
cp "$D/build/native-target/aastream" "$OUT/lib/aastream"
cp "$D/build/native-target/aaaudio" "$OUT/lib/aaaudio"
chmod 755 "$OUT/lib/aastream" "$OUT/lib/aaaudio"
cp "$D/third_party/mbedtls/LICENSE" "$OUT/lib/mbedtls-LICENSE.txt"

cp "$D/config.txt" "$OUT/data/config.txt"
python3 "$D/make_icon.py" "$OUT/data/icon.png"

# Copy head-unit TLS cert/key into build/androidauto/data/certs/ if available (never committed to git).
CERT_SRC="${G80_AA_CERTS:-}"
if [ -z "$CERT_SRC" ] && [ -f "$D/certs/hu_cert.pem" ] && [ -f "$D/certs/hu_key.pem" ]; then
    CERT_SRC="$D/certs"
elif [ -z "$CERT_SRC" ] && [ -f "$D/../../g80_retromod/androidauto/certs/hu_cert.pem" ]; then
    CERT_SRC="$D/../../g80_retromod/androidauto/certs"
fi
if [ -n "$CERT_SRC" ] && [ -f "$CERT_SRC/hu_cert.pem" ] && [ -f "$CERT_SRC/hu_key.pem" ]; then
    mkdir -p "$OUT/data/certs"
    cp "$CERT_SRC/hu_cert.pem" "$CERT_SRC/hu_key.pem" "$OUT/data/certs/"
    echo "certs: bundled from $CERT_SRC"
else
    echo "certs: not bundled (provide Documents/androidauto/certs/hu_{cert,key}.pem on card or set G80_AA_CERTS)"
fi

rm -rf "$OUT/lib/__pycache__"
echo "target: $OUT ($(du -sk "$OUT" | cut -f1) KB)"
