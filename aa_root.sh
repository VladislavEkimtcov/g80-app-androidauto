#!/bin/bash
# Android Auto app root helper (mirrors g80-app-carplay/cp_root.sh).
#
#   aa_root.sh g80aa <app-dir> <data-dir> <wid> <width> <height> [audio,keys]
#
# aa_app.py (meego) copies this file to /tmp/AppUpgrade with the factory sudoers' `sudo -n /bin/cp`
# and runs it with `sudo -n /tmp/AppUpgrade ...` (sudo drops G80_AUDIO and G80_KEYS).
# It restores any card update UISM had staged in /tmp/AppUpgrade, copies the engine into RAM
# (/tmp/g80aa/run.<pid>/) and execs it there so pulling the card never pulls files from under the
# running engine. Nothing is written to the unit's flash.
# AA_ROUTE / AA_ROUTE_KEEP / AA_RUN_BASE: host tests only (sudo drops them on the car).
ROUTE=${AA_ROUTE:-/tmp/AppUpgrade}; ROUTE_KEEP=${AA_ROUTE_KEEP:-/tmp/g80aa_staged_AppUpgrade}
if [ "$0" = "$ROUTE" ]; then
    if [ -f "$ROUTE_KEEP" ]; then mv -f "$ROUTE_KEEP" "$ROUTE" || rm -f "$ROUTE"; else rm -f "$ROUTE"; fi
fi
PATH=/sbin:/bin:/usr/sbin:/usr/bin
export LANG=C LC_ALL=C
BASE=${AA_RUN_BASE:-/tmp/g80aa}

if [ "$1" != g80aa ] || [ $# -lt 6 ] || [ $# -gt 7 ]; then
    echo "usage: aa_root.sh g80aa <app> <data> <wid> <w> <h> [audio,keys]" >&2
    exit 2
fi
APP=$2; DATA=$3; WID=$4; W=$5; H=$6
case "$APP" in */g80apps/androidauto) ;; *) echo "not an Android Auto app folder: $APP" >&2; exit 2 ;; esac
case "$WID" in ''|*[!0-9]*) exit 2 ;; esac
case "$W$H" in ''|*[!0-9]*) exit 2 ;; esac
[ -f "$APP/lib/aa_engine.py" ] || { echo "no engine in $APP/lib" >&2; exit 2; }

mkdir -p "$BASE" || exit 3
for d in "$BASE"/run.*; do
    [ -d "$d" ] || continue
    p=${d##*.}
    case "$p" in ''|*[!0-9]*) continue ;; esac
    kill -0 "$p" 2>/dev/null || rm -rf "$d"
done
RUN=$BASE/run.$$
rm -rf "$RUN"
mkdir -p "$RUN/data" || exit 3
if ! cp -r "$APP/lib" "$RUN/lib" 2>/dev/null; then rm -rf "$RUN"; echo "copy failed (/tmp full?)" >&2; exit 3; fi
for f in "$APP"/data/*; do
    [ -e "$f" ] || continue
    case "${f##*/}" in sim) continue ;; esac
    cp -r "$f" "$RUN/data/" 2>/dev/null || { rm -rf "$RUN"; echo "copy failed (/tmp full?)" >&2; exit 3; }
done
rm -rf "$RUN/lib/__pycache__"
case ",${7:-}," in *,audio,*) export G80_AUDIO=1 ;; esac
case ",${7:-}," in *,keys,*) export G80_KEYS=1 ;; esac
chmod 755 "$RUN/lib/aastream" "$RUN/lib/aaaudio" 2>/dev/null
export DISPLAY=${DISPLAY:-:0}
[ -z "$XAUTHORITY" ] && [ -f /home/meego/.Xauthority ] && export XAUTHORITY=/home/meego/.Xauthority
exec ${AA_PYTHON:-python} "$RUN/lib/aa_engine.py" "$APP" "$DATA" "$WID" "$W" "$H"
