# -*- coding: utf-8 -*-
"""Android Auto as a G80 Apps cartridge app: pure logic (no X, no USB, no processes).

Head unit Python 2.6; also Python 3 for host tests. Mirrors g80-app-carplay/cp_proto.py.
"""
import errno
import os
import re

PROC = '/proc'

# Known Android USB vendor IDs (hex strings, lowercase).
ANDROID_VIDS = set([
    '18d1',  # Google
    '04e8',  # Samsung
    '22b8',  # Motorola
    '2a70',  # OnePlus
    '2717',  # Xiaomi
    '0fce',  # Sony
    '12d1',  # Huawei
    '22d9',  # Oppo
    '2d95',  # Vivo
    '0bb4',  # HTC
    '1004',  # LG
    '2ae5',  # Fairphone
    '0b05',  # Asus
    '05c6',  # Qualcomm
    '0e8d',  # MediaTek
    '19d2',  # ZTE
    '2b4c',  # Nothing
])
APPLE_VID = '05ac'
ACCESSORY_PIDS = ('2d00', '2d01', '2d02', '2d03', '2d04', '2d05')

KEY_HOME = 3
KEY_BACK = 4
KEY_DPAD_UP = 19
KEY_DPAD_DOWN = 20
KEY_DPAD_LEFT = 21
KEY_DPAD_RIGHT = 22
KEY_DPAD_CENTER = 23
KEY_SEARCH = 84
KEY_PLAY_PAUSE = 85
KEY_NEXT = 87
KEY_PREV = 88

ALLOWED_BTNS = set([
    KEY_HOME, KEY_BACK, KEY_DPAD_UP, KEY_DPAD_DOWN, KEY_DPAD_LEFT, KEY_DPAD_RIGHT,
    KEY_DPAD_CENTER, KEY_SEARCH, KEY_PLAY_PAUSE, KEY_NEXT, KEY_PREV,
])

_INT_RE = re.compile(r'^-?[0-9]{1,6}$')
KEY_STATUSES = ('press', 'release', 'long', 'cancel')
ENGINE_STATES = ('idle', 'connecting', 'live', 'ended', 'error', 'closing', 'replug')


def engine_running(pid):
    """True while pid belongs to a running Android Auto engine (guards against stale pid files)."""
    if pid <= 1:
        return False
    try:
        os.kill(pid, 0)
    except OSError as e:
        if e.errno != errno.EPERM:
            return False
    try:
        f = open('%s/%d/cmdline' % (PROC, pid), 'rb')
        try:
            cmd = f.read()
        finally:
            f.close()
    except (IOError, OSError):
        return not os.path.isdir(PROC + '/self')
    return b'aa_engine' in cmd or b'g80aa' in cmd


def is_accessory(vid, pid):
    return (vid or '').lower() == '18d1' and (pid or '').lower() in ACCESSORY_PIDS


def parse_extra_vids(val):
    out = set()
    for part in (val or '').split(','):
        p = part.strip().lower()
        if p.startswith('0x'):
            p = p[2:]
        if len(p) == 4:
            try:
                int(p, 16)
                out.add(p)
            except ValueError:
                pass
    return out


def port_matches(port, console_port='1-1', console_only=True):
    if not console_only:
        return True
    return port == console_port or port.startswith(console_port + '.')


def is_android_device(info, extra_vids=None, console_port='1-1', console_only=True):
    """True if sysfs device dict looks like an Android phone (or AOA accessory) on an allowed port."""
    port = info.get('port', '')
    if not port_matches(port, console_port, console_only):
        return False
    vid = (info.get('vid') or '').lower()
    pid = (info.get('pid') or '').lower()
    if not vid or vid == APPLE_VID:
        return False
    if is_accessory(vid, pid):
        return True
    cls = set(info.get('ifclasses') or [])
    if cls and (cls <= set(['08']) or cls <= set(['03'])):
        return False
    vids = ANDROID_VIDS | (extra_vids or set())
    return vid in vids


# ------------------------------------------------------------------ g80app/1 lines
def parse_launcher_line(line):
    p = line.strip().split()
    if not p:
        return None
    c = p[0]
    if c == 'hello' and len(p) >= 5 and p[1] == 'g80app/1':
        try:
            w, h = int(p[3]), int(p[4])
        except ValueError:
            return None
        if not (0 < w <= 4096 and 0 < h <= 4096):
            return None
        return ('hello', p[2], w, h)
    if c in ('fg', 'bg', 'quit') and len(p) == 1:
        return (c,)
    if c == 'lang' and len(p) == 2:
        return ('lang', p[1])
    if c == 'ping' and len(p) == 2 and p[1].isdigit():
        return ('ping', p[1])
    if c == 'parked' and len(p) == 2 and p[1] in ('0', '1', '?'):
        return ('parked', p[1])
    if c == 'menu' and len(p) == 2:
        return ('menu', p[1])
    if c == 'menu' and len(p) == 3 and _INT_RE.match(p[2]):
        return ('menu', p[1], int(p[2]))
    if c == 'key' and len(p) in (3, 4) and p[2] in KEY_STATUSES:
        n = 0
        if len(p) == 4:
            try:
                n = int(p[3])
            except ValueError:
                return None
        return ('key', p[1], p[2], n)
    return None


def title_line(text):
    t = ''.join([ch for ch in text if 32 <= ord(ch) < 127])[:60]
    return 'title ' + t if t else 'title'


# ------------------------------------------------------------------ key policy
_TILT_TO_DPAD = {
    'up': KEY_DPAD_UP, 'down': KEY_DPAD_DOWN,
    'left': KEY_DPAD_LEFT, 'ul': KEY_DPAD_LEFT, 'dl': KEY_DPAD_LEFT,
    'right': KEY_DPAD_RIGHT, 'ur': KEY_DPAD_RIGHT, 'dr': KEY_DPAD_RIGHT,
}


def key_action(name, status, n, jog='knob', live=True):
    """Map a launcher key event to ('park',), ('engine', line), or None (swallowed)."""
    if jog == 'knob':
        if name == 'back':
            if status == 'press':
                return ('engine', 'btn %d 1' % KEY_BACK) if live else ('park',)
            if status in ('release', 'cancel'):
                return ('engine', 'btn %d 0' % KEY_BACK)
            return None
        if name in ('jog', 'tune') and status == 'press' and n:
            return ('engine', 'rotary %d' % max(-20, min(20, n)))
        if name in ('push', 'tunepush'):
            if status == 'press':
                return ('engine', 'btn %d 1' % KEY_DPAD_CENTER)
            if status in ('release', 'cancel'):
                return ('engine', 'btn %d 0' % KEY_DPAD_CENTER)
            return None
        if name in _TILT_TO_DPAD:
            kc = _TILT_TO_DPAD[name]
            if status == 'press':
                return ('engine', 'btn %d 1' % kc)
            if status in ('release', 'cancel'):
                return ('engine', 'btn %d 0' % kc)
            return None
    else:
        if name == 'back':
            return ('park',) if status == 'press' else None
        if name == 'jog' and status == 'press' and n:
            return ('engine', 'rotary %d' % max(-20, min(20, n)))
    if name in ('seek+', 'seek-') and status in ('press', 'release'):
        return ('engine', 'media %s %d' % ('next' if name == 'seek+' else 'prev', 1 if status == 'press' else 0))
    return None


# ------------------------------------------------------------------ engine pipe
def parse_engine_line(line):
    s = line.rstrip('\r\n')
    if s == 'video' or s == 'bye':
        return (s,)
    if s.startswith('log '):
        return ('log', s[4:][:300])
    if s.startswith('state '):
        word, _, text = s[6:].partition(' ')
        if word in ENGINE_STATES:
            return ('state', word, text[:120])
    return None


def parse_app_line(line):
    p = line.strip().split()
    if not p:
        return None
    c = p[0]
    if c in ('fg', 'bg', 'quit', 'start', 'hud-clear') and len(p) == 1:
        return (c,)
    if c == 'rotary' and len(p) == 2:
        try:
            return ('rotary', max(-20, min(20, int(p[1]))))
        except ValueError:
            return None
    if c == 'btn' and len(p) == 3 and p[2] in ('0', '1'):
        try:
            kc = int(p[1])
        except ValueError:
            return None
        if kc in ALLOWED_BTNS:
            return ('btn', kc, int(p[2]))
        return None
    if c == 'media' and len(p) == 3 and p[1] in ('next', 'prev', 'playpause') and p[2] in ('0', '1'):
        return ('media', p[1], int(p[2]))
    if c == 'set' and len(p) == 3:
        k, v = p[1], p[2]
        if k in TOGGLE_KEYS and v in ('0', '1'):
            return ('set', k, int(v))
        if k in LEVEL_KEYS and v in LEVEL_WORDS:
            return ('set', k, int(v))
        if k == 'NIGHT_MODE' and v in ('auto', 'on', 'off'):
            return ('set', k, v)
    return None


# ------------------------------------------------------------------ screen texts
SCREEN = {
    'starting':   ('Starting', 'Starting Android Auto', '', None),
    'idle':       ('Plug in Android', 'Plug in your Android phone', 'Use the USB port in the center console.', None),
    'connecting': ('Connecting', 'Connecting', 'Unlock your phone and accept Android Auto.', None),
    'live':       ('Live', 'Android Auto is on', '', None),
    'ended':      ('Ended', 'Android Auto ended', 'Unplug and replug the phone, or tap Start.', 'Start Android Auto'),
    'error':      ('Not available', 'Android Auto is not available', '', 'Try again'),
    'closing':    ('Closing', 'Closing Android Auto', 'One moment.', None),
    'replug':     ('Plug in Android', 'Unplug and replug phone', 'The phone did not answer the handshake.', 'Try again'),
}


def screen_for(word, text=''):
    t, main, hint, button = SCREEN.get(word, SCREEN['error'])
    if word in ('error', 'ended', 'connecting') and text:
        hint = text
    return t, main, hint, button


def tile_title(word, parked):
    t = SCREEN.get(word, SCREEN['error'])[0]
    if word == 'live' and parked:
        return 'Live - tap to show'
    return t


# ------------------------------------------------------------------ auto-jump
class AutoFront(object):
    """Jump to front once when video starts after a plug-in; never undo a manual minimize."""

    def __init__(self, enabled=True):
        self.enabled = enabled
        self.hid = False
        self.jumped = False

    def new_session(self):
        self.hid = False
        self.jumped = False

    def user_hid(self):
        self.hid = True

    def on_video(self, in_front):
        if not self.enabled or self.hid or self.jumped or in_front:
            return False
        self.jumped = True
        return True


# ------------------------------------------------------------------ config whitelist
# (type, default, min, max)
CONFIG = {
    'PREWARM':           ('int', 1, 0, 1),
    'PREWARM_SECS':      ('float', 4.0, 1.0, 10.0),
    'PREWARM_PICS':      ('int', 5, 0, 60),
    'PREWARM_SETTLE':    ('float', 1.0, 0.0, 10.0),
    'PLUG_SETTLE':       ('float', 2.0, 0.0, 15.0),
    'DECODER':           ('str', 'auto', ('auto', 'mix', 'vaapi', 'ffdec', 'avdec'), None),
    'VIDEO_MAP':         ('str', 'scale', ('scale', 'fit'), None),
    'DPI':               ('int', 140, 80, 320),
    'VIDEO_RES':         ('int', 2, 1, 3),
    'VIDEO_FPS':         ('int', 2, 1, 2),
    'JOG':               ('str', 'knob', ('knob', 'none'), None),
    'PARK':              ('int', 1, 0, 1),
    'AUTO_FG':           ('int', 1, 0, 1),
    'NATIVE_QUEUE':      ('int', 4, 1, 60),
    'NATIVE_AUD':        ('int', 1, 0, 1),
    'EXTRA_VIDS':        ('raw', '', None, None),
    'CONSOLE_PORT_ONLY': ('int', 1, 0, 1),
    'MEDIA_INFO':        ('int', 1, 0, 1),
    'RIDE_OUT':          ('int', 1, 0, 1),
    'NIGHT_MODE':        ('str', 'auto', ('auto', 'on', 'off'), None),
    'DRIVING_STATUS':    ('int', 0, 0, 31),
    'HUD':               ('int', 1, 0, 1),
    'HUD_METRIC':        ('int', 0, 0, 1),
    'MUSIC':             ('int', 1, 0, 1),
    'MUSIC_HOLD':        ('int', 15, 2, 120),
    'MUSIC_DEV':         ('raw', 'hw:0,1', None, None),
    'NAVI':              ('int', 1, 0, 1),
    'NAVI_VOICE':        ('int', 1, 0, 1),
    'NAVI_LEVEL':        ('int', 0, -12, 12),
    'VOICE_LEVEL':       ('int', 0, -12, 12),
    'VOICE_BTN':         ('int', 1, 0, 1),
    'VOICE_HOLD_MS':     ('int', 500, 200, 900),
    'AA_ON_PLUG':        ('int', 1, 0, 1),
    'WARM_AT_BOOT':      ('int', 1, 0, 1),
    'TCP_HOST':          ('raw', '', None, None),
    'REPORT':            ('int', 0, 0, 1),
    'LOG_SECS':          ('int', 600, 30, 3600),
}

TOGGLE_KEYS = ('AA_ON_PLUG', 'MUSIC', 'NAVI', 'NAVI_VOICE', 'VOICE_BTN', 'WARM_AT_BOOT')
LEVEL_KEYS = ('NAVI_LEVEL', 'VOICE_LEVEL')
LEVEL_WORDS = set([str(v) for v in range(-12, 13)])

MENU_MAP = {
    'on-plug':     ('AA_ON_PLUG', 'Auto-start on plug'),
    'music':       ('MUSIC', 'Enable audio relay'),
    'navi':        ('NAVI', 'Directions over radio'),
    'voice-btn':   ('VOICE_BTN', 'Assistant on voice'),
    'voice':       ('NAVI_VOICE', 'AA directions'),
    'warm-boot':   ('WARM_AT_BOOT', 'Prewarm at boot'),
    'navi-level':  ('NAVI_LEVEL', 'Directions volume'),
    'voice-level': ('VOICE_LEVEL', 'Assistant volume'),
    'night':       ('NIGHT_MODE', 'Night mode'),
}


def default_config():
    return dict((k, spec[1]) for k, spec in CONFIG.items())


def parse_config(text, base=None, notes=None):
    cfg = dict(base) if base is not None else default_config()
    for raw in (text or '').splitlines():
        line = raw.split('#', 1)[0].strip()
        if not line or '=' not in line:
            continue
        k, v = line.split('=', 1)
        k = k.strip()
        v = v.strip()
        spec = CONFIG.get(k)
        if spec is None:
            if notes is not None:
                notes.append('ignored unknown key %s' % k)
            continue
        kind = spec[0]
        if kind == 'int':
            try:
                iv = int(v)
            except ValueError:
                continue
            cfg[k] = max(spec[2], min(spec[3], iv))
        elif kind == 'float':
            try:
                fv = float(v)
            except ValueError:
                continue
            cfg[k] = max(spec[2], min(spec[3], fv))
        elif kind == 'str':
            vl = v.lower()
            if vl in spec[2]:
                cfg[k] = vl
        elif kind == 'raw':
            cfg[k] = v
    return cfg


def update_config_file(path, updates):
    """Update KEY=VALUE lines atomically in path (creating parent dir if needed)."""
    d = os.path.dirname(path)
    if d and not os.path.isdir(d):
        os.makedirs(d)
    lines = []
    if os.path.exists(path):
        f = open(path, 'r')
        try:
            lines = f.read().splitlines()
        finally:
            f.close()
    seen = set()
    out = []
    for raw in lines:
        stripped = raw.strip()
        if stripped and not stripped.startswith('#') and '=' in stripped:
            k = stripped.split('=', 1)[0].strip()
            if k in updates:
                out.append('%s=%s' % (k, updates[k]))
                seen.add(k)
                continue
        out.append(raw)
    for k in sorted(updates.keys()):
        if k not in seen:
            out.append('%s=%s' % (k, updates[k]))
    tmp = path + '.tmp'
    f = open(tmp, 'w')
    try:
        f.write('\n'.join(out) + '\n')
        f.flush()
        os.fsync(f.fileno())
    finally:
        f.close()
    os.rename(tmp, path)


def level_label(db):
    if db == 0:
        return 'Normal'
    return '%+d dB' % db


def menu_label(item_id, cfg):
    spec = MENU_MAP.get(item_id)
    if not spec:
        return None
    key, name = spec
    val = cfg.get(key)
    if key in TOGGLE_KEYS:
        return '%s: %s' % (name, 'On' if val else 'Off')
    if key in LEVEL_KEYS:
        return '%s: %s' % (name, level_label(int(val)))
    if key == 'NIGHT_MODE':
        return '%s: %s' % (name, {'auto': 'Auto', 'on': 'On', 'off': 'Off'}.get(val, 'Auto'))
    return None


def menu_notice(key, val):
    if key in ('MUSIC', 'NAVI', 'VOICE_BTN') and val:
        return 'Restart Android Auto or the car to apply fully.'
    return None


def night_mode_state(setting, hour=12):
    if setting == 'on':
        return True
    if setting == 'off':
        return False
    return hour < 6 or hour >= 19


# ------------------------------------------------------------------ plug state machine
class EngineCore(object):
    """Non-blocking USB plug-in / quiet-window state machine (host-tested)."""
    END_QUIET_S = 10.0
    UNPLUG_DEBOUNCE_S = 2.0

    def __init__(self, plug_settle=2.0, tcp_mode=False):
        self.plug_settle = plug_settle
        self.tcp_mode = tcp_mode
        self.state = 'idle'             # idle | settling | running | ended
        self.plug_at = None
        self.end_at = None
        self.absent_since = None
        self.manual_start = False

    def request_start(self):
        self.manual_start = True

    def session_ended(self, now):
        self.state = 'ended'
        self.end_at = now
        self.absent_since = None
        self.manual_start = False

    def tick(self, present, now):
        """Returns 'start' when a new session should launch, else None."""
        if self.tcp_mode:
            if self.state == 'idle' or (self.state == 'ended' and self.manual_start):
                self.state = 'running'
                self.plug_at = now
                self.manual_start = False
                return 'start'
            return None

        if self.state == 'running':
            return None

        if self.state == 'ended':
            if self.manual_start and present:
                self.state = 'running'
                self.plug_at = now
                self.manual_start = False
                return 'start'
            if not present:
                if self.absent_since is None:
                    self.absent_since = now
                elif now - self.absent_since >= self.UNPLUG_DEBOUNCE_S:
                    self.state = 'idle'
                    self.plug_at = None
            else:
                self.absent_since = None
            return None

        if not present:
            self.state = 'idle'
            self.plug_at = None
            return None

        if self.state == 'idle':
            self.state = 'settling'
            self.plug_at = now
            if self.plug_settle <= 0:
                self.state = 'running'
                return 'start'
            return None

        if self.state == 'settling':
            if now - self.plug_at >= self.plug_settle:
                self.state = 'running'
                return 'start'
        return None


# ------------------------------------------------------------------ startup timing line
class StartupTimes(object):
    ORDER = ('settle', 'viewer', 'aastream', 'ver', 'tls', 'sd', 'video', 'picture')

    def __init__(self, plug_at, start_at, front):
        self.base = plug_at if plug_at is not None else start_at
        self.front = 1 if front else 0
        self.marks = {}

    def mark(self, name, now):
        if name not in self.marks:
            self.marks[name] = max(0.0, now - self.base)

    def line(self, end_reason=None):
        parts = ['%s %.1f' % (k, self.marks[k]) for k in self.ORDER if k in self.marks]
        parts.append('front %d' % self.front)
        if end_reason:
            parts.append('end %s' % end_reason)
        return 'startup: ' + ' '.join(parts)
