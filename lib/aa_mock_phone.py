#!/usr/bin/env python3
"""Standalone mock Android Auto phone over TCP with real TLS 1.2 + H.264 video + audio + nav + media.

Used by test.sh and emulator_e2e.sh to verify the full Android Auto stack (aastream mbedTLS 3.6 LTS,
per-frame TLS record decryption, multi-frame fragmentation, video FIFO decoding inside g80launcher,
touch/rotary/button input round-trip, HUD navigation relay, and media metadata) without a phone.
"""
import argparse
import os
import socket
import ssl
import struct
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import aa_wire as W  # noqa: E402


def split_access_units(data):
    starts, i = [], 0
    while True:
        i = data.find(b'\x00\x00\x01', i)
        if i < 0:
            break
        starts.append(i - 1 if i > 0 and data[i - 1] == 0 else i)
        i += 3
    units, cur, cur_cfg = [], bytearray(), None
    for n, s in enumerate(starts):
        nal = data[s:starts[n + 1] if n + 1 < len(starts) else len(data)]
        typ = nal[4 if nal[2] == 0 else 3] & 0x1f
        cfg = typ in (7, 8)
        if cur and cfg != cur_cfg:
            units.append((cur_cfg, bytes(cur)))
            cur = bytearray()
        cur += nal
        cur_cfg = cfg
        if typ in (1, 5):
            units.append((False, bytes(cur)))
            cur = bytearray()
    if cur:
        units.append((cur_cfg, bytes(cur)))
    return units


class MockMessenger:
    def __init__(self, conn):
        self.s = conn
        self.buf = bytearray()
        self.parts = {}
        self.tls = self.inb = self.outb = None

    def start_tls(self, ctx):
        self.inb, self.outb = ssl.MemoryBIO(), ssl.MemoryBIO()
        self.tls = ctx.wrap_bio(self.inb, self.outb, server_side=True)

    def _decrypt(self, payload):
        self.inb.write(payload)
        out = bytearray()
        while True:
            try:
                d = self.tls.read(65536)
            except ssl.SSLWantReadError:
                break
            if not d:
                break
            out += d
        return bytes(out)

    def send(self, ch, mid, body=b'', control=False, plain=False):
        data = struct.pack('>H', mid) + body
        chunks = [data[i:i + W.MAX_FRAME] for i in range(0, len(data), W.MAX_FRAME)]
        wire = bytearray()
        for i, chunk in enumerate(chunks):
            flags = (W.F_CONTROL if control else 0) | (W.F_FIRST if i == 0 else 0) | (
                W.F_LAST if i == len(chunks) - 1 else 0)
            if not plain:
                self.tls.write(chunk)
                chunk = self.outb.read()
                flags |= W.F_ENC
            wire += struct.pack('>BBH', ch, flags, len(chunk))
            if (flags & 3) == W.F_FIRST:
                wire += struct.pack('>I', len(data))
            wire += chunk
        self.s.sendall(bytes(wire))

    def recv(self, timeout=5.0):
        end = time.time() + timeout
        while True:
            while len(self.buf) >= 4:
                ch, flags, ln = struct.unpack('>BBH', self.buf[:4])
                hdr = 8 if (flags & 3) == W.F_FIRST else 4
                if len(self.buf) < hdr + ln:
                    break
                pay = bytes(self.buf[hdr:hdr + ln])
                del self.buf[:hdr + ln]
                if flags & W.F_ENC:
                    pay = self._decrypt(pay)
                kind = flags & 3
                if kind == (W.F_FIRST | W.F_LAST):
                    return ch, flags, pay
                if kind == W.F_FIRST:
                    self.parts[ch] = bytearray(pay)
                elif ch in self.parts:
                    self.parts[ch] += pay
                    if kind == W.F_LAST:
                        return ch, flags, bytes(self.parts.pop(ch))
            left = end - time.time()
            if left <= 0:
                return None
            self.s.settimeout(max(left, 0.01))
            try:
                d = self.s.recv(65536)
            except socket.timeout:
                return None
            if not d:
                raise EOFError('peer closed')
            self.buf += d

    def handshake(self):
        while True:
            try:
                self.tls.do_handshake()
                done = True
            except ssl.SSLWantReadError:
                done = False
            out = self.outb.read()
            if out:
                self.send(0, W.SSL_HANDSHAKE, out, plain=True)
            if done:
                return
            msg = self.recv(10.0)
            if msg is None:
                raise RuntimeError('TLS handshake timeout')
            self.inb.write(msg[2][2:])


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--bind', default='127.0.0.1')
    ap.add_argument('--port', type=int, default=5277)
    ap.add_argument('--cert', required=True)
    ap.add_argument('--key', required=True)
    ap.add_argument('--video', required=True)
    ap.add_argument('--fps', type=float, default=15.0)
    ap.add_argument('--seconds', type=float, default=0.0)
    ap.add_argument('--send-nav', action='store_true')
    ap.add_argument('--send-audio', action='store_true')
    ap.add_argument('--wait-ver', type=float, default=10.0)
    a = ap.parse_args()

    units = split_access_units(open(a.video, 'rb').read())
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind((a.bind, a.port))
    srv.listen(1)
    print('READY port=%d units=%d' % (a.port, len(units)), flush=True)
    conn, addr = srv.accept()
    print('ACCEPTED %s:%d' % addr, flush=True)
    m = MockMessenger(conn)

    acks = {'video': 0, 'audio': 0}
    inputs = []

    def handle(ch, flags, data):
        mid = struct.unpack('>H', data[:2])[0]
        body = data[2:]
        if ch == 0 and mid == W.PING_REQUEST:
            m.send(0, W.PING_RESPONSE, body)
        elif ch == W.CH_VIDEO and mid == W.AV_ACK:
            acks['video'] += 1
        elif ch in (W.CH_MEDIA, W.CH_SPEECH, W.CH_SYSTEM) and mid == W.AV_ACK:
            acks['audio'] += 1
        elif ch == W.CH_INPUT and mid == W.INPUT_EVENT:
            ev = W.dec_input_event(body)
            inputs.append(ev)
            print('INPUT %r' % (ev,), flush=True)

    def expect(ch, mid, timeout=10.0, require_plain=None):
        end = time.time() + timeout
        while time.time() < end:
            msg = m.recv(end - time.time())
            if msg is None:
                break
            got = struct.unpack('>H', msg[2][:2])[0]
            if msg[0] == ch and got == mid:
                if require_plain is True and (msg[1] & W.F_ENC):
                    raise RuntimeError('expected plain ch=%d mid=0x%04x, got encrypted' % (ch, mid))
                if require_plain is False and not (msg[1] & W.F_ENC):
                    raise RuntimeError('expected encrypted ch=%d mid=0x%04x, got plain' % (ch, mid))
                return msg[2][2:]
            handle(*msg)
        raise RuntimeError('expected ch=%d mid=0x%04x' % (ch, mid))

    expect(0, W.VERSION_REQUEST, timeout=a.wait_ver, require_plain=True)
    m.send(0, W.VERSION_RESPONSE, struct.pack('>HHH', 1, 7, 0), plain=True)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.maximum_version = ssl.TLSVersion.TLSv1_2
    try:
        ctx.set_ciphers('ALL:@SECLEVEL=0')
    except ssl.SSLError:
        pass
    ctx.load_cert_chain(a.cert, a.key)
    m.start_tls(ctx)
    m.handshake()
    print('TLS_OK', flush=True)
    # Like a real phone: AUTH_COMPLETE (plain) must be the first message after the handshake.
    msg = m.recv(10.0)
    if msg is None or msg[0] != 0 or msg[1] & W.F_ENC or msg[2] != struct.pack('>H', W.AUTH_COMPLETE) + b'\x08\x00':
        raise RuntimeError('first message after TLS must be a plain AUTH_COMPLETE, got %r' % (msg,))
    print('AUTH_OK', flush=True)

    # 20 KB fragmented SD request to exercise multi-frame TLS reassembly!
    sdreq = W.f_bytes(3, bytes(range(256)) * 80) + W.f_str(4, 'Mock Android') + W.f_str(5, 'G80Test')
    m.send(0, W.SD_REQUEST, sdreq)
    sd_raw = expect(0, W.SD_RESPONSE)
    sdf = W.parse_fields(sd_raw)
    chans = sorted([W.first_int(W.parse_fields(b), 1) for b in W.all_bytes(sdf, 1)])
    print('SD_OK hu=%s chans=%r' % (W.first_str(sdf, 2), chans), flush=True)

    for ch in chans:
        m.send(ch, W.CHANNEL_OPEN_REQUEST, W.f_varint(1, 0) + W.f_varint(2, ch), control=True)
        expect(ch, W.CHANNEL_OPEN_RESPONSE)
    for st in (W.SENSOR_DRIVING, W.SENSOR_NIGHT):
        m.send(W.CH_SENSOR, W.SENSOR_REQUEST, W.f_varint(1, st) + W.f_varint(2, 0))
        expect(W.CH_SENSOR, W.SENSOR_START_RESPONSE)
    m.send(W.CH_INPUT, W.BINDING_REQUEST, W.f_varint(1, 3) + W.f_varint(1, 4) + W.f_varint(1, 65536))
    expect(W.CH_INPUT, W.BINDING_RESPONSE)

    m.send(W.CH_VIDEO, W.AV_SETUP_REQUEST, W.f_varint(1, 3))
    expect(W.CH_VIDEO, W.AV_SETUP_RESPONSE)
    expect(W.CH_VIDEO, W.VIDEO_FOCUS_INDICATION)
    m.send(W.CH_VIDEO, W.AV_START, W.f_varint(1, 1) + W.f_varint(2, 0))

    if a.send_audio and W.CH_MEDIA in chans:
        m.send(W.CH_MEDIA, W.AV_SETUP_REQUEST, W.f_varint(1, 1))
        expect(W.CH_MEDIA, W.AV_SETUP_RESPONSE)
        m.send(W.CH_MEDIA, W.AV_START, W.f_varint(1, 2) + W.f_varint(2, 0))

    if a.send_nav and W.CH_NAV in chans:
        m.send(W.CH_NAV, W.NAV_STATE, W.f_varint(1, 1))
        m.send(W.CH_NAV, W.NAV_NOTIFICATION,
               W.f_msg(1, W.f_msg(1, W.f_varint(1, 8)) + W.f_msg(4, W.f_str(1, 'Neil St'))))

    if W.CH_MEDIA_INFO in chans:
        m.send(W.CH_MEDIA_INFO, W.MEDIA_PLAYBACK_STATUS,
               W.f_varint(1, 2) + W.f_str(2, 'YouTube Music') + W.f_varint(3, 12))
        m.send(W.CH_MEDIA_INFO, W.MEDIA_PLAYBACK_METADATA,
               W.f_str(1, 'Test Track') + W.f_str(2, 'G80 Band'))

    print('STREAMING', flush=True)
    sent = 0
    t0 = time.time()
    try:
        while not a.seconds or time.time() - t0 < a.seconds:
            for cfg, data in units:
                if cfg:
                    m.send(W.CH_VIDEO, W.AV_MEDIA, data)
                else:
                    ts = struct.pack('>Q', int(time.time() * 1e6))
                    m.send(W.CH_VIDEO, W.AV_MEDIA_TS, ts + data)
                    if a.send_audio and W.CH_MEDIA in chans:
                        # 1600 bytes of quiet stereo PCM tone marker
                        m.send(W.CH_MEDIA, W.AV_MEDIA_TS, ts + (b'\x00\x02' * 800))
                    nxt = time.time() + 1.0 / max(a.fps, 1.0)
                    while time.time() < nxt:
                        msg = m.recv(max(nxt - time.time(), 0.005))
                        if msg is not None:
                            handle(*msg)
                sent += 1
                if a.seconds and time.time() - t0 >= a.seconds:
                    break
    except (EOFError, OSError):
        pass
    print('DONE sent=%d vacks=%d aacks=%d inputs=%d' % (sent, acks['video'], acks['audio'], len(inputs)), flush=True)
    conn.close()
    srv.close()


if __name__ == '__main__':
    main()
