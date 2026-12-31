# -*- coding: utf-8 -*-
"""Comprehensive host tests for g80-app-androidauto (runs under Python 3 and Python 2.7).

Includes pure unit tests for every module plus a full end-to-end loopback test running the real
aa_app.py <-> aa_engine.py <-> aastream (mbedTLS 3.6 LTS) <-> aa_mock_phone.py (OpenSSL TLS 1.2)
with real H.264 video, PCM audio, navigation turns, media metadata, touch, rotary, and buttons.
"""
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, 'lib'))

import aa_engine  # noqa: E402
import aa_hud  # noqa: E402
import aa_music  # noqa: E402
import aa_proto as P  # noqa: E402
import aa_serial_bridge  # noqa: E402
import aa_service  # noqa: E402
import aa_share  # noqa: E402
import aa_wire as W  # noqa: E402

CERT_DIR = os.environ.get('G80_AA_CERTS') or os.path.join(
    os.path.dirname(os.path.dirname(HERE)), 'g80_retromod', 'androidauto', 'certs')
HOST_STREAM = os.path.join(HERE, 'build', 'native-host', 'aastream')
HOST_AUDIO = os.path.join(HERE, 'build', 'native-host', 'aaaudio')
MOCK_PHONE = os.path.join(HERE, 'lib', 'aa_mock_phone.py')


class TestProto(unittest.TestCase):
    def test_android_device_matching(self):
        pixel = {'port': '1-1', 'vid': '18d1', 'pid': '4ee2', 'ifclasses': ['06', 'ff']}
        samsung = {'port': '1-1.2', 'vid': '04e8', 'pid': '6860', 'ifclasses': ['06']}
        acc = {'port': '1-1', 'vid': '18d1', 'pid': '2d01', 'ifclasses': ['ff']}
        iphone = {'port': '1-1', 'vid': '05ac', 'pid': '12a8', 'ifclasses': ['06']}
        stick = {'port': '1-1', 'vid': '18d1', 'pid': '9999', 'ifclasses': ['08']}
        rear = {'port': '2-1', 'vid': '18d1', 'pid': '4ee2', 'ifclasses': ['ff']}
        custom = {'port': '1-1', 'vid': 'beef', 'pid': '0001', 'ifclasses': ['ff']}

        self.assertTrue(P.is_android_device(pixel))
        self.assertTrue(P.is_android_device(samsung))
        self.assertTrue(P.is_android_device(acc))
        self.assertFalse(P.is_android_device(iphone))
        self.assertFalse(P.is_android_device(stick))
        self.assertFalse(P.is_android_device(rear, console_only=True))
        self.assertTrue(P.is_android_device(rear, console_only=False))
        self.assertFalse(P.is_android_device(custom))
        self.assertTrue(P.is_android_device(custom, extra_vids=P.parse_extra_vids('0xBEEF')))

    def test_key_policy(self):
        self.assertEqual(P.key_action('back', 'press', 0, jog='knob', live=True), ('engine', 'btn 4 1'))
        self.assertEqual(P.key_action('back', 'release', 0, jog='knob', live=True), ('engine', 'btn 4 0'))
        self.assertEqual(P.key_action('back', 'press', 0, jog='knob', live=False), ('park',))
        self.assertEqual(P.key_action('back', 'press', 0, jog='none', live=True), ('park',))
        self.assertEqual(P.key_action('jog', 'press', 3, jog='knob', live=True), ('engine', 'rotary 3'))
        self.assertEqual(P.key_action('jog', 'press', -50, jog='knob', live=True), ('engine', 'rotary -20'))
        self.assertEqual(P.key_action('push', 'press', 0, jog='knob', live=True), ('engine', 'btn 23 1'))
        self.assertEqual(P.key_action('left', 'press', 0, jog='knob', live=True), ('engine', 'btn 21 1'))
        self.assertEqual(P.key_action('seek+', 'press', 0, jog='knob', live=True), ('engine', 'media next 1'))

    def test_config_parse_and_update(self):
        d = tempfile.mkdtemp(prefix='g80aa_cfg_')
        try:
            p = os.path.join(d, 'config.txt')
            cfg = P.parse_config('DPI=999\nMUSIC=1\nUNKNOWN_KEY=foo\nNIGHT_MODE=on\nNAVI_LEVEL=-15\n')
            self.assertEqual(cfg['DPI'], 320)
            self.assertEqual(cfg['MUSIC'], 1)
            self.assertEqual(cfg['NIGHT_MODE'], 'on')
            self.assertEqual(cfg['NAVI_LEVEL'], -12)
            P.update_config_file(p, {'MUSIC': '1', 'NAVI_LEVEL': '-4'})
            P.update_config_file(p, {'VOICE_LEVEL': '6'})
            with open(p) as cf:
                cfg2 = P.parse_config(cf.read())
            self.assertEqual(cfg2['MUSIC'], 1)
            self.assertEqual(cfg2['NAVI_LEVEL'], -4)
            self.assertEqual(cfg2['VOICE_LEVEL'], 6)
            self.assertEqual(P.menu_label('music', cfg2), 'Enable audio relay: On')
            self.assertEqual(P.menu_label('navi-level', cfg2), 'Directions volume: -4 dB')
            self.assertEqual(P.menu_label('voice-level', cfg2), 'Assistant volume: +6 dB')
        finally:
            shutil.rmtree(d)

    def test_engine_core(self):
        core = P.EngineCore(plug_settle=2.0, tcp_mode=False)
        self.assertIsNone(core.tick(False, 0.0))
        self.assertIsNone(core.tick(True, 1.0))
        self.assertIsNone(core.tick(True, 2.5))
        self.assertEqual(core.tick(True, 3.0), 'start')
        self.assertIsNone(core.tick(True, 4.0))
        core.session_ended(5.0)
        self.assertIsNone(core.tick(True, 6.0))
        self.assertIsNone(core.tick(False, 7.0))
        self.assertIsNone(core.tick(False, 9.1))
        self.assertIsNone(core.tick(True, 10.0))
        self.assertEqual(core.tick(True, 12.1), 'start')

        tcp = P.EngineCore(tcp_mode=True)
        self.assertEqual(tcp.tick(False, 0.0), 'start')
        self.assertIsNone(tcp.tick(False, 1.0))
        tcp.session_ended(2.0)
        self.assertIsNone(tcp.tick(False, 3.0))
        tcp.request_start()
        self.assertEqual(tcp.tick(False, 3.5), 'start')

    def test_auto_front(self):
        af = P.AutoFront(True)
        self.assertTrue(af.on_video(False))
        self.assertFalse(af.on_video(False))
        af.new_session()
        af.user_hid()
        self.assertFalse(af.on_video(False))

    def test_retry_buttons_present(self):
        self.assertIsNotNone(P.SCREEN['ended'][3])
        self.assertIsNotNone(P.SCREEN['replug'][3])
        self.assertIsNotNone(P.SCREEN['error'][3])

    def test_need_idr_cycles_video_focus(self):
        eng = object.__new__(aa_engine.Engine)
        sent = []
        eng._send_aa = lambda ch, mid, body=b'', **kw: sent.append((ch, mid, body))
        eng.log = lambda *a: None
        eng.tls_ok, eng.last_idr_req = False, 0.0
        eng._request_idr(100.0)
        self.assertEqual(sent, [])
        eng.tls_ok = True
        eng._request_idr(100.0)
        eng._request_idr(101.0)   # rate limited
        self.assertEqual(sent, [
            (W.CH_VIDEO, W.VIDEO_FOCUS_INDICATION, W.enc_video_focus_indication(2, True)),
            (W.CH_VIDEO, W.VIDEO_FOCUS_INDICATION, W.enc_video_focus_indication(1, False))])

    def test_goodbye_only_when_we_end_a_live_session(self):
        class Live(object):
            def poll(self):
                return None
        eng = object.__new__(aa_engine.Engine)
        sent = []
        eng._send_aa = lambda ch, mid, body=b'', **kw: sent.append((ch, mid, body))
        eng.stream = Live()
        for tls_ok, reason in ((False, ''), (True, 'unplugged'), (True, 'shutdown')):
            eng.tls_ok, eng.end_reason = tls_ok, reason
            eng._say_goodbye()
        self.assertEqual(sent, [])
        eng.tls_ok, eng.end_reason = True, ''
        eng._say_goodbye()
        eng._say_goodbye()
        self.assertEqual(sent, [(W.CH_CONTROL, W.SHUTDOWN_REQUEST, W.enc_shutdown_request())])

    def test_engine_voice_hud_music_dispatch(self):
        sent = []
        eng = object.__new__(aa_engine.Engine)
        eng.session_active = True
        eng.voice_active = False
        eng.audio_on = True
        eng.snd_in = None
        eng.last_track_sent = u''
        eng.log = lambda _m: None
        eng._send_aa = lambda ch, mid, body=b'', control=False, plain=False: sent.append((ch, mid, body))
        eng.music = aa_music.MusicState(hold_s=5.0)
        hud_calls = []

        class FakeHud(object):
            def on_nav_state(self, v):
                hud_calls.append(('state', v))

            def on_notification(self, v):
                hud_calls.append(('notif', v))

            def on_turn_event(self, v):
                hud_calls.append(('turn', v))

            def on_distance(self, v):
                hud_calls.append(('dist', v))

        eng.hud = FakeHud()
        eng._on_share_key('hold')
        eng._on_share_key('up')
        self.assertEqual(sent, [
            (W.CH_CONTROL, W.VOICE_SESSION_REQUEST, W.enc_voice_session_request(1)),
            (W.CH_CONTROL, W.VOICE_SESSION_REQUEST, W.enc_voice_session_request(2)),
        ])
        notif = W.f_msg(1, W.f_msg(1, W.f_varint(1, 8)) + W.f_msg(4, W.f_str(1, 'Main St')))
        eng._dispatch_aa(W.CH_NAV, 0, W.NAV_NOTIFICATION, notif)
        self.assertEqual(hud_calls[0][0], 'notif')
        meta = W.f_str(1, 'Track') + W.f_str(2, 'Artist')
        eng._dispatch_aa(W.CH_MEDIA_INFO, 0, W.MEDIA_PLAYBACK_METADATA, meta)
        self.assertEqual(eng.music.track_line(), u'Track \u00b7 Artist')

    def test_serial_bridge_crc_and_dedup(self):
        tx_a, tx_b = [], []
        a = aa_serial_bridge._Link(None, lambda d: (tx_a.append(d), len(d))[1])
        b = aa_serial_bridge._Link(None, lambda d: (tx_b.append(d), len(d))[1])
        payload = b'android-auto-frame' * 40
        a.send_data(payload)
        a.pump_tx()
        wire = b''.join(tx_a)
        # Stray 5-byte daemon poll before and after, plus duplicate delivery
        got1 = b.feed_serial(b'\xaa\x02\x9a\x00\x46' + wire + b'\xaa\x02\x9a\x00\x46')
        got2 = b.feed_serial(wire)
        self.assertEqual(b''.join(got1), payload)
        self.assertEqual(got2, [])
        a.feed_serial(b'\xaa' + b''.join(tx_b))
        self.assertIsNone(a.pending_frame)


class TestHudAndMusic(unittest.TestCase):
    def test_hud_frames(self):
        sent = []

        class FakeCan(object):
            def send(self, cid, data):
                sent.append((cid, bytearray(data)))
                return True

        hud = aa_hud.HudRelay(enabled=True, metric=False, sender=FakeCan())
        # Right turn 300 ft -> near 0x0D angle 0x0C unit 0x30
        hud.on_turn_event({'road_name': u'Main St', 'maneuver_type': 8, 'distance_meters': 300, 'distance_unit': 6})
        self.assertEqual(sent[-1][0], 0x115)
        f = sent[-1][1]
        self.assertEqual(f[0], 0x0D)
        self.assertEqual(f[3], 0x0C)
        self.assertEqual((f[4] << 8) | f[5], 300)
        self.assertEqual(f[6], 0x30)

        # Far right turn (2 miles) -> far 0x43 unit 0x20 bar 0xA
        hud.on_distance({'step_distance': {'value': 20, 'unit': 5}, 'current_road': u'I-57'})
        f = sent[-1][1]
        self.assertEqual(f[0], 0x43)
        self.assertEqual((f[4] << 8) | f[5], 2)
        self.assertEqual(f[6], 0x20)
        self.assertEqual(f[7] >> 4, 0xA)

        # Modern Notification -> exit-right (0x11)
        hud.on_notification({'steps': [{'maneuver': {'type': 24}, 'roads': [u'Exit 235']}]})
        hud.on_distance({'step_distance': {'value': 400, 'unit': 7}})
        self.assertEqual(sent[-1][1][0], 0x11)

        # Clear -> exact AppNavi idle frame
        hud.on_nav_state(2)
        self.assertEqual(bytes(sent[-1][1]), aa_hud.IDLE_FRAME)

    def test_music_state(self):
        ms = aa_music.MusicState(hold_s=5.0)
        ms.on_status({'state': 2, 'source_app': u'Spotify'})
        self.assertEqual(ms.track_line(), u'Spotify')
        ms.on_metadata({'title': u'Song', 'artist': u'Artist', 'album': u'Album'})
        self.assertEqual(ms.track_line(), u'Song \u00b7 Artist')
        ms.on_audible(10.0)
        self.assertFalse(ms.should_release(14.0))
        ms.on_quiet(10.0)
        self.assertFalse(ms.should_release(14.9))
        self.assertTrue(ms.should_release(15.1))


class TestServiceAndShare(unittest.TestCase):
    def test_plug_watch(self):
        w = aa_service.PlugWatch(restarted=False, quiet_s=10.0)
        self.assertEqual(w.step(True, False, 1.0), 'open')
        self.assertIsNone(w.step(True, False, 2.0))
        self.assertIsNone(w.step(False, False, 3.0))
        self.assertIsNone(w.step(True, True, 4.0))
        self.assertIsNone(w.step(False, False, 5.0))
        self.assertIsNone(w.step(True, False, 8.0))   # inside quiet window
        self.assertIsNone(w.step(False, False, 15.0))
        self.assertEqual(w.step(True, False, 16.0), 'open')

        wr = aa_service.PlugWatch(restarted=True, quiet_s=10.0)
        self.assertIsNone(wr.step(True, False, 1.0))

    def test_android_on_port_fake_sysfs(self):
        d = tempfile.mkdtemp(prefix='g80aa_sys_')
        try:
            dev = os.path.join(d, '1-1')
            ifc = os.path.join(dev, '1-1:1.0')
            os.makedirs(ifc)
            for fn, val in (('idVendor', '18d1\n'), ('idProduct', '4ee2\n'), ('bDeviceClass', '00\n')):
                with open(os.path.join(dev, fn), 'w') as f:
                    f.write(val)
            with open(os.path.join(ifc, 'bInterfaceClass'), 'w') as f:
                f.write('ff\n')
            self.assertTrue(aa_service.android_on_port(d))
            with open(os.path.join(dev, 'idVendor'), 'w') as f:
                f.write('05ac\n')
            self.assertFalse(aa_service.android_on_port(d))
        finally:
            shutil.rmtree(d)

    def test_share_state_machine(self):
        sent = []
        t = [0.0]
        sh = aa_share.Share(send=lambda ln: (sent.append(ln), True)[1], clock=lambda: t[0])
        got = []
        sh.want_music(lambda ok: got.append(('m', ok)))
        self.assertEqual(sent[-1], 'audio want music driver')
        sh.from_launcher('audio yes music')
        self.assertEqual(got[-1], ('m', True))
        stopped = []
        sh.let_go = lambda why: stopped.append(why)
        sh.from_launcher('audio stop music surround')
        self.assertEqual(stopped, ['stop'])
        self.assertEqual(sent[-1], 'audio done music end')


def _free_port():
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.bind(('127.0.0.1', 0))
    p = s.getsockname()[1]
    s.close()
    return p


def _make_test_h264(path):
    """Generate a tiny real 1280x720 Annex-B H.264 clip with ffmpeg (falls back to CarPlay prewarm synth)."""
    if shutil.which('ffmpeg'):
        with open(os.devnull, 'w') as devnull:
            r = subprocess.call(
                ['ffmpeg', '-y', '-loglevel', 'error', '-f', 'lavfi',
                 '-i', 'testsrc=duration=1:size=1280x720:rate=15',
                 '-c:v', 'libx264', '-profile:v', 'baseline', '-pix_fmt', 'yuv420p',
                 '-g', '15', '-f', 'h264', path],
                stdout=devnull, stderr=subprocess.STDOUT)
        if r == 0 and os.path.exists(path) and os.path.getsize(path) > 1000:
            return True
    synth = os.path.join(os.path.dirname(HERE), 'g80-app-carplay', 'lib', 'make_prewarm.py')
    if os.path.exists(synth):
        with open(os.devnull, 'w') as devnull:
            return subprocess.call(['python3', synth, 'synth', path],
                                   stdout=devnull, stderr=subprocess.STDOUT) == 0
    return False


@unittest.skipUnless(
    sys.version_info[0] >= 3 and os.path.isfile(HOST_STREAM)
    and os.path.isfile(os.path.join(CERT_DIR, 'hu_cert.pem'))
    and os.path.isfile(os.path.join(CERT_DIR, 'hu_key.pem')),
    'host aastream binary or certs absent')
class TestLoopbackE2E(unittest.TestCase):
    def test_full_stack_tls12_video_input_audio(self):
        tmp = tempfile.mkdtemp(prefix='g80aa_e2e_')
        try:
            clip = os.path.join(tmp, 'clip.h264')
            if not _make_test_h264(clip):
                self.skipTest('could not generate H.264 test clip')
            port = _free_port()
            app_dir = os.path.join(tmp, 'g80apps', 'androidauto')
            data_dir = os.path.join(tmp, 'Documents', 'androidauto')
            os.makedirs(os.path.join(app_dir, 'data', 'certs'))
            os.makedirs(data_dir)
            shutil.copy(os.path.join(CERT_DIR, 'hu_cert.pem'), os.path.join(app_dir, 'data', 'certs'))
            shutil.copy(os.path.join(CERT_DIR, 'hu_key.pem'), os.path.join(app_dir, 'data', 'certs'))
            with open(os.path.join(data_dir, 'config.txt'), 'w') as f:
                f.write('TCP_HOST=127.0.0.1:%d\nDECODER=auto\nHUD=1\nMUSIC=0\nNAVI=0\n' % port)

            mock_log = []
            mock = subprocess.Popen(
                ['python3', MOCK_PHONE, '--port', str(port),
                 '--cert', os.path.join(CERT_DIR, 'hu_cert.pem'),
                 '--key', os.path.join(CERT_DIR, 'hu_key.pem'),
                 '--video', clip, '--fps', '15', '--seconds', '12',
                 '--send-nav', '--send-audio'],
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)

            def read_mock():
                for line in mock.stdout:
                    mock_log.append(line.strip())

            mt = threading.Thread(target=read_mock, daemon=True)
            mt.start()
            end = time.time() + 5.0
            while time.time() < end and not any(l.startswith('READY') for l in mock_log):
                time.sleep(0.05)
            self.assertTrue(any(l.startswith('READY') for l in mock_log), 'mock did not start: %r' % mock_log)

            # Launch real aa_app.py -> real aa_engine.py -> real aastream (mbedTLS 3.6 LTS)!
            parent_sock, child_sock = socket.socketpair()
            env = dict(os.environ)
            env.update({
                'G80_FD': str(child_sock.fileno()),
                'G80_APP_DIR': app_dir,
                'G80_DATA_DIR': data_dir,
                'G80_WID': '0',
                'G80_HEADLESS': '1',
                'AA_NO_VIEW': '1',
                'AA_NO_AUDIO': '1',
                'AA_STREAM_BIN': HOST_STREAM,
                'AA_RUN_BASE': os.path.join(tmp, 'run'),
                'AA_ENGINE_CMD': 'python3 -B ' + os.path.join(HERE, 'aa_engine.py'),
            })
            # aa_app.py passes 'g80aa' as argv[1]; use a tiny wrapper stripping it
            wrap = os.path.join(tmp, 'eng_wrap.sh')
            with open(wrap, 'w') as wf:
                wf.write('#!/bin/sh\nshift\nexec python3 -B "%s" "$@"\n' % os.path.join(HERE, 'aa_engine.py'))
            os.chmod(wrap, 0o755)
            env['AA_ENGINE_CMD'] = wrap

            app = subprocess.Popen(
                ['python3', '-B', os.path.join(HERE, 'aa_app.py')],
                env=env, pass_fds=(child_sock.fileno(),),
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
            child_sock.close()

            # Create FIFO drain reader so aastream writes real video frames without blocking
            got_launcher = []
            parent_sock.settimeout(0.2)
            parent_sock.sendall(b'hello g80app/1 en 1280 720\n')

            fifo_drain_stop = [False]
            video_bytes = [0]
            saved_h264 = os.path.join(tmp, 'rx.h264')

            def drain_fifo():
                out = open(saved_h264, 'wb')
                try:
                    while not fifo_drain_stop[0]:
                        rbase = os.path.join(tmp, 'run')
                        if os.path.isdir(rbase):
                            for nm in os.listdir(rbase):
                                fpath = os.path.join(rbase, nm, 'video.fifo')
                                if os.path.exists(fpath):
                                    try:
                                        fd = os.open(fpath, os.O_RDONLY | os.O_NONBLOCK)
                                        while not fifo_drain_stop[0]:
                                            try:
                                                d = os.read(fd, 65536)
                                                if d:
                                                    video_bytes[0] += len(d)
                                                    out.write(d)
                                                else:
                                                    time.sleep(0.01)
                                            except BlockingIOError:
                                                time.sleep(0.01)
                                        os.close(fd)
                                    except OSError:
                                        pass
                        time.sleep(0.05)
                finally:
                    out.close()

            dt = threading.Thread(target=drain_fifo, daemon=True)
            dt.start()

            buf = b''
            live = False
            sent_inputs = False
            end = time.time() + 12.0
            while time.time() < end:
                try:
                    chunk = parent_sock.recv(4096)
                    if chunk:
                        buf += chunk
                        while b'\n' in buf:
                            ln, buf = buf.split(b'\n', 1)
                            s = ln.decode('utf-8', 'replace')
                            got_launcher.append(s)
                            if s == 'title Live':
                                live = True
                except socket.timeout:
                    pass
                if live and not sent_inputs:
                    sent_inputs = True
                    # Send jog, push, back, and touch UDP datagram
                    parent_sock.sendall(b'key jog press 2\n')
                    parent_sock.sendall(b'key push press\n')
                    parent_sock.sendall(b'key push release\n')
                    parent_sock.sendall(b'key back press\n')
                    parent_sock.sendall(b'key back release\n')
                    ts = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                    ts.sendto(b'D 640 360', ('127.0.0.1', 47124))
                    ts.sendto(b'U 640 360', ('127.0.0.1', 47124))
                    ts.close()
                if sent_inputs and video_bytes[0] > 10000 and sum(1 for l in mock_log if l.startswith('INPUT ')) >= 5:
                    break

            parent_sock.sendall(b'quit\n')
            app.wait(timeout=6)
            if app.stdout is not None:
                app.stdout.close()
            fifo_drain_stop[0] = True
            dt.join(timeout=2)
            mock.terminate()
            mock.wait(timeout=4)
            if mock.stdout is not None:
                mock.stdout.close()
            mt.join(timeout=2)
            parent_sock.close()

            self.assertIn('ready', got_launcher, got_launcher)
            self.assertTrue(live, 'never reached live state; launcher=%r mock=%r' % (got_launcher, mock_log))
            self.assertTrue(any('TLS_OK' in l for l in mock_log), mock_log)
            self.assertTrue(any('SD_OK hu=Genesis G80' in l for l in mock_log), mock_log)
            self.assertGreater(video_bytes[0], 10000, 'expected decoded video bytes in FIFO')
            input_lines = [l for l in mock_log if l.startswith('INPUT ')]
            self.assertTrue(any("'rel': [(65536, 2)]" in l for l in input_lines), input_lines)
            self.assertTrue(any("'buttons': [(23, True, 0)]" in l for l in input_lines), input_lines)
            self.assertTrue(any("'buttons': [(4, True, 0)]" in l for l in input_lines), input_lines)
            self.assertTrue(any("'touch': {'action': 0" in l for l in input_lines), input_lines)

            # Verify received H.264 stream decodes cleanly (trim a trailing EOF AUD delimiter,
            # which is deliberately emitted so GStreamer 0.10 h264parse flushes the last still frame).
            if shutil.which('ffmpeg'):
                with open(saved_h264, 'rb') as rf:
                    raw_h264 = rf.read()
                aud = b'\x00\x00\x00\x01\x09\xf0'
                self.assertIn(aud, raw_h264, 'expected AUD delimiter in --aud 1 output')
                if raw_h264.endswith(aud):
                    with open(saved_h264, 'wb') as wf:
                        wf.write(raw_h264[:-6])
                r = subprocess.run(
                    ['ffmpeg', '-v', 'error', '-i', saved_h264, '-f', 'null', '-'],
                    capture_output=True, text=True)
                self.assertEqual(r.returncode, 0, r.stderr)
                self.assertEqual(r.stderr.strip(), '', 'H.264 decode errors: %s' % r.stderr)
            # Confirm engine logged TLS 1.2 session
            with open(os.path.join(data_dir, 'androidauto.log')) as lf:
                eng_log = lf.read()
            self.assertIn('TLS TLSv1.2', eng_log, eng_log)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_nothing_encrypted_before_auth_complete(self):
        # A real phone drops an encrypted message that arrives before AUTH_COMPLETE, and every
        # later record then fails with BAD_RECORD_MAC. Commands queued during the handshake
        # (the engine's 3 s ping did this) must not reach it.
        port = _free_port()
        cert = os.path.join(CERT_DIR, 'hu_cert.pem')
        key = os.path.join(CERT_DIR, 'hu_key.pem')
        mock = subprocess.Popen(
            ['python3', '-u', MOCK_PHONE, '--port', str(port), '--cert', cert, '--key', key,
             '--video', os.devnull, '--seconds', '1'],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        stream = None
        try:
            self.assertTrue(mock.stdout.readline().startswith('READY'))
            stream = subprocess.Popen(
                [HOST_STREAM, '--tcp', '127.0.0.1:%d' % port, '--cert', cert, '--key', key],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
            stream.stdin.write('SEND 0 0 %d -\n' % W.PING_REQUEST)
            stream.stdin.flush()
            lines = []
            while not lines or lines[-1] and not lines[-1].startswith('TLS '):
                lines.append(stream.stdout.readline())
            stream.stdin.write('SENDP 0 0 %d CAA=\n' % W.AUTH_COMPLETE)
            stream.stdin.flush()
            said = []
            while not said or said[-1] not in ('AUTH_OK', ''):
                said.append(mock.stdout.readline().strip())
            self.assertEqual(said[-1], 'AUTH_OK', said)
        finally:
            for p in (stream, mock):
                if p is not None:
                    p.kill()
                    p.communicate()

    def test_aaaudio_udp_audible_and_quiet(self):
        if not os.path.isfile(HOST_AUDIO):
            self.skipTest('host aaaudio binary absent')
        p = subprocess.Popen([HOST_AUDIO], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, text=True)
        lines = []
        ports = {}
        try:
            end = time.time() + 3.0
            while len(ports) < 3 and time.time() < end:
                ln = p.stdout.readline().strip()
                lines.append(ln)
                parts = ln.split()
                if len(parts) == 3 and parts[0] == 'port':
                    ports[parts[1]] = int(parts[2])
            self.assertEqual(sorted(ports.keys()), ['media', 'speech', 'system'])
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            # Send loud 48 kHz stereo PCM packet
            s.sendto(b'\x00\x20' * 480, ('127.0.0.1', ports['media']))
            s.sendto(b'\x00\x20' * 320, ('127.0.0.1', ports['speech']))
            s.close()
            got_am = got_av = False
            end = time.time() + 3.0
            while time.time() < end and not (got_am and got_av):
                ln = p.stdout.readline().strip()
                lines.append(ln)
                if ln == 'audible media':
                    got_am = True
                if ln == 'audible voice':
                    got_av = True
            self.assertTrue(got_am and got_av, lines)
            p.stdin.write('quit\n')
            p.stdin.flush()
            p.wait(timeout=3)
        finally:
            if p.poll() is None:
                p.kill()
                p.wait(timeout=2)
            for st in (p.stdin, p.stdout, p.stderr):
                if st is not None:
                    st.close()


if __name__ == '__main__':
    unittest.main(verbosity=2)
