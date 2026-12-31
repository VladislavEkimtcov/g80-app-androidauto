# -*- coding: utf-8 -*-
"""Android Auto's session-bus MICOM audio/text helper (runs as meego, mirrors g80-app-carplay/cp_snd.py).

Allow-lists only:
  - main source 0x61 (Jukebox SPDIF = hw:0,1) after a non-disc base source is known
  - mixed channels 0x00 (map voice prompt) and 0x01 (VR voice/mic)
  - Jukebox cluster UTF-16LE text frame (0x04E2) via CAN-TP
  - EVT_UPDATE_CLUSTER (6025) to repaint the car's own source when returning audio
On stdin EOF / SIGTERM / SIGHUP, closes open channels and restores the car's own source.
"""
import os
import select
import signal
import sys
import time

_HERE = os.path.dirname(os.path.abspath(__file__))
for _p in (os.path.join(_HERE, 'lib'), _HERE):
    if _p not in sys.path:
        sys.path.insert(0, _p)
import aa_clock  # noqa: E402,F401

OURS = 0x61
DISC = (0x20, 0x21, 0x22, 0x23)
NOT_A_SOURCE = (0xFE, 0xFF)
TP_JUKEBOX = 0x4E2
TEXT_MAX = 32
CMD_MAIN, CMD_MIX, CMD_LAST = 0x0110, 0x0112, 0x0212
VOICE_CH = 0x01
SAY_CH = 0x00
CHANNEL = {'mix': VOICE_CH, 'say': SAY_CH}
MIX_KEEP_S = 15.0
EV_CLUSTER = 6025
PAINTER = {0x10: 5, 0x11: 5, 0x12: 5, 0xB0: 23, 0x31: 28, 0x41: 28, 0x70: 28}


def tp_line(text):
    raw = (text or u'').encode('utf-16-le')[:2 * TEXT_MAX] or b'\x00\x00'
    return bytes(bytearray([TP_JUKEBOX >> 8, TP_JUKEBOX & 0xFF, len(raw)]) + bytearray(raw))


class _AudioBus(object):
    """Best-effort session-bus MICOM audio/CAN-TP client (never autolaunches a bus)."""

    def __init__(self):
        self.bus = None
        self.audio_if = None
        if not os.environ.get('DBUS_SESSION_BUS_ADDRESS'):
            return
        try:
            import dbus
            self.dbus = dbus
            self.bus = dbus.SessionBus()
            obj = self.bus.get_object('com.lge.car.micom', '/')
            self.audio_if = dbus.Interface(obj, 'com.lge.car.micom.audioif')
        except Exception:
            self.bus = None
            self.audio_if = None

    def send_main(self, src, mute=0):
        if self.audio_if is None:
            return False
        try:
            self.audio_if.ProcessAudioControlMessage(self.dbus.UInt16(CMD_MAIN),
                                                     self.dbus.Byte(src), self.dbus.Byte(mute))
            return True
        except Exception:
            return False

    def send_mix(self, ch, on):
        if self.audio_if is None:
            return False
        try:
            self.audio_if.ProcessAudioControlMessage(self.dbus.UInt16(CMD_MIX),
                                                     self.dbus.Byte(ch), self.dbus.Byte(1 if on else 0))
            return True
        except Exception:
            return False

    def send_tp(self, payload):
        if self.bus is None:
            return False
        try:
            obj = self.bus.get_object('com.lge.car.micom', '/')
            iface = self.dbus.Interface(obj, 'com.lge.car.micom.cantp')
            iface.ProcessCanTpMessage(self.dbus.Array([self.dbus.Byte(b) for b in bytearray(payload)], signature='y'))
            return True
        except Exception:
            return False

    def repaint_source(self, src):
        app_id = PAINTER.get(src)
        if not app_id or self.bus is None:
            return
        try:
            obj = self.bus.get_object('com.lge.car.afw.app%d' % app_id, '/')
            iface = self.dbus.Interface(obj, 'com.lge.car.afw.app')
            iface.ReceiveEvent(self.dbus.Int32(0), self.dbus.Int32(app_id), self.dbus.Int32(EV_CLUSTER),
                               self.dbus.Array([], signature='y'))
        except Exception:
            pass


def serve():
    bus = _AudioBus()
    base = None
    taken = False
    open_ch = {'mix': None, 'say': None}
    stop = [False]

    def cleanup():
        for name, ts in list(open_ch.items()):
            if ts is not None:
                bus.send_mix(CHANNEL[name], 0)
                open_ch[name] = None
        if taken and base is not None:
            bus.send_main(base[0], base[1])
            bus.send_tp(tp_line(u''))
            bus.repaint_source(base[0])

    def on_sig(*_):
        stop[0] = True
    signal.signal(signal.SIGTERM, on_sig)
    signal.signal(signal.SIGHUP, on_sig)

    buf = b''
    fd = sys.stdin.fileno()
    while not stop[0]:
        try:
            r, _, _ = select.select([fd], [], [], 0.5)
        except Exception:
            r = []
        now = time.time()
        for name, ts in list(open_ch.items()):
            if ts is not None and now - ts >= MIX_KEEP_S:
                bus.send_mix(CHANNEL[name], 0)
                open_ch[name] = None
        if fd not in r:
            continue
        try:
            chunk = os.read(fd, 4096)
        except OSError:
            break
        if not chunk:
            break
        buf += chunk
        while b'\n' in buf:
            raw, buf = buf.split(b'\n', 1)
            line = raw.decode('utf-8', 'replace').strip()
            p = line.split()
            if not p:
                continue
            cmd = p[0]
            if cmd == 'base' and len(p) == 3:
                try:
                    src, mute = int(p[1], 0), int(p[2], 0)
                except ValueError:
                    sys.stdout.write('refused base\n')
                    sys.stdout.flush()
                    continue
                if src in NOT_A_SOURCE or src == OURS or mute not in (0, 1):
                    sys.stdout.write('refused base\n')
                    sys.stdout.flush()
                    continue
                base = (src, mute)
                sys.stdout.write('ok base\n')
                sys.stdout.flush()
            elif cmd == 'main' and len(p) == 2:
                if p[1] == '1':
                    if base is None or base[0] in DISC:
                        sys.stdout.write('refused main\n')
                    else:
                        taken = bus.send_main(OURS, 0)
                        sys.stdout.write('ok main 1\n' if taken else 'error dbus\n')
                else:
                    if taken and base is not None:
                        bus.send_main(base[0], base[1])
                        bus.send_tp(tp_line(u''))
                        bus.repaint_source(base[0])
                        taken = False
                    sys.stdout.write('ok main 0\n')
                sys.stdout.flush()
            elif cmd == 'away':
                taken = False
                sys.stdout.write('ok away\n')
                sys.stdout.flush()
            elif cmd in ('mix', 'say') and len(p) == 2:
                on = (p[1] == '1')
                if on:
                    if bus.send_mix(CHANNEL[cmd], 1):
                        open_ch[cmd] = now
                        sys.stdout.write('ok %s 1\n' % cmd)
                    else:
                        sys.stdout.write('error dbus\n')
                else:
                    if open_ch[cmd] is not None:
                        bus.send_mix(CHANNEL[cmd], 0)
                        open_ch[cmd] = None
                        if cmd == 'mix' and (taken or base is not None):
                            target = (OURS, 0) if taken else base
                            bus.send_main(target[0], target[1])
                    sys.stdout.write('ok %s 0\n' % cmd)
                sys.stdout.flush()
            elif cmd == 'text' and len(p) >= 2:
                if taken:
                    text = line.split(' ', 1)[1]
                    bus.send_tp(tp_line(text))
                sys.stdout.write('ok text\n')
                sys.stdout.flush()
            elif cmd == 'quit':
                stop[0] = True
                break
    cleanup()
    return 0


if __name__ == '__main__':
    if len(sys.argv) >= 2 and sys.argv[1] == 'serve':
        sys.exit(serve())
    sys.stderr.write('usage: aa_snd.py serve\n')
    sys.exit(2)
