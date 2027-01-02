# g80-app-androidauto (Beta)

**100% native, no-dongle wired Android Auto** directly on the Genesis / G80 9.2" factory head unit and USB port (`g80app/1`, [spec 81](docs/81_android_auto.md)). No external adapter box or dash teardown required. Uses the map SD card only (`media=sd`): the console USB port stays free directly for the Android phone.

Install in minutes with the [G80 Apps Installer](https://github.com/VladislavEkimtcov/g80-installer) — **manually** using the native macOS/Windows app, or **agentically** with its scriptable Python CLI (`python3 -m g80installer install ... androidauto --yes`).

> **Beta release — bug reports welcome!** This app works in the emulator with a real phone, and audio is on by default, but it has not yet been tested end-to-end on every car and phone. If you hit a bug, crash, audio issue, or connection problem, please [open an issue](https://github.com/VladislavEkimtcov/g80-app-androidauto/issues) with your car year/trim, phone model, Android version, what happened, and any logs from the card.

Emulator screenshots with a real Pixel 3 (the map is hidden):

![Android Auto in the Apps grid](docs/screenshots/apps.png)
![Android Auto running](docs/screenshots/running.png)

## Architecture

- **Native TLS 1.2 & data plane (`lib/aastream`)**: cross-compiled for `i686-linux-gnu` (glibc 2.15) with static **mbedTLS 3.6 LTS** (Apache-2.0). The head unit's OpenSSL 1.0.0c only speaks TLS 1.0, which Android phones reject; `aastream` brings TLS 1.2 (including Extended Master Secret, RSA-PSS, `ECDHE-RSA-AES128-GCM-SHA256`, `CHACHA20-POLY1305`, `x25519`, `secp256r1`, `secp384r1`). It talks AOA 2.0 directly over Linux `usbfs` with pipelined bulk-IN URBs (no `libusb` needed), resets the USB device on exit (a new session still needs a replug, see Known limits), reassembles fragmented per-frame TLS records, handles H.264 buffering/AUD/`SIGUSR1` IDR restarts straight to a FIFO, and forwards PCM audio channels over loopback UDP.
- **Audio mixer & mic (`lib/aaaudio`)**: mixes 48 kHz stereo media with 16 kHz mono speech/system prompts (ducked -14 dB, soft-knee volume), routes to `hw:0,1` (Jukebox `0x61`) or `plughw:0,0` (mixed prompt channel `0x00`), and captures cabin mic (`hw:1,0,3` stereo-left, 16 kHz mono) when requested.
- **Control plane (`aa_app.py`, `aa_engine.py`, `aa_view.py`, `aa_service.py`, `lib/aa_wire.py`)**: zero-dependency Python 2.6/3 protobuf codec verified byte-for-byte against `oaa/*_pb2.py`, fullscreen 1280×720 viewer (`MixVideoDecoderH264` on the car; `ffdec_h264`/`ximagesink` with XShape click-through in the emulator), touch/drag/jog/D-pad/BACK/SEEK handling, boot auto-start service with battery guard, HUD turn-arrow relay (`aa_hud.py`, car-proven `0x115` frames), and media metadata (`aa_music.py`). Audio routing (`MUSIC=1`/`NAVI=1`) is on by default since 0.1.1; not yet verified on a car.

## Status (0.1.2 beta)

Please report bugs and problems in [GitHub Issues](https://github.com/VladislavEkimtcov/g80-app-androidauto/issues). Include your car year/trim, phone model, Android version, steps to reproduce, and any logs from the card (`Documents/androidauto/`).

- **Host (`./test.sh`)**: `py26_lint`, `symcheck` (`aastream` 332 KB, `aaaudio` 20 KB), Python 3 & 2.7 unit tests, and full TLS 1.2 loopback E2E (`ffmpeg`-clean H.264, 20 KB fragmented SD, touch/rotary/button, `aaaudio` UDP).
- **Emulator (`g80emu`, mock phone)**: launched from the real **Apps** grid alongside CarPlay; completed TLS 1.2, fragmented SD, channels 1–9, and live 1280×720 H.264 video in **1.6 s** over the CRC32-framed `ttyS3` serial bridge at **~4.5% CPU**; verified tap/drag pass-through (`XShape` `ShapeInput`), `push`/`back`, `MENU` park/settings, and clean `Stop Android Auto` teardown. Verified `aaaudio` UDP `audible media`/`audible voice` on guest glibc 2.15.
- **Emulator (`g80emu`, real Google Pixel 3, Android 11, Gearhead 18.2)**: verified AOA 2.0 switch (`18d1:4ee7` → `18d1:2d01`), `VER 1 7`, `TLSv1.2 TLS-ECDHE-RSA-WITH-AES-128-GCM-SHA256`, service discovery, all 9 channels (`1..9`), and live 1280×720 H.264 Baseline video streaming (240 frames / 2.54 MB captured, decoded with `ffmpeg`).
- **Packaged app with the Pixel 3, in the emulator (2026-12-31)**: picture, touch (opens apps on the phone), `HOME` and back, and recovery after dropped frames all work. Audio, microphone and knob/keys have not been tried with a real phone.
- **Pending on-car verification**: real EHCI `usbfs` throughput and repeat-session behavior, `MixVideoDecoderH264 ! MixVideoSink`, ALSA audio/mic routing (`MUSIC=1`/`NAVI=1`), headlight signal for `NIGHT_MODE=auto`, CAN-TP street names/ETA in `aa_hud.py`, and automatic Bluetooth pairing initiation.

## Known limits

- Sound is on by default but has not been tried on a car. If it misbehaves, turn off "Enable audio relay" and "Directions over radio" in the app menu. In 0.1.0 both were off and the phone was likely silent; turn them on there.
- **After Stop (or any end of a session), unplug the phone and plug it in again.** The phone stays in USB accessory mode and no longer answers; neither a port reset nor repeating the accessory switch brought it back.
- The first USB switch sometimes fails ("phone did not re-enumerate as accessory"); **Try again** or a replug fixes it. Seen in the emulator, not yet checked on a car.
- In the emulator the software decoder is slower than the phone, so the picture lags by a few seconds. The car uses its hardware decoder; not yet measured there.

## Certificate files

Android phones require a head-unit TLS client certificate issued by "Google Automotive Link" (`hu_cert.pem` and `hu_key.pem`). Private keys are never committed to this repository (`.gitignore` excludes `certs/*.pem` and `data/certs/*.pem`). Official release `.g80pkg` builds inject them at release time via CI secrets (`G80_AA_CERT_PEM`, `G80_AA_KEY_PEM`). For local builds, set `G80_AA_CERTS=/path/to/certs`, or place overrides on the map card at `Documents/androidauto/certs/hu_cert.pem` and `hu_key.pem`.

## Install

Install with the [G80 Apps installer](https://github.com/VladislavEkimtcov/g80-installer) onto your Genesis G80 navigation **SD card** (`media=sd`, requires G80 Apps `1.21.0` or later). The console USB port stays free for your Android phone.

## Build, test, and package

```bash
./test.sh       # build target + host binaries, py26_lint, symcheck, Python 3 & 2.7 tests, TLS 1.2 E2E
./package.sh    # build target and pack dist/androidauto-<version>.g80pkg (spec 90)
```

## Testing with a real Android phone on `g80emu`

1. Build a test SD card image containing `g80-platform` core and `dist/androidauto-<version>.g80pkg` (no `TCP_HOST` override in `data/config.txt`).
2. Start the emulator with USB pass-through (`--phone`; root is needed only if macOS holds a kernel driver for the phone — see `g80-platform/docs/10_firmware_emulation_guide.md` §4.5):
   ```bash
   G80_INSTANCE=10 g80-platform/emulator/g80emu run <overlay> --phone --sd <card.img>
   ```
   On macOS, stop `adb` from claiming the phone (`adb kill-server && adb --one-device NONE start-server`).
3. Open **Apps** → **Android Auto** (or let `AA_ON_PLUG=1` open it automatically), then plug in the unlocked Android phone and pass it through:
   ```bash
   G80_INSTANCE=10 g80-platform/emulator/g80emu phone plug --full --android
   ```
   For non-Google phones, set `G80_ANDROID_VID=<4-hex-vid>` (e.g. `04e8` for Samsung).

## Configuration (`config.txt`)

Copy [`config.txt`](config.txt) to `Documents/androidauto/config.txt` on the map card to override defaults (`DPI`, `VIDEO_RES`, `VIDEO_FPS`, `JOG`, `PARK`, `AUTO_FG`, `NIGHT_MODE`, `DRIVING_STATUS`, `HUD`, `HUD_METRIC`, `MUSIC`, `NAVI`, `NAVI_VOICE`, `NAVI_LEVEL`, `VOICE_LEVEL`, `VOICE_BTN`, `AA_ON_PLUG`, `EXTRA_VIDS`, `CONSOLE_PORT_ONLY`, `TCP_HOST`).

## License

MIT (see [`LICENSE`](LICENSE)). `aastream` statically links mbedTLS 3.6.8 LTS (Apache-2.0, local timezone-offset patch documented in [`third_party/mbedtls/G80_PATCH.md`](third_party/mbedtls/G80_PATCH.md)). Not affiliated with Genesis, Hyundai, Mobis, or Google.
