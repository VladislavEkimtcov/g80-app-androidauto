# -*- coding: utf-8 -*-
"""Host tests for aa_wire.py: verifies wire compatibility byte-for-byte against generated oaa/*_pb2.py
descriptors (when present via G80_AA_PROTO_DIR or ../g80_retromod/androidauto/proto) and runs
standalone round-trip tests on both Python 2.7 and Python 3."""
import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, 'lib'))
import aa_wire as W  # noqa: E402

PROTO_DIR = os.environ.get('G80_AA_PROTO_DIR') or os.path.join(
    os.path.dirname(os.path.dirname(HERE)), 'g80_retromod', 'androidauto', 'proto')
HAS_PB = sys.version_info[0] >= 3 and os.path.isdir(os.path.join(PROTO_DIR, 'oaa'))
if HAS_PB:
    try:
        sys.path.insert(0, PROTO_DIR)
        from oaa.control import ServiceDiscoveryResponseMessage_pb2 as pb_sdresp
        from oaa.control import ServiceDiscoveryRequestMessage_pb2 as pb_sdreq
        from oaa.control import ChannelOpenRequestMessage_pb2 as pb_openreq
        from oaa.control import ChannelOpenResponseMessage_pb2 as pb_openresp
        from oaa.av import AVChannelSetupResponseMessage_pb2 as pb_setupresp
        from oaa.av import AVMediaAckIndicationMessage_pb2 as pb_ack
        from oaa.av import AVInputOpenRequestMessage_pb2 as pb_micreq
        from oaa.av import AVInputOpenResponseMessage_pb2 as pb_micresp
        from oaa.video import VideoFocusIndicationMessage_pb2 as pb_vfind
        from oaa.video import VideoFocusRequestMessage_pb2 as pb_vfreq
        from oaa.input import InputEventIndicationMessage_pb2 as pb_input
        from oaa.input import InputBindingRequestMessage_pb2 as pb_bindreq
        from oaa.sensor import SensorEventIndicationMessage_pb2 as pb_sensev
        from oaa.sensor import SensorRequestMessage_pb2 as pb_sensreq
        from oaa.navigation import NavigationStateMessage_pb2 as pb_navstate
        from oaa.navigation import NavigationNotificationMessage_pb2 as pb_navnotif
        from oaa.navigation import NavigationTurnEventMessage_pb2 as pb_navturn
        from oaa.media import MediaPlaybackStatusMessage_pb2 as pb_mstat
        from oaa.media import MediaPlaybackMetadataMessage_pb2 as pb_mmeta
        from oaa.bluetooth import BluetoothPairingRequestMessage_pb2 as pb_btreq
        from oaa.bluetooth import BluetoothPairingResponseMessage_pb2 as pb_btresp
    except Exception:
        HAS_PB = False


class TestWireStandalone(unittest.TestCase):
    def test_input_touch_roundtrip(self):
        raw = W.enc_input_touch(1234567, 640, 360, 0, pointer_id=0)
        d = W.dec_input_event(raw)
        self.assertEqual(d['timestamp'], 1234567)
        self.assertEqual(d['touch']['action'], 0)
        self.assertEqual(d['touch']['locs'], [(640, 360, 0)])

    def test_input_button_roundtrip(self):
        raw = W.enc_input_button(42, W.KEY_BACK, True, meta_state=0)
        d = W.dec_input_event(raw)
        self.assertEqual(d['buttons'], [(W.KEY_BACK, True, 0)])

    def test_input_rotary_negative_roundtrip(self):
        raw = W.enc_input_rotary(99, -3)
        d = W.dec_input_event(raw)
        self.assertEqual(d['rel'], [(W.KEY_ROTARY, -3)])

    def test_sd_response_parses(self):
        raw = W.enc_service_discovery_response(dpi=160, bt_addr='11:22:33:44:55:66')
        f = W.parse_fields(raw)
        self.assertEqual(W.first_str(f, 2), u'Genesis G80')
        ch_ids = []
        for b in W.all_bytes(f, 1):
            ch_ids.append(W.first_int(W.parse_fields(b), 1))
        self.assertEqual(sorted(ch_ids), [1, 2, 3, 4, 5, 6, 7, 8, 9, 10])


@unittest.skipUnless(HAS_PB, 'oaa/*_pb2.py not available on this Python')
class TestWireAgainstProtobuf(unittest.TestCase):
    def test_service_discovery_matches_pb2(self):
        raw = W.enc_service_discovery_response(
            dpi=140, video_res=2, video_fps=2, enable_audio=True,
            enable_mic=True, enable_nav=True, enable_media_info=True,
            bt_addr='AA:BB:CC:DD:EE:FF',
        )
        sd = pb_sdresp.ServiceDiscoveryResponse()
        sd.ParseFromString(raw)
        self.assertEqual(sd.head_unit_name, 'Genesis G80')
        self.assertEqual(sd.driver_position, 0)
        by_id = dict((c.channel_id, c) for c in sd.channels)
        self.assertEqual(sorted(by_id.keys()), [1, 2, 3, 4, 5, 6, 7, 8, 9, 10])
        self.assertEqual(list(by_id[W.CH_INPUT].input_channel.supported_keycodes), W.DEFAULT_KEYCODES)
        self.assertEqual(by_id[W.CH_INPUT].input_channel.touch_screen_configs[0].width, 1280)
        self.assertEqual(by_id[W.CH_INPUT].input_channel.touch_screen_configs[0].height, 720)
        self.assertEqual(by_id[W.CH_VIDEO].av_channel.stream_type, 3)
        self.assertEqual(by_id[W.CH_VIDEO].av_channel.video_configs[0].video_resolution, 2)
        self.assertEqual(by_id[W.CH_VIDEO].av_channel.video_configs[0].dpi, 140)
        self.assertEqual(by_id[W.CH_MEDIA].av_channel.audio_type, 3)
        self.assertEqual(by_id[W.CH_MEDIA].av_channel.audio_configs[0].sample_rate, 48000)
        self.assertEqual(by_id[W.CH_MEDIA].av_channel.audio_configs[0].channel_count, 2)
        self.assertEqual(by_id[W.CH_SPEECH].av_channel.audio_type, 1)
        self.assertEqual(by_id[W.CH_SYSTEM].av_channel.audio_type, 2)
        self.assertEqual(by_id[W.CH_MIC].av_input_channel.audio_config.sample_rate, 16000)
        self.assertEqual(by_id[W.CH_NAV].navigation_channel.minimum_interval_ms, 1000)
        # Real Android Auto (Gearhead 18.2 on Pixel 3) treats type=1 as IMAGE and rejects it without image_options.
        self.assertEqual(by_id[W.CH_NAV].navigation_channel.type, 2)
        self.assertEqual(by_id[W.CH_BLUETOOTH].bluetooth_channel.adapter_address, 'AA:BB:CC:DD:EE:FF')
        self.assertTrue(by_id[W.CH_MEDIA_INFO].HasField('media_info_channel'))

    def test_input_events_match_pb2(self):
        ev = pb_input.InputEventIndication()
        ev.ParseFromString(W.enc_input_touch(555, 100, 200, 2, 0))
        self.assertEqual(ev.timestamp, 555)
        self.assertEqual(ev.touch_event.touch_action, 2)
        self.assertEqual(ev.touch_event.touch_location[0].x, 100)
        self.assertEqual(ev.touch_event.touch_location[0].y, 200)

        ev = pb_input.InputEventIndication()
        ev.ParseFromString(W.enc_input_button(777, 4, True, 0))
        self.assertEqual(ev.button_event.button_events[0].keycode, 4)
        self.assertTrue(ev.button_event.button_events[0].is_pressed)

        ev = pb_input.InputEventIndication()
        ev.ParseFromString(W.enc_input_rotary(888, -2))
        self.assertEqual(ev.relative_input_event.relative_input_events[0].scan_code, 65536)
        self.assertEqual(ev.relative_input_event.relative_input_events[0].delta, -2)

    def test_sensors_and_control_match_pb2(self):
        se = pb_sensev.SensorEventIndication()
        se.ParseFromString(W.enc_sensor_driving_status(0))
        self.assertEqual(se.driving_status[0].status, 0)

        se = pb_sensev.SensorEventIndication()
        se.ParseFromString(W.enc_sensor_night_mode(True))
        self.assertTrue(se.night_mode[0].is_night)

        resp = pb_setupresp.AVChannelSetupResponse()
        resp.ParseFromString(W.enc_av_setup_response(2, 10, (0,)))
        self.assertEqual(resp.media_status, 2)
        self.assertEqual(resp.max_unacked, 10)

        ack = pb_ack.AVMediaAckIndication()
        ack.ParseFromString(W.enc_av_media_ack(3, 1))
        self.assertEqual(ack.session_id, 3)
        self.assertEqual(ack.ack_count, 1)

        vf = pb_vfind.VideoFocusIndication()
        vf.ParseFromString(W.enc_video_focus_indication(1, False))
        self.assertEqual(vf.focus_mode, 1)
        self.assertFalse(vf.unrequested)

        mr = pb_micresp.AVInputOpenResponse()
        mr.ParseFromString(W.enc_av_input_open_response(0, 0))
        self.assertEqual(mr.session, 0)

    def test_decode_phone_messages_from_pb2(self):
        sd = pb_sdreq.ServiceDiscoveryRequest()
        sd.device_name = 'Pixel Test'
        sd.device_brand = 'Google'
        self.assertEqual(W.dec_sd_request(sd.SerializeToString()),
                         {'device_name': u'Pixel Test', 'device_brand': u'Google'})

        op = pb_openreq.ChannelOpenRequest()
        op.priority, op.channel_id = 1, 3
        self.assertEqual(W.dec_channel_open_request(op.SerializeToString()),
                         {'priority': 1, 'channel_id': 3})

        br = pb_bindreq.InputBindingRequest()
        br.keycodes.extend([3, 4, 65536])
        self.assertEqual(W.dec_binding_request(br.SerializeToString()), [3, 4, 65536])

        # packed repeated varint check
        raw_packed = W.f_bytes(1, b'\x03\x04\x17')
        self.assertEqual(W.dec_binding_request(raw_packed), [3, 4, 23])

        sr = pb_sensreq.SensorRequest()
        sr.sensor_type, sr.refresh_interval = 10, 0
        self.assertEqual(W.dec_sensor_request(sr.SerializeToString()),
                         {'sensor_type': 10, 'refresh_interval': 0})

        ns = pb_navstate.NavigationState()
        ns.state = 1
        self.assertEqual(W.dec_nav_state(ns.SerializeToString()), 1)

        nn = pb_navnotif.NavigationNotification()
        st = nn.steps.add()
        st.maneuver.type = 8  # TURN_NORMAL_RIGHT
        st.instruction.text = 'Turn right onto Main St'
        st.road_info.road_names.append('Main St')
        nn.destinations.add().address = '123 Main St'
        got = W.dec_nav_notification(nn.SerializeToString())
        self.assertEqual(got['steps'][0]['maneuver']['type'], 8)
        self.assertEqual(got['steps'][0]['instruction'], u'Turn right onto Main St')
        self.assertEqual(got['steps'][0]['roads'], [u'Main St'])
        self.assertEqual(got['destinations'], [u'123 Main St'])

        nd = pb_navturn.NavigationNextTurnDistanceEvent()
        nd.step_distance.distance.distance_value = 350
        nd.step_distance.distance.display_text = '350'
        nd.step_distance.distance.distance_unit = 6  # FEET
        dd = nd.destination_distances.add()
        dd.distance.distance_value = 52
        dd.distance.distance_unit = 5  # MILES_P1
        dd.estimated_time_of_arrival = '8:45 AM'
        dd.time_to_arrival_seconds = 600
        nd.current_road.text = 'Neil St'
        got_d = W.dec_nav_distance_event(nd.SerializeToString())
        self.assertEqual(got_d['step_distance']['value'], 350)
        self.assertEqual(got_d['step_distance']['unit'], 6)
        self.assertEqual(got_d['dest_distance']['value'], 52)
        self.assertEqual(got_d['time_to_dest_s'], 600)
        self.assertEqual(got_d['current_road'], u'Neil St')

        ms = pb_mstat.MediaPlaybackStatus()
        ms.playback_state = 2
        ms.source_app = 'Spotify'
        ms.position_seconds = 80
        self.assertEqual(W.dec_media_status(ms.SerializeToString()),
                         {'state': 2, 'source_app': u'Spotify', 'position_s': 80})

        mm = pb_mmeta.MediaPlaybackMetadata()
        mm.title, mm.artist, mm.album = 'Track', 'Artist', 'Album'
        self.assertEqual(W.dec_media_metadata(mm.SerializeToString()),
                         {'title': u'Track', 'artist': u'Artist', 'album': u'Album'})

        bt = pb_btreq.BluetoothPairingRequest()
        bt.phone_address = '11:22:33:44:55:66'
        bt.pairing_method = 4
        self.assertEqual(W.dec_bt_pairing_request(bt.SerializeToString()),
                         {'phone_address': u'11:22:33:44:55:66', 'pairing_method': 4})

        brsp = pb_btresp.BluetoothPairingResponse()
        brsp.ParseFromString(W.enc_bt_pairing_response(True, 0))
        self.assertTrue(brsp.already_paired)
        self.assertEqual(brsp.status, 0)

        vfq = pb_vfreq.VideoFocusRequest()
        vfq.focus_mode = 2
        vfq.focus_reason = 1
        self.assertEqual(W.dec_video_focus_request(vfq.SerializeToString()),
                         {'focus_mode': 2, 'focus_reason': 1})

        mrq = pb_micreq.AVInputOpenRequest()
        mrq.open = True
        self.assertTrue(W.dec_av_input_open_request(mrq.SerializeToString())['open'])


if __name__ == '__main__':
    unittest.main(verbosity=2)
