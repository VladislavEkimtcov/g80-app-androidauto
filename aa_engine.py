# -*- coding: utf-8 -*-
"""Android Auto engine: the root half of the G80 Android Auto app.

    aa_engine.py <app-dir> <data-dir> <wid> <width> <height>

Started by aa_root.sh (as root, from a RAM copy under /tmp/g80aa/run.<pid>/) for aa_app.py,
talking over stdin/stdout lines (aa_proto.parse_app_line / state / video / bye).
Supervises:
  - aastream   (native i686 C: USB AOA 2.0 or --tcp, mbedTLS 3.6 LTS TLS 1.2, H.264 FIFO, UDP audio/mic)
  - aa_view.py (hosted GTK/GStreamer 0.10 viewer inside G80_WID, touch UDP -> D/M/U lines)
  - aaaudio    (optional ALSA mixer + cabin mic when MUSIC=1 or NAVI=1)
  - aa_snd.py  (meego session-bus helper for MICOM 0x0110/0x0112 and Jukebox cluster text)
  - aa_hud.py  (turn-by-turn CAN 0x115 HUD relay)
  - aa_share.py (G80_AUDIO / G80_KEYS sharing via aa_service.py)

Zero video or audio bytes enter Python.
"""
import base64
import errno
import fcntl
import os
import select
import shutil
import signal
import socket
import struct
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
for _p in (HERE, os.path.join(HERE, 'lib')):
    if os.path.isdir(_p) and _p not in sys.path:
        sys.path.insert(0, _p)
import aa_clock  # noqa: E402,F401
import aa_hud  # noqa: E402
import aa_music  # noqa: E402
import aa_proto as P  # noqa: E402
import aa_share  # noqa: E402
import aa_wire as W  # noqa: E402

LOG_CAP = 256 * 1024
PORT_TOUCH = 47124
TICK_S = 0.05
PING_S = 3.0
RUN_BASE = os.environ.get('AA_RUN_BASE') or '/tmp/g80aa'
PID_FILE = os.environ.get('AA_ENGINE_PID') or os.path.join(RUN_BASE, 'engine.pid')
USB_ROOT = os.environ.get('AA_USB_ROOT') or '/sys/bus/usb/devices'


def _read_text(path):
    try:
        f = open(path)
        try:
            return f.read().strip()
        finally:
            f.close()
    except (IOError, OSError):
        return ''


def scan_android_usb(usb_root=USB_ROOT, extra_vids=None, console_only=True):
    """Return list of dicts for attached Android phones / AOA accessories."""
    out = []
    try:
        names = sorted(os.listdir(usb_root))
    except OSError:
        return out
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
        if P.is_android_device(info, extra_vids=extra_vids, console_only=console_only):
            out.append(info)
    return out


def find_certs(app_dir, data_dir):
    """Locate hu_cert.pem and hu_key.pem (Documents overrides shipped data/certs)."""
    for base in (os.path.join(data_dir, 'certs'), os.path.join(app_dir, 'data', 'certs')):
        cert = os.path.join(base, 'hu_cert.pem')
        key = os.path.join(base, 'hu_key.pem')
        if os.path.isfile(cert) and os.path.isfile(key):
            return cert, key
    return None, None


def nonblock(fd):
    fl = fcntl.fcntl(fd, fcntl.F_GETFL)
    fcntl.fcntl(fd, fcntl.F_SETFL, fl | os.O_NONBLOCK)


def b64_enc(data):
    if not data:
        return '-'
    r = base64.b64encode(data)
    return r.decode('ascii') if not isinstance(r, str) else r


def b64_dec(s):
    if not s or s == '-':
        return b''
    return base64.b64decode(s)


def mono_us():
    return int((time.time() - aa_clock.BASE) * 1e6)


class LineReader(object):
    def __init__(self, fd, max_line=262144):
        self.fd = fd
        self.max_line = max_line
        self.buf = b''
        self.eof = False

    def read(self):
        out = []
        while True:
            try:
                d = os.read(self.fd, 65536)
            except OSError as e:
                if e.errno in (errno.EAGAIN, errno.EWOULDBLOCK, errno.EINTR):
                    break
                d = b''
            if not d:
                self.eof = True
                break
            self.buf += d
            while b'\n' in self.buf:
                ln, self.buf = self.buf.split(b'\n', 1)
                if len(ln) <= self.max_line:
                    out.append(ln.decode('utf-8', 'replace'))
            if len(self.buf) > self.max_line:
                self.buf = b''
        return out


class Log(object):
    def __init__(self, path):
        self.path = path

    def __call__(self, msg):
        if not self.path:
            return
        try:
            d = os.path.dirname(self.path)
            if d and not os.path.isdir(d):
                os.makedirs(d)
            if os.path.exists(self.path) and os.path.getsize(self.path) > LOG_CAP:
                os.rename(self.path, self.path + '.1')
            f = open(self.path, 'a')
            try:
                f.write('%s %s\n' % (time.strftime('%Y-%m-%d %H:%M:%S'), msg))
            finally:
                f.close()
        except Exception:
            pass


class Engine(object):
    def __init__(self, app_dir, data_dir, wid, w, h, out_fd=1, in_fd=0):
        self.app_dir = app_dir
        self.data_dir = data_dir
        self.wid = wid
        self.w = w
        self.h = h
        self.out_fd = out_fd
        self.in_fd = in_fd
        self.in_lines = LineReader(in_fd, max_line=4096)
        nonblock(in_fd)
        self.log = Log(os.path.join(data_dir, 'androidauto.log'))
        self.cfg = self._load_config()
        self.tmp = os.path.join(RUN_BASE, 'sess.%d' % os.getpid())
        self.fifo = os.path.join(self.tmp, 'video.fifo')
        self.stats_path = os.path.join(self.tmp, 'status')
        self.stream_pid_file = os.path.join(self.tmp, 'aastream.pid')
        self.fg = True
        self.quitting = False
        self.core = P.EngineCore(plug_settle=self.cfg.get('PLUG_SETTLE', 2.0),
                                 tcp_mode=bool(self.cfg.get('TCP_HOST', '').strip()))
        self.stream = None
        self.stream_lines = None
        self.stream_in = None
        self.stream_out = None
        self.viewer = None
        self.viewer_in = None
        self.audio = None
        self.audio_lines = None
        self.audio_in = None
        self.audio_ports = {}
        self.mic_port = 0
        self.mic_open = False
        self.snd = None
        self.snd_in = None
        self.share_link = None
        self.share = None
        self.music = aa_music.MusicState(hold_s=self.cfg.get('MUSIC_HOLD', 15))
        self.hud = aa_hud.HudRelay(enabled=bool(self.cfg.get('HUD', 1)),
                                   metric=bool(self.cfg.get('HUD_METRIC', 0)),
                                   log=self.log)
        self.touch_sock = None
        self.touch_down = False
        self.input_ready = False
        self.tls_ok = False
        self.last_idr_req = 0.0
        self.video_seen = False
        self.sessions = {}
        self.times = None
        self.last_ping = 0.0
        self.last_usb_poll = 0.0
        self.last_stat_poll = 0.0
        self.last_state = ''
        self.last_detail = ''
        self.audio_on = False
        self.end_reason = ''
        self.session_active = False
        self.last_night = None
        self.last_keys_beat = 0.0
        self.voice_active = False
        self.ride_tries = []
        self.ride_retry_at = 0.0
        self.last_track_sent = u''

        self._write_pid()
        self._init_touch()
        self._init_share()

    def _load_config(self):
        cfg = None
        for p in (os.path.join(self.app_dir, 'data', 'config.txt'),
                  os.path.join(self.data_dir, 'config.txt')):
            try:
                cfg = P.parse_config(open(p).read(), cfg)
            except (IOError, OSError):
                continue
        return cfg or P.default_config()

    def _write_pid(self):
        try:
            if not os.path.isdir(RUN_BASE):
                os.makedirs(RUN_BASE)
            f = open(PID_FILE, 'w')
            try:
                f.write('%d\n' % os.getpid())
            finally:
                f.close()
        except OSError:
            pass

    def _init_touch(self):
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            s.bind(('127.0.0.1', PORT_TOUCH))
            s.setblocking(0)
            self.touch_sock = s
        except OSError as e:
            self.log('touch socket bind failed: %r' % (e,))

    def _init_share(self):
        if os.environ.get('G80_AUDIO') == '1' or os.environ.get('G80_KEYS') == '1':
            self.share = aa_share.Share(
                send=lambda ln: self.share_link.send(ln) if self.share_link else False,
                log=self.log,
            )
            self.share.let_go = self._on_share_let_go
            self.share.press = self._on_share_seek
            self.share.on_key = self._on_share_key
            self.share_link = aa_share.Link(self.share.from_launcher, log=self.log)
            self.share_link.start()

    def _on_share_let_go(self, why):
        self.log('audio share let go: %s' % why)
        if self.audio_in is not None:
            self._write_fd(self.audio_in, 'play 0\n')
        if self.snd_in is not None:
            self._write_fd(self.snd_in, 'main 0\n')
        if why == 'stop' and self.input_ready:
            self._send_btn(W.KEY_PLAY_PAUSE, 1)
            self._send_btn(W.KEY_PLAY_PAUSE, 0)
        return True

    def _on_share_seek(self, which, down):
        kc = W.KEY_NEXT if which == 'next' else W.KEY_PREV
        if self.input_ready:
            self._send_btn(kc, 1 if down else 0)

    def _on_share_key(self, msg):
        if not self.session_active:
            return
        cmd = (msg or '').split()[0] if msg else ''
        if cmd == 'hold':
            self.voice_active = True
            self.log('voice button held -> VOICE_SESSION_START')
            self._send_aa(W.CH_CONTROL, W.VOICE_SESSION_REQUEST, W.enc_voice_session_request(1))
        elif cmd == 'up' and self.voice_active:
            self.voice_active = False
            self.log('voice button up -> VOICE_SESSION_STOP')
            self._send_aa(W.CH_CONTROL, W.VOICE_SESSION_REQUEST, W.enc_voice_session_request(2))

    def _start_snd_helper(self):
        if not self.cfg.get('MUSIC') and not self.cfg.get('NAVI'):
            return
        if os.environ.get('AA_NO_AUDIO') == '1':
            return
        snd_py = self._find_bin('aa_snd.py')
        if not os.path.isfile(snd_py):
            return
        py = os.environ.get('AA_PYTHON') or sys.executable or 'python'
        try:
            cmd = [py, '-B', snd_py, 'serve']
            if os.getuid() == 0:
                cmd = ['su', '-s', '/bin/sh', 'meego', '-c', '%s -B %s serve' % (py, snd_py)]
            p = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=open(os.devnull, 'w'),
                                 stderr=subprocess.STDOUT, close_fds=True)
            self.snd = p
            self.snd_in = p.stdin.fileno()
        except Exception as e:
            self.log('aa_snd start failed: %r' % (e,))

    def _push_track_text(self):
        if self.snd_in is None or not self.audio_on:
            return
        line = self.music.track_line()
        if line and line != self.last_track_sent:
            self.last_track_sent = line
            try:
                os.write(self.snd_in, (u'text %s\n' % line).encode('utf-8'))
            except OSError:
                pass

    def _write_fd(self, fd, text):
        if fd is None:
            return False
        try:
            os.write(fd, text.encode('ascii'))
            return True
        except OSError:
            return False

    def emit(self, line):
        try:
            os.write(self.out_fd, (line + '\n').encode('utf-8'))
        except OSError:
            pass

    def set_state(self, word, detail=''):
        if word != self.last_state or detail != self.last_detail:
            self.last_state = word
            self.last_detail = detail
            self.emit('state %s %s' % (word, detail) if detail else 'state %s' % word)

    def _prep_tmp(self):
        if os.path.isdir(self.tmp):
            shutil.rmtree(self.tmp, ignore_errors=True)
        os.makedirs(self.tmp)
        os.mkfifo(self.fifo)

    def _find_bin(self, name):
        for d in (HERE, os.path.join(HERE, 'lib'), os.path.join(self.app_dir, 'lib')):
            p = os.path.join(d, name)
            if os.path.exists(p):
                return p
        return os.path.join(HERE, name)

    def _start_audio_helper(self):
        if not self.cfg.get('MUSIC') and not self.cfg.get('NAVI'):
            return
        bin_path = self._find_bin('aaaudio')
        if not os.path.isfile(bin_path) or os.environ.get('AA_NO_AUDIO') == '1':
            return
        dev = self.cfg.get('MUSIC_DEV') or 'hw:0,1'
        cmd = [bin_path,
               '--player', 'aplay -q -D %s -f S16_LE -r 48000 -c 2 -' % dev,
               '--voice-player', 'aplay -q -D plughw:0,0 -f S16_LE -r 48000 -c 2 -']
        if self.cfg.get('VOICE_BTN'):
            sock_tmp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            sock_tmp.bind(('127.0.0.1', 0))
            self.mic_port = sock_tmp.getsockname()[1]
            sock_tmp.close()
            cmd += ['--mic-rec', 'arecord -q -D hw:1,0,3 -f S16_LE -r 16000 -c 2 -',
                    '--mic-port', str(self.mic_port)]
        try:
            p = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                 stderr=open(os.devnull, 'w'), close_fds=True)
            self.audio = p
            self.audio_in = p.stdin.fileno()
            out_fd = p.stdout.fileno()
            nonblock(out_fd)
            self.audio_lines = LineReader(out_fd, max_line=1024)
            # Wait briefly for port lines
            end = time.time() + 1.5
            while len(self.audio_ports) < 3 and time.time() < end:
                for ln in self.audio_lines.read():
                    self._on_audio_line(ln)
                if len(self.audio_ports) < 3:
                    time.sleep(0.02)
            self._write_fd(self.audio_in, 'vmute %d\n' % (0 if self.cfg.get('NAVI_VOICE', 1) else 1))
            self._write_fd(self.audio_in, 'level %d\n' % int(self.cfg.get('NAVI_LEVEL', 0)))
            self._write_fd(self.audio_in, 'vlevel %d\n' % int(self.cfg.get('VOICE_LEVEL', 0)))
        except Exception as e:
            self.log('aaaudio start failed: %r' % (e,))

    def _on_audio_line(self, line):
        p = line.split()
        if not p:
            return
        if p[0] == 'port' and len(p) == 3 and p[2].isdigit():
            self.audio_ports[p[1]] = int(p[2])
        elif p[0] == 'audible' and len(p) == 2:
            if p[1] == 'media' and self.cfg.get('MUSIC'):
                self.music.on_audible(time.time())
                self._request_play_media()
            elif p[1] == 'voice' and self.cfg.get('NAVI') and not self.audio_on:
                self._request_play_voice()
        elif p[0] == 'quiet' and len(p) == 2:
            if p[1] == 'media':
                self.music.on_quiet(time.time())
            elif p[1] == 'voice' and not self.audio_on:
                self._write_fd(self.audio_in, 'play 0\n')
                if self.share is not None:
                    self.share.done_voice('say', 'end')

    def _request_play_media(self):
        def go(ok):
            if ok:
                self.audio_on = True
                self._write_fd(self.audio_in, 'play 1\n')
                if self.snd_in is not None:
                    self._write_fd(self.snd_in, 'main 1\n')
        if self.share is not None:
            self.share.want_music(go)
        else:
            go(True)

    def _request_play_voice(self):
        def go(ok, _own):
            if ok:
                self._write_fd(self.audio_in, 'play 2\n')
        if self.share is not None:
            self.share.want_voice('say', go)
        else:
            go(True, True)

    def _start_viewer(self):
        if os.environ.get('AA_NO_VIEW') == '1':
            return
        py = os.environ.get('AA_PYTHON') or sys.executable or 'python'
        vpath = self._find_bin('aa_view.py')
        env = dict(os.environ)
        env.update({
            'AA_TMP': self.tmp,
            'AA_FIFO': self.fifo,
            'AA_STATUS': self.stats_path,
            'AA_STREAM_PID_FILE': self.stream_pid_file,
            'AA_TOUCH_PORT': str(PORT_TOUCH),
            'AA_WID': str(self.wid),
            'AA_W': str(self.w),
            'AA_H': str(self.h),
            'AA_DECODER': self.cfg.get('DECODER', 'auto'),
            'AA_VIDEO_MAP': self.cfg.get('VIDEO_MAP', 'scale'),
            'AA_PARK': str(self.cfg.get('PARK', 1)),
            'AA_START': 'active' if self.fg else 'suspended',
        })
        try:
            p = subprocess.Popen([py, '-B', vpath, self.tmp], env=env,
                                 stdin=subprocess.PIPE, stdout=open(os.devnull, 'w'),
                                 stderr=subprocess.STDOUT, close_fds=True)
            self.viewer = p
            self.viewer_in = p.stdin.fileno()
            if self.times:
                self.times.mark('viewer', time.time())
            self.log('aa_view started pid=%d' % p.pid)
        except Exception as e:
            self.log('aa_view start failed: %r' % (e,))

    def _start_session(self):
        cert, key = find_certs(self.app_dir, self.data_dir)
        if not cert or not key:
            self.log('missing hu_cert.pem / hu_key.pem')
            self.set_state('error', 'Missing Android Auto certificate files.')
            self.core.session_ended(time.time())
            return

        stream_bin = os.environ.get('AA_STREAM_BIN') or self._find_bin('aastream')
        if not os.path.isfile(stream_bin):
            self.log('missing aastream binary at %s' % stream_bin)
            self.set_state('error', 'Missing aastream binary.')
            self.core.session_ended(time.time())
            return

        self._prep_tmp()
        self.session_active = True
        self.input_ready = False
        self.tls_ok = False
        self.video_seen = False
        self.sessions = {}
        self.mic_open = False
        self.end_reason = ''
        self.last_night = None
        now = time.time()
        self.times = P.StartupTimes(self.core.plug_at, now, self.fg)
        self.times.mark('settle', now)
        self.last_ping = now
        self.set_state('connecting')

        self._start_audio_helper()
        self._start_snd_helper()
        self._start_viewer()

        cmd = [stream_bin]
        tcp = (self.cfg.get('TCP_HOST') or '').strip()
        if tcp:
            cmd += ['--tcp', tcp]
        else:
            cmd.append('--usb')
            if self.cfg.get('CONSOLE_PORT_ONLY', 1):
                cmd += ['--port', os.environ.get('AA_CONSOLE_PORT', '1-1')]
            for vid in sorted(P.parse_extra_vids(self.cfg.get('EXTRA_VIDS', ''))):
                cmd += ['--vid', vid]
        cmd += [
            '--cert', cert,
            '--key', key,
            '--video-fifo', self.fifo,
            '--stats', self.stats_path,
            '--max-queue', str(self.cfg.get('NATIVE_QUEUE', 4)),
            '--aud', str(self.cfg.get('NATIVE_AUD', 1)),
            '--die-with-parent',
        ]
        if self.audio_ports.get('media'):
            cmd += ['--media-port', str(self.audio_ports['media'])]
        if self.audio_ports.get('speech'):
            cmd += ['--speech-port', str(self.audio_ports['speech'])]
        if self.audio_ports.get('system'):
            cmd += ['--system-port', str(self.audio_ports['system'])]
        if self.mic_port:
            cmd += ['--mic-port', str(self.mic_port)]

        try:
            p = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                 stderr=open(os.devnull, 'w'), close_fds=True)
            self.stream = p
            self.stream_in = p.stdin.fileno()
            out_fd = p.stdout.fileno()
            nonblock(out_fd)
            self.stream_lines = LineReader(out_fd, max_line=1048576)
            f = open(self.stream_pid_file, 'w')
            try:
                f.write('%d\n' % p.pid)
            finally:
                f.close()
            self.times.mark('aastream', time.time())
            self.log('aastream started pid=%d (%s)' % (p.pid, tcp or 'usb'))
        except Exception as e:
            self.log('aastream start failed: %r' % (e,))
            self._stop_session('error', 'Could not start Android Auto transport.')

    def _say_goodbye(self):
        # We are ending a live session ourselves (Stop, quit): tell the phone before closing USB.
        # Not when the phone or the cable ended it (end_reason is set then).
        if not self.tls_ok or self.end_reason or self.stream is None or self.stream.poll() is not None:
            return
        self._send_aa(W.CH_CONTROL, W.SHUTDOWN_REQUEST, W.enc_shutdown_request())
        self.tls_ok = False
        time.sleep(0.3)

    def _stop_session(self, state_word='ended', detail=''):
        if not self.session_active and self.stream is None and self.viewer is None:
            return
        self.log('stopping session (%s: %s)' % (state_word, detail or self.end_reason or 'done'))
        if self.times is not None:
            self.log(self.times.line(end_reason=self.end_reason or state_word))
        try:
            open(os.path.join(self.tmp, 'exit_request'), 'w').close()
        except OSError:
            pass
        self._say_goodbye()
        self._stop_proc(self.stream, self.stream_in, 'QUIT\n', 3.0)
        self.stream = self.stream_in = self.stream_lines = None
        self._stop_proc(self.viewer, self.viewer_in, 'quit\n', 2.0)
        self.viewer = self.viewer_in = None
        self._stop_proc(self.audio, self.audio_in, 'quit\n', 1.5)
        self.audio = self.audio_in = self.audio_lines = None
        self._stop_proc(self.snd, self.snd_in, 'quit\n', 1.0)
        self.snd = self.snd_in = None
        self.audio_ports = {}
        self.audio_on = False
        self.last_track_sent = u''
        self.voice_active = False
        if self.share_link is not None and os.environ.get('G80_KEYS') == '1':
            self.share_link.send('keys voice 0')
            self.share_link.send('keys off')
        if self.share is not None:
            self.share.done_music('end')
            self.share.done_voice('say', 'end')
        self.hud.clear()
        self.session_active = False
        self.input_ready = False
        self.video_seen = False
        self.touch_down = False
        self.core.session_ended(time.time())
        try:
            shutil.rmtree(self.tmp, ignore_errors=True)
        except Exception:
            pass
        if not self.quitting:
            self.set_state(state_word, detail)

    def _stop_proc(self, p, in_fd, quit_line, wait_s):
        if in_fd is not None:
            if quit_line:
                self._write_fd(in_fd, quit_line)
            try:
                os.close(in_fd)
            except OSError:
                pass
        if p is None:
            return
        end = time.time() + wait_s
        while p.poll() is None and time.time() < end:
            time.sleep(0.05)
        if p.poll() is None:
            try:
                p.terminate()
            except OSError:
                pass
            end2 = time.time() + 1.0
            while p.poll() is None and time.time() < end2:
                time.sleep(0.05)
        if p.poll() is None:
            try:
                p.kill()
            except OSError:
                pass
            p.poll()

    # -- AA protocol control helpers --
    def _send_aa(self, ch, mid, body=b'', control=False, plain=False):
        if self.stream_in is None:
            return
        flags = W.F_CONTROL if control else 0
        verb = 'SENDP' if plain else 'SEND'
        self._write_fd(self.stream_in, '%s %d %d %d %s\n' % (verb, ch, flags, mid, b64_enc(body)))

    def _send_btn(self, keycode, is_pressed):
        self._send_aa(W.CH_INPUT, W.INPUT_EVENT, W.enc_input_button(mono_us(), keycode, bool(is_pressed)))

    def _send_rotary(self, delta):
        self._send_aa(W.CH_INPUT, W.INPUT_EVENT, W.enc_input_rotary(mono_us(), delta))

    def _send_touch(self, action, x, y):
        self._send_aa(W.CH_INPUT, W.INPUT_EVENT, W.enc_input_touch(mono_us(), x, y, action))

    def _send_night(self):
        nm = P.night_mode_state(self.cfg.get('NIGHT_MODE', 'auto'), time.localtime().tm_hour)
        if nm != self.last_night:
            self.last_night = nm
            self._send_aa(W.CH_SENSOR, W.SENSOR_EVENT, W.enc_sensor_night_mode(nm))

    def _request_idr(self, now):
        # Android Auto restarts its video with an IDR when projection loses focus and gets it back.
        if not self.tls_ok or now - self.last_idr_req < 2.0:
            return
        self.last_idr_req = now
        self.log('asking the phone for a new IDR')
        self._send_aa(W.CH_VIDEO, W.VIDEO_FOCUS_INDICATION, W.enc_video_focus_indication(2, True))
        self._send_aa(W.CH_VIDEO, W.VIDEO_FOCUS_INDICATION, W.enc_video_focus_indication(1, False))

    def _on_stream_line(self, line):
        if line == 'VIDEO':
            if not self.video_seen:
                self.video_seen = True
                if self.times:
                    self.times.mark('video', time.time())
                    self.times.mark('picture', time.time())
                    self.log(self.times.line())
                self.set_state('live')
                self.emit('video')
            return
        if line.startswith('VER '):
            if self.times:
                self.times.mark('ver', time.time())
            self.log('stream: %s' % line)
            return
        if line.startswith('TLS '):
            if self.times:
                self.times.mark('tls', time.time())
            self.log('stream: %s' % line)
            # AUTH_COMPLETE travels in the clear (docs/14 section 4.1, aa_session.py).
            self._send_aa(W.CH_CONTROL, W.AUTH_COMPLETE, W.enc_auth_complete(0), plain=True)
            self.tls_ok = True
            return
        if line.startswith('NEED_IDR'):
            self.log('stream: %s' % line)
            self._request_idr(time.time())
            return
        if line.startswith('USB ') or line.startswith('ERR ') or line.startswith('IDR '):
            self.log('stream: %s' % line)
            return
        if line.startswith('END '):
            self.end_reason = line[4:].strip()
            self.log('stream ended: %s' % self.end_reason)
            now = time.time()
            self.ride_tries = [t for t in self.ride_tries if now - t < 600.0]
            can_ride = (
                bool(self.cfg.get('RIDE_OUT', 1))
                and not (self.cfg.get('TCP_HOST') or '').strip()
                and self.end_reason in ('unplugged', 'need_replug')
                and len(self.ride_tries) < 3
            )
            if can_ride:
                self.ride_tries.append(now)
                self.ride_retry_at = now + 2.5
                self._stop_session('connecting', 'Reconnecting to Android phone...')
            elif self.end_reason == 'need_replug':
                self._stop_session('replug', 'Unplug and replug the Android phone.')
            elif self.end_reason in ('unplugged', 'eof', 'ok'):
                self._stop_session('ended', 'Phone disconnected. Plug it in or tap Start.')
            else:
                self._stop_session('error', 'Connection error (%s).' % self.end_reason)
            return
        if line.startswith('MSG '):
            parts = line.split(' ', 4)
            if len(parts) == 5:
                try:
                    ch = int(parts[1])
                    flags = int(parts[2])
                    mid = int(parts[3])
                    body = b64_dec(parts[4])
                except Exception:
                    return
                self._dispatch_aa(ch, flags, mid, body)

    def _dispatch_aa(self, ch, flags, mid, body):
        if mid == W.CHANNEL_OPEN_REQUEST and ((flags & W.F_CONTROL) or ch == 0):
            self._send_aa(ch, W.CHANNEL_OPEN_RESPONSE, W.enc_channel_open_response(0), control=True)
            self.log('channel %d (%s) opened' % (ch, W.CH_NAMES.get(ch, '?')))
            return

        if ch == W.CH_CONTROL:
            if mid == W.SD_REQUEST:
                req = W.dec_sd_request(body)
                if self.times:
                    self.times.mark('sd', time.time())
                self.log('phone: %s (%s)' % (req['device_name'], req['device_brand']))
                sd = W.enc_service_discovery_response(
                    dpi=int(self.cfg.get('DPI', 140)),
                    video_res=int(self.cfg.get('VIDEO_RES', 2)),
                    video_fps=int(self.cfg.get('VIDEO_FPS', 2)),
                    enable_audio=True,
                    enable_mic=True,
                    enable_nav=bool(self.cfg.get('HUD', 1)),
                    enable_media_info=bool(self.cfg.get('MEDIA_INFO', 1)),
                )
                self._send_aa(W.CH_CONTROL, W.SD_RESPONSE, sd)
            elif mid == W.PING_REQUEST:
                ts = W.dec_ping(body)
                self._send_aa(W.CH_CONTROL, W.PING_RESPONSE, W.enc_ping_response(ts))
            elif mid == W.AUDIO_FOCUS_REQUEST:
                req_t = W.dec_audio_focus_request(body)
                state = {1: 1, 2: 2, 3: 2, 4: 3}.get(req_t, 1)
                self._send_aa(W.CH_CONTROL, W.AUDIO_FOCUS_RESPONSE, W.enc_audio_focus_response(state))
            elif mid == W.NAV_FOCUS_REQUEST:
                self._send_aa(W.CH_CONTROL, W.NAV_FOCUS_RESPONSE, W.enc_nav_focus_response(2))
            elif mid == W.SHUTDOWN_REQUEST:
                self._send_aa(W.CH_CONTROL, W.SHUTDOWN_RESPONSE, W.enc_shutdown_response())
                self.end_reason = 'shutdown'
                self._stop_session('ended', 'Android Auto closed by the phone.')

        elif ch == W.CH_VIDEO:
            if mid == W.AV_SETUP_REQUEST:
                self._send_aa(ch, W.AV_SETUP_RESPONSE, W.enc_av_setup_response(2, 10, (0,)))
                self._send_aa(ch, W.VIDEO_FOCUS_INDICATION, W.enc_video_focus_indication(1, False))
            elif mid == W.AV_START:
                st = W.dec_av_start(body)
                self.sessions[ch] = st['session']
            elif mid == W.VIDEO_FOCUS_REQUEST:
                # Keep projection active on request; owner uses HOME/BACK/MENU to leave.
                self._send_aa(ch, W.VIDEO_FOCUS_INDICATION, W.enc_video_focus_indication(1, False))

        elif ch in (W.CH_MEDIA, W.CH_SPEECH, W.CH_SYSTEM):
            if mid == W.AV_SETUP_REQUEST:
                self._send_aa(ch, W.AV_SETUP_RESPONSE, W.enc_av_setup_response(2, 4, (0,)))
            elif mid == W.AV_START:
                st = W.dec_av_start(body)
                self.sessions[ch] = st['session']

        elif ch == W.CH_MIC:
            if mid == W.AV_SETUP_REQUEST:
                self._send_aa(ch, W.AV_SETUP_RESPONSE, W.enc_av_setup_response(2, 4, (0,)))
            elif mid == W.AV_INPUT_OPEN_REQUEST:
                req = W.dec_av_input_open_request(body)
                self.mic_open = req['open']
                self._send_aa(ch, W.AV_INPUT_OPEN_RESPONSE, W.enc_av_input_open_response(0, 0))
                self._write_fd(self.stream_in, 'MIC %d\n' % (1 if self.mic_open else 0))
                if self.audio_in is not None:
                    self._write_fd(self.audio_in, 'mic %d\n' % (1 if self.mic_open else 0))

        elif ch == W.CH_INPUT:
            if mid == W.BINDING_REQUEST:
                self._send_aa(ch, W.BINDING_RESPONSE, W.enc_binding_response(0))
                self.input_ready = True
                self.log('input bound')

        elif ch == W.CH_SENSOR:
            if mid == W.SENSOR_REQUEST:
                req = W.dec_sensor_request(body)
                self._send_aa(ch, W.SENSOR_START_RESPONSE, W.enc_sensor_start_response(0))
                st = req['sensor_type']
                if st == W.SENSOR_DRIVING:
                    ds = int(self.cfg.get('DRIVING_STATUS', 0))
                    self._send_aa(ch, W.SENSOR_EVENT, W.enc_sensor_driving_status(ds))
                elif st == W.SENSOR_NIGHT:
                    self.last_night = None
                    self._send_night()

        elif ch == W.CH_NAV:
            if mid == W.NAV_STATE:
                self.hud.on_nav_state(W.dec_nav_state(body))
            elif mid == W.NAV_NOTIFICATION:
                self.hud.on_notification(W.dec_nav_notification(body))
            elif mid == W.NAV_TURN_EVENT:
                self.hud.on_turn_event(W.dec_nav_turn_event(body))
            elif mid == W.NAV_DISTANCE_EVENT:
                self.hud.on_distance(W.dec_nav_distance_event(body))

        elif ch == W.CH_MEDIA_INFO:
            if mid == W.MEDIA_PLAYBACK_STATUS:
                self.music.on_status(W.dec_media_status(body))
                self._push_track_text()
            elif mid == W.MEDIA_PLAYBACK_METADATA:
                self.music.on_metadata(W.dec_media_metadata(body))
                self._push_track_text()

        elif ch == W.CH_BLUETOOTH:
            if mid == W.BT_PAIRING_REQUEST:
                self._send_aa(ch, W.BT_PAIRING_RESPONSE, W.enc_bt_pairing_response(True, 0))

    def _poll_touch(self):
        if self.touch_sock is None:
            return
        while True:
            try:
                raw = self.touch_sock.recv(1024)
            except (socket.error, OSError):
                break
            if not self.input_ready:
                continue
            p = raw.decode('ascii', 'replace').strip().split()
            if len(p) != 3 or p[0] not in ('D', 'M', 'U'):
                continue
            try:
                x, y = int(p[1]), int(p[2])
            except ValueError:
                continue
            act = {'D': 0, 'U': 1, 'M': 2}[p[0]]
            if act == 0:
                self.touch_down = True
            elif not self.touch_down:
                continue
            if act == 1:
                self.touch_down = False
            self._send_touch(act, x, y)

    def _on_app(self, line):
        cmd = P.parse_app_line(line)
        if not cmd:
            return
        k = cmd[0]
        if k == 'fg':
            self.fg = True
            self._write_fd(self.viewer_in, 'resume\n')
        elif k == 'bg':
            self.fg = False
            self._write_fd(self.viewer_in, 'suspend\n')
        elif k == 'quit':
            self.quitting = True
            self._stop_session('closing')
        elif k == 'start':
            self.core.request_start()
        elif k == 'hud-clear':
            self.hud.clear()
        elif k == 'rotary':
            if self.input_ready:
                self._send_rotary(cmd[1])
        elif k == 'btn':
            if self.input_ready:
                self._send_btn(cmd[1], cmd[2])
        elif k == 'media':
            if self.input_ready:
                kc = {'next': W.KEY_NEXT, 'prev': W.KEY_PREV, 'playpause': W.KEY_PLAY_PAUSE}[cmd[1]]
                self._send_btn(kc, cmd[2])
        elif k == 'set':
            key, val = cmd[1], cmd[2]
            self.cfg[key] = val
            if key == 'NAVI_VOICE' and self.audio_in is not None:
                self._write_fd(self.audio_in, 'vmute %d\n' % (0 if val else 1))
            elif key == 'NAVI_LEVEL' and self.audio_in is not None:
                self._write_fd(self.audio_in, 'level %d\n' % int(val))
            elif key == 'VOICE_LEVEL' and self.audio_in is not None:
                self._write_fd(self.audio_in, 'vlevel %d\n' % int(val))
            elif key == 'NIGHT_MODE' and self.session_active:
                self._send_night()

    def run(self):
        def on_sig(*_):
            self.quitting = True
        signal.signal(signal.SIGTERM, on_sig)
        signal.signal(signal.SIGINT, on_sig)
        self.set_state('idle')
        self.log('engine start pid=%d wid=%d %dx%d tcp=%s' % (
            os.getpid(), self.wid, self.w, self.h, self.cfg.get('TCP_HOST') or 'no'))

        while not self.quitting:
            fds = [self.in_fd]
            if self.stream_lines is not None and not self.stream_lines.eof:
                fds.append(self.stream_lines.fd)
            if self.audio_lines is not None and not self.audio_lines.eof:
                fds.append(self.audio_lines.fd)
            if self.touch_sock is not None:
                fds.append(self.touch_sock.fileno())
            try:
                r, _, _ = select.select(fds, [], [], TICK_S)
            except (select.error, OSError):
                r = []

            if self.in_fd in r:
                for ln in self.in_lines.read():
                    self._on_app(ln)
                if self.in_lines.eof:
                    self.quitting = True
                    break

            if self.stream_lines is not None and self.stream_lines.fd in r:
                for ln in self.stream_lines.read():
                    self._on_stream_line(ln)

            if self.audio_lines is not None and self.audio_lines.fd in r:
                for ln in self.audio_lines.read():
                    self._on_audio_line(ln)

            if self.touch_sock is not None and self.touch_sock.fileno() in r:
                self._poll_touch()

            now = time.time()
            if self.share is not None:
                self.share.tick()

            if self.session_active:
                if self.stream is not None and self.stream.poll() is not None and self.stream_lines is not None:
                    for ln in self.stream_lines.read():
                        self._on_stream_line(ln)
                    if self.session_active:
                        self._stop_session('ended', 'Android Auto transport exited.')
                # Nothing encrypted may go out before AUTH_COMPLETE: the phone drops it
                # and every later record then fails to decrypt (BAD_RECORD_MAC).
                elif self.tls_ok and now - self.last_ping >= PING_S:
                    self.last_ping = now
                    self._send_aa(W.CH_CONTROL, W.PING_REQUEST, W.enc_ping_request(mono_us()))
                if self.share_link is not None and os.environ.get('G80_KEYS') == '1' and self.cfg.get('VOICE_BTN'):
                    if now - self.last_keys_beat >= 1.5:
                        self.last_keys_beat = now
                        self.share_link.send('keys on %d' % int(self.cfg.get('VOICE_HOLD_MS', 500)))
                        self.share_link.send('keys voice 1')
                if self.audio_on and self.music.should_release(now):
                    self.audio_on = False
                    self._write_fd(self.audio_in, 'play 0\n')
                    if self.snd_in is not None:
                        self._write_fd(self.snd_in, 'main 0\n')
                    if self.share is not None:
                        self.share.done_music('end')
            else:
                if self.ride_retry_at and now >= self.ride_retry_at:
                    self.ride_retry_at = 0.0
                    extra = P.parse_extra_vids(self.cfg.get('EXTRA_VIDS', ''))
                    if scan_android_usb(extra_vids=extra,
                                        console_only=bool(self.cfg.get('CONSOLE_PORT_ONLY', 1))):
                        self.log('ride-out reconnect attempt %d' % len(self.ride_tries))
                        self.core.request_start()
                if now - self.last_usb_poll >= 0.5:
                    self.last_usb_poll = now
                    extra = P.parse_extra_vids(self.cfg.get('EXTRA_VIDS', ''))
                    devs = scan_android_usb(extra_vids=extra,
                                            console_only=bool(self.cfg.get('CONSOLE_PORT_ONLY', 1)))
                    if self.core.tick(bool(devs), now) == 'start':
                        self._start_session()

        self._stop_session('closing')
        if self.share_link is not None:
            self.share_link.close()
        self.hud.close()
        if self.touch_sock is not None:
            self.touch_sock.close()
        try:
            if os.path.exists(PID_FILE):
                os.unlink(PID_FILE)
        except OSError:
            pass
        self.emit('bye')
        return 0


def main(argv):
    if len(argv) < 5:
        sys.stderr.write('usage: aa_engine.py <app-dir> <data-dir> <wid> <w> <h>\n')
        return 2
    app_dir, data_dir, wid, w, h = argv[0], argv[1], int(argv[2]), int(argv[3]), int(argv[4])
    eng = Engine(app_dir, data_dir, wid, w, h)
    return eng.run()


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
