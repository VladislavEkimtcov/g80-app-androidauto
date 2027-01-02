# Spec 81: Android Auto as a G80 cartridge app (`g80-app-androidauto`)

Status: **0.1.2 beta (2027-01-02; sound on by default since 0.1.1; labeled `(Beta)` in launcher/installer)**, verified on host (Python 3 + Python 2.7, `py26_lint`, `symcheck`, full TLS 1.2 loopback E2E with real H.264 video, touch, rotary, and buttons), in `g80emu` with mock phone (live 1280×720 H.264 in 1.6 s, ~4.5% CPU, XShape click-through touch/drag, `push`/`back`, `MENU` park, clean `Stop Android Auto` teardown, and `aaaudio` on glibc 2.15), and in `g80emu` with a real Google Pixel 3 (Android 11, Gearhead 18.2: AOA 2.0 switch, `VER 1 7`, TLS 1.2, channels 1–9, 240 live 1280×720 H.264 Baseline frames), and the packaged app with that phone (picture, touch, `HOME` and back). On-car verification is pending; limits are in the README.

## 1. Why a cartridge app (instead of replacing `AppAhaRadio`)

Early Android Auto notes proposed replacing `/app/bin/AppAhaRadio` (app id 33, Bluetooth Aha tile). Since then, `g80-platform` introduced the **Apps** launcher (`g80app/1`), proven in daily car use by `g80-app-carplay` (spec 80). Hosting Android Auto in the launcher gives:

- zero modifications to any factory binary or language file
- fullscreen 1280×720 rendering, launcher `MENU` toggles/volume adjusters, `BACK` handling, and `PARK=1`
- peaceful coexistence with CarPlay on the same SD card (CarPlay watches `05ac`, Android Auto watches Android vendor IDs and excludes `05ac`)
- `G80_AUDIO` / `G80_KEYS` sharing with Surround, CarPlay, and future apps

## 2. Process layout

```
g80launcher ── fd 3 g80app/1 ──► aa_app.py (meego, screen in G80_WID)
                                   │ stdin/stdout lines
                                   ▼
                     sudo -n /tmp/AppUpgrade (= aa_root.sh) ─exec─► aa_engine.py (root, RAM copy /tmp/g80aa/run.<pid>)
                                   ├─ lib/aastream  (i686 C + static mbedTLS 3.6 LTS; USB AOA 2.0 usbfs or --tcp)
                                   │    ├─ video FIFO ──► aa_view.py (MIX on car; embedded xv/x in emulator)
                                   │    └─ UDP PCM    ──► lib/aaaudio (aplay hw:0,1 / plughw:0,0; arecord hw:1,0,3)
                                   ├─ aa_hud.py     (CAN 0x115 turn arrows, car-proven CarPlay frame layout)
                                   └─ aa_share.py   (/tmp/g80aa_audio.sock ──► aa_service.py ──► g80launcher)
```

No video or audio bytes pass through Python.

## 3. Native TLS 1.2 and framing (`lib/aastream.c`, `lib/aa_aoa.c`)

- **Why mbedTLS 3.6 LTS**: the head unit ships OpenSSL 1.0.0c (TLS 1.0 only). Android phones ignore ClientHello capped at TLS 1.0 or 1.1 and require TLS 1.2 with modern cipher suites and RSA-PSS support. mbedTLS 3.6 LTS compiles statically into `aastream` with `NEEDED = [libpthread.so.0, librt.so.1, libc.so.6]` and passes `g80-platform`'s glibc 2.15 `symcheck`.
- **Strict TLS record ordering**: `send_msg()` holds `tx_mu` around both `ssl_mu` (`mbedtls_ssl_write`) and `tp_write_raw_locked()` (lock order `tx_mu` → `ssl_mu`). Releasing `ssl_mu` before taking `tx_mu` allowed `cmd_reader_thr` and `AV_MEDIA_ACK` to transmit records out of order, triggering BoringSSL `BAD_RECORD_MAC` on a real Pixel 3.
- **Nothing encrypted before `AUTH_COMPLETE`**: the phone drops such a message without decrypting it, its record counter falls behind, and the next message fails with `BAD_RECORD_MAC`. The engine's 3 s ping, queued in `aastream`'s stdin during the USB switch and handshake, did this every time. The engine now pings only after TLS, and `aastream` discards an encrypted `SEND` that comes before `AUTH_COMPLETE`.
- **Video flow control**: a frame is acknowledged when it leaves `aastream`'s queue, not when it arrives, so a slow decoder slows the phone. Acks for a previous stream (before the last video `AV_START`) are not sent. Android Auto sends no IDR on its own, so after any drop `aastream` prints `NEED_IDR <why>` and the engine takes video focus away and gives it back. The phone keeps more frames in flight than the `max_unacked=10` asked for (12 to about 60 seen), so the queue limit is `--max-queue` + 60.
- **A session cannot be restarted on a phone left in accessory mode**: `USBDEVFS_RESET` re-enumerates it still as `18d1:2d01` and the version request is not answered; sending the AOA strings and `START` again is accepted but the Pixel does not re-enumerate. Open.
- **Per-frame TLS record decryption**: Android Auto frames messages >16 KB across `F_FIRST` (8-byte header with BE total length), middle (`0`), and `F_LAST` (`2`) fragments. Each encrypted frame (`F_ENC = 8`) carries its own TLS record(s). `aastream` drains all plaintext records from each individual frame before reading the next frame.
- **USB AOA 2.0 (`lib/aa_aoa.c`)**: stays USB host the whole time (no OTG role switch needed). Sends `GET_PROTOCOL` (51), `SEND_STRING` (52) × 6, `START` (53), waits for `18d1:2d00..2d05` (and rescans if the phone switches mid-`GET_PROTOCOL`), waits up to 3 s for `bConfigurationValue > 0` and retries `USBDEVFS_CLAIMINTERFACE` on `ENOENT`/`EBUSY`/`EAGAIN`, claims interface `ff/ff/00`, reads bulk IN using two pipelined `USBDEVFS_SUBMITURB` URBs (`poll` + `REAPURBNDELAY` + `DISCARDURB`), writes bulk OUT via `USBDEVFS_BULK`, and runs `USBDEVFS_RESET` on exit so repeat sessions work without replugging. Stale accessory devices left from an earlier crash are reset once automatically.
- **Navigation channel enum (`lib/aa_wire.py`)**: real Android Auto (Gearhead 18.2 on Pixel 3) rejects `NavigationChannel.type = 1` without `image_options` (`Critical error 2 detail: 9: No image options set for image capable instrument cluster`), even though open-source `oaa` descriptors label `1` as `TURN_BY_TURN`. `type = 2` is used for turn-by-turn codes.
- **Video FIFO policy**: appends H.264 Annex-B AUD (`00 00 00 01 09 F0`) when `--aud 1`, drops queued P-frames on overflow (preserving cached SPS/PPS), and handles `SIGUSR1` by flushing to the next IDR behind cached SPS/PPS for clean decoder restarts.
- **Monotonic clock**: `lib/aa_clock.py`, `aastream.c`, and `aaaudio.c` all use `CLOCK_MONOTONIC + 1e9` so MICOM wall-clock jumps never trip deadlines. `aastream`'s video-writer `pthread_cond_timedwait` uses `CLOCK_REALTIME` (`real_ts()`) to match `pthread_cond_init(NULL)` — using `CLOCK_MONOTONIC` there caused immediate `ETIMEDOUT` spinning (87% CPU) on Linux 2.6.37 before the fix (~4.5% CPU streaming after).
- **Non-blocking entropy on Linux 2.6.37**: `lib/aa_mbedtls_config.h` sets `MBEDTLS_PLATFORM_DEV_RANDOM "/dev/urandom"` because kernel 2.6.37 lacks `getrandom(2)` and low-entropy head units (~95 bits in `g80emu`) block indefinitely reading `/dev/random`.
- **Emulator click-through & teardown (`lib/xraise.py`, `aa_view.py`)**: when `pygst` is absent in the emulator, `gst-launch-0.10` (`ximagesink`) creates a top-level window over our `DrawingArea`. `xraise.X.click_through()` clears its `ShapeInput` region via `libXext` so taps and drags pass straight through to Android Auto, `park_sinks()` moves it off-screen (`y=720`) when parked, and a `SIGTERM` handler ensures `gst-launch-0.10` is terminated cleanly on exit.

## 4. Wire codec (`lib/aa_wire.py`)

Zero-dependency Python 2.6/3 encoder/decoder for the exact OAA messages used (Service Discovery, Channel Open with zigzag `sint32` priority, Ping, Focus, AV Setup/Start/Ack, Input touch/button/rotary, Sensors driving/night, Navigation state/notification/legacy-turn/distance, Media status/metadata, Bluetooth pairing response with `status=1, already_paired=2`). Verified against generated `oaa/*_pb2.py` descriptors in `test_aa_wire.py`.

## 5. Known gaps (car verification pending)

- First on-car test of `aastream` over real EHCI usbfs (`1-1`, `18d1:2d01`) for 720p H.264 throughput and `USBDEVFS_RESET` behavior on Linux 2.6.37.
- First on-car audio test of `lib/aaaudio` (`hw:0,1` media, `plughw:0,0` prompts, `hw:1,0,3` cabin mic) and echo cancellation (SpeexDSP from `g80-app-carplay` can be ported into `aa_audio.c` once real AA calls/Assistant are verified).
- Headlight CAN/MICOM signal wiring for automatic `NIGHT_MODE=auto` (currently falls back to local hour heuristic).
- `aa_hud.py` CAN-TP street-name forwarding (`0x49B F0`) and `0x506` trip ETA frames.
- Live Bluetooth adapter address discovery for automatic `CH_BLUETOOTH` pairing initiation.
