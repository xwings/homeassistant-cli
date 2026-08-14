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


if __name__ == '__main__':
    unittest.main()
