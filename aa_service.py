# -*- coding: utf-8 -*-
"""Android Auto boot service: g80svc/1 companion process started by g80launcher.

Watches the console USB port (1-1) for an Android phone when AA_ON_PLUG=1 (ignoring Apple 05ac,
pure mass-storage/HID devices, and quiet windows right after an Android Auto session).
Checks MICOM power state (battery guard: never wakes up or auto-opens while the car is off).
Forwards launcher audio/keys sharing lines to aa_engine.py over /tmp/g80aa_audio.sock.
"""
import errno
import os
import select
import socket
import sys
import time

sys.dont_write_bytecode = True
HERE = os.path.dirname(os.path.abspath(__file__))
for _p in (os.path.join(HERE, 'lib'), HERE):
    if _p not in sys.path:
        sys.path.insert(0, _p)
import aa_clock  # noqa: E402,F401
import aa_proto as P  # noqa: E402

CONSOLE_PORT = '1-1'
POLL_S = 1.0
ENGINE_QUIET_S = 10.0
AUDIO_SOCK = '/tmp/g80aa_audio.sock'
ENGINE_PID = '/tmp/g80aa/engine.pid'


def load_config(app_dir, data_dir):
    cfg = None
    for p in (os.path.join(app_dir, 'data', 'config.txt'), os.path.join(data_dir, 'config.txt')):
        try:
            text = open(p).read()
        except (IOError, OSError):
            continue
        cfg = P.parse_config(text, cfg)
    return cfg or P.default_config()


def _read_text(path):
    try:
        f = open(path)
        try:
            return f.read().strip()
        finally:
            f.close()
    except (IOError, OSError):
        return ''


def android_on_port(usb_root, extra_vids=None, console_port=CONSOLE_PORT, console_only=True):
    try:
        names = os.listdir(usb_root)
    except OSError:
        return False
    for n in names:
        if ':' in n or n.startswith('usb'):
            continue
        d = os.path.join(usb_root, n)
        if _read_text(os.path.join(d, 'bDeviceClass')) == '09':
            continue
        ifclasses = []
        try:
            for sub in os.listdir(d):
                if sub.startswith(n + ':'):
                    c = _read_text(os.path.join(d, sub, 'bInterfaceClass'))
                    if c:
                        ifclasses.append(c)
        except OSError:
            pass
        info = {
            'port': n,
            'vid': _read_text(os.path.join(d, 'idVendor')),
            'pid': _read_text(os.path.join(d, 'idProduct')),
            'ifclasses': ifclasses,
        }
        if P.is_android_device(info, extra_vids=extra_vids,
                               console_port=console_port, console_only=console_only):
            return True
    return False


def engine_alive(path):
    v = _read_text(path)
    return v.isdigit() and P.engine_running(int(v))


def car_is_on():
    """Battery guard: query MICOM ACC/IGN if available; return True when unknown."""
    pf = os.environ.get('AA_POWER_FILE')
    if pf:
        v = _read_text(pf)
        if v == '0':
            return False
        if v == '1':
            return True
    if not os.environ.get('DBUS_SESSION_BUS_ADDRESS'):
        return True
    try:
        import dbus
        bus = dbus.SessionBus()
        obj = bus.get_object('com.lge.car.micom', '/SysInfo')
        iface = dbus.Interface(obj, 'com.lge.car.micom.sysinfo')
        raw = iface.LgeDBus_AskSysLastStatus()
        if len(raw) >= 3:
            b1, b2 = int(raw[1]), int(raw[2])
            return bool((b2 & 1) or (b1 & 2))
    except Exception:
        return True
    return True


class PlugWatch(object):
    def __init__(self, restarted=False, quiet_s=ENGINE_QUIET_S):
        self.was = None
        self.restarted = restarted
        self.quiet_s = quiet_s
        self.engine_t = None

    def step(self, present, engine, now):
        if engine:
            self.engine_t = now
        was, self.was = self.was, present
        if not present:
            return None
        if was:
            return None
        if was is None and self.restarted:
            return None
        if engine or (self.engine_t is not None and now - self.engine_t < self.quiet_s):
            return None
        return 'open'


class AudioBridge(object):
    def __init__(self, send, path=None):
        self.send = send
        self.path = path or os.environ.get('AA_AUDIO_SOCK') or AUDIO_SOCK
        self.srv = self.conn = None
        self.buf = b''
        try:
            if os.path.lexists(self.path):
                os.unlink(self.path)
            s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            old = os.umask(0o177)
            try:
                s.bind(self.path)
            finally:
                os.umask(old)
            s.listen(2)
            s.setblocking(0)
            self.srv = s
        except (IOError, OSError, socket.error):
            self.srv = None

    def fds(self):
        out = []
        if self.srv is not None:
            out.append(self.srv.fileno())
        if self.conn is not None:
            out.append(self.conn.fileno())
        return out

    def on_readable(self, r):
        if self.srv is not None and self.srv.fileno() in r:
            try:
                c, _ = self.srv.accept()
                c.setblocking(0)
                if self.conn is not None:
                    self.conn.close()
                self.conn = c
                self.buf = b''
            except Exception:
                pass
        if self.conn is not None and self.conn.fileno() in r:
            try:
                d = self.conn.recv(4096)
            except Exception:
                d = b''
            if not d:
                self._drop()
                return
            self.buf += d
            while b'\n' in self.buf:
                raw, self.buf = self.buf.split(b'\n', 1)
                ln = raw.decode('utf-8', 'replace').strip()
                if ln.startswith('audio ') or ln.startswith('keys '):
                    self.send(ln)

    def forward_to_engine(self, line):
        if self.conn is not None:
            try:
                self.conn.sendall((line + '\n').encode('ascii'))
            except Exception:
                self._drop()

    def _drop(self):
        if self.conn is not None:
            try:
                self.conn.close()
            except Exception:
                pass
            self.conn = None
        self.buf = b''

    def close(self):
        self._drop()
        if self.srv is not None:
            try:
                self.srv.close()
            except Exception:
                pass
            self.srv = None
        try:
            if os.path.lexists(self.path):
                os.unlink(self.path)
        except OSError:
            pass


def main():
    fd = int(os.environ.get('G80_FD', '3'))
    app_dir = os.environ.get('G80_APP_DIR') or os.path.dirname(HERE)
    data_dir = os.environ.get('G80_DATA_DIR') or '/tmp/g80aa_data'
    usb_root = os.environ.get('AA_USB_ROOT') or '/sys/bus/usb/devices'
    pid_path = os.environ.get('AA_ENGINE_PID') or ENGINE_PID
    poll_s = float(os.environ.get('AA_SVC_POLL') or POLL_S)
    quiet_s = float(os.environ.get('AA_SVC_QUIET') or ENGINE_QUIET_S)
    restarted = int(os.environ.get('G80_SERVICE_RUN', '1') or 1) > 1
    cfg = load_config(app_dir, data_dir)
    if not cfg.get('AA_ON_PLUG') and not cfg.get('MUSIC') and not cfg.get('NAVI') and not cfg.get('VOICE_BTN'):
        return 0

    def send(line):
        try:
            os.write(fd, (line + '\n').encode('utf-8'))
        except OSError:
            pass

    bridge = AudioBridge(send)
    watcher = PlugWatch(restarted=restarted, quiet_s=quiet_s)
    buf = b''
    cfg_path = os.path.join(data_dir, 'config.txt')
    cfg_mtime = None
    last_poll = 0.0
    last_power = 0.0
    power_on = True

    try:
        while True:
            fds = [fd] + bridge.fds()
            try:
                r, _, _ = select.select(fds, [], [], 0.25)
            except (select.error, OSError):
                r = []

            if fd in r:
                try:
                    d = os.read(fd, 4096)
                except OSError as e:
                    if e.errno in (errno.EAGAIN, errno.EINTR):
                        d = b' '
                    else:
                        d = b''
                if not d:
                    break
                if d != b' ':
                    buf += d
                while b'\n' in buf:
                    raw, buf = buf.split(b'\n', 1)
                    ln = raw.decode('utf-8', 'replace').strip()
                    if ln == 'quit':
                        return 0
                    if ln.startswith('audio ') or ln.startswith('keys '):
                        bridge.forward_to_engine(ln)

            bridge.on_readable(r)

            now = time.time()
            if now - last_poll >= poll_s:
                last_poll = now
                try:
                    mt = os.path.getmtime(cfg_path)
                except OSError:
                    mt = None
                if mt != cfg_mtime:
                    cfg_mtime = mt
                    cfg = load_config(app_dir, data_dir)

                if now - last_power >= (10.0 if power_on else 5.0):
                    last_power = now
                    power_on = car_is_on()

                if power_on and cfg.get('AA_ON_PLUG'):
                    extra = P.parse_extra_vids(cfg.get('EXTRA_VIDS', ''))
                    present = android_on_port(usb_root, extra_vids=extra,
                                              console_only=bool(cfg.get('CONSOLE_PORT_ONLY', 1)))
                    if watcher.step(present, engine_alive(pid_path), now) == 'open':
                        send('open')
    finally:
        bridge.close()
    return 0


if __name__ == '__main__':
    sys.exit(main())
