# -*- coding: utf-8 -*-
"""Android Auto turn-by-turn navigation -> G80 HUD / cluster relay (CAN 0x115 / 0x123 / 0x506).

Reuses the car-proven Genesis G80 CAN frame format documented in g80-app-carplay/docs/43:
  - 0x115 (HU_CLU_PE_02, DLC 8): maneuver kind byte 0, turn angle byte 3, distance + unit bytes 4-5
  - 0x506 (trip remaining): distance and h:mm remaining
  - CAN-TP F0 street text via optional meego D-Bus helper

Translates Android Auto ManeuverType (0..50) and DistanceDisplayUnit (1..7) from
NavigationNotification (0x8006), legacy NavigationTurnEvent (0x8004), NavigationState (0x8003),
and NavigationNextTurnDistanceEvent (0x8007).
"""
import ctypes
import os
import socket
import struct
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
for _p in (os.path.join(_HERE, 'lib'), _HERE):
    if _p not in sys.path:
        sys.path.insert(0, _p)
import aa_clock  # noqa: E402,F401

# Car-proven 0x115 (HU_CLU_PE_02) frame shapes from g80-app-carplay/cp_hud.py FRAMES_CAR (docs/43):
# (near_b0, near_b3, far_b0)
IDLE_FRAME = b'\x08\x00\x00\x00\x00\x0A\x00\xF0'
NEAR_M = 488.0
FRAMES_CAR = {
    'straight':     (0x0D, 0x00, None),
    'left':         (0x0D, 0x24, 0x46),
    'right':        (0x0D, 0x0C, 0x43),
    'slight-left':  (0x0D, 0x2A, None),
    'slight-right': (0x0D, 0x06, None),
    'sharp-left':   (0x0D, 0x1E, 0x46),
    'sharp-right':  (0x0D, 0x12, 0x43),
    'u-turn':       (0x1F, 0x24, 0x46),
    'keep-left':    (0x0D, 0x2A, None),
    'keep-right':   (0x0D, 0x06, None),
    'exit-left':    (0x0D, 0x2A, None),
    'exit-right':   (0x11, 0x0C, None),
    'roundabout':   (0x20, 0x0C, None),
    'arrive':       (0x70, 0x00, 0x70),
    'arrive-left':  (0x72, 0x00, 0x72),
    'arrive-right': (0x70, 0x00, 0x70),
}
UNIT_BYTE = {'m': 0x00, 'km': 0x10, 'mi': 0x20, 'ft': 0x30}

# Android Auto ManeuverType enum (oaa/navigation/ManeuverTypeEnum.proto) -> HUD kind
AA_MANEUVER_KIND = {
    0: 'straight',    # UNKNOWN
    1: 'straight',    # DEPART
    2: 'straight',    # NAME_CHANGE
    3: 'slight-left', # KEEP_LEFT
    4: 'slight-right',# KEEP_RIGHT
    5: 'slight-left',
    6: 'slight-right',
    7: 'left',
    8: 'right',
    9: 'sharp-left',
    10: 'sharp-right',
    11: 'u-turn',
    12: 'u-turn',
    13: 'slight-left',
    14: 'slight-right',
    15: 'left',
    16: 'right',
    17: 'sharp-left',
    18: 'sharp-right',
    19: 'u-turn',
    20: 'u-turn',
    21: 'exit-left',
    22: 'exit-right',
    23: 'exit-left',
    24: 'exit-right',
    25: 'slight-left',
    26: 'slight-right',
    27: 'slight-left',
    28: 'slight-right',
    29: 'straight',
    32: 'roundabout',
    33: 'roundabout',
    34: 'roundabout',
    35: 'roundabout',
    36: 'straight',
    39: 'arrive',
    40: 'arrive',
    41: 'arrive',
    42: 'arrive',
    43: 'roundabout',
    44: 'roundabout',
    45: 'roundabout',
    46: 'roundabout',
}

# DistanceDisplayUnit -> meters multiplier
_UNIT_TO_M = {
    1: 1.0,        # METERS
    2: 1000.0,     # KILOMETERS
    3: 100.0,      # KILOMETERS_P1 (tenths)
    4: 1609.344,   # MILES
    5: 160.9344,   # MILES_P1 (tenths)
    6: 0.3048,     # FEET
    7: 0.9144,     # YARDS
}


def distance_to_meters(val, unit):
    mult = _UNIT_TO_M.get(unit, 1.0)
    return max(0.0, float(val) * mult)


def encode_0x115(kind, meters, metric=False):
    """Build 8-byte 0x115 (HU_CLU_PE_02) frame matching CarPlay's car-proven layout (cp_hud.py)."""
    sh = FRAMES_CAR.get(kind)
    if sh is None:
        return IDLE_FRAME
    near_b0, near_b3, far_b0 = sh
    dest = near_b0 in (0x70, 0x72)
    far = (meters > NEAR_M) and (far_b0 is not None) and (not dest)
    b = bytearray(8)
    b[0] = far_b0 if far else near_b0
    b[3] = 0x00 if (far or dest) else (near_b3 & 0xFF)
    bar = 0xA if (far or dest) else max(0, min(0xA, int(round((meters / NEAR_M) * 0xA))))
    if metric:
        if meters >= 1000.0:
            km = meters / 1000.0
            value = int(km)
            tenths = int(round((km - value) * 10.0))
            unit = UNIT_BYTE['km']
        else:
            value = max(10, int(round(meters)))
            tenths = 0
            unit = UNIT_BYTE['m']
    else:
        miles = meters / 1609.344
        if miles >= 0.2:
            value = int(miles)
            tenths = int(round((miles - value) * 10.0))
            if tenths >= 10:
                value += 1
                tenths = 0
            unit = UNIT_BYTE['mi']
        else:
            value = max(10, int(round(meters / 0.3048)))
            tenths = 0
            unit = UNIT_BYTE['ft']
    value = max(0, min(0xFFFF, value))
    b[4] = (value >> 8) & 0xFF
    b[5] = value & 0xFF
    b[6] = unit
    b[7] = ((bar & 0xF) << 4) | (tenths & 0xF)
    return bytes(b)


class _CanSock(object):
    """Tiny SocketCAN raw sender using ctypes (works on Python 2.6 without AF_CAN constant)."""
    PF_CAN = 29
    CAN_RAW = 1

    def __init__(self, iface='can0'):
        self.fd = -1
        if not sys.platform.startswith('linux'):
            return
        try:
            import fcntl
            libc = ctypes.CDLL('libc.so.6', use_errno=True)
            fd = libc.socket(self.PF_CAN, socket.SOCK_RAW, self.CAN_RAW)
            if fd < 0:
                return
            ifreq = struct.pack('16sI12x', iface.encode('ascii'), 0)
            res = fcntl.ioctl(fd, 0x8933, ifreq)   # SIOCGIFINDEX
            ifidx = struct.unpack('16sI12x', res)[1]
            addr = struct.pack('=HI8x', self.PF_CAN, ifidx)
            if libc.bind(fd, addr, len(addr)) < 0:
                os.close(fd)
                return
            self.fd = fd
        except Exception:
            self.fd = -1

    def send(self, can_id, data):
        if self.fd < 0:
            return False
        d = bytes(data)[:8].ljust(8, b'\x00')
        frame = struct.pack('=IB3x8s', int(can_id), len(data) if len(data) <= 8 else 8, d)
        try:
            return os.write(self.fd, frame) == len(frame)
        except OSError:
            return False

    def close(self):
        if self.fd >= 0:
            try:
                os.close(self.fd)
            except OSError:
                pass
            self.fd = -1


class HudRelay(object):
    def __init__(self, enabled=True, metric=False, log=None, sender=None):
        self.enabled = bool(enabled)
        self.metric = bool(metric)
        self.log = log or (lambda s: None)
        self.can = sender if sender is not None else (_CanSock('can0') if self.enabled else None)
        self.active = False
        self.kind = 'none'
        self.street = u''
        self.dist_m = 0.0
        self.last_frame = None

    def on_nav_state(self, state):
        # 1 = ACTIVE, 3 = REROUTING; 0 = UNAVAILABLE, 2 = INACTIVE
        if state in (1, 3):
            self.active = True
        else:
            self.active = False
            self.kind = 'none'
            self.street = u''
            self.dist_m = 0.0
            self._emit()

    def on_notification(self, notif):
        steps = notif.get('steps') or []
        if not steps:
            return
        st = steps[0]
        man = st.get('maneuver') or {}
        self.kind = AA_MANEUVER_KIND.get(man.get('type', 0), 'straight')
        roads = st.get('roads') or []
        self.street = roads[0] if roads else (st.get('instruction') or u'')
        self.active = True
        self._emit()

    def on_turn_event(self, ev):
        self.kind = AA_MANEUVER_KIND.get(ev.get('maneuver_type', 0), 'straight')
        self.street = ev.get('road_name') or u''
        self.dist_m = distance_to_meters(ev.get('distance_meters', 0), ev.get('distance_unit', 1))
        self.active = True
        self._emit()

    def on_distance(self, ev):
        sd = ev.get('step_distance')
        if sd:
            self.dist_m = distance_to_meters(sd.get('value', 0), sd.get('unit', 1))
        if ev.get('current_road') and not self.street:
            self.street = ev['current_road']
        if self.active:
            self._emit()

    def clear(self):
        self.active = False
        self.kind = 'none'
        self.street = u''
        self.dist_m = 0.0
        self._emit(force=True)

    def _emit(self, force=False):
        if not self.enabled or self.can is None:
            return
        frame = encode_0x115(self.kind if self.active else 'none', self.dist_m, self.metric)
        if force or frame != self.last_frame:
            self.last_frame = frame
            self.can.send(0x115, frame)

    def close(self):
        if self.active:
            self.clear()
        if self.can is not None and hasattr(self.can, 'close'):
            self.can.close()
