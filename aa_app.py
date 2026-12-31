# -*- coding: utf-8 -*-
"""Android Auto cartridge app: the meego half hosted by g80launcher (g80app/1).

    started by g80launcher as bin/androidauto (meego, cwd = <card>/g80apps/androidauto, fd 3 = g80app/1)

Speaks g80app/1 with the launcher, draws Android Auto's status screens (plug in, connecting,
ended, error) into G80_WID, and runs aa_engine.py as root via the factory sudoers route
(sudo -n /bin/cp aa_root.sh /tmp/AppUpgrade; sudo -n /tmp/AppUpgrade g80aa ...).
Mirrors g80-app-carplay/cp_app.py.

Test hooks: AA_ENGINE_CMD (override engine launch), G80_HEADLESS (no GTK screen).
"""
import errno
import fcntl
import os
import select
import signal
import socket
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
for _p in (os.path.join(HERE, 'lib'), HERE):
    if _p not in sys.path:
        sys.path.insert(0, _p)
import aa_clock  # noqa: E402,F401
import aa_proto as P  # noqa: E402

QUIT_WAIT_S = 1.5
ENGINE_RESTARTS = 3
ROUTE = '/tmp/AppUpgrade'
ROUTE_KEEP = '/tmp/g80aa_staged_AppUpgrade'
ROUTE_LOCK = '/tmp/g80carplay_route.lock'   # shared lock with CarPlay so both never race /tmp/AppUpgrade
ROUTE_MARK = b'# Android Auto app root helper'
_route_fd = [None]


def nonblock(fd):
    fl = fcntl.fcntl(fd, fcntl.F_GETFL)
    fcntl.fcntl(fd, fcntl.F_SETFL, fl | os.O_NONBLOCK)


class Lines(object):
    def __init__(self, fd):
        self.fd = fd
        self.buf = b''
        self.eof = False

    def read(self):
        out = []
        try:
            data = os.read(self.fd, 8192)
        except OSError as e:
            if e.errno in (errno.EAGAIN, errno.EWOULDBLOCK, errno.EINTR):
                return out
            data = b''
        if not data:
            self.eof = True
            return out
        self.buf += data
        while b'\n' in self.buf:
            line, self.buf = self.buf.split(b'\n', 1)
            if len(line) <= 4096:
                out.append(line.decode('utf-8', 'replace'))
        if len(self.buf) > 4096:
            self.buf = b''
        return out


def _cmdlines():
    try:
        pids = [p for p in os.listdir('/proc') if p.isdigit()]
    except OSError:
        return
    for p in pids:
        try:
            yield open('/proc/%s/cmdline' % p, 'rb').read().split(b'\0')
        except Exception:
            continue


def update_running():
    """True while UISM's /tmp/AppUpgrade runs (ignores CarPlay and Android Auto's own uses)."""
    for cmd in _cmdlines():
        if any([c.endswith(b'AppUpgrade') for c in cmd[:3]]):
            if not any([c.startswith(b'g80carplay') or c.startswith(b'g80aa') for c in cmd]):
                return True
    return False


def run_short(cmd, timeout=5.0):
    try:
        p = subprocess.Popen(cmd, stdin=open(os.devnull), stdout=open(os.devnull, 'w'),
                             stderr=subprocess.STDOUT, close_fds=True)
    except Exception:
        return -1
    end = time.time() + timeout
    while p.poll() is None and time.time() < end:
        time.sleep(0.05)
    if p.poll() is None:
        try:
            p.kill()
        except Exception:
            pass
        return -1
    return p.returncode


def route_is_ours(path=None):
    try:
        f = open(path or ROUTE, 'rb')
        try:
            head = f.read(256)
        finally:
            f.close()
    except (IOError, OSError):
        return False
    return ROUTE_MARK in head


def settled(path, still=0.5, wait=5.0):
    def look():
        try:
            st = os.stat(path)
            return st.st_size, st.st_mtime, st.st_ino
        except OSError:
            return None
    end = time.time() + wait
    last, same = look(), 0
    while time.time() < end:
        time.sleep(still)
        cur = look()
        if cur is None:
            return False
        same = same + 1 if cur == last else 0
        if same == 2:
            return True
        last = cur
    return False


def same_file(a, b):
    try:
        fa, fb = open(a, 'rb'), open(b, 'rb')
        try:
            return fa.read() == fb.read()
        finally:
            fa.close()
            fb.close()
    except (IOError, OSError):
        return False


def take_route(root_sh, wait=10.0):
    try:
        fd = os.open(ROUTE_LOCK, os.O_RDWR | os.O_CREAT, 0o666)
    except OSError as e:
        return 'no route lock (%s)' % (e,)
    end = time.time() + wait
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            break
        except (IOError, OSError):
            if time.time() >= end:
                os.close(fd)
                return 'the route is busy'
            time.sleep(0.05)
    _route_fd[0] = fd
    if os.path.lexists(ROUTE) and not route_is_ours():
        if not settled(ROUTE):
            release_route(0)
            return 'a card update is being staged right now'
        if run_short(['sudo', '-n', '/bin/cp', '-p', ROUTE, ROUTE_KEEP]) != 0 or not same_file(ROUTE, ROUTE_KEEP):
            release_route(0)
            return 'a card update is waiting in the route'
    if run_short(['sudo', '-n', '/bin/cp', root_sh, ROUTE]) != 0:
        if os.path.exists(ROUTE_KEEP) and not os.path.lexists(ROUTE):
            run_short(['sudo', '-n', '/bin/cp', '-p', ROUTE_KEEP, ROUTE])
        release_route(0)
        return 'the route is not available'
    if not route_is_ours():
        release_route(0)
        return 'a card update was staged just now'
    return None


def release_route(wait=5.0):
    fd = _route_fd[0]
    if fd is None:
        return
    end = time.time() + wait
    while route_is_ours() and time.time() < end:
        time.sleep(0.05)
    _route_fd[0] = None
    try:
        fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def shared():
    return ','.join([w for w, k in (('audio', 'G80_AUDIO'), ('keys', 'G80_KEYS')) if os.environ.get(k) == '1']) or '-'


def engine_command(app_dir, args):
    test = os.environ.get('AA_ENGINE_CMD', '')
    if test:
        return test.split() + args, None
    root_sh = os.path.join(app_dir, 'bin', 'aa_root.sh')
    if os.getuid() == 0:
        return ['/bin/bash', root_sh] + args, None
    if update_running():
        return None, 'A card update is running. Try again after it.'
    why = take_route(root_sh)
    if why == 'the route is not available':
        return None, 'This car does not let Android Auto start here.'
    if why:
        return None, 'A card update is waiting. Try again in a moment.'
    return ['sudo', '-n', ROUTE] + args, None


# ------------------------------------------------------------------ screen (GTK inside G80_WID)
class Screen(object):
    BTN_W, BTN_H = 440, 110

    def __init__(self, wid, w, h, on_button, footer='BACK hides Android Auto. MENU to stop it.'):
        import gtk
        self.gtk = gtk
        self.w, self.h = w, h
        self.on_button = on_button
        self.footer = footer
        self.content = ('Starting', '', None)
        win = gtk.Window(gtk.WINDOW_POPUP)
        win.set_default_size(w, h)
        area = gtk.DrawingArea()
        area.set_size_request(w, h)
        area.add_events(gtk.gdk.BUTTON_PRESS_MASK | gtk.gdk.BUTTON_RELEASE_MASK)
        area.connect('expose-event', self.expose)
        area.connect('button-release-event', self.release)
        win.add(area)
        win.realize()
        parent = None
        if wid:
            try:
                parent = gtk.gdk.window_foreign_new(wid)
            except Exception:
                parent = None
        if parent is not None:
            win.window.reparent(parent, 0, 0)
        else:
            win.move(0, 720 - h)
        win.show_all()
        self.win, self.area = win, area

    def set(self, main, hint, button):
        if (main, hint, button) != self.content:
            self.content = (main, hint, button)
            self.area.queue_draw()

    def btn_rect(self):
        return (self.w - self.BTN_W) // 2, int(self.h * 0.62), self.BTN_W, self.BTN_H

    def release(self, _widget, ev):
        if self.content[2]:
            x, y, w, h = self.btn_rect()
            if x <= ev.x <= x + w and y <= ev.y <= y + h:
                self.on_button()
        return True

    def expose(self, area, _ev):
        cr = area.window.cairo_create()
        main, hint, button = self.content
        cr.set_source_rgb(0.024, 0.063, 0.102)
        cr.paint()
        # Subtle top brand accent bar (Android Auto blue-teal)
        cr.set_source_rgb(0.18, 0.62, 0.90)
        cr.rectangle(0, 0, self.w, 4)
        cr.fill()
        cr.select_font_face('Sans', 0, 1)
        cr.set_font_size(52)
        cr.set_source_rgb(1, 1, 1)
        ext = cr.text_extents(main)
        cr.move_to((self.w - ext[2]) / 2.0 - ext[0], self.h * 0.40)
        cr.show_text(main)
        if hint:
            cr.select_font_face('Sans', 0, 0)
            cr.set_font_size(28)
            cr.set_source_rgb(0.72, 0.78, 0.85)
            ext = cr.text_extents(hint)
            cr.move_to((self.w - ext[2]) / 2.0 - ext[0], self.h * 0.51)
            cr.show_text(hint)
        if button:
            x, y, w, h = self.btn_rect()
            cr.set_source_rgb(0.15, 0.48, 0.76)
            cr.rectangle(x, y, w, h)
            cr.fill()
            cr.set_source_rgb(0.55, 0.82, 1.0)
            cr.set_line_width(3)
            cr.rectangle(x, y, w, h)
            cr.stroke()
            cr.select_font_face('Sans', 0, 1)
            cr.set_font_size(34)
            cr.set_source_rgb(1, 1, 1)
            ext = cr.text_extents(button)
            cr.move_to(x + (w - ext[2]) / 2.0 - ext[0], y + (h + ext[3]) / 2.0)
            cr.show_text(button)
        cr.select_font_face('Sans', 0, 0)
        cr.set_font_size(22)
        cr.set_source_rgb(0.50, 0.56, 0.64)
        ext = cr.text_extents(self.footer)
        cr.move_to((self.w - ext[2]) / 2.0 - ext[0], self.h - 28)
        cr.show_text(self.footer)
        return True

    def close(self):
        try:
            self.win.destroy()
        except Exception:
            pass


def load_config(app_dir, data_dir):
    cfg = None
    for p in (os.path.join(app_dir, 'data', 'config.txt'), os.path.join(data_dir, 'config.txt')):
        try:
            text = open(p).read()
        except (IOError, OSError):
            continue
        cfg = P.parse_config(text, cfg)
    return cfg or P.default_config()


class App(object):
    def __init__(self, fd, app_dir, data_dir, wid):
        self.fd = fd
        self.app_dir = app_dir
        self.data_dir = data_dir
        self.wid = wid
        self.w, self.h = 1280, 720
        self.cfg = load_config(app_dir, data_dir)
        self.cfg_path = os.path.join(data_dir, 'config.txt')
        self.in_front = True
        self.state = 'starting'
        self.detail = ''
        self.last_title = ''
        self.quitting = False
        self.bye_seen = False
        self.quit_at = 0.0
        self.auto = P.AutoFront(bool(self.cfg.get('AUTO_FG', 1)))
        self.engine = None
        self.eng_in = None
        self.eng_out = None
        self.eng_lines = None
        self.eng_restarts = 0
        self.eng_retry_at = 0.0
        self.screen = None
        self.l_lines = Lines(fd)
        self.save_pending = {}
        self.save_at = 0.0
        self.need_save_now = False
        nonblock(fd)

    def send_l(self, line):
        try:
            os.write(self.fd, (line + '\n').encode('utf-8'))
        except OSError:
            pass

    def send_e(self, line):
        if self.eng_in is not None:
            try:
                os.write(self.eng_in, (line + '\n').encode('ascii'))
            except OSError:
                pass

    def set_title(self, text):
        if text != self.last_title:
            self.last_title = text
            self.send_l(P.title_line(text))

    def refresh_screen(self):
        _, main, hint, btn = P.screen_for(self.state, self.detail)
        if self.screen is not None:
            self.screen.set(main, hint, btn)
        self.set_title(P.tile_title(self.state, not self.in_front))

    def push_menu_labels(self):
        for mid in P.MENU_MAP:
            lbl = P.menu_label(mid, self.cfg)
            if lbl:
                self.send_l('menu-label %s %s' % (mid, lbl))
        for mid in ('navi-level', 'voice-level'):
            key = P.MENU_MAP[mid][0]
            self.send_l('menu-value %s %d' % (mid, int(self.cfg.get(key, 0))))

    def start_engine(self):
        args = ['g80aa', self.app_dir, self.data_dir, str(self.wid), str(self.w), str(self.h), shared()]
        argv, err = engine_command(self.app_dir, args)
        if argv is None:
            self.state = 'error'
            self.detail = err
            self.refresh_screen()
            return
        try:
            p = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                 stderr=sys.stderr, close_fds=True)
        except Exception as e:
            release_route(0)
            self.state = 'error'
            self.detail = 'Could not start engine: %s' % (e,)
            self.refresh_screen()
            return
        if os.environ.get('AA_ENGINE_CMD', '') == '' and os.getuid() != 0:
            release_route()
        self.engine = p
        self.eng_in = p.stdin.fileno()
        self.eng_out = p.stdout.fileno()
        nonblock(self.eng_out)
        self.eng_lines = Lines(self.eng_out)
        if self.in_front:
            self.send_e('fg')
        else:
            self.send_e('bg')

    def stop_engine(self):
        if self.engine is not None and self.engine.poll() is None:
            self.send_e('quit')
        if self.eng_in is not None:
            try:
                os.close(self.eng_in)
            except OSError:
                pass
            self.eng_in = None

    def flush_config(self, force=False):
        if self.save_pending and (force or time.time() >= self.save_at):
            try:
                P.update_config_file(self.cfg_path, self.save_pending)
            except (IOError, OSError):
                pass
            self.save_pending = {}

    def on_menu(self, item_id, val=None):
        if item_id == 'hud-clear':
            self.send_e('hud-clear')
            return
        spec = P.MENU_MAP.get(item_id)
        if not spec:
            return
        key = spec[0]
        if key in P.TOGGLE_KEYS:
            nv = 0 if self.cfg.get(key) else 1
            self.cfg[key] = nv
            self.save_pending[key] = str(nv)
            self.save_at = time.time()
            self.flush_config(force=True)
            self.send_l('menu-label %s %s' % (item_id, P.menu_label(item_id, self.cfg)))
            self.send_e('set %s %d' % (key, nv))
            note = P.menu_notice(key, nv)
            if note:
                self.send_l('notice %s' % note)
        elif key in P.LEVEL_KEYS:
            if val is None:
                steps = (-6, 0, 6, 10)
                cur = int(self.cfg.get(key, 0))
                nv = steps[0]
                for s in steps:
                    if s > cur:
                        nv = s
                        break
            else:
                nv = max(-12, min(12, int(val)))
            self.cfg[key] = nv
            self.save_pending[key] = str(nv)
            self.save_at = time.time() + 1.0
            self.send_l('menu-label %s %s' % (item_id, P.menu_label(item_id, self.cfg)))
            self.send_e('set %s %d' % (key, nv))
        elif key == 'NIGHT_MODE':
            order = ('auto', 'on', 'off')
            cur = self.cfg.get(key, 'auto')
            nv = order[(order.index(cur) + 1) % len(order)] if cur in order else 'auto'
            self.cfg[key] = nv
            self.save_pending[key] = nv
            self.flush_config(force=True)
            self.send_l('menu-label %s %s' % (item_id, P.menu_label(item_id, self.cfg)))
            self.send_e('set %s %s' % (key, nv))

    def on_launcher(self, line):
        msg = P.parse_launcher_line(line)
        if not msg:
            return
        kind = msg[0]
        if kind == 'hello':
            self.w, self.h = msg[2], msg[3]
            if not os.environ.get('G80_HEADLESS'):
                self.screen = Screen(self.wid, self.w, self.h, lambda: self.send_e('start'))
            self.refresh_screen()
            self.send_l('ready')
            self.push_menu_labels()
            self.start_engine()
        elif kind == 'fg':
            self.in_front = True
            self.send_e('fg')
            self.refresh_screen()
        elif kind == 'bg':
            self.in_front = False
            self.auto.user_hid()
            self.send_e('bg')
            self.refresh_screen()
        elif kind == 'ping':
            self.send_l('pong ' + msg[1])
        elif kind == 'menu':
            self.on_menu(msg[1], msg[2] if len(msg) > 2 else None)
        elif kind == 'key':
            _, name, status, n = msg
            act = P.key_action(name, status, n, jog=self.cfg.get('JOG', 'knob'), live=(self.state == 'live'))
            if name == 'back' and status == 'press':
                self.send_l('back-handled')
            if act is not None:
                if act[0] == 'park':
                    self.auto.user_hid()
                    self.in_front = False
                    self.send_e('bg')
                    self.send_l('park')
                    self.refresh_screen()
                elif act[0] == 'engine':
                    self.send_e(act[1])
        elif kind == 'quit':
            self.begin_quit()

    def on_engine(self, line):
        msg = P.parse_engine_line(line)
        if not msg:
            return
        kind = msg[0]
        if kind == 'state':
            prev = self.state
            self.state, self.detail = msg[1], msg[2]
            if self.state in ('connecting', 'idle') and prev not in ('connecting', 'live'):
                self.auto.new_session()
            self.refresh_screen()
        elif kind == 'video':
            if self.auto.on_video(self.in_front):
                self.send_l('want-fg')
        elif kind == 'bye':
            self.bye_seen = True

    def begin_quit(self):
        if self.quitting:
            return
        self.quitting = True
        self.quit_at = time.time()
        self.state = 'closing'
        self.detail = ''
        self.refresh_screen()
        self.flush_config(force=True)
        self.stop_engine()

    def run(self):
        gtk = None
        if not os.environ.get('G80_HEADLESS'):
            import gtk as _gtk
            gtk = _gtk

        def on_sig(*_):
            self.begin_quit()
        signal.signal(signal.SIGTERM, on_sig)
        signal.signal(signal.SIGINT, on_sig)

        while True:
            if gtk is not None:
                while gtk.events_pending():
                    gtk.main_iteration(False)

            fds = [self.fd]
            if self.eng_lines is not None and not self.eng_lines.eof:
                fds.append(self.eng_out)
            try:
                r, _, _ = select.select(fds, [], [], 0.05)
            except (select.error, OSError):
                r = []

            if self.fd in r:
                for line in self.l_lines.read():
                    self.on_launcher(line)
                if self.l_lines.eof:
                    self.begin_quit()

            if self.eng_lines is not None and self.eng_out in r:
                for line in self.eng_lines.read():
                    self.on_engine(line)

            self.flush_config(force=False)

            if self.quitting:
                if self.bye_seen or (self.engine is None) or (self.engine.poll() is not None) or (
                        time.time() - self.quit_at >= QUIT_WAIT_S):
                    break
            elif self.eng_lines is not None and self.eng_lines.eof and self.engine is not None:
                rc = self.engine.poll()
                if rc is not None:
                    self.eng_lines = None
                    self.engine = None
                    if self.eng_restarts < ENGINE_RESTARTS:
                        self.eng_restarts += 1
                        self.eng_retry_at = time.time() + 2.0
                        self.state = 'error'
                        self.detail = 'Engine exited (%s), restarting...' % rc
                        self.refresh_screen()
                    else:
                        self.state = 'error'
                        self.detail = 'Engine stopped repeatedly (%s).' % rc
                        self.refresh_screen()
            elif self.eng_retry_at and time.time() >= self.eng_retry_at:
                self.eng_retry_at = 0.0
                self.start_engine()

        self.flush_config(force=True)
        if self.screen is not None:
            self.screen.close()
        return 0


def main():
    fd = int(os.environ.get('G80_FD', '3'))
    app_dir = os.environ.get('G80_APP_DIR') or os.path.dirname(HERE)
    data_dir = os.environ.get('G80_DATA_DIR') or os.path.join('/tmp', 'g80aa_data')
    try:
        wid = int(os.environ.get('G80_WID', '0'), 0)
    except ValueError:
        wid = 0
    if not os.path.isdir(data_dir):
        try:
            os.makedirs(data_dir)
        except OSError:
            pass
    app = App(fd, app_dir, data_dir, wid)
    return app.run()


if __name__ == '__main__':
    sys.exit(main())
