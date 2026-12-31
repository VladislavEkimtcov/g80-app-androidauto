#!/usr/bin/env bash
# build_native.sh: compile aastream (with static mbedTLS 3.6 LTS) and aaaudio.
#   ./lib/build_native.sh target <out-dir>   # i686-linux-gnu (glibc 2.15), symchecked
#   ./lib/build_native.sh host   <out-dir>   # macOS/host binary for unit + mock-phone tests
set -euo pipefail

D="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
G80_PLATFORM="${G80_PLATFORM:-$D/../g80-platform}"
MODE="${1:-target}"
OUT="${2:-$D/build/native-$MODE}"
MBED="$D/third_party/mbedtls"
OBJ="$OUT/obj"
mkdir -p "$OBJ"

# Extract the exact source list from mbedTLS library/CMakeLists.txt (108 files).
MBED_SRCS=()
while IFS= read -r line; do
    [ -n "$line" ] && MBED_SRCS+=("$MBED/library/$line")
done < <(python3 -c "
import re, pathlib
txt = pathlib.Path('$MBED/library/CMakeLists.txt').read_text()
for name in ('src_crypto', 'src_x509', 'src_tls'):
    m = re.search(rf'set\({name}\s+(.*?)\)', txt, re.S)
    for x in m.group(1).splitlines():
        x = x.strip()
        if x.endswith('.c'):
            print(x)
")

COMMON_INC=(-I"$D/lib" -I"$MBED/include" -I"$MBED/library")
MBED_DEFS=(-DMBEDTLS_CONFIG_FILE='"aa_mbedtls_config.h"')

if [ "$MODE" = "target" ]; then
    if [ "${G80_SYSROOT:-}" != "rootfs" ] && [ ! -d "$G80_PLATFORM/tools/sysroot/build/sysroot/usr/include" ]; then
        "$G80_PLATFORM/build.sh"
    fi
    # shellcheck source=../../g80-platform/tools/toolchain.sh
    source "$G80_PLATFORM/tools/toolchain.sh"
    CC_MBED=(clang --target=i686-linux-gnu --sysroot="$G80_R" -march=i686 -msse2 -mfpmath=sse -O2 -fPIC -fno-stack-protector -w -Wa,-mrelax-relocations=no "${COMMON_INC[@]}" "${MBED_DEFS[@]}")
    CC_APP=(clang --target=i686-linux-gnu --sysroot="$G80_R" -march=i686 -msse2 -mfpmath=sse -O2 -fPIC -fno-stack-protector -std=gnu99 -Wall -Wextra -Werror -Wa,-mrelax-relocations=no "${COMMON_INC[@]}" "${MBED_DEFS[@]}")
    AR_CMD="$G80_LLVM/llvm-ar"
elif [ "$MODE" = "host" ]; then
    CC_MBED=(clang -O1 -g -w "${COMMON_INC[@]}" "${MBED_DEFS[@]}")
    CC_APP=(clang -O1 -g -std=gnu99 -Wall -Wextra -Werror "${COMMON_INC[@]}" "${MBED_DEFS[@]}")
    AR_CMD="$(command -v ar)"
else
    echo "usage: build_native.sh [target|host] <out-dir>" >&2
    exit 2
fi

# Cache libmbedtls.a across rebuilds unless config or mode changes.
CFG_STAMP="$OUT/.mbed_stamp"
WANT_STAMP="$(shasum -a 256 "$D/lib/aa_mbedtls_config.h" "$MBED/library/x509.c" | shasum -a 256 | awk '{print $1}')-$MODE"
if [ ! -f "$OUT/libmbedtls.a" ] || [ "$(cat "$CFG_STAMP" 2>/dev/null || true)" != "$WANT_STAMP" ]; then
    rm -f "$OBJ"/mb_*.o "$OUT/libmbedtls.a"
    pids=()
    for src in "${MBED_SRCS[@]}"; do
        base="$(basename "$src" .c)"
        "${CC_MBED[@]}" -c -o "$OBJ/mb_${base}.o" "$src" &
        pids+=($!)
        if [ "${#pids[@]}" -ge 8 ]; then
            for pid in "${pids[@]}"; do wait "$pid"; done
            pids=()
        fi
    done
    for pid in "${pids[@]+"${pids[@]}"}"; do wait "$pid"; done
    "$AR_CMD" rcs "$OUT/libmbedtls.a" "$OBJ"/mb_*.o
    printf '%s\n' "$WANT_STAMP" > "$CFG_STAMP"
fi

"${CC_APP[@]}" -c -o "$OBJ/aa_aoa.o" "$D/lib/aa_aoa.c"
"${CC_APP[@]}" -c -o "$OBJ/aastream.o" "$D/lib/aastream.c"
"${CC_APP[@]}" -c -o "$OBJ/aa_audio.o" "$D/lib/aa_audio.c"

if [ "$MODE" = "target" ]; then
    xlink "$OUT/aastream" "$OBJ/aastream.o" "$OBJ/aa_aoa.o" "$OUT/libmbedtls.a" -- pthread rt
    xlink "$OUT/aaaudio" "$OBJ/aa_audio.o" -- pthread rt
    echo "NEEDED aastream: $(elf_needed "$OUT/aastream" | tr '\n' ' ')"
    echo "NEEDED aaaudio:  $(elf_needed "$OUT/aaaudio" | tr '\n' ' ')"
    echo "native (target): $(du -h "$OUT/aastream" "$OUT/aaaudio" | tr '\n' ' ')"
else
    clang -O1 -g -o "$OUT/aastream" "$OBJ/aastream.o" "$OBJ/aa_aoa.o" "$OUT/libmbedtls.a" -lpthread
    clang -O1 -g -o "$OUT/aaaudio" "$OBJ/aa_audio.o" -lpthread
    echo "native (host): $OUT/aastream ($("$OUT/aastream" --version)), $OUT/aaaudio ($("$OUT/aaaudio" --version))"
fi
