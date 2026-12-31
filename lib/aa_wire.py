# -*- coding: utf-8 -*-
"""Minimal zero-dependency protobuf wire codec for Android Auto (Python 2.6 and 3).

The head unit ships Python 2.6 with no protobuf library. Rather than pulling a heavy protobuf
runtime onto the car, this module encodes and decodes only the exact OAA message fields used by
g80-app-androidauto. Every encoder and decoder is verified byte-for-byte against the generated
oaa/*_pb2.py descriptors in tests/test_aa_wire.py.
"""
import struct

# ---- framing constants ----------------------------------------------------------------------
F_FIRST = 1
F_LAST = 2
F_CONTROL = 4
F_ENC = 8
MAX_FRAME = 0x4000

# ---- message IDs ----------------------------------------------------------------------------
# Control channel (0) and channel-open on any channel
VERSION_REQUEST = 1
VERSION_RESPONSE = 2
SSL_HANDSHAKE = 3
AUTH_COMPLETE = 4
SD_REQUEST = 5
SD_RESPONSE = 6
CHANNEL_OPEN_REQUEST = 7
CHANNEL_OPEN_RESPONSE = 8
PING_REQUEST = 11
PING_RESPONSE = 12
NAV_FOCUS_REQUEST = 13
NAV_FOCUS_RESPONSE = 14
SHUTDOWN_REQUEST = 15
SHUTDOWN_RESPONSE = 16
VOICE_SESSION_REQUEST = 17
AUDIO_FOCUS_REQUEST = 18
AUDIO_FOCUS_RESPONSE = 19

# AV channels (video, media audio, speech audio, system audio, mic)
AV_MEDIA_TS = 0x0000
AV_MEDIA = 0x0001
AV_SETUP_REQUEST = 0x8000
AV_START = 0x8001
AV_STOP = 0x8002
AV_SETUP_RESPONSE = 0x8003
AV_ACK = 0x8004
AV_INPUT_OPEN_REQUEST = 0x8005
AV_INPUT_OPEN_RESPONSE = 0x8006
VIDEO_FOCUS_REQUEST = 0x8007
VIDEO_FOCUS_INDICATION = 0x8008

# Input channel
INPUT_EVENT = 0x8001
BINDING_REQUEST = 0x8002
BINDING_RESPONSE = 0x8003

# Sensor channel
SENSOR_REQUEST = 0x8001
SENSOR_START_RESPONSE = 0x8002
SENSOR_EVENT = 0x8003

# Navigation status channel
NAV_STATE = 0x8003
NAV_TURN_EVENT = 0x8004
NAV_NOTIFICATION = 0x8006
NAV_DISTANCE_EVENT = 0x8007

# Media playback status channel
MEDIA_PLAYBACK_STATUS = 0x8001
MEDIA_PLAYBACK_METADATA = 0x8003

# Bluetooth channel
BT_PAIRING_REQUEST = 0x8001
BT_PAIRING_RESPONSE = 0x8002

# Our channel numbering (free choice; phone learns them from ServiceDiscoveryResponse)
CH_CONTROL = 0
CH_INPUT = 1
CH_SENSOR = 2
CH_VIDEO = 3
CH_MEDIA = 4
CH_SPEECH = 5
CH_SYSTEM = 6
CH_MIC = 7
CH_NAV = 8
CH_MEDIA_INFO = 9
CH_BLUETOOTH = 10

CH_NAMES = {
    CH_CONTROL: 'control',
    CH_INPUT: 'input',
    CH_SENSOR: 'sensor',
    CH_VIDEO: 'video',
    CH_MEDIA: 'media audio',
    CH_SPEECH: 'speech audio',
    CH_SYSTEM: 'system audio',
    CH_MIC: 'microphone',
    CH_NAV: 'navigation',
    CH_MEDIA_INFO: 'media info',
    CH_BLUETOOTH: 'bluetooth',
}

AUDIO_FORMAT = {
    CH_MEDIA: (48000, 2),
    CH_SPEECH: (16000, 1),
    CH_SYSTEM: (16000, 1),
}
AUDIO_TYPE = {
    CH_MEDIA: 3,   # MEDIA
    CH_SPEECH: 1,  # SPEECH
    CH_SYSTEM: 2,  # SYSTEM
}

SENSOR_NIGHT = 10
SENSOR_DRIVING = 13

# Video resolution enum (oaa.proto.enums.VideoResolution)
VIDEO_RES_MAP = {
    1: (800, 480),
    2: (1280, 720),
    3: (1920, 1080),
}
# Android Auto keycodes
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
KEY_ROTARY = 65536
DEFAULT_KEYCODES = [
    KEY_HOME, KEY_BACK, KEY_DPAD_UP, KEY_DPAD_DOWN, KEY_DPAD_LEFT, KEY_DPAD_RIGHT,
    KEY_DPAD_CENTER, KEY_SEARCH, KEY_PLAY_PAUSE, KEY_NEXT, KEY_PREV, KEY_ROTARY,
]


# ---- wire primitives ------------------------------------------------------------------------
def _varint(v):
    if v < 0:
        v = v & 0xffffffffffffffff
    out = bytearray()
    while True:
        b = v & 0x7f
        v >>= 7
        if v:
            out.append(b | 0x80)
        else:
            out.append(b)
            break
    return bytes(out)


def _tag(field_no, wire_type):
    return _varint((field_no << 3) | wire_type)


def f_varint(field_no, v):
    return _tag(field_no, 0) + _varint(int(v))


def f_bytes(field_no, b):
    if not isinstance(b, bytes):
        b = b.encode('utf-8')
    return _tag(field_no, 2) + _varint(len(b)) + b


def f_str(field_no, s):
    if isinstance(s, bytes):
        b = s
    else:
        b = s.encode('utf-8')
    return _tag(field_no, 2) + _varint(len(b)) + b


def f_msg(field_no, body):
    return _tag(field_no, 2) + _varint(len(body)) + body


def _read_varint(buf, i, end):
    val = 0
    shift = 0
    while i < end:
        b = buf[i]
        i += 1
        val |= (b & 0x7f) << shift
        if not (b & 0x80):
            return val, i
        shift += 7
        if shift > 70:
            raise ValueError('varint overflow')
    raise ValueError('truncated varint')


def _to_s64(v):
    return v - (1 << 64) if v >= (1 << 63) else v


def parse_fields(data):
    """Parse protobuf wire bytes into a dict: field_no -> list of (wire_type, value).
    wire_type 0 -> int (unsigned), 2 -> bytes, 1 -> bytes(8), 5 -> bytes(4).
    """
    buf = bytearray(data)
    i = 0
    end = len(buf)
    out = {}
    while i < end:
        key, i = _read_varint(buf, i, end)
        fno = key >> 3
        wt = key & 7
        if fno == 0:
            raise ValueError('invalid field number 0')
        if wt == 0:
            val, i = _read_varint(buf, i, end)
        elif wt == 2:
            ln, i = _read_varint(buf, i, end)
            if i + ln > end:
                raise ValueError('truncated length-delimited field')
            val = bytes(buf[i:i + ln])
            i += ln
        elif wt == 1:
            if i + 8 > end:
                raise ValueError('truncated fixed64')
            val = bytes(buf[i:i + 8])
            i += 8
        elif wt == 5:
            if i + 4 > end:
                raise ValueError('truncated fixed32')
            val = bytes(buf[i:i + 4])
            i += 4
        else:
            raise ValueError('unsupported wire type %d' % wt)
        out.setdefault(fno, []).append((wt, val))
    return out


def first_int(fields, fno, default=0):
    for wt, v in fields.get(fno, []):
        if wt == 0:
            return v
    return default


def first_s64(fields, fno, default=0):
    for wt, v in fields.get(fno, []):
        if wt == 0:
            return _to_s64(v)
    return default


def first_bytes(fields, fno, default=b''):
    for wt, v in fields.get(fno, []):
        if wt == 2:
            return v
    return default


def first_str(fields, fno, default=u''):
    b = first_bytes(fields, fno, None)
    if b is None:
        return default
    return b.decode('utf-8', 'replace')


def all_ints(fields, fno):
    out = []
    for wt, v in fields.get(fno, []):
        if wt == 0:
            out.append(v)
        elif wt == 2:
            # packed repeated varint
            buf = bytearray(v)
            i = 0
            end = len(buf)
            while i < end:
                val, i = _read_varint(buf, i, end)
                out.append(val)
    return out


def all_bytes(fields, fno):
    return [v for wt, v in fields.get(fno, []) if wt == 2]


def all_strs(fields, fno):
    return [v.decode('utf-8', 'replace') for wt, v in fields.get(fno, []) if wt == 2]


# ---- encoders -------------------------------------------------------------------------------
def enc_auth_complete(status=0):
    return f_varint(1, status)


def enc_channel_open_response(status=0):
    return f_varint(1, status)


def enc_ping_request(timestamp_us):
    return f_varint(1, timestamp_us)


def enc_ping_response(timestamp_us):
    return f_varint(1, timestamp_us)


def enc_shutdown_request(reason=1):
    # ShutdownRequest: field 1 = ShutdownReason (1=QUIT)
    return f_varint(1, reason)


def enc_shutdown_response():
    return b''


def enc_voice_session_request(session_type=1):
    # VoiceSessionNotification: field 1 = VoiceSessionStatus (1=START, 2=STOP)
    return f_varint(1, session_type)


def enc_audio_focus_response(state):
    return f_varint(1, state)


def enc_nav_focus_response(focus_type=2):
    # 1 = native (car), 2 = projected (phone)
    return f_varint(1, focus_type)


def enc_av_setup_response(media_status=2, max_unacked=10, configs=(0,)):
    out = bytearray()
    out += f_varint(1, media_status)
    out += f_varint(2, max_unacked)
    for c in configs:
        out += f_varint(3, c)
    return bytes(out)


def enc_av_media_ack(session_id, ack_count=1):
    return f_varint(1, session_id) + f_varint(2, ack_count)


def enc_av_input_open_response(session=0, value=0):
    return f_varint(1, session) + f_varint(2, value)


def enc_video_focus_indication(focus_mode=1, unrequested=False):
    # focus_mode: 1 = projected, 2 = native
    return f_varint(1, focus_mode) + f_varint(2, 1 if unrequested else 0)


def enc_binding_response(status=0):
    return f_varint(1, status)


def enc_sensor_start_response(status=0):
    return f_varint(1, status)


def enc_sensor_driving_status(status=0):
    return f_msg(13, f_varint(1, status))


def enc_sensor_night_mode(is_night=False):
    return f_msg(10, f_varint(1, 1 if is_night else 0))


def enc_input_touch(timestamp_us, x, y, action, pointer_id=0):
    # action: 0=down, 1=up, 2=move
    loc = f_varint(1, x) + f_varint(2, y) + f_varint(3, pointer_id)
    ev = f_msg(1, loc) + f_varint(2, 0) + f_varint(3, action)
    return f_varint(1, timestamp_us) + f_msg(3, ev)


def enc_input_button(timestamp_us, keycode, is_pressed, meta_state=0, long_press=None):
    btn = f_varint(1, keycode) + f_varint(2, 1 if is_pressed else 0) + f_varint(3, meta_state)
    if long_press is not None:
        btn += f_varint(4, 1 if long_press else 0)
    return f_varint(1, timestamp_us) + f_msg(4, f_msg(1, btn))


def enc_input_rotary(timestamp_us, delta, scan_code=KEY_ROTARY):
    ev = f_varint(1, scan_code) + f_varint(2, int(delta))
    return f_varint(1, timestamp_us) + f_msg(6, f_msg(1, ev))


def enc_bt_pairing_response(already_paired=True, status=0):
    # BluetoothPairingResponse: field 1 = status (Status.Enum, 0=OK), field 2 = already_paired (bool)
    return f_varint(1, status) + f_varint(2, 1 if already_paired else 0)


def enc_service_discovery_response(
    dpi=140,
    video_res=2,
    video_fps=2,
    keycodes=None,
    enable_audio=True,
    enable_mic=True,
    enable_nav=True,
    enable_media_info=True,
    bt_addr=None,
    sw_build='DH.USA.SOP.10.031',
    sw_version='1.0',
):
    """Build ServiceDiscoveryResponse (field numbers match oaa/control/ServiceDiscoveryResponseMessage.proto)."""
    if keycodes is None:
        keycodes = DEFAULT_KEYCODES
    vid_w, vid_h = VIDEO_RES_MAP.get(video_res, (1280, 720))

    def wrap_ch(ch_id, body_fno, body):
        return f_msg(1, f_varint(1, ch_id) + f_msg(body_fno, body))

    out = bytearray()

    # Input channel (descriptor field 4)
    in_body = bytearray()
    for kc in keycodes:
        in_body += f_varint(1, kc)
    in_body += f_msg(2, f_varint(1, vid_w) + f_varint(2, vid_h))
    out += wrap_ch(CH_INPUT, 4, bytes(in_body))

    # Sensor channel (descriptor field 2)
    sens_body = f_msg(1, f_varint(1, SENSOR_DRIVING)) + f_msg(1, f_varint(1, SENSOR_NIGHT))
    out += wrap_ch(CH_SENSOR, 2, sens_body)

    # Video channel (descriptor field 3: AVChannel stream_type=1=VIDEO? Wait: aa_session uses 3!)
    # Verified against aa_session.py and real Pixel 3 (docs/14 section 4.2):
    # AVChannel.stream_type = 3 (H.264), video_configs = field 4:
    # VideoConfig: 1=resolution, 2=fps, 3=margin_width, 4=margin_height, 5=dpi
    vcfg = (f_varint(1, video_res) + f_varint(2, video_fps)
            + f_varint(3, 0) + f_varint(4, 0) + f_varint(5, dpi))
    vid_body = f_varint(1, 3) + f_msg(4, vcfg)
    out += wrap_ch(CH_VIDEO, 3, vid_body)

    # Audio channels (descriptor field 3: AVChannel stream_type=1 (PCM), audio_type=field 2, audio_configs=field 3)
    if enable_audio:
        for ch in (CH_MEDIA, CH_SPEECH, CH_SYSTEM):
            rate, chans = AUDIO_FORMAT[ch]
            acfg = f_varint(1, rate) + f_varint(2, 16) + f_varint(3, chans)
            aud_body = f_varint(1, 1) + f_varint(2, AUDIO_TYPE[ch]) + f_msg(3, acfg)
            out += wrap_ch(ch, 3, aud_body)

    # Microphone input channel (descriptor field 5: AVInputChannel stream_type=1, audio_config=field 2)
    if enable_mic:
        mcfg = f_varint(1, 16000) + f_varint(2, 16) + f_varint(3, 1)
        mic_body = f_varint(1, 1) + f_msg(2, mcfg)
        out += wrap_ch(CH_MIC, 5, mic_body)

    # Navigation status channel (descriptor field 8: NavigationChannel).
    # Note: real Android Auto (Gearhead 18.2 on Pixel 3) rejects type=1 without image_options
    # ("No image options set for image capable instrument cluster"); type=2 is turn-by-turn codes.
    if enable_nav:
        nav_body = f_varint(1, 1000) + f_varint(2, 2)
        out += wrap_ch(CH_NAV, 8, nav_body)

    # Media playback info channel (descriptor field 9: empty MediaInfoChannel)
    if enable_media_info:
        out += wrap_ch(CH_MEDIA_INFO, 9, b'')

    # Bluetooth channel (descriptor field 6: adapter_address=1, supported_pairing_methods=2 (NUMERIC_COMPARISON=4))
    if bt_addr:
        bt_body = f_str(1, bt_addr) + f_varint(2, 4)
        out += wrap_ch(CH_BLUETOOTH, 6, bt_body)

    # Head-unit metadata (fields 2..11 of ServiceDiscoveryResponse)
    out += f_str(2, 'Genesis G80')
    out += f_str(3, 'G80 DH')
    out += f_str(4, '2017')
    out += f_str(5, 'G80DH-0001')
    out += f_varint(6, 0)                      # driver_position = LEFT
    out += f_str(7, 'Hyundai Mobis')
    out += f_str(8, 'DHAVN')
    out += f_str(9, sw_build)
    out += f_str(10, sw_version)
    out += f_varint(11, 0)                     # can_play_native_media_during_vr = false
    return bytes(out)


# ---- decoders -------------------------------------------------------------------------------
def dec_sd_request(body):
    f = parse_fields(body)
    return {
        'device_name': first_str(f, 4, u''),
        'device_brand': first_str(f, 5, u''),
    }


def _zigzag_dec(v):
    return (v >> 1) ^ -(v & 1)


def dec_channel_open_request(body):
    f = parse_fields(body)
    return {'priority': _zigzag_dec(first_int(f, 1)), 'channel_id': first_int(f, 2)}


def dec_ping(body):
    f = parse_fields(body)
    return first_int(f, 1)


def dec_audio_focus_request(body):
    f = parse_fields(body)
    return first_int(f, 1)


def dec_nav_focus_request(body):
    f = parse_fields(body)
    return first_int(f, 1)


def dec_shutdown_request(body):
    f = parse_fields(body)
    return first_int(f, 1)


def dec_av_setup_request(body):
    f = parse_fields(body)
    return first_int(f, 1)


def dec_av_start(body):
    f = parse_fields(body)
    return {'session': first_s64(f, 1), 'config': first_int(f, 2)}


def dec_av_input_open_request(body):
    f = parse_fields(body)
    return {
        'open': bool(first_int(f, 1)),
        'anc': bool(first_int(f, 2)),
        'ec': bool(first_int(f, 3)),
        'max_unacked': first_int(f, 4),
    }


def dec_video_focus_request(body):
    f = parse_fields(body)
    return {'focus_mode': first_int(f, 2), 'focus_reason': first_int(f, 3)}


def dec_binding_request(body):
    f = parse_fields(body)
    return all_ints(f, 1)


def dec_sensor_request(body):
    f = parse_fields(body)
    return {'sensor_type': first_int(f, 1), 'refresh_interval': first_s64(f, 2)}


def dec_nav_state(body):
    f = parse_fields(body)
    return first_int(f, 1)


def dec_nav_turn_event(body):
    """Legacy 0x8004 NavigationTurnEvent."""
    f = parse_fields(body)
    return {
        'road_name': first_str(f, 1, u''),
        'maneuver_type': first_int(f, 2),
        'turn_direction': first_int(f, 3),
        'distance_meters': first_s64(f, 5),
        'distance_unit': first_int(f, 6),
    }


def dec_nav_notification(body):
    """Modern 0x8006 NavigationNotification."""
    f = parse_fields(body)
    steps = []
    for raw_step in all_bytes(f, 1):
        sf = parse_fields(raw_step)
        man = None
        mb = first_bytes(sf, 1, None)
        if mb is not None:
            mf = parse_fields(mb)
            man = {
                'type': first_int(mf, 1),
                'roundabout_exit': first_int(mf, 2),
                'roundabout_angle': first_s64(mf, 3),
            }
        instr = u''
        ib = first_bytes(sf, 2, None)
        if ib is not None:
            instr = first_str(parse_fields(ib), 1, u'')
        roads = []
        rb = first_bytes(sf, 4, None)
        if rb is not None:
            roads = all_strs(parse_fields(rb), 1)
        steps.append({'maneuver': man, 'instruction': instr, 'roads': roads})
    dests = []
    for raw_d in all_bytes(f, 2):
        df = parse_fields(raw_d)
        addr = first_str(df, 1, u'')
        if addr:
            dests.append(addr)
    return {'steps': steps, 'destinations': dests}


def _dec_turn_distance(raw):
    df = parse_fields(raw)
    return {
        'value': first_s64(df, 1),
        'text': first_str(df, 2, u''),
        'unit': first_int(df, 3),
    }


def dec_nav_distance_event(body):
    """0x8007 NavigationNextTurnDistanceEvent."""
    f = parse_fields(body)
    out = {'step_distance': None, 'time_to_step_s': None,
           'dest_distance': None, 'time_to_dest_s': None, 'eta': u'', 'current_road': u''}
    sb = first_bytes(f, 1, None)
    if sb is not None:
        sf = parse_fields(sb)
        db = first_bytes(sf, 1, None)
        if db is not None:
            out['step_distance'] = _dec_turn_distance(db)
        if 2 in sf:
            out['time_to_step_s'] = first_s64(sf, 2)
    dests = all_bytes(f, 2)
    if dests:
        df = parse_fields(dests[0])
        db = first_bytes(df, 1, None)
        if db is not None:
            out['dest_distance'] = _dec_turn_distance(db)
        out['eta'] = first_str(df, 2, u'')
        if 3 in df:
            out['time_to_dest_s'] = first_s64(df, 3)
    cb = first_bytes(f, 3, None)
    if cb is not None:
        out['current_road'] = first_str(parse_fields(cb), 1, u'')
    return out


def dec_media_status(body):
    f = parse_fields(body)
    return {
        'state': first_int(f, 1),       # 1=STOPPED, 2=PLAYING, 3=PAUSED, 4=ERROR
        'source_app': first_str(f, 2, u''),
        'position_s': first_int(f, 3),
    }


def dec_media_metadata(body):
    f = parse_fields(body)
    return {
        'title': first_str(f, 1, u''),
        'artist': first_str(f, 2, u''),
        'album': first_str(f, 3, u''),
    }


def dec_bt_pairing_request(body):
    f = parse_fields(body)
    return {'phone_address': first_str(f, 1, u''), 'pairing_method': first_int(f, 2)}


def dec_input_event(body):
    """Only used by tests / mock checks."""
    f = parse_fields(body)
    out = {'timestamp': first_int(f, 1)}
    tb = first_bytes(f, 3, None)
    if tb is not None:
        tf = parse_fields(tb)
        locs = []
        for lb in all_bytes(tf, 1):
            lf = parse_fields(lb)
            locs.append((first_int(lf, 1), first_int(lf, 2), first_int(lf, 3)))
        out['touch'] = {'action': first_int(tf, 3), 'index': first_int(tf, 2), 'locs': locs}
    bb = first_bytes(f, 4, None)
    if bb is not None:
        bf = parse_fields(bb)
        btns = []
        for eb in all_bytes(bf, 1):
            ef = parse_fields(eb)
            btns.append((first_int(ef, 1), bool(first_int(ef, 2)), first_int(ef, 3)))
        out['buttons'] = btns
    rb = first_bytes(f, 6, None)
    if rb is not None:
        rf = parse_fields(rb)
        rels = []
        for eb in all_bytes(rf, 1):
            ef = parse_fields(eb)
            rels.append((first_int(ef, 1), first_s64(ef, 2)))
        out['rel'] = rels
    return out


# ---- stream framing helpers (for tests and Python helpers) ----------------------------------
def frame_pack(ch, flags, mid, body=b''):
    payload = struct.pack('>H', mid) + body
    return struct.pack('>BBH', ch, flags, len(payload)) + payload
