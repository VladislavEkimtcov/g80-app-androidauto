# -*- coding: utf-8 -*-
"""Android Auto hosted viewer: renders H.264 video inside g80launcher's app window (AA_WID).

    aa_view.py <out-dir>

Environment:
  AA_TMP, AA_FIFO, AA_STATUS, AA_TOUCH_PORT, AA_WID, AA_W (1280), AA_H (720)
  AA_DECODER (auto|mix|vaapi|ffdec|avdec), AA_VIDEO_MAP (scale|fit)
  AA_PARK (1|0), AA_PARK_MAX (600)
  AA_STREAM_PID_FILE (<tmp>/aastream.pid)

On the car: MixVideoDecoderH264 ! MixVideoSink WID=<xid> (hardware MSVDX; no software fallback).
In the emulator (/etc/g80emu-shim): prefers ffdec_h264/avdec_h264 embedded directly into AA_WID's
drawing area (via pygst set_xwindow_id + handle-events=false so touches hit our DrawingArea right
through the video!), falling back to gst-launch-0.10 + xraise window placement if pygst is absent.

Commands on stdin (from aa_engine.py):
  suspend   park window to y+720 (if AA_PARK=1, video live, no AppCamera) else stop decoder & drop window
  resume    unpark or rebuild window + restart decoder (sends SIGUSR1 to aastream for fresh IDR)
  quit      stop decoder, destroy window, exit
"""
import errno
import fcntl
import os
import signal
import socket
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
for _p in (HERE, os.path.join(HERE, 'lib')):
    if os.path.isdir(_p) and _p not in sys.path:
        sys.path.insert(0, _p)
import aa_clock  # noqa: E402,F401

EMU_MARKER = '/etc/g80emu-shim'
PARK_DY = 720
CAMERA_WINDOW = 'AppCamera'
CAMERA_EVERY = 0.5
COVER_EVERY = 0.4
PIC_GRACE = 1.5
VIDEO_W = 1280
VIDEO_H = 720

STAGE_RGB = {
    'ok': (0.45, 0.88, 0.50),
    'warn': (0.98, 0.78, 0.30),
    'bad': (1.0, 0.42, 0.42),
}


def decoder_rungs(first, emulated):
    rungs = ['mix', 'vaapi', 'xv', 'x']
    first = (first or 'auto').lower()
    if first == 'ffdec':
        first = 'xv'
    elif first == 'avdec':
        first = 'xv'
    if first == 'auto' or first not in rungs:
        first = 'xv' if emulated else 'mix'
    if emulated:
        return [r for r in ('xv', 'x') if r != first] if first == 'mix' else rungs[rungs.index(first):]
    return [first]


def map_touch(x, y, win_w, win_h, mode='scale', src_w=VIDEO_W, src_h=VIDEO_H):
    if win_w <= 0 or win_h <= 0:
        return (0, 0)
    if mode == 'fit':
        s = min(float(win_w) / src_w, float(win_h) / src_h)
        dw, dh = src_w * s, src_h * s
        ox, oy = (win_w - dw) / 2.0, (win_h - dh) / 2.0
        px = int((x - ox) * src_w / dw)
        py = int((y - oy) * src_h / dh)
    else:
        px = int(x * src_w / float(win_w))
        py = int(y * src_h / float(win_h))
    px = max(0, min(src_w - 1, px))
    py = max(0, min(src_h - 1, py))
    return (px, py)


def gst_cmd(rung, wid, vw, vh):
    head = ['gst-launch-0.10', '-v', 'fdsrc', 'fd=0', '!', 'h264parse', '!',
            'video/x-h264,stream-format=byte-stream,alignment=au', '!']
    scale = ['videoscale', '!', 'video/x-raw-yuv,width=%d,height=%d' % (vw, vh), '!']
    if rung == 'mix':
        tail = ['MixVideoDecoderH264', '!', 'MixVideoSink', 'sync=false', 'WID=%d' % wid]
    elif rung == 'vaapi':
        tail = ['vaapidecode', '!', 'vaapisink', 'sync=false']
    elif rung == 'xv':
        tail = ['ffdec_h264', '!'] + scale + ['xvimagesink', 'sync=false']
    else:
        tail = ['ffdec_h264', '!'] + scale + ['ffmpegcolorspace', '!', 'ximagesink', 'sync=false']
    return head + tail


def drain_fd(fd):
    if fd is None or fd < 0:
        return
    try:
        while True:
            d = os.read(fd, 65536)
            if not d:
                break
    except OSError:
        pass


def camera_viewable(xw):
    for w in xw.children():
        a = xw.attrs(w)
        if a is not None and a.map_state == 2 and xw.name(w) == CAMERA_WINDOW:
            return True
    return False


def read_kv(path):
    out = {}
    try:
        for line in open(path).read().splitlines():
            if '=' in line:
                k, v = line.split('=', 1)
                out[k.strip()] = v.strip()
    except (IOError, OSError):
        pass
    return out


def write_kv_atomic(path, d):
    tmp = path + '.tmp'
    try:
        f = open(tmp, 'w')
        try:
            for k in sorted(d.keys()):
                f.write('%s=%s\n' % (k, d[k]))
        finally:
            f.close()
        os.rename(tmp, path)
    except (IOError, OSError):
        pass


def signal_aastream_idr(pid_file):
    try:
        v = open(pid_file).read().strip()
        if v.isdigit():
            os.kill(int(v), signal.SIGUSR1)
            time.sleep(0.05)
    except Exception:
        pass


# Embedded pygst runner used in emulator so xvimagesink/ximagesink draw INSIDE our DrawingArea
# and leave mouse/touch events for our DrawingArea directly.
_PYGST_EMBED = r"""
import sys, os
import pygst
pygst.require('0.10')
import gst, gobject, glib
rung, wid, vw, vh = sys.argv[1], int(sys.argv[2]), int(sys.argv[3]), int(sys.argv[4])
sink_name = 'xvimagesink' if rung == 'xv' else 'ximagesink'
desc = 'fdsrc fd=0 ! h264parse ! video/x-h264,stream-format=byte-stream,alignment=au ! ffdec_h264 ! videoscale ! video/x-raw-yuv,width=%d,height=%d ! %s%s name=vs sync=false' % (
    vw, vh, 'ffmpegcolorspace ! ' if rung != 'xv' else '', sink_name)
pipe = gst.parse_launch(desc)
sink = pipe.get_by_name('vs')
try:
    sink.set_property('handle-events', False)
except Exception:
    pass
bus = pipe.get_bus()
bus.enable_sync_message_emission()
def on_sync(_bus, msg):
    if msg.structure is not None and msg.structure.get_name() == 'prepare-xwindow-id':
        msg.src.set_xwindow_id(wid)
bus.connect('sync-message::element', on_sync)
loop = glib.MainLoop()
def on_msg(_bus, msg):
    if msg.type in (gst.MESSAGE_EOS, gst.MESSAGE_ERROR):
        loop.quit()
bus.add_signal_watch()
bus.connect('message', on_msg)
pipe.set_state(gst.STATE_PLAYING)
try:
    loop.run()
except KeyboardInterrupt:
    pass
pipe.set_state(gst.STATE_NULL)
"""


def run_view(outdir):
    import gtk
    import gobject

    tmp = os.environ.get('AA_TMP') or '/tmp/g80aa/t'
    fifo = os.environ.get('AA_FIFO') or os.path.join(tmp, 'video.fifo')
    status_path = os.environ.get('AA_STATUS') or os.path.join(tmp, 'status')
    pid_file = os.environ.get('AA_STREAM_PID_FILE') or os.path.join(tmp, 'aastream.pid')
    port = int(os.environ.get('AA_TOUCH_PORT') or '47124')
    map_mode = os.environ.get('AA_VIDEO_MAP') or 'scale'
    emulated = os.path.exists(EMU_MARKER)
    rungs = decoder_rungs(os.environ.get('AA_DECODER') or 'auto', emulated)
    try:
        wid = int(os.environ.get('AA_WID', '0'), 0)
    except ValueError:
        wid = 0
    W = max(320, min(1280, int(os.environ.get('AA_W') or '1280')))
    H = max(240, min(720, int(os.environ.get('AA_H') or '720')))
    park_on = (os.environ.get('AA_PARK') or '1') == '1'
    park_max = float(os.environ.get('AA_PARK_MAX') or '600')
    start_suspended = os.environ.get('AA_START') == 'suspended'

    has_pygst = False
    if emulated:
        try:
            __import__('pygst')
            has_pygst = True
        except Exception:
            has_pygst = False

    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    log_path = os.path.join(outdir, 'view.txt')
    try:
        logf = open(log_path, 'a')
    except (IOError, OSError):
        logf = None

    def log(msg):
        if logf is not None:
            try:
                logf.write('[%.2f] %s\n' % (time.time(), msg))
                logf.flush()
            except Exception:
                pass

    def send_touch(kind, x, y):
        px, py = map_touch(x, y, W, H, map_mode)
        try:
            sock.sendto(('%s %d %d' % (kind, px, py)).encode('ascii'), ('127.0.0.1', port))
        except Exception:
            pass

    st = {
        'ui': 'suspended' if start_suspended else 'active',
        'dec': None,
        'rung_idx': 0,
        'rung': rungs[0],
        'dec_started': 0.0,
        'fifo_fd': None,
        'video_seen': False,
        'video_t': None,
        'status': {},
        'cover': ('warn', 'Waiting for Android Auto video'),
        'cover_t': 0.0,
        'parked_t': None,
        'cam_t': 0.0,
        'quit': False,
        'down': False,
        'last_move': 0.0,
        'x': None,
        'shaped': set(),
        'starts': 0,
    }
    ui = {'win': None, 'area': None}
    black = gtk.gdk.color_parse('#000000')
    mask = (gtk.gdk.BUTTON_PRESS_MASK | gtk.gdk.BUTTON_RELEASE_MASK |
            gtk.gdk.POINTER_MOTION_MASK)

    def get_x():
        if st['x'] is None:
            try:
                import xraise
                st['x'] = xraise.X()
            except Exception:
                st['x'] = False
        return st['x'] if st['x'] else None

    def open_fifo():
        try:
            fd = os.open(fifo, os.O_RDWR | os.O_NONBLOCK)
            return fd
        except OSError:
            return None

    def write_status():
        write_kv_atomic(os.path.join(tmp, 'view_status'), {
            'rung': st['rung'],
            'decoder_pid': st['dec'].pid if st['dec'] is not None and st['dec'].poll() is None else 0,
            'ui': st['ui'],
            'state': 'running' if st['dec'] is not None and st['dec'].poll() is None else 'idle',
            'starts': st['starts'],
            'parked': '1' if st['parked_t'] is not None else '0',
        })

    def stop_decoder():
        p = st['dec']
        st['dec'] = None
        if p is not None:
            try:
                p.terminate()
            except OSError:
                pass
            end = time.time() + 1.5
            while p.poll() is None and time.time() < end:
                time.sleep(0.03)
            if p.poll() is None:
                try:
                    p.kill()
                except OSError:
                    pass
                p.poll()
        write_status()

    def start_decoder():
        if st['quit'] or st['dec'] is not None or ui['area'] is None or ui['area'].window is None:
            return
        if st['fifo_fd'] is None:
            st['fifo_fd'] = open_fifo()
        if st['fifo_fd'] is None:
            return
        if st['starts'] > 0:
            signal_aastream_idr(pid_file)
            drain_fd(st['fifo_fd'])
        # Switch FIFO fd back to blocking only for the child's stdin
        try:
            child_fd = os.open(fifo, os.O_RDONLY)
        except OSError as e:
            log('fifo open failed: %r' % (e,))
            return
        rung = rungs[st['rung_idx'] % len(rungs)]
        st['rung'] = rung
        xid = ui['area'].window.xid
        if emulated and rung in ('xv', 'x') and has_pygst:
            cmd = ['python', '-c', _PYGST_EMBED, rung, str(xid), str(W), str(H)]
        else:
            cmd = gst_cmd(rung, xid, W, H)
        try:
            p = subprocess.Popen(cmd, stdin=child_fd, stdout=open(os.devnull, 'w'),
                                 stderr=subprocess.STDOUT, close_fds=True)
            st['dec'] = p
            st['dec_started'] = time.time()
            st['starts'] += 1
            log('decoder start rung=%s pid=%d xid=0x%x cmd=%r' % (rung, p.pid, xid, cmd[:4]))
        except Exception as e:
            log('decoder spawn failed: %r' % (e,))
        finally:
            try:
                os.close(child_fd)
            except OSError:
                pass
        write_status()

    def keep_sinks():
        if not emulated or has_pygst or ui['win'] is None or ui['win'].window is None:
            return
        xw = get_x()
        if xw is None:
            return
        ox, oy = ui['win'].window.get_origin()
        for w_ in xw.children():
            nm = xw.name(w_) or ''
            if 'gst-launch' in nm:
                a = xw.attrs(w_)
                if a is not None and a.map_state == 2:
                    if w_ not in st['shaped']:
                        if xw.click_through(w_):
                            st['shaped'].add(w_)
                    if (a.x, a.y) != (ox, oy):
                        xw.move_resize(w_, ox, oy, W, H)
                xw.raise_(w_)
        xw.flush()

    def park_sinks(y_off):
        if not emulated or has_pygst:
            return
        xw = get_x()
        if xw is None:
            return
        for w_ in xw.children():
            nm = xw.name(w_) or ''
            if 'gst-launch' in nm:
                a = xw.attrs(w_)
                if a is not None and a.map_state == 2:
                    xw.move_resize(w_, 0, y_off, W, H)
        xw.flush()

    def on_expose(area, _ev):
        if st['cover'] is None:
            return False
        lvl, text = st['cover']
        cr = area.window.cairo_create()
        cr.set_source_rgb(0.024, 0.063, 0.102)
        cr.paint()
        col = STAGE_RGB.get(lvl, (1, 1, 1))
        cr.select_font_face('Sans', 0, 1)
        cr.set_font_size(36)
        cr.set_source_rgb(col[0], col[1], col[2])
        ext = cr.text_extents(text)
        cr.move_to((W - ext[2]) / 2.0 - ext[0], H / 2.0)
        cr.show_text(text)
        return True

    def ev_xy(ev):
        if ui['win'] is not None and ui['win'].window is not None:
            ox, oy = ui['win'].window.get_origin()
            return ev.x_root - ox, ev.y_root - oy
        return ev.x, ev.y

    def on_press(_w, ev):
        x, y = ev_xy(ev)
        if x == 0 and y == 0:
            return True
        st['down'] = True
        send_touch('D', x, y)
        return True

    def on_motion(_w, ev):
        if not st['down']:
            return True
        now = time.time()
        if now - st['last_move'] >= 0.025:
            st['last_move'] = now
            x, y = ev_xy(ev)
            send_touch('M', x, y)
        return True

    def on_release(_w, ev):
        if st['down']:
            st['down'] = False
            x, y = ev_xy(ev)
            send_touch('U', x, y)
        return True

    def on_map(_w, _ev):
        if st['dec'] is None:
            start_decoder()
        return False

    def build_window():
        win = gtk.Window(gtk.WINDOW_POPUP)
        win.set_default_size(W, H)
        win.modify_bg(gtk.STATE_NORMAL, black)
        area = gtk.DrawingArea()
        area.set_size_request(W, H)
        area.modify_bg(gtk.STATE_NORMAL, black)
        area.add_events(mask)
        win.add(area)
        area.connect('expose-event', on_expose)
        area.connect('button-press-event', on_press)
        area.connect('motion-notify-event', on_motion)
        area.connect('button-release-event', on_release)
        win.connect('map-event', on_map)
        win.realize()
        if wid:
            try:
                parent = gtk.gdk.window_foreign_new(wid)
                if parent is not None:
                    win.window.reparent(parent, 0, 0)
            except Exception as e:
                log('reparent 0x%x failed: %r' % (wid, e))
        else:
            win.move(0, 720 - H)
        ui['win'], ui['area'] = win, area
        win.show_all()

    def drop_window():
        win = ui['win']
        ui['win'] = ui['area'] = None
        if win is not None:
            try:
                win.hide()
                win.destroy()
            except Exception:
                pass
        gtk.gdk.flush()

    def suspend_view():
        if st['ui'] == 'suspended':
            return
        st['ui'] = 'suspended'
        st['down'] = False
        xw = get_x()
        cam = camera_viewable(xw) if xw is not None else None
        if park_on and st['dec'] is not None and st['dec'].poll() is None and st['video_seen'] and cam is False and ui['win'] is not None:
            ui['win'].window.move(0, PARK_DY)
            park_sinks(PARK_DY)
            st['parked_t'] = time.time()
            log('parked at y=%d' % PARK_DY)
        else:
            stop_decoder()
            drop_window()
        write_status()

    def resume_view():
        if st['ui'] == 'active':
            return
        st['ui'] = 'active'
        if st['parked_t'] is not None and ui['win'] is not None and ui['win'].window is not None:
            ui['win'].window.move(0, 0)
            park_sinks(0)
            st['parked_t'] = None
            log('unparked')
        else:
            build_window()
            start_decoder()
        write_status()

    def close_view(why):
        if st['quit']:
            return
        st['quit'] = True
        stop_decoder()
        drop_window()
        if st['fifo_fd'] is not None:
            try:
                os.close(st['fifo_fd'])
            except OSError:
                pass
        log('view exit: %s' % why)
        if logf is not None:
            logf.close()
        gtk.main_quit()

    def on_stdin(fd, _cond):
        try:
            d = os.read(fd, 512)
        except OSError:
            d = b''
        if not d:
            close_view('engine gone')
            return False
        for cmd in d.decode('ascii', 'replace').split():
            if cmd == 'suspend':
                suspend_view()
            elif cmd == 'resume':
                resume_view()
            elif cmd == 'quit':
                close_view('quit')
                return False
        return True

    def on_term(_sig, _frame):
        st['want_quit'] = True

    signal.signal(signal.SIGTERM, on_term)

    def tick():
        now = time.time()
        if st.get('want_quit') or os.path.exists(os.path.join(tmp, 'exit_request')):
            close_view('exit_request')
            return False
        s = read_kv(status_path)
        st['status'] = s
        if int(s.get('video_frames') or '0') > 0 and not st['video_seen']:
            st['video_seen'] = True
            st['video_t'] = now

        if st['ui'] == 'suspended':
            if st['parked_t'] is None:
                if st['fifo_fd'] is None:
                    st['fifo_fd'] = open_fifo()
                drain_fd(st['fifo_fd'])
            elif now - st['cam_t'] >= CAMERA_EVERY:
                st['cam_t'] = now
                xw = get_x()
                if xw is not None and camera_viewable(xw):
                    st['parked_t'] = None
                    stop_decoder()
                    drop_window()
                elif now - st['parked_t'] > park_max:
                    st['parked_t'] = None
                    stop_decoder()
                    drop_window()
        else:
            if st['dec'] is not None and st['dec'].poll() is not None:
                rc = st['dec'].returncode
                log('decoder exited rc=%s rung=%s' % (rc, st['rung']))
                st['dec'] = None
                if emulated and now - st['dec_started'] < 5.0 and len(rungs) > 1:
                    st['rung_idx'] = (st['rung_idx'] + 1) % len(rungs)
                start_decoder()
            elif st['dec'] is None and ui['area'] is not None:
                start_decoder()
            keep_sinks()

            if st['video_seen']:
                since = max(st['video_t'] or now, st['dec_started'])
                cover = None if (now - since >= PIC_GRACE) else ('ok', 'Starting Android Auto video')
            else:
                cover = ('warn', 'Connecting to Android Auto')
            if cover != st['cover']:
                st['cover'] = cover
                st['cover_t'] = now
                if ui['area'] is not None:
                    ui['area'].queue_draw()
            elif cover is not None and now - st['cover_t'] >= COVER_EVERY and ui['area'] is not None:
                st['cover_t'] = now
                ui['area'].queue_draw()

            # Watchdog: restart stalled decoder if aastream write_busy >= 4 s
            busy = float(s.get('write_busy') or '0')
            if st['dec'] is not None and st['video_seen'] and busy >= 4.0 and (now - st['dec_started']) >= 6.0:
                log('decoder stall (write_busy=%.1f), restarting' % busy)
                stop_decoder()
                start_decoder()
        return True

    if st['ui'] == 'active':
        build_window()
    else:
        st['fifo_fd'] = open_fifo()
    write_status()
    fl = fcntl.fcntl(sys.stdin.fileno(), fcntl.F_GETFL)
    fcntl.fcntl(sys.stdin.fileno(), fcntl.F_SETFL, fl | os.O_NONBLOCK)
    gobject.io_add_watch(sys.stdin.fileno(), gobject.IO_IN | gobject.IO_HUP | gobject.IO_ERR, on_stdin)
    gobject.timeout_add(100, tick)
    gtk.main()
    return 0


if __name__ == '__main__':
    if len(sys.argv) >= 2:
        sys.exit(run_view(sys.argv[1]))
    sys.stderr.write('usage: aa_view.py <out-dir>\n')
    sys.exit(2)
