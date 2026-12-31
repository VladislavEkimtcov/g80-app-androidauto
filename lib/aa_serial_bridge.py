# -*- coding: utf-8 -*-
"""Framed, CRC32-verified TCP <-> serial bridge for testing aastream --tcp inside g80emu.

g80emu boots with -nic none, and guest daemons hold /dev/ttyS1..3 open (occasionally emitting
5-byte AA 02 9A 00 46 polls on /dev/ttyS3). Wrapping chunks in a small magic+seq+len+CRC32 frame
with stop-and-wait ACK/retry guarantees bit-exact tunneling across the virtual 16550A UART.

Guest mode (listens on 127.0.0.1:5277, bridges to /dev/ttyS3):
    python aa_serial_bridge.py guest /dev/ttyS3 5277

Host mode (connects to QEMU serial TCP port 5459 and host aa_mock_phone port 5277):
    python3 aa_serial_bridge.py host 127.0.0.1:5459 127.0.0.1:5277
"""
import os
import select
import socket
import struct
import sys
import termios
import time
import tty
import zlib

MAGIC = b'\x5a\xa5'
TYP_DATA = 1
TYP_ACK = 2
TYP_FIN = 3
TYP_RST = 4
HDR_FMT = '>BHHII'   # typ, seq, length, crc32, pad(0)
HDR_LEN = struct.calcsize(HDR_FMT)
MAX_CHUNK = 1024
RETRY_S = 0.25


def set_raw(fd):
    tty.setraw(fd)
    attrs = termios.tcgetattr(fd)
    attrs[0] = 0
    attrs[1] = 0
    attrs[2] = attrs[2] | termios.CLOCAL | termios.CREAD
    attrs[3] = 0
    attrs[6][termios.VMIN] = 1
    attrs[6][termios.VTIME] = 0
    termios.tcsetattr(fd, termios.TCSANOW, attrs)


def _pack_frame(typ, seq, payload=b''):
    crc = zlib.crc32(payload) & 0xffffffff
    return MAGIC + struct.pack(HDR_FMT, typ, seq & 0xffff, len(payload), crc, 0) + payload


class _Link(object):
    def __init__(self, ser_read, ser_write):
        self.ser_read = ser_read
        self.ser_write = ser_write
        self.rx_buf = bytearray()
        self.tx_seq = 1
        self.rx_expected = 1
        self.pending_frame = None
        self.pending_seq = None
        self.pending_sent = 0.0
        self.tx_queue = []
        self.peer_fin = False

    def reset(self):
        self.tx_seq = 1
        self.rx_expected = 1
        self.pending_frame = None
        self.pending_seq = None
        self.tx_queue = []
        self.peer_fin = False

    def send_data(self, data):
        for i in range(0, len(data), MAX_CHUNK):
            self.tx_queue.append((TYP_DATA, bytes(data[i:i + MAX_CHUNK])))

    def send_fin(self):
        self.tx_queue.append((TYP_FIN, b''))

    def send_rst(self):
        self._write_paced(_pack_frame(TYP_RST, 0, b''))

    def _write_paced(self, raw):
        off = 0
        while off < len(raw):
            chunk = raw[off:off + 128]
            w = self.ser_write(chunk)
            if w > 0:
                off += w
            else:
                time.sleep(0.002)

    def pump_tx(self):
        now = time.time()
        if self.pending_frame is not None:
            if now - self.pending_sent >= RETRY_S:
                self._write_paced(self.pending_frame)
                self.pending_sent = now
            return
        if self.tx_queue:
            typ, payload = self.tx_queue.pop(0)
            seq = self.tx_seq
            self.tx_seq = (self.tx_seq + 1) & 0xffff
            if self.tx_seq == 0:
                self.tx_seq = 1
            fr = _pack_frame(typ, seq, payload)
            self.pending_frame = fr
            self.pending_seq = seq
            self.pending_sent = now
            self._write_paced(fr)

    def feed_serial(self, chunk):
        out = []
        if chunk:
            self.rx_buf.extend(chunk)
        while True:
            idx = self.rx_buf.find(MAGIC)
            if idx < 0:
                if len(self.rx_buf) > 1:
                    del self.rx_buf[:-1]
                break
            if idx > 0:
                del self.rx_buf[:idx]
            if len(self.rx_buf) < 2 + HDR_LEN:
                break
            typ, seq, ln, crc, pad = struct.unpack(HDR_FMT, bytes(self.rx_buf[2:2 + HDR_LEN]))
            if pad != 0 or ln > MAX_CHUNK or typ not in (TYP_DATA, TYP_ACK, TYP_FIN, TYP_RST):
                del self.rx_buf[:2]
                continue
            total = 2 + HDR_LEN + ln
            if len(self.rx_buf) < total:
                break
            payload = bytes(self.rx_buf[2 + HDR_LEN:total])
            if (zlib.crc32(payload) & 0xffffffff) != crc:
                del self.rx_buf[:2]
                continue
            del self.rx_buf[:total]
            if typ == TYP_RST:
                self.reset()
            elif typ == TYP_ACK:
                if self.pending_seq == seq:
                    self.pending_frame = None
                    self.pending_seq = None
            elif typ == TYP_DATA:
                self._write_paced(_pack_frame(TYP_ACK, seq, b''))
                if seq == self.rx_expected:
                    self.rx_expected = (self.rx_expected + 1) & 0xffff
                    if self.rx_expected == 0:
                        self.rx_expected = 1
                    out.append(payload)
            elif typ == TYP_FIN:
                self._write_paced(_pack_frame(TYP_ACK, seq, b''))
                if seq == self.rx_expected:
                    self.peer_fin = True
        return out


def _bridge_loop(conn, sfd, send_rst_first=False, exit_on_eof=False):
    conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    conn.setblocking(0)

    def sw(data):
        try:
            return os.write(sfd, data)
        except OSError:
            return 0

    link = _Link(lambda: os.read(sfd, 4096), sw)
    if send_rst_first:
        link.send_rst()
        time.sleep(0.05)

    conn_eof = False
    try:
        while True:
            link.pump_tx()
            rfds = [sfd]
            if not conn_eof:
                rfds.append(conn.fileno())
            r, _, _ = select.select(rfds, [], [], 0.02)
            if not conn_eof and conn.fileno() in r:
                try:
                    d = conn.recv(4096)
                except OSError:
                    d = b''
                if not d:
                    conn_eof = True
                    link.send_fin()
                else:
                    link.send_data(d)
            if sfd in r:
                try:
                    d = os.read(sfd, 4096)
                except OSError:
                    d = b''
                if d:
                    for payload in link.feed_serial(d):
                        try:
                            conn.setblocking(1)
                            conn.sendall(payload)
                            conn.setblocking(0)
                        except OSError:
                            conn_eof = True
                            link.send_fin()
                            break
            if link.peer_fin:
                break
            if conn_eof and link.pending_frame is None and not link.tx_queue:
                break
    finally:
        conn.close()
    return 0 if exit_on_eof else 0


def run_guest(dev, port):
    sfd = os.open(dev, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
    set_raw(sfd)
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(('127.0.0.1', port))
    srv.listen(1)
    sys.stdout.write('GUEST_READY %s:%d\n' % (dev, port))
    sys.stdout.flush()
    while True:
        conn, _ = srv.accept()
        while True:
            try:
                old = os.read(sfd, 4096)
                if not old:
                    break
            except OSError:
                break
        _bridge_loop(conn, sfd, send_rst_first=False)


def run_host(ser_hp, mock_hp):
    sh, sp = ser_hp.rsplit(':', 1)
    mh, mp = mock_hp.rsplit(':', 1)
    ser = socket.create_connection((sh, int(sp)), timeout=5)
    mock = socket.create_connection((mh, int(mp)), timeout=5)
    ser.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    mock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    ser.setblocking(0)
    mock.setblocking(0)

    def sw(data):
        try:
            ser.setblocking(1)
            ser.sendall(data)
            ser.setblocking(0)
            return len(data)
        except OSError:
            return 0

    link = _Link(None, sw)
    link.send_rst()
    sys.stdout.write('HOST_BRIDGED %s <-> %s\n' % (ser_hp, mock_hp))
    sys.stdout.flush()
    try:
        mock_eof = False
        while True:
            link.pump_tx()
            rfds = [ser]
            if not mock_eof:
                rfds.append(mock)
            r, _, _ = select.select(rfds, [], [], 0.02)
            if not mock_eof and mock in r:
                try:
                    d = mock.recv(4096)
                except OSError:
                    d = b''
                if not d:
                    mock_eof = True
                    link.send_fin()
                else:
                    link.send_data(d)
            if ser in r:
                try:
                    d = ser.recv(4096)
                except OSError:
                    return 0
                if not d:
                    return 0
                for payload in link.feed_serial(d):
                    try:
                        mock.setblocking(1)
                        mock.sendall(payload)
                        mock.setblocking(0)
                    except OSError:
                        mock_eof = True
                        link.send_fin()
                        break
            if link.peer_fin:
                return 0
            if mock_eof and link.pending_frame is None and not link.tx_queue:
                return 0
    finally:
        ser.close()
        mock.close()


if __name__ == '__main__':
    if len(sys.argv) == 4 and sys.argv[1] == 'guest':
        sys.exit(run_guest(sys.argv[2], int(sys.argv[3])))
    if len(sys.argv) == 4 and sys.argv[1] == 'host':
        sys.exit(run_host(sys.argv[2], sys.argv[3]))
    sys.stderr.write(__doc__)
    sys.exit(2)
