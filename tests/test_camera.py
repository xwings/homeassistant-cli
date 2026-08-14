import datetime
import importlib.util
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock


SCRIPT = Path(__file__).resolve().parents[1] / 'scripts' / 'homeassistant-cli.py'
SPEC = importlib.util.spec_from_file_location('homeassistant_cli', str(SCRIPT))
CLI = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(CLI)


class CameraSourceTests(unittest.TestCase):
    def test_xiaomi_motion_playlist_is_event_cache(self):
        state = {
            'attributes': {
                'supported_features': 0,
                'motion_video_time': '2026-08-13 21:06:36',
                'stream_address': (
                    'https://business.smartcamera.api.io.mi.com/'
                    'common/app/m3u8?secret=must-not-be-reported'
                ),
            },
        }

        result = CLI.classify_camera_source(state)

        self.assertEqual(result['source_kind'], 'event_cache')
        self.assertFalse(result['capture_allowed'])

    def test_verified_home_assistant_stream_is_live(self):
        state = {'attributes': {'supported_features': 2}}

        result = CLI.classify_camera_source(state)

        self.assertEqual(result['source_kind'], 'live')
        self.assertTrue(result['capture_allowed'])

    def test_stream_feature_with_motion_metadata_is_event_cache(self):
        state = {
            'attributes': {
                'supported_features': 2,
                'motion_video_time': '2026-08-13 21:06:36',
                'motion_video_type': 'Pass',
            },
        }

        result = CLI.classify_camera_source(state)

        self.assertEqual(result['source_kind'], 'event_cache')
        self.assertFalse(result['capture_allowed'])

    def test_xiaomi_motion_camera_feature_is_not_live(self):
        state = {
            'attributes': {
                'supported_features': 2,
                'entity_class': 'MotionCameraEntity',
                'parent_entity_id': 'camera.front_door',
            },
        }

        result = CLI.classify_camera_source(state)

        self.assertEqual(result['source_kind'], 'event_cache')
        self.assertFalse(result['capture_allowed'])

    def test_motion_metadata_does_not_hide_other_verified_live_camera(self):
        state = {
            'attributes': {
                'supported_features': 2,
                'motion_video_time': '2026-08-13 21:06:36',
                'stream_address': 'rtsp://camera.local/live',
            },
        }

        result = CLI.classify_camera_source(state)

        self.assertEqual(result['source_kind'], 'live')
        self.assertTrue(result['capture_allowed'])

    def test_service_qualified_xiaomi_stream_address_is_live(self):
        state = {
            'attributes': {
                'supported_features': 2,
                'motion_video_time': '2026-08-13 21:06:36',
                'camera_stream_for_google_home.stream_address': (
                    'https://camera-live.example/stream.m3u8'
                ),
            },
        }

        result = CLI.classify_camera_source(state)

        self.assertEqual(result['source_kind'], 'live')
        self.assertTrue(result['capture_allowed'])

    def test_service_qualified_xiaomi_event_address_is_not_live(self):
        state = {
            'attributes': {
                'supported_features': 2,
                'camera_stream.stream_address': (
                    'https://business.smartcamera.api.io.mi.com/'
                    'common/app/m3u8?secret=stream-secret'
                ),
            },
        }

        result = CLI.classify_camera_source(state)

        self.assertEqual(result['source_kind'], 'event_cache')
        self.assertFalse(result['capture_allowed'])

    def test_explicit_live_input_does_not_receive_home_assistant_token(self):
        url, headers = CLI.camera_stream_input(
            'http://homeassistant.local:8123',
            'home-assistant-secret',
            'camera.front_door',
            'rtsp://camera.local/live',
        )

        self.assertEqual(url, 'rtsp://camera.local/live')
        self.assertIsNone(headers)

    def test_unverified_camera_fails_closed(self):
        result = CLI.classify_camera_source({'attributes': {'supported_features': 0}})

        self.assertEqual(result['source_kind'], 'unverified')
        self.assertFalse(result['capture_allowed'])

    def test_source_report_does_not_leak_camera_credentials(self):
        state = {
            'entity_id': 'camera.front_door',
            'state': 'idle',
            'attributes': {
                'access_token': 'camera-secret',
                'stream_address': (
                    'https://business.smartcamera.api.io.mi.com/'
                    'common/app/m3u8?secret=stream-secret'
                ),
                'motion_video_time': '2026-08-13 21:06:36',
                'motion_video_type': 'Pass',
            },
        }

        report = CLI.camera_source_report(state)
        encoded = CLI.json.dumps(report)

        self.assertNotIn('camera-secret', encoded)
        self.assertNotIn('stream-secret', encoded)
        self.assertEqual(report['event_type'], 'Pass')

    @mock.patch.object(CLI, 'refresh_camera_state')
    def test_motion_camera_capture_resolves_verified_live_parent(self, refresh):
        motion_state = {
            'entity_id': 'camera.front_door_motion_event',
            'attributes': {
                'supported_features': 2,
                'entity_class': 'MotionCameraEntity',
                'parent_entity_id': 'camera.front_door',
            },
        }
        parent_state = {
            'entity_id': 'camera.front_door',
            'attributes': {'supported_features': 2},
        }
        refresh.return_value = parent_state

        state, report = CLI.resolve_camera_capture_source(
            'http://homeassistant.local:8123', 'token', motion_state
        )

        refresh.assert_called_once_with(
            'http://homeassistant.local:8123', 'token', 'camera.front_door'
        )
        self.assertIs(state, parent_state)
        self.assertTrue(report['capture_allowed'])
        self.assertEqual(
            report['resolved_from_entity_id'],
            'camera.front_door_motion_event',
        )

    @mock.patch.object(CLI, 'refresh_camera_state')
    def test_motion_camera_does_not_resolve_event_backed_parent(self, refresh):
        motion_state = {
            'entity_id': 'camera.front_door_motion_event',
            'attributes': {
                'supported_features': 2,
                'entity_class': 'MotionCameraEntity',
                'parent_entity_id': 'camera.front_door',
            },
        }
        refresh.return_value = {
            'entity_id': 'camera.front_door',
            'attributes': {
                'supported_features': 2,
                'motion_video_time': '2026-08-13 21:06:36',
            },
        }

        state, report = CLI.resolve_camera_capture_source(
            'http://homeassistant.local:8123', 'token', motion_state
        )

        self.assertIs(state, motion_state)
        self.assertFalse(report['capture_allowed'])
        self.assertEqual(report['live_candidate_source_kind'], 'event_cache')

    def test_existing_capture_is_never_overwritten(self):
        with tempfile.TemporaryDirectory() as directory:
            output = os.path.join(directory, 'capture.mp4')
            with open(output, 'wb') as handle:
                handle.write(b'old capture')

            with self.assertRaises(RuntimeError):
                CLI.require_new_output_path(output)

            with open(output, 'rb') as handle:
                self.assertEqual(handle.read(), b'old capture')


HK = datetime.timezone(datetime.timedelta(hours=8))


def state_with_alert(raw_time, event_type='PeopleMotion'):
    return {
        'entity_id': 'camera.living_room',
        'state': 'idle',
        'attributes': {
            'supported_features': 0,
            'motion_video_time': raw_time,
            'motion_video_type': event_type,
        },
    }


def local_time_offset_by(seconds):
    """Build a naive HA-local timestamp `seconds` in the past."""
    moment = datetime.datetime.now(HK) - datetime.timedelta(seconds=seconds)
    return moment.strftime('%Y-%m-%d %H:%M:%S')


class AlertFreshnessTests(unittest.TestCase):
    def test_recent_alert_is_fresh(self):
        report = CLI.alert_freshness(state_with_alert(local_time_offset_by(300)), HK)

        self.assertTrue(report['event_is_fresh'])
        self.assertEqual(report['age_confidence'], 'resolved')
        self.assertAlmostEqual(report['event_age_seconds'], 300, delta=30)
        self.assertEqual(report['event_type'], 'PeopleMotion')

    def test_alert_older_than_window_is_not_fresh(self):
        report = CLI.alert_freshness(state_with_alert(local_time_offset_by(1800)), HK)

        self.assertFalse(report['event_is_fresh'])
        self.assertEqual(report['age_confidence'], 'resolved')
        self.assertGreater(report['event_age_seconds'], 900)

    def test_alert_exactly_at_window_edge_is_fresh(self):
        report = CLI.alert_freshness(
            state_with_alert(local_time_offset_by(890)), HK, max_age_seconds=900
        )

        self.assertTrue(report['event_is_fresh'])

    def test_custom_window_is_honoured(self):
        state = state_with_alert(local_time_offset_by(400))

        self.assertTrue(CLI.alert_freshness(state, HK, 900)['event_is_fresh'])
        self.assertFalse(CLI.alert_freshness(state, HK, 120)['event_is_fresh'])

    def test_fractional_seconds_timestamp_parses(self):
        moment = datetime.datetime.now(HK) - datetime.timedelta(seconds=120)
        raw = moment.strftime('%Y-%m-%d %H:%M:%S.%f')

        report = CLI.alert_freshness(state_with_alert(raw), HK)

        self.assertTrue(report['event_is_fresh'])
        self.assertAlmostEqual(report['event_age_seconds'], 120, delta=30)

    def test_unresolvable_timezone_fails_closed(self):
        """A naive timestamp with no timezone must never be reported as fresh."""
        report = CLI.alert_freshness(state_with_alert(local_time_offset_by(60)), None)

        self.assertFalse(report['event_is_fresh'])
        self.assertEqual(report['age_confidence'], 'unresolved')
        self.assertNotIn('event_age_seconds', report)

    def test_unparseable_timestamp_fails_closed(self):
        report = CLI.alert_freshness(state_with_alert('not-a-timestamp'), HK)

        self.assertFalse(report['event_is_fresh'])
        self.assertEqual(report['age_confidence'], 'unresolved')

    def test_missing_alert_is_reported_as_no_event(self):
        report = CLI.alert_freshness({'attributes': {'supported_features': 0}}, HK)

        self.assertFalse(report['event_is_fresh'])
        self.assertEqual(report['age_confidence'], 'no_event')

    def test_future_timestamp_fails_closed(self):
        report = CLI.alert_freshness(state_with_alert(local_time_offset_by(-3600)), HK)

        self.assertFalse(report['event_is_fresh'])
        self.assertEqual(report['age_confidence'], 'clock_skew')

    def test_small_clock_skew_still_counts_as_fresh(self):
        report = CLI.alert_freshness(state_with_alert(local_time_offset_by(-30)), HK)

        self.assertTrue(report['event_is_fresh'])
        self.assertEqual(report['age_confidence'], 'resolved')

    def test_timestamp_with_explicit_offset_ignores_fallback_timezone(self):
        moment = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(seconds=60)
        wrong_tz = datetime.timezone(datetime.timedelta(hours=-5))

        report = CLI.alert_freshness(state_with_alert(moment.isoformat()), wrong_tz)

        self.assertTrue(report['event_is_fresh'])
        self.assertAlmostEqual(report['event_age_seconds'], 60, delta=30)

    def test_source_report_includes_freshness_without_leaking_secrets(self):
        state = state_with_alert(local_time_offset_by(120))
        state['attributes']['access_token'] = 'camera-secret'
        state['attributes']['stream_address'] = (
            'https://business.smartcamera.api.io.mi.com/common/app/m3u8?secret=nope'
        )

        report = CLI.camera_source_report(state, HK)
        encoded = CLI.json.dumps(report)

        self.assertEqual(report['source_kind'], 'event_cache')
        self.assertFalse(report['capture_allowed'])
        self.assertTrue(report['event_is_fresh'])
        self.assertNotIn('camera-secret', encoded)
        self.assertNotIn('nope', encoded)

    def test_fresh_alert_never_makes_capture_allowed(self):
        """Freshness is metadata only; it must not unlock a cached source."""
        report = CLI.camera_source_report(state_with_alert(local_time_offset_by(5)), HK)

        self.assertTrue(report['event_is_fresh'])
        self.assertFalse(report['capture_allowed'])


XIAOMI_EVENT_URL = (
    'https://business.smartcamera.api.io.mi.com/common/app/m3u8?secret=stream-secret'
)

PLAYLIST = (
    '#EXTM3U\n'
    '#EXT-X-VERSION:7\n'
    '#EXT-X-KEY:METHOD=AES-128,URI="https://key.example/key?k=secret",IV=0xABCD\n'
    '#EXTINF:1.2\n'
    'https://seg.example/common/app/play/v1/file.mp4?a=1\n'
    '#EXTINF:4.2\n'
    'https://seg.example/common/app/play/v1/video?a=2\n'
    '#EXT-X-ENDLIST\n'
)


class EventClipTests(unittest.TestCase):
    def test_event_clip_address_finds_alert_recording(self):
        state = {'attributes': {'stream_address': XIAOMI_EVENT_URL}}

        self.assertEqual(CLI.event_clip_address(state), XIAOMI_EVENT_URL)

    def test_event_clip_address_ignores_a_live_source(self):
        state = {'attributes': {'stream_address': 'rtsp://camera.local/live'}}

        self.assertIsNone(CLI.event_clip_address(state))

    def test_event_clip_address_absent_when_no_stream(self):
        self.assertIsNone(CLI.event_clip_address({'attributes': {}}))

    @mock.patch.object(CLI.urllib.request, 'urlopen')
    def test_playlist_parsing_extracts_key_and_segments(self, urlopen):
        urlopen.return_value.__enter__.return_value.read.return_value = PLAYLIST.encode()

        key_line, segments = CLI.fetch_event_playlist(XIAOMI_EVENT_URL)

        self.assertIn('METHOD=AES-128', key_line)
        self.assertEqual(len(segments), 2)
        self.assertEqual(segments[0][0], '1.2')
        self.assertTrue(segments[1][1].endswith('video?a=2'))

    @mock.patch.object(CLI.urllib.request, 'urlopen')
    def test_playlist_without_segments_is_an_error(self, urlopen):
        urlopen.return_value.__enter__.return_value.read.return_value = b'#EXTM3U\n'

        with self.assertRaises(RuntimeError):
            CLI.fetch_event_playlist(XIAOMI_EVENT_URL)

    @mock.patch.object(CLI.urllib.request, 'urlopen')
    def test_oversized_playlist_is_refused(self, urlopen):
        body = '#EXTM3U\n' + ''.join(
            f'#EXTINF:1.0\nhttps://seg.example/s{i}.mp4\n'
            for i in range(CLI.MAX_EVENT_SEGMENTS + 1)
        )
        urlopen.return_value.__enter__.return_value.read.return_value = body.encode()

        with self.assertRaises(RuntimeError):
            CLI.fetch_event_playlist(XIAOMI_EVENT_URL)

    @mock.patch.object(CLI.urllib.request, 'urlopen')
    def test_unreachable_playlist_raises_without_leaking_the_url(self, urlopen):
        urlopen.side_effect = CLI.urllib.error.URLError('boom')

        with self.assertRaises(RuntimeError) as caught:
            CLI.fetch_event_playlist(XIAOMI_EVENT_URL)

        self.assertNotIn('stream-secret', str(caught.exception))


class HlsCompatFlagTests(unittest.TestCase):
    def setUp(self):
        CLI.hls_compat_flags._cache = None

    def tearDown(self):
        CLI.hls_compat_flags._cache = None

    @mock.patch.object(CLI.subprocess, 'run')
    @mock.patch.object(CLI.shutil, 'which', return_value='/usr/bin/ffmpeg')
    def test_supported_options_are_included(self, which, run):
        run.return_value = mock.Mock(
            stdout=b'-allowed_extensions x -allowed_segment_extensions y '
                   b'-extension_picky z'
        )

        flags = CLI.hls_compat_flags()

        self.assertIn('-allowed_extensions', flags)
        self.assertIn('-allowed_segment_extensions', flags)
        self.assertIn('-extension_picky', flags)
        self.assertIn('-protocol_whitelist', flags)

    @mock.patch.object(CLI.subprocess, 'run')
    @mock.patch.object(CLI.shutil, 'which', return_value='/usr/bin/ffmpeg')
    def test_unsupported_options_are_omitted(self, which, run):
        """An older ffmpeg must not be handed options it will reject."""
        run.return_value = mock.Mock(stdout=b'-allowed_extensions x')

        flags = CLI.hls_compat_flags()

        self.assertIn('-allowed_extensions', flags)
        self.assertNotIn('-allowed_segment_extensions', flags)
        self.assertNotIn('-extension_picky', flags)


class TimezoneResolutionTests(unittest.TestCase):
    def setUp(self):
        CLI._TIMEZONE_CACHE.clear()

    def tearDown(self):
        CLI._TIMEZONE_CACHE.clear()

    @mock.patch.object(CLI, 'try_api_request')
    def test_timezone_comes_from_home_assistant_config(self, request):
        request.return_value = {'time_zone': 'Asia/Hong_Kong'}

        tzinfo = CLI.resolve_ha_timezone('http://ha.local', 'token')

        moment = datetime.datetime(2026, 8, 14, 12, 0, tzinfo=tzinfo)
        self.assertEqual(moment.utcoffset(), datetime.timedelta(hours=8))

    @mock.patch.object(CLI, 'try_api_request')
    def test_falls_back_to_template_offset(self, request):
        def responses(server, token, path, method='GET', data=None):
            if path == '/api/config':
                return {'time_zone': 'Not/A_Real_Zone'}
            return 28800.0

        request.side_effect = responses

        tzinfo = CLI.resolve_ha_timezone('http://ha.local', 'token')

        self.assertEqual(
            datetime.datetime(2026, 8, 14, tzinfo=tzinfo).utcoffset(),
            datetime.timedelta(hours=8),
        )

    @mock.patch.object(CLI, 'try_api_request')
    def test_unreachable_home_assistant_yields_no_timezone(self, request):
        request.return_value = None

        self.assertIsNone(CLI.resolve_ha_timezone('http://ha.local', 'token'))

    @mock.patch.object(CLI, 'try_api_request')
    def test_timezone_is_cached_per_server(self, request):
        request.return_value = {'time_zone': 'Asia/Hong_Kong'}

        CLI.resolve_ha_timezone('http://ha.local', 'token')
        CLI.resolve_ha_timezone('http://ha.local', 'token')

        self.assertEqual(request.call_count, 1)


if __name__ == '__main__':
    unittest.main()
