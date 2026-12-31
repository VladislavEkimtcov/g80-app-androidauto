# -*- coding: utf-8 -*-
"""Android Auto's side of sharing the car's sound and wheel buttons with the Apps launcher (1.11+/1.13+).

Mirrors g80-app-carplay/cp_share.py cleanly over /tmp/g80aa_audio.sock.
"""
import os
import select
import socket
import sys
import threading
import time

_HERE = os.path.dirname(os.path.abspath(__file__))
for _p in (os.path.join(_HERE, 'lib'), _HERE):
    if _p not in sys.path:
        sys.path.insert(0, _p)
import aa_clock  # noqa: E402,F401

SOCK = '/tmp/g80aa_audio.sock'
KIND = {'say': 'speech', 'mix': 'talk'}


class Share(object):
    MUSIC_S = 5.5
    VOICE_S = 2.5
    DONE_S = 1.0

    def __init__(self, send, by=None, log=None, clock=time.time):
        self.send_out = send
        self.by = by or (lambda: 'driver')
        self.log = log or (lambda s: None)
        self.clock = clock
        self.lock = threading.RLock()
        self.let_go = lambda why: False
        self.press = lambda name, down: None
        self.on_key = lambda msg: None
        self.music = None
        self.music_at = 0.0
        self.music_cb = None
        self.voice = None
        self.voice_cb = None
        self.own = True
        self.lanes = {'say': [None, 0.0], 'mix': [None, 0.0]}

    def _send(self, line):
        ok = self.send_out('audio ' + line)
        if ok:
            self.log('share: > %s' % line)
        return ok

    def want_music(self, cb):
        self.lock.acquire()
        try:
            self.music_cb = cb
            if self.music == 'yes':
                cb(True)
                return
            if self.music is None:
                self.music, self.music_at = 'asked', self.clock()
                if not self._send('want music %s' % self.by()):
                    self.music = 'yes'
                    cb(True)
        finally:
            self.lock.release()

    def done_music(self, why='end'):
        self.lock.acquire()
        try:
            if self.music is not None:
                self.music = None
                self._send('done music %s' % why)
        finally:
            self.lock.release()

    def want_voice(self, lane, cb):
        self.lock.acquire()
        try:
            self.voice_cb = cb
            st = self.lanes.get(lane)
            if st is None:
                cb(True, True)
                return
            if self.voice == KIND[lane]:
                st[0] = 'open'
                cb(True, self.own)
                return
            if st[0] != 'asked':
                st[0], st[1] = 'asked', self.clock()
                if not self._send('want %s' % KIND[lane]):
                    st[0] = 'open'
                    cb(True, True)
        finally:
            self.lock.release()

    def done_voice(self, lane, why='end'):
        self.lock.acquire()
        try:
            st = self.lanes.get(lane)
            if st is None:
                return
            st[0] = None
            if all([v[0] is None for v in self.lanes.values()]) and self.voice is not None:
                self.voice = None
                self._send('done voice %s' % why)
        finally:
            self.lock.release()

    def from_launcher(self, line):
        p = line.split()
        if not p:
            return
        if p[0] == 'keys':
            self.on_key(' '.join(p[1:]))
            return
        if p[0] != 'audio' or len(p) < 2:
            return
        self.log('share: < %s' % ' '.join(p[1:]))
        cmd = p[1]
        if cmd == 'key' and len(p) >= 4:
            self.press(p[2], p[3] == '1')
            return
        cb_music = None
        cb_voice = None
        self.lock.acquire()
        try:
            if cmd == 'yes' and len(p) >= 3 and p[2] == 'music':
                self.music = 'yes'
                cb_music = self.music_cb
            elif cmd == 'no' and len(p) >= 3 and p[2] == 'music':
                self.music = None
                if self.music_cb is not None:
                    self.music_cb(False)
            elif cmd == 'stop' and len(p) >= 3 and p[2] == 'music':
                self.music = None
                self.let_go('stop')
                self._send('done music end')
            elif cmd == 'hold':
                self.let_go('hold')
                self._send('held')
            elif cmd == 'go':
                if self.music == 'yes' and self.music_cb is not None:
                    cb_music = self.music_cb
            elif cmd == 'yes' and len(p) >= 3 and p[2] in ('speech', 'talk'):
                self.voice = p[2]
                self.own = (len(p) < 4 or p[3] == 'own')
                for k, v in self.lanes.items():
                    if KIND[k] == p[2] and v[0] == 'asked':
                        v[0] = 'open'
                        cb_voice = (self.voice_cb, True, self.own)
            elif cmd == 'no' and len(p) >= 3 and p[2] in ('speech', 'talk'):
                for k, v in self.lanes.items():
                    if KIND[k] == p[2] and v[0] == 'asked':
                        v[0] = None
                        cb_voice = (self.voice_cb, False, False)
        finally:
            self.lock.release()
        if cb_music is not None:
            cb_music(True)
        if cb_voice is not None and cb_voice[0] is not None:
            cb_voice[0](cb_voice[1], cb_voice[2])

    def tick(self):
        now = self.clock()
        self.lock.acquire()
        try:
            if self.music == 'asked' and now - self.music_at >= self.MUSIC_S:
                self.music = 'yes'
                cb = self.music_cb
            else:
                cb = None
            vcb = None
            for k, v in self.lanes.items():
                if v[0] == 'asked' and now - v[1] >= self.VOICE_S:
                    v[0] = 'open'
                    vcb = self.voice_cb
        finally:
            self.lock.release()
        if cb is not None:
            cb(True)
        if vcb is not None:
            vcb(True, True)


class Link(threading.Thread):
    """Connects aa_engine.py (root) to aa_service.py (meego) over /tmp/g80aa_audio.sock."""

    def __init__(self, on_line, log=None, path=None):
        threading.Thread.__init__(self)
        self.daemon = True
        self.on_line = on_line
        self.log = log or (lambda s: None)
        self.path = path or os.environ.get('AA_AUDIO_SOCK') or SOCK
        self.sock = None
        self.lock = threading.Lock()
        self.stop_flag = False
        self.last_beat = 0.0

    def send(self, line):
        self.lock.acquire()
        try:
            if self.sock is None:
                return False
            self.sock.sendall((line + '\n').encode('ascii'))
            return True
        except Exception:
            self._close_locked()
            return False
        finally:
            self.lock.release()

    def _close_locked(self):
        if self.sock is not None:
            try:
                self.sock.close()
            except Exception:
                pass
            self.sock = None

    def close(self):
        self.stop_flag = True
        self.lock.acquire()
        try:
            self._close_locked()
        finally:
            self.lock.release()

    def run(self):
        buf = b''
        while not self.stop_flag:
            if self.sock is None:
                try:
                    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                    s.settimeout(2.0)
                    s.connect(self.path)
                    s.setblocking(0)
                    self.lock.acquire()
                    self.sock = s
                    self.lock.release()
                    self.last_beat = time.time()
                    buf = b''
                except Exception:
                    time.sleep(1.0)
                    continue
            now = time.time()
            if now - self.last_beat >= 2.0:
                self.last_beat = now
                self.send('beat')
            try:
                r, _, _ = select.select([self.sock], [], [], 0.2)
            except Exception:
                self.lock.acquire()
                self._close_locked()
                self.lock.release()
                continue
            if self.sock in r:
                try:
                    d = self.sock.recv(4096)
                except Exception:
                    d = b''
                if not d:
                    self.lock.acquire()
                    self._close_locked()
                    self.lock.release()
                    continue
                buf += d
                while b'\n' in buf:
                    ln, buf = buf.split(b'\n', 1)
                    try:
                        self.on_line(ln.decode('utf-8', 'replace').strip())
                    except Exception:
                        pass
