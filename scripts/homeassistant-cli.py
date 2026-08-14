#!/usr/bin/env python3
"""Home Assistant CLI - Control smart home devices via the Home Assistant REST API."""

import argparse
from datetime import datetime, timedelta, timezone
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.request
import urllib.error
import uuid
from urllib.parse import urlencode, urlparse


def get_config(args):
    """Get server URL and token from args or environment variables."""
    server = getattr(args, 'server', None) or os.environ.get('HA_URL')
    token = getattr(args, 'token', None) or os.environ.get('HA_TOKEN')
    if not server:
        print("Error: Server URL required. Use --server or set HA_URL env var.", file=sys.stderr)
        sys.exit(1)
    if not token:
        print("Error: Token required. Use --token or set HA_TOKEN env var.", file=sys.stderr)
        sys.exit(1)
    return server.rstrip('/'), token


def api_request(server, token, path, method='GET', data=None):
    """Make an API request to Home Assistant."""
    url = f"{server}{path}"
    headers = {
        'Authorization': f'Bearer {token}',
        'Content-Type': 'application/json',
    }
    body = json.dumps(data).encode() if data is not None else None
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req) as resp:
            content = resp.read().decode()
            if content:
                return json.loads(content)
            return None
    except urllib.error.HTTPError as e:
        error_body = e.read().decode() if e.fp else ''
        print(f"Error: HTTP {e.code} - {e.reason}", file=sys.stderr)
        if error_body:
            try:
                print(json.dumps(json.loads(error_body), indent=2), file=sys.stderr)
            except json.JSONDecodeError:
                print(error_body, file=sys.stderr)
        sys.exit(1)
    except urllib.error.URLError as e:
        print(f"Error: Could not connect to {server} - {e.reason}", file=sys.stderr)
        sys.exit(1)


def try_api_request(server, token, path, method='GET', data=None):
    """Best-effort API request that returns None instead of exiting on failure."""
    url = f"{server}{path}"
    headers = {
        'Authorization': f'Bearer {token}',
        'Content-Type': 'application/json',
    }
    body = json.dumps(data).encode() if data is not None else None
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            content = resp.read().decode()
    except (urllib.error.URLError, OSError):
        return None
    if not content:
        return None
    try:
        return json.loads(content)
    except json.JSONDecodeError:
        return content.strip()


def call_service(server, token, domain, service, data):
    """Call a Home Assistant service."""
    result = api_request(server, token, f"/api/services/{domain}/{service}", method='POST', data=data)
    if result:
        print(json.dumps(result, indent=2))
    else:
        print("OK")


def print_json(data):
    """Print data as formatted JSON."""
    print(json.dumps(data, indent=2))


def utc_now_iso():
    """Return a portable ISO-8601 UTC timestamp."""
    return datetime.now(timezone.utc).isoformat().replace('+00:00', 'Z')


DEFAULT_ALERT_MAX_AGE_SECONDS = 900

# Alert clips are re-encoded for portability: these cameras emit HEVC at up to
# 4K with a frame rate that varies between segments, which many players reject.
DEFAULT_CLIP_MAX_WIDTH = 1280
MAX_EVENT_SEGMENTS = 60

# Tolerance for small clock differences between Home Assistant and this host.
# An alert dated further into the future than this is not trusted.
MAX_CLOCK_SKEW_SECONDS = 300

EVENT_TIME_FORMATS = (
    '%Y-%m-%d %H:%M:%S.%f',
    '%Y-%m-%d %H:%M:%S',
    '%Y-%m-%dT%H:%M:%S.%f',
    '%Y-%m-%dT%H:%M:%S',
)

_TIMEZONE_CACHE = {}


def resolve_ha_timezone(server, token):
    """Resolve the timezone Home Assistant uses for naive device timestamps.

    Xiaomi/Mi Home reports `motion_video_time` as a local wall-clock string with
    no offset, so an alert's age cannot be computed without this.
    """
    if server in _TIMEZONE_CACHE:
        return _TIMEZONE_CACHE[server]

    resolved = None
    config = try_api_request(server, token, '/api/config')
    zone_name = (config or {}).get('time_zone') if isinstance(config, dict) else None
    if zone_name:
        try:
            from zoneinfo import ZoneInfo
            resolved = ZoneInfo(zone_name)
        except Exception:
            resolved = None

    if resolved is None:
        # Fallback for hosts without zoneinfo: ask Home Assistant for its own
        # current UTC offset. Accurate except across a DST transition.
        offset = try_api_request(
            server, token, '/api/template', method='POST',
            data={'template': '{{ now().utcoffset().total_seconds() }}'},
        )
        try:
            resolved = timezone(timedelta(seconds=float(offset)))
        except (TypeError, ValueError):
            resolved = None

    _TIMEZONE_CACHE[server] = resolved
    return resolved


def parse_event_timestamp(raw, tzinfo):
    """Parse a device alert timestamp, attaching HA's timezone when it is naive."""
    if not isinstance(raw, str) or not raw.strip():
        return None
    text = raw.strip()
    parsed = None
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        for fmt in EVENT_TIME_FORMATS:
            try:
                parsed = datetime.strptime(text, fmt)
                break
            except ValueError:
                continue
    if parsed is None:
        return None
    if parsed.tzinfo is None:
        if tzinfo is None:
            return None
        parsed = parsed.replace(tzinfo=tzinfo)
    return parsed


def alert_freshness(state, tzinfo=None,
                    max_age_seconds=DEFAULT_ALERT_MAX_AGE_SECONDS):
    """Report how old a camera's latest motion-alert recording is.

    Fails closed: an alert whose age cannot be established is never fresh, so a
    caller filtering on `event_is_fresh` can never resurface stale footage.
    """
    attrs = state.get('attributes') or {}
    report = {
        'max_age_seconds': max_age_seconds,
        'event_is_fresh': False,
    }
    if attrs.get('motion_video_type'):
        report['event_type'] = attrs.get('motion_video_type')

    raw = attrs.get('motion_video_time')
    if not raw:
        report['age_confidence'] = 'no_event'
        report['event_freshness_reason'] = (
            'Home Assistant reports no motion-alert recording for this camera.'
        )
        return report

    report['event_time_reported'] = raw
    event_time = parse_event_timestamp(raw, tzinfo)
    if event_time is None:
        report['age_confidence'] = 'unresolved'
        report['event_freshness_reason'] = (
            'Could not resolve the alert timestamp to an absolute time; '
            'treating it as stale.'
        )
        return report

    age = (datetime.now(timezone.utc) - event_time).total_seconds()
    report['event_time_utc'] = (
        event_time.astimezone(timezone.utc).isoformat().replace('+00:00', 'Z')
    )
    report['event_age_seconds'] = round(age, 3)

    if age < -MAX_CLOCK_SKEW_SECONDS:
        report['age_confidence'] = 'clock_skew'
        report['event_freshness_reason'] = (
            'Alert timestamp is in the future; treating it as stale.'
        )
        return report

    report['age_confidence'] = 'resolved'
    report['event_is_fresh'] = age <= max_age_seconds
    if report['event_is_fresh']:
        report['event_freshness_reason'] = (
            f'Alert recorded {int(max(age, 0))}s ago, '
            f'within the {max_age_seconds}s window.'
        )
    else:
        report['event_freshness_reason'] = (
            f'Alert recorded {int(age)}s ago, '
            f'older than the {max_age_seconds}s window.'
        )
    return report


def classify_camera_source(state):
    """Classify whether a camera entity exposes current or recorded media."""
    attrs = state.get('attributes') or {}
    stream_addresses = []
    for key, value in attrs.items():
        if (key == 'stream_address' or key.endswith('.stream_address')) \
                and isinstance(value, str) and value.strip():
            stream_addresses.append((key, value.strip()))

    event_stream_found = any(
        is_xiaomi_event_stream_address(address)
        for _, address in stream_addresses
    )
    motion_entity = str(attrs.get('entity_class') or '').lower() \
        == 'motioncameraentity'
    motion_metadata = any(
        attrs.get(key) not in (None, '')
        for key in ('motion_video_time', 'motion_video_type', 'motion_video_latest')
    )
    explicit_live_stream = any(
        is_explicit_live_stream_address(key, address)
        for key, address in stream_addresses
    )

    # Xiaomi MIoT's MotionCameraEntity advertises CameraEntityFeature.STREAM,
    # but its stream_source() deliberately returns the latest alert recording.
    # Some versions expose only the motion metadata, not the event URL.
    if event_stream_found or motion_entity or (motion_metadata and not explicit_live_stream):
        return {
            'source_kind': 'event_cache',
            'capture_allowed': False,
            'reason': 'Camera media is backed by recorded motion-event footage.',
        }

    # Home Assistant's CameraEntityFeature.STREAM bit is 2. A camera that does
    # not explicitly advertise it is not safe to describe as a live source.
    try:
        supported_features = int(attrs.get('supported_features') or 0)
    except (TypeError, ValueError):
        supported_features = 0
    if supported_features & 2:
        return {
            'source_kind': 'live',
            'capture_allowed': True,
            'reason': 'Camera explicitly advertises Home Assistant live-stream support.',
        }

    return {
        'source_kind': 'unverified',
        'capture_allowed': False,
        'reason': 'Home Assistant does not expose a verifiable live stream for this entity.',
    }


def is_xiaomi_event_stream_address(address):
    """Return whether an address is a known Xiaomi alert-recording endpoint."""
    parsed = urlparse(address)
    stream_host = (parsed.hostname or '').lower()
    stream_path = (parsed.path or '').lower()
    return (
        (
            stream_host == 'smartcamera.api.io.mi.com'
            or stream_host.endswith('.smartcamera.api.io.mi.com')
        )
        and ('/common/app/m3u8' in stream_path or '/alarm/' in stream_path)
    )


def is_explicit_live_stream_address(attribute, address):
    """Recognize a source address that is distinct from motion-event media."""
    if is_xiaomi_event_stream_address(address):
        return False
    parsed = urlparse(address)
    if parsed.scheme.lower() in ('rtsp', 'rtsps', 'rtmp', 'rtmps'):
        return True
    # Xiaomi MIoT live actions use a service-qualified property such as
    # camera_stream_for_google_home.stream_address. Its event camera uses the
    # unqualified stream_address attribute instead.
    return attribute != 'stream_address' and attribute.endswith('.stream_address')


def verified_live_stream_address(state):
    """Return an explicit live address without including it in command output."""
    attrs = state.get('attributes') or {}
    for key, value in attrs.items():
        if (key == 'stream_address' or key.endswith('.stream_address')) \
                and isinstance(value, str) and value.strip() \
                and is_explicit_live_stream_address(key, value.strip()):
            return value.strip()
    return None


def live_parent_entity_id(state):
    """Return an integration-declared parent that may provide the live view."""
    attrs = state.get('attributes') or {}
    if str(attrs.get('entity_class') or '').lower() != 'motioncameraentity':
        return None
    parent = attrs.get('parent_entity_id')
    if isinstance(parent, str) and parent.startswith('camera.'):
        return parent
    return None


def camera_source_report(state, tzinfo=None,
                         max_age_seconds=DEFAULT_ALERT_MAX_AGE_SECONDS):
    """Build a redacted camera-source report suitable for automation."""
    attrs = state.get('attributes') or {}
    report = {
        'entity_id': state.get('entity_id'),
        'state': state.get('state'),
        'friendly_name': attrs.get('friendly_name'),
        'inspected_at': utc_now_iso(),
    }
    report.update(classify_camera_source(state))
    report.update(alert_freshness(state, tzinfo, max_age_seconds))
    parent_entity_id = live_parent_entity_id(state)
    if parent_entity_id:
        report['live_candidate_entity_id'] = parent_entity_id
    return report


def resolve_camera_capture_source(server, token, state, tzinfo=None,
                                  max_age_seconds=DEFAULT_ALERT_MAX_AGE_SECONDS):
    """Use a declared live parent instead of a Xiaomi motion-event subcamera."""
    report = camera_source_report(state, tzinfo, max_age_seconds)
    if report['capture_allowed']:
        return state, report

    parent_entity_id = live_parent_entity_id(state)
    if not parent_entity_id:
        return state, report

    parent_state = refresh_camera_state(server, token, parent_entity_id)
    parent_report = camera_source_report(parent_state, tzinfo, max_age_seconds)
    if not parent_report['capture_allowed']:
        report['live_candidate_source_kind'] = parent_report['source_kind']
        report['live_candidate_reason'] = parent_report['reason']
        return state, report

    parent_report['resolved_from_entity_id'] = state.get('entity_id')
    return parent_state, parent_report


def refresh_camera_state(server, token, entity_id):
    """Ask Home Assistant to refresh an entity before inspecting its source."""
    api_request(
        server,
        token,
        '/api/services/homeassistant/update_entity',
        method='POST',
        data={'entity_id': entity_id},
    )
    return api_request(server, token, f"/api/states/{entity_id}")


def require_new_output_path(output):
    """Validate an output path without ever overwriting an older capture."""
    output = os.path.abspath(output)
    parent = os.path.dirname(output)
    if not os.path.isdir(parent):
        raise RuntimeError(f"Output directory does not exist: {parent}")
    if os.path.lexists(output):
        raise RuntimeError(f"Refusing to overwrite existing capture: {output}")
    return output


def publish_new_capture(temporary, output):
    """Atomically publish a capture only when the output name is still unused."""
    try:
        os.link(temporary, output)
    except FileExistsError:
        raise RuntimeError(f"Refusing to overwrite existing capture: {output}")
    except OSError as exc:
        raise RuntimeError(f"Could not publish camera capture: {exc}")
    try:
        os.unlink(temporary)
    except OSError as exc:
        raise RuntimeError(f"Camera capture was published but cleanup failed: {exc}")


def camera_stream_input(server, token, entity_id, stream_address=None):
    """Build an ffmpeg input for an explicit source or Home Assistant proxy."""
    if stream_address:
        return stream_address, None
    query = urlencode({'_ha_cli_nonce': uuid.uuid4().hex})
    url = f"{server}/api/camera_proxy_stream/{entity_id}?{query}"
    headers = (
        f"Authorization: Bearer {token}\r\n"
        "Cache-Control: no-cache, no-store, max-age=0\r\n"
        "Pragma: no-cache\r\n"
    )
    return url, headers


def hls_compat_flags():
    """Flags letting ffmpeg read Xiaomi HLS segments that lack a file extension.

    Probed rather than assumed, because option names differ across ffmpeg builds.
    """
    if hls_compat_flags._cache is not None:
        return list(hls_compat_flags._cache)
    ffmpeg = shutil.which('ffmpeg')
    supported = ''
    if ffmpeg:
        try:
            probe = subprocess.run(
                [ffmpeg, '-hide_banner', '-h', 'demuxer=hls'],
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=30,
            )
            supported = probe.stdout.decode('utf-8', 'replace')
        except (OSError, subprocess.TimeoutExpired):
            supported = ''
    flags = ['-protocol_whitelist', 'file,http,https,tcp,tls,crypto']
    for option, value in (('allowed_extensions', 'ALL'),
                          ('allowed_segment_extensions', 'ALL'),
                          ('extension_picky', '0')):
        if f'-{option}' in supported:
            flags.extend([f'-{option}', value])
    hls_compat_flags._cache = flags
    return list(flags)


hls_compat_flags._cache = None


def fetch_event_playlist(address):
    """Download and parse a Xiaomi alert playlist into its key line and segments."""
    request = urllib.request.Request(address, headers={'User-Agent': 'okhttp'})
    try:
        with urllib.request.urlopen(request, timeout=30) as resp:
            body = resp.read().decode('utf-8', 'replace')
    except (urllib.error.URLError, OSError):
        raise RuntimeError('Could not download the alert recording playlist.')

    key_match = re.search(r'#EXT-X-KEY:([^\n]+)', body)
    segments = re.findall(r'#EXTINF:([\d.]+)\s*\n(https?://\S+)', body)
    if not segments:
        raise RuntimeError('Alert recording playlist contained no media segments.')
    if len(segments) > MAX_EVENT_SEGMENTS:
        raise RuntimeError(
            f'Alert recording has {len(segments)} segments, '
            f'more than the {MAX_EVENT_SEGMENTS} allowed.'
        )
    key_line = key_match.group(1).strip() if key_match else None
    return key_line, [(duration, url) for duration, url in segments]


def write_event_clip(address, output, max_width=DEFAULT_CLIP_MAX_WIDTH,
                     include_audio=True):
    """Assemble the camera's latest motion-alert recording into one file.

    Each Xiaomi segment is a standalone MP4 with its own moov atom, so ffmpeg
    cannot read the playlist in one pass -- it silently stops after the first
    segment. Segments are therefore pulled individually, then concatenated and
    re-encoded once to H.264/AAC, which also normalizes the variable frame rate
    these cameras emit between segments.
    """
    ffmpeg = shutil.which('ffmpeg')
    if not ffmpeg:
        raise RuntimeError('ffmpeg is required for alert clip capture.')

    key_line, segments = fetch_event_playlist(address)
    playlist_duration = sum(float(duration) for duration, _ in segments)
    flags = hls_compat_flags()
    workspace = tempfile.mkdtemp(prefix='.ha-camera-', dir=os.path.dirname(output))
    suffix = os.path.splitext(output)[1] or '.mp4'
    temporary = os.path.join(
        os.path.dirname(output), f".ha-camera-{uuid.uuid4().hex}{suffix}"
    )
    try:
        parts = []
        for index, (duration, segment_url) in enumerate(segments):
            playlist_path = os.path.join(workspace, f'segment-{index}.m3u8')
            with open(playlist_path, 'w') as handle:
                handle.write('#EXTM3U\n#EXT-X-VERSION:7\n#EXT-X-TARGETDURATION:35\n')
                handle.write(f'#EXT-X-MEDIA-SEQUENCE:{index}\n')
                if key_line:
                    handle.write(f'#EXT-X-KEY:{key_line}\n')
                handle.write(f'#EXTINF:{duration}\n{segment_url}\n#EXT-X-ENDLIST\n')
            part = os.path.join(workspace, f'segment-{index}.mp4')
            try:
                result = subprocess.run(
                    [ffmpeg, '-nostdin', '-hide_banner', '-loglevel', 'error']
                    + flags + ['-i', playlist_path, '-c', 'copy', '-y', part],
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=120,
                )
            except subprocess.TimeoutExpired:
                raise RuntimeError(f'Alert segment {index} timed out.')
            if result.returncode == 0 and os.path.exists(part) \
                    and os.path.getsize(part) > 1024:
                parts.append(part)

        if not parts:
            raise RuntimeError('No alert segments could be downloaded.')

        concat_list = os.path.join(workspace, 'segments.txt')
        with open(concat_list, 'w') as handle:
            for part in parts:
                handle.write("file '%s'\n" % part.replace("'", r"'\''"))

        command = [
            ffmpeg, '-nostdin', '-hide_banner', '-loglevel', 'error',
            '-fflags', '+genpts', '-f', 'concat', '-safe', '0', '-i', concat_list,
            '-vf', f'scale={max_width}:-2:force_original_aspect_ratio=decrease,fps=15',
            '-c:v', 'libx264', '-preset', 'veryfast', '-crf', '26',
            '-pix_fmt', 'yuv420p',
        ]
        command.extend(['-an'] if not include_audio else ['-c:a', 'aac', '-b:a', '64k'])
        command.extend(['-movflags', '+faststart', '-y', temporary])
        try:
            result = subprocess.run(
                command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=300
            )
        except subprocess.TimeoutExpired:
            raise RuntimeError('Alert clip assembly timed out.')
        if result.returncode != 0:
            raise RuntimeError('Alert clip assembly failed.')
        if not os.path.exists(temporary) or os.path.getsize(temporary) < 4096:
            raise RuntimeError('Alert clip was empty or unexpectedly small.')

        publish_new_capture(temporary, output)
        return {
            'segments_downloaded': len(parts),
            'segments_total': len(segments),
            'playlist_duration_seconds': round(playlist_duration, 3),
        }
    finally:
        shutil.rmtree(workspace, ignore_errors=True)
        if os.path.exists(temporary):
            try:
                os.unlink(temporary)
            except OSError:
                pass


def write_live_snapshot(server, token, entity_id, output, stream_address=None):
    """Extract one frame from a camera that passed live-source validation."""
    ffmpeg = shutil.which('ffmpeg')
    if not ffmpeg:
        raise RuntimeError('ffmpeg is required for camera snapshot capture.')
    suffix = os.path.splitext(output)[1] or '.jpg'
    temporary = os.path.join(
        os.path.dirname(output), f".ha-camera-{uuid.uuid4().hex}{suffix}"
    )
    url, headers = camera_stream_input(server, token, entity_id, stream_address)
    command = [
        ffmpeg, '-nostdin', '-hide_banner', '-loglevel', 'error',
    ]
    if headers:
        command.extend(['-headers', headers])
    command.extend([
        '-i', url, '-frames:v', '1', '-q:v', '2', '-y', temporary,
    ])
    try:
        try:
            result = subprocess.run(
                command,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=30,
            )
        except subprocess.TimeoutExpired:
            raise RuntimeError('Current snapshot timed out.')
        if result.returncode != 0:
            raise RuntimeError('Current snapshot failed.')
        if not os.path.exists(temporary) or os.path.getsize(temporary) < 1024:
            raise RuntimeError('Current snapshot was empty or unexpectedly small.')
        publish_new_capture(temporary, output)
    finally:
        if os.path.exists(temporary):
            try:
                os.unlink(temporary)
            except OSError:
                pass


def write_live_recording(server, token, entity_id, output, duration,
                         stream_address=None):
    """Record a camera stream after it passed source validation."""
    ffmpeg = shutil.which('ffmpeg')
    if not ffmpeg:
        raise RuntimeError('ffmpeg is required for camera video capture.')
    suffix = os.path.splitext(output)[1] or '.mp4'
    temporary = os.path.join(
        os.path.dirname(output), f".ha-camera-{uuid.uuid4().hex}{suffix}"
    )
    url, headers = camera_stream_input(server, token, entity_id, stream_address)
    command = [
        ffmpeg, '-nostdin', '-hide_banner', '-loglevel', 'error',
    ]
    if headers:
        command.extend(['-headers', headers])
    command.extend([
        '-i', url, '-t', str(duration), '-an',
        '-c:v', 'libx264', '-preset', 'veryfast', '-pix_fmt', 'yuv420p',
        '-movflags', '+faststart', '-y', temporary,
    ])
    try:
        try:
            result = subprocess.run(
                command,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=duration + 30,
            )
        except subprocess.TimeoutExpired:
            raise RuntimeError('Live recording timed out.')
        if result.returncode != 0:
            raise RuntimeError('Live recording failed.')
        if not os.path.exists(temporary) or os.path.getsize(temporary) < 4096:
            raise RuntimeError('Live recording was empty or unexpectedly small.')
        publish_new_capture(temporary, output)
    finally:
        if os.path.exists(temporary):
            try:
                os.unlink(temporary)
            except OSError:
                pass


# --- Command handlers ---

def cmd_check(args):
    server, token = get_config(args)
    url = f"{server}/api/"
    headers = {'Authorization': f'Bearer {token}'}
    req = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(req) as resp:
            print(f"OK - HTTP {resp.status}")
            content = resp.read().decode()
            if content:
                print_json(json.loads(content))
    except urllib.error.HTTPError as e:
        print(f"Error: HTTP {e.code} - {e.reason}", file=sys.stderr)
        sys.exit(1)
    except urllib.error.URLError as e:
        print(f"Error: Could not connect - {e.reason}", file=sys.stderr)
        sys.exit(1)


def cmd_entities(args):
    server, token = get_config(args)
    states = api_request(server, token, "/api/states")
    for entity in sorted(states, key=lambda e: e['entity_id']):
        eid = entity['entity_id']
        if args.domain and not eid.startswith(f"{args.domain}."):
            continue
        if args.domain == 'sensor':
            unit = entity.get('attributes', {}).get('unit_of_measurement', '')
            print(f"{eid}: {entity['state']} {unit}".strip())
        else:
            print(f"{eid}: {entity['state']}")


def cmd_state(args):
    server, token = get_config(args)
    result = api_request(server, token, f"/api/states/{args.entity_id}")
    print_json(result)


def camera_entity_ids(server, token):
    """List every camera entity Home Assistant exposes."""
    states = api_request(server, token, "/api/states") or []
    return sorted(
        entity['entity_id'] for entity in states
        if str(entity.get('entity_id', '')).startswith('camera.')
    )


def event_clip_address(state):
    """Return the alert-recording address for a camera, if it exposes one."""
    attrs = state.get('attributes') or {}
    for key, value in attrs.items():
        if (key == 'stream_address' or key.endswith('.stream_address')) \
                and isinstance(value, str) and value.strip() \
                and is_xiaomi_event_stream_address(value.strip()):
            return value.strip()
    return None


def cmd_camera_event_clip(server, token, entity_id, args, max_age):
    """Download the latest motion-alert recording, but only while it is fresh.

    This is recorded footage of a past event, never a current view. It is gated
    on freshness so an unchanged alert can never be re-sent as if it were new.
    """
    if not args.output:
        print("Error: --output is required for camera event-clip.", file=sys.stderr)
        sys.exit(1)

    tzinfo = resolve_ha_timezone(server, token)
    state = refresh_camera_state(server, token, entity_id)
    report = camera_source_report(state, tzinfo, max_age)

    if not report.get('event_is_fresh'):
        print_json(report)
        print(
            "Error: Refusing to download the alert recording because it is not "
            f"fresh ({report.get('event_freshness_reason')}). No media file was "
            "created.",
            file=sys.stderr,
        )
        sys.exit(2)

    address = event_clip_address(state)
    if not address:
        print_json(report)
        print(
            "Error: This camera exposes no alert recording to download. "
            "No media file was created.",
            file=sys.stderr,
        )
        sys.exit(2)

    try:
        output = require_new_output_path(args.output)
        started_at = utc_now_iso()
        details = write_event_clip(
            address, output, args.max_width, not args.no_audio
        )
    except RuntimeError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        sys.exit(1)

    result = {
        'entity_id': entity_id,
        'capture_kind': 'alert_recording',
        'source_kind': report['source_kind'],
        'is_live_view': False,
        'event_type': report.get('event_type'),
        'event_time_utc': report.get('event_time_utc'),
        'event_age_seconds': report.get('event_age_seconds'),
        'max_age_seconds': max_age,
        'started_at': started_at,
        'completed_at': utc_now_iso(),
        'output': output,
        'bytes': os.path.getsize(output),
    }
    result.update(details)
    print_json(result)


def cmd_camera(args):
    server, token = get_config(args)
    entity_ids = list(args.entity_id or [])
    max_age = args.max_age
    if max_age < 0:
        print("Error: --max-age must not be negative.", file=sys.stderr)
        sys.exit(1)

    if args.action == 'alerts':
        tzinfo = resolve_ha_timezone(server, token)
        if not entity_ids:
            entity_ids = camera_entity_ids(server, token)
        reports = [
            camera_source_report(
                refresh_camera_state(server, token, entity_id), tzinfo, max_age
            )
            for entity_id in entity_ids
        ]
        if args.only_fresh:
            reports = [r for r in reports if r.get('event_is_fresh')]
        print_json(reports)
        return

    if len(entity_ids) != 1:
        print(
            f"Error: camera {args.action} takes exactly one entity ID.",
            file=sys.stderr,
        )
        sys.exit(1)
    entity_id = entity_ids[0]

    if args.action == 'event-clip':
        cmd_camera_event_clip(server, token, entity_id, args, max_age)
        return

    if args.action in ('snapshot', 'record') and not args.output:
        print("Error: --output is required for camera snapshot/record.", file=sys.stderr)
        sys.exit(1)
    if args.action == 'record' and not 1 <= args.duration <= 3600:
        print("Error: --duration must be between 1 and 3600 seconds.", file=sys.stderr)
        sys.exit(1)
    tzinfo = resolve_ha_timezone(server, token)
    requested_state = refresh_camera_state(server, token, entity_id)
    report = camera_source_report(requested_state, tzinfo, max_age)

    if args.action == 'source':
        print_json(report)
        return

    state, report = resolve_camera_capture_source(
        server, token, requested_state, tzinfo, max_age
    )

    if not report['capture_allowed']:
        print_json(report)
        print(
            "Error: Refusing camera capture because the source is not verified live. "
            "No media file was created.",
            file=sys.stderr,
        )
        sys.exit(2)

    try:
        output = require_new_output_path(args.output)
        started_at = utc_now_iso()
        capture_entity_id = state.get('entity_id') or entity_id
        stream_address = verified_live_stream_address(state)
        if args.action == 'snapshot':
            write_live_snapshot(
                server, token, capture_entity_id, output, stream_address
            )
            capture_kind = 'current_snapshot'
        elif args.action == 'record':
            write_live_recording(
                server, token, capture_entity_id, output, args.duration,
                stream_address,
            )
            capture_kind = 'live_recording'
        else:
            raise RuntimeError(f"Unsupported camera action: {args.action}")
    except RuntimeError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        sys.exit(1)

    print_json({
        'entity_id': capture_entity_id,
        'requested_entity_id': entity_id,
        'capture_kind': capture_kind,
        'source_kind': report['source_kind'],
        'started_at': started_at,
        'completed_at': utc_now_iso(),
        'output': output,
        'bytes': os.path.getsize(output),
    })


def cmd_areas(args):
    server, token = get_config(args)
    result = api_request(server, token, "/api/template", method='POST',
                         data={"template": "{{ areas() }}"})
    print(result)


def cmd_area_entities(args):
    server, token = get_config(args)
    template = '{{ area_entities("' + args.area + '") }}'
    if args.domain:
        template = '{{ area_entities("' + args.area + '") | select("match", "' + args.domain + '.") | list }}'
    result = api_request(server, token, "/api/template", method='POST',
                         data={"template": template})
    print(result)


def cmd_area_of(args):
    server, token = get_config(args)
    result = api_request(server, token, "/api/template", method='POST',
                         data={"template": '{{ area_name("' + args.entity_id + '") }}'})
    print(result)


def cmd_floors(args):
    server, token = get_config(args)
    template = '{% for floor in floors() %}{{ floor }}: {{ floor_areas(floor) }}\n{% endfor %}'
    result = api_request(server, token, "/api/template", method='POST',
                         data={"template": template})
    print(result)


def cmd_switch(args):
    server, token = get_config(args)
    call_service(server, token, 'switch', args.action, {"entity_id": args.entity_id})


def cmd_light(args):
    server, token = get_config(args)
    data = {"entity_id": args.entity_id}
    if args.action == 'turn_on':
        if args.brightness is not None:
            data["brightness_pct"] = args.brightness
        if args.rgb:
            data["rgb_color"] = [int(x) for x in args.rgb.split(',')]
        if args.color_temp is not None:
            data["color_temp"] = args.color_temp
    call_service(server, token, 'light', args.action, data)


def cmd_scene(args):
    server, token = get_config(args)
    call_service(server, token, 'scene', 'turn_on', {"entity_id": args.entity_id})


def cmd_script(args):
    server, token = get_config(args)
    if args.action == 'list':
        states = api_request(server, token, "/api/states")
        for entity in sorted(states, key=lambda e: e['entity_id']):
            if entity['entity_id'].startswith('script.'):
                print(f"{entity['entity_id']}: {entity['state']}")
    elif args.action == 'run':
        if args.variables:
            script_name = args.entity_id.replace('script.', '')
            data = {"variables": json.loads(args.variables)}
            call_service(server, token, 'script', script_name, data)
        else:
            call_service(server, token, 'script', 'turn_on', {"entity_id": args.entity_id})


def cmd_automation(args):
    server, token = get_config(args)
    if args.action == 'list':
        states = api_request(server, token, "/api/states")
        for entity in sorted(states, key=lambda e: e['entity_id']):
            if entity['entity_id'].startswith('automation.'):
                print(f"{entity['entity_id']}: {entity['state']}")
    elif args.action == 'trigger':
        call_service(server, token, 'automation', 'trigger', {"entity_id": args.entity_id})
    elif args.action == 'enable':
        call_service(server, token, 'automation', 'turn_on', {"entity_id": args.entity_id})
    elif args.action == 'disable':
        call_service(server, token, 'automation', 'turn_off', {"entity_id": args.entity_id})


def cmd_climate(args):
    server, token = get_config(args)
    if args.action == 'state':
        result = api_request(server, token, f"/api/states/{args.entity_id}")
        attrs = result.get('attributes', {})
        print_json({
            "state": result['state'],
            "current_temp": attrs.get('current_temperature'),
            "target_temp": attrs.get('temperature'),
        })
    elif args.action == 'set_temp':
        call_service(server, token, 'climate', 'set_temperature',
                     {"entity_id": args.entity_id, "temperature": args.temperature})
    elif args.action == 'set_mode':
        call_service(server, token, 'climate', 'set_hvac_mode',
                     {"entity_id": args.entity_id, "hvac_mode": args.mode})


def cmd_cover(args):
    server, token = get_config(args)
    if args.action == 'open':
        call_service(server, token, 'cover', 'open_cover', {"entity_id": args.entity_id})
    elif args.action == 'close':
        call_service(server, token, 'cover', 'close_cover', {"entity_id": args.entity_id})
    elif args.action == 'set_position':
        call_service(server, token, 'cover', 'set_cover_position',
                     {"entity_id": args.entity_id, "position": args.position})


def cmd_lock(args):
    server, token = get_config(args)
    call_service(server, token, 'lock', args.action, {"entity_id": args.entity_id})


def cmd_fan(args):
    server, token = get_config(args)
    data = {"entity_id": args.entity_id}
    if args.action == 'turn_on' and args.percentage is not None:
        data["percentage"] = args.percentage
    call_service(server, token, 'fan', args.action, data)


def cmd_media(args):
    server, token = get_config(args)
    if args.action == 'play_pause':
        call_service(server, token, 'media_player', 'media_play_pause',
                     {"entity_id": args.entity_id})
    elif args.action == 'volume':
        call_service(server, token, 'media_player', 'volume_set',
                     {"entity_id": args.entity_id, "volume_level": args.level})


def cmd_vacuum(args):
    server, token = get_config(args)
    if args.action == 'start':
        call_service(server, token, 'vacuum', 'start', {"entity_id": args.entity_id})
    elif args.action == 'dock':
        call_service(server, token, 'vacuum', 'return_to_base', {"entity_id": args.entity_id})


def cmd_alarm(args):
    server, token = get_config(args)
    data = {"entity_id": args.entity_id}
    if args.action == 'arm_home':
        call_service(server, token, 'alarm_control_panel', 'alarm_arm_home', data)
    elif args.action == 'disarm':
        if args.code:
            data["code"] = args.code
        call_service(server, token, 'alarm_control_panel', 'alarm_disarm', data)


def cmd_notify(args):
    server, token = get_config(args)
    if args.action == 'list':
        services = api_request(server, token, "/api/services")
        for svc in services:
            if svc.get('domain') == 'notify':
                for name in sorted(svc.get('services', {}).keys()):
                    print(f"notify.{name}")
    elif args.action == 'send':
        data = {"message": args.message}
        if args.title:
            data["title"] = args.title
        call_service(server, token, 'notify', args.service, data)


def cmd_presence(args):
    server, token = get_config(args)
    states = api_request(server, token, "/api/states")
    if args.trackers:
        for entity in sorted(states, key=lambda e: e['entity_id']):
            if entity['entity_id'].startswith('device_tracker.'):
                print(f"{entity['entity_id']}: {entity['state']}")
    else:
        for entity in sorted(states, key=lambda e: e['entity_id']):
            if entity['entity_id'].startswith('person.'):
                name = entity.get('attributes', {}).get('friendly_name', entity['entity_id'])
                print(f"{name}: {entity['state']}")


def cmd_weather(args):
    server, token = get_config(args)
    entity_id = args.entity_id or 'weather.home'
    if args.forecast:
        result = api_request(server, token, "/api/services/weather/get_forecasts",
                             method='POST',
                             data={"entity_id": entity_id, "type": args.forecast})
        print_json(result)
    else:
        result = api_request(server, token, f"/api/states/{entity_id}")
        attrs = result.get('attributes', {})
        print_json({
            "state": result['state'],
            "temperature": attrs.get('temperature'),
            "humidity": attrs.get('humidity'),
            "wind_speed": attrs.get('wind_speed'),
        })


def cmd_input(args):
    server, token = get_config(args)
    domain_service_map = {
        'boolean': ('input_boolean', 'toggle', None),
        'number': ('input_number', 'set_value', 'value'),
        'select': ('input_select', 'select_option', 'option'),
        'text': ('input_text', 'set_value', 'value'),
        'datetime': ('input_datetime', 'set_datetime', 'time'),
    }
    domain, service, value_key = domain_service_map[args.type]
    data = {"entity_id": args.entity_id}
    if value_key and args.value:
        try:
            data[value_key] = json.loads(args.value)
        except (json.JSONDecodeError, TypeError):
            data[value_key] = args.value
    call_service(server, token, domain, service, data)


def cmd_calendar(args):
    server, token = get_config(args)
    if args.action == 'list':
        result = api_request(server, token, "/api/calendars")
        for cal in result:
            print(cal['entity_id'])
    elif args.action == 'events':
        from datetime import datetime, timedelta, timezone
        now = datetime.now(timezone.utc)
        days = args.days or 7
        end = now + timedelta(days=days)
        start_str = now.strftime('%Y-%m-%dT%H:%M:%S.000Z')
        end_str = end.strftime('%Y-%m-%dT%H:%M:%S.000Z')
        result = api_request(server, token,
                             f"/api/calendars/{args.entity_id}?start={start_str}&end={end_str}")
        print_json(result)


def cmd_tts(args):
    server, token = get_config(args)
    call_service(server, token, 'tts', 'speak', {
        "entity_id": args.tts_entity,
        "media_player_entity_id": args.media_player,
        "message": args.message,
    })


def cmd_services(args):
    server, token = get_config(args)
    result = api_request(server, token, "/api/services")
    for svc in sorted(result, key=lambda s: s.get('domain', '')):
        domain = svc.get('domain', '')
        if args.domain and domain != args.domain:
            continue
        for name in sorted(svc.get('services', {}).keys()):
            print(f"{domain}.{name}")


def cmd_service(args):
    server, token = get_config(args)
    data = json.loads(args.data) if args.data else {}
    call_service(server, token, args.domain, args.service, data)


def cmd_template(args):
    server, token = get_config(args)
    result = api_request(server, token, "/api/template", method='POST',
                         data={"template": args.template})
    print(result)


def cmd_history(args):
    server, token = get_config(args)
    path = "/api/history/period"
    if args.start:
        path += f"/{args.start}"
    path += f"?filter_entity_id={args.entity_id}"
    if args.end:
        path += f"&end_time={args.end}"
    result = api_request(server, token, path)
    if result and len(result) > 0:
        entries = [{"state": e['state'], "last_changed": e['last_changed']} for e in result[0]]
        print_json(entries)
    else:
        print("No history data found.")


def cmd_logbook(args):
    server, token = get_config(args)
    path = "/api/logbook"
    if args.entity:
        path += f"?entity={args.entity}"
    result = api_request(server, token, path)
    limit = args.limit or 10
    for entry in result[:limit]:
        name = entry.get('name', '')
        message = entry.get('message', '')
        when = entry.get('when', '')
        print(f"{when} - {name}: {message}")


def cmd_dashboard(args):
    server, token = get_config(args)
    states = api_request(server, token, "/api/states")

    sections = {
        'Lights ON': lambda e: e['entity_id'].startswith('light.') and e['state'] == 'on',
        'Open Doors/Windows': lambda e: (
            e['entity_id'].startswith('binary_sensor.')
            and e['state'] == 'on'
            and e.get('attributes', {}).get('device_class') in ('door', 'window')
        ),
        'Temperature Sensors': lambda e: (
            e['entity_id'].startswith('sensor.')
            and e.get('attributes', {}).get('device_class') == 'temperature'
        ),
        'Climate': lambda e: e['entity_id'].startswith('climate.'),
        'Locks': lambda e: e['entity_id'].startswith('lock.'),
        'Presence': lambda e: e['entity_id'].startswith('person.'),
    }

    for title, filter_fn in sections.items():
        matches = [e for e in states if filter_fn(e)]
        if matches:
            print(f"\n--- {title} ---")
            for e in sorted(matches, key=lambda x: x['entity_id']):
                name = e.get('attributes', {}).get('friendly_name', e['entity_id'])
                if title == 'Temperature Sensors':
                    unit = e.get('attributes', {}).get('unit_of_measurement', '')
                    print(f"  {name}: {e['state']}{unit}")
                elif title == 'Climate':
                    attrs = e.get('attributes', {})
                    cur = attrs.get('current_temperature', '?')
                    tgt = attrs.get('temperature', '?')
                    print(f"  {name}: {e['state']}, current: {cur}°, target: {tgt}°")
                else:
                    print(f"  {name}: {e['state']}")


def cmd_tesla(args):
    server, token = get_config(args)
    if args.action == 'battery':
        result = api_request(server, token, "/api/states/sensor.mao_dou_battery")
        print(f"Battery: {result['state']}%")
    elif args.action == 'location':
        result = api_request(server, token,
                             "/api/states/device_tracker.mao_dou_location_tracker")
        attrs = result.get('attributes', {})
        print_json({
            "entity_id": result['entity_id'],
            "state": result['state'],
            "latitude": attrs.get('latitude'),
            "longitude": attrs.get('longitude'),
            "heading": attrs.get('heading'),
            "speed": attrs.get('speed'),
        })
    elif args.action == 'destination':
        result = api_request(server, token,
                             "/api/states/device_tracker.mao_dou_destination_location_tracker")
        attrs = result.get('attributes', {})
        print_json({
            "entity_id": result['entity_id'],
            "state": result['state'],
            "latitude": attrs.get('latitude'),
            "longitude": attrs.get('longitude'),
        })
    elif args.action == 'automations':
        states = api_request(server, token, "/api/states")
        for entity in sorted(states, key=lambda e: e['entity_id']):
            if 'tesla' in entity['entity_id'].lower():
                print(f"{entity['entity_id']}: {entity['state']}")


def build_parser():
    parser = argparse.ArgumentParser(
        description='Home Assistant CLI - Control smart home devices via REST API',
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument('--server', help='Home Assistant URL (or set HA_URL env var)')
    parser.add_argument('--token', help='Long-lived access token (or set HA_TOKEN env var)')

    sub = parser.add_subparsers(dest='command', help='Available commands')

    # check
    sub.add_parser('check', help='Check API connectivity')

    # entities
    p = sub.add_parser('entities', help='List entities')
    p.add_argument('--domain', '-d', help='Filter by domain (e.g. light, switch, sensor)')

    # state
    p = sub.add_parser('state', help='Get entity state')
    p.add_argument('entity_id', help='Entity ID (e.g. light.living_room)')

    # camera
    p = sub.add_parser('camera', help='Inspect or capture verified-live camera media')
    p.add_argument('action',
                   choices=['source', 'alerts', 'event-clip', 'snapshot', 'record'])
    p.add_argument('entity_id', nargs='*',
                   help='Camera entity ID; alerts accepts many or none (all cameras)')
    p.add_argument('--output', '-o',
                   help='New output file (required for snapshot/record/event-clip)')
    p.add_argument('--duration', '-d', type=int, default=10,
                   help='Recording duration in seconds (default: 10)')
    p.add_argument('--max-age', type=int, default=DEFAULT_ALERT_MAX_AGE_SECONDS,
                   help='Motion alerts older than this many seconds are not fresh '
                        f'(default: {DEFAULT_ALERT_MAX_AGE_SECONDS})')
    p.add_argument('--only-fresh', action='store_true',
                   help='For alerts: list only cameras with a fresh motion alert')
    p.add_argument('--max-width', type=int, default=DEFAULT_CLIP_MAX_WIDTH,
                   help='For event-clip: downscale wider footage to this width '
                        f'(default: {DEFAULT_CLIP_MAX_WIDTH})')
    p.add_argument('--no-audio', action='store_true',
                   help='For event-clip: drop the audio track')

    # areas
    sub.add_parser('areas', help='List all areas')

    # area-entities
    p = sub.add_parser('area-entities', help='List entities in an area')
    p.add_argument('area', help='Area name')
    p.add_argument('--domain', '-d', help='Filter by domain')

    # area-of
    p = sub.add_parser('area-of', help='Find which area an entity belongs to')
    p.add_argument('entity_id', help='Entity ID')

    # floors
    sub.add_parser('floors', help='List all floors and their areas')

    # switch
    p = sub.add_parser('switch', help='Control switches')
    p.add_argument('action', choices=['turn_on', 'turn_off', 'toggle'])
    p.add_argument('entity_id', help='Switch entity ID')

    # light
    p = sub.add_parser('light', help='Control lights')
    p.add_argument('action', choices=['turn_on', 'turn_off'])
    p.add_argument('entity_id', help='Light entity ID')
    p.add_argument('--brightness', '-b', type=int, help='Brightness percentage (0-100)')
    p.add_argument('--rgb', help='RGB color as R,G,B (e.g. 255,150,50)')
    p.add_argument('--color-temp', type=int, help='Color temperature in mireds')

    # scene
    p = sub.add_parser('scene', help='Activate a scene')
    p.add_argument('entity_id', help='Scene entity ID')

    # script
    p = sub.add_parser('script', help='List or run scripts')
    p.add_argument('action', choices=['list', 'run'])
    p.add_argument('entity_id', nargs='?', help='Script entity ID (for run)')
    p.add_argument('--variables', '-v', help='Variables as JSON string')

    # automation
    p = sub.add_parser('automation', help='Manage automations')
    p.add_argument('action', choices=['list', 'trigger', 'enable', 'disable'])
    p.add_argument('entity_id', nargs='?', help='Automation entity ID')

    # climate
    p = sub.add_parser('climate', help='Control climate/thermostat')
    p.add_argument('action', choices=['state', 'set_temp', 'set_mode'])
    p.add_argument('entity_id', help='Climate entity ID')
    p.add_argument('--temperature', '-t', type=float, help='Target temperature')
    p.add_argument('--mode', '-m', help='HVAC mode (heat, cool, auto, off)')

    # cover
    p = sub.add_parser('cover', help='Control covers (blinds, garage doors)')
    p.add_argument('action', choices=['open', 'close', 'set_position'])
    p.add_argument('entity_id', help='Cover entity ID')
    p.add_argument('--position', '-p', type=int, help='Position (0=closed, 100=open)')

    # lock
    p = sub.add_parser('lock', help='Control locks')
    p.add_argument('action', choices=['lock', 'unlock'])
    p.add_argument('entity_id', help='Lock entity ID')

    # fan
    p = sub.add_parser('fan', help='Control fans')
    p.add_argument('action', choices=['turn_on', 'turn_off'])
    p.add_argument('entity_id', help='Fan entity ID')
    p.add_argument('--percentage', '-p', type=int, help='Fan speed percentage')

    # media
    p = sub.add_parser('media', help='Control media players')
    p.add_argument('action', choices=['play_pause', 'volume'])
    p.add_argument('entity_id', help='Media player entity ID')
    p.add_argument('--level', '-l', type=float, help='Volume level (0.0-1.0)')

    # vacuum
    p = sub.add_parser('vacuum', help='Control vacuum')
    p.add_argument('action', choices=['start', 'dock'])
    p.add_argument('entity_id', help='Vacuum entity ID')

    # alarm
    p = sub.add_parser('alarm', help='Control alarm panel')
    p.add_argument('action', choices=['arm_home', 'disarm'])
    p.add_argument('entity_id', help='Alarm panel entity ID')
    p.add_argument('--code', '-c', help='Alarm code (if required)')

    # notify
    p = sub.add_parser('notify', help='List targets or send notifications')
    p.add_argument('action', choices=['list', 'send'], help='list targets or send a message')
    p.add_argument('service', nargs='?', help='Notification service (e.g. mobile_app_phone, notify)')
    p.add_argument('message', nargs='?', help='Notification message')
    p.add_argument('--title', '-t', help='Notification title')

    # presence
    p = sub.add_parser('presence', help='Check who is home')
    p.add_argument('--trackers', action='store_true', help='Show device trackers instead')

    # weather
    p = sub.add_parser('weather', help='Get weather info')
    p.add_argument('--entity-id', '-e', help='Weather entity ID (default: weather.home)')
    p.add_argument('--forecast', '-f', choices=['daily', 'hourly'], help='Get forecast')

    # input
    p = sub.add_parser('input', help='Control input helpers')
    p.add_argument('type', choices=['boolean', 'number', 'select', 'text', 'datetime'])
    p.add_argument('entity_id', help='Input entity ID')
    p.add_argument('value', nargs='?', help='Value to set (not needed for boolean toggle)')

    # calendar
    p = sub.add_parser('calendar', help='Calendar operations')
    p.add_argument('action', choices=['list', 'events'])
    p.add_argument('entity_id', nargs='?', help='Calendar entity ID (for events)')
    p.add_argument('--days', '-d', type=int, help='Number of days ahead (default: 7)')

    # tts
    p = sub.add_parser('tts', help='Text-to-speech')
    p.add_argument('tts_entity', help='TTS entity ID (e.g. tts.google_en)')
    p.add_argument('media_player', help='Media player entity ID')
    p.add_argument('message', help='Message to speak')

    # services (list available services)
    p = sub.add_parser('services', help='List available services')
    p.add_argument('--domain', '-d', help='Filter by domain (e.g. light, notify)')

    # service (call a service)
    p = sub.add_parser('service', help='Call any service')
    p.add_argument('domain', help='Service domain')
    p.add_argument('service', help='Service name')
    p.add_argument('--data', '-d', help='Service data as JSON string')

    # template
    p = sub.add_parser('template', help='Evaluate a Jinja2 template')
    p.add_argument('template', help='Template string')

    # history
    p = sub.add_parser('history', help='Get entity state history')
    p.add_argument('entity_id', help='Entity ID')
    p.add_argument('--start', '-s', help='Start time (ISO 8601)')
    p.add_argument('--end', '-e', help='End time (ISO 8601)')

    # logbook
    p = sub.add_parser('logbook', help='View logbook entries')
    p.add_argument('--entity', '-e', help='Filter by entity ID')
    p.add_argument('--limit', '-l', type=int, help='Number of entries (default: 10)')

    # dashboard
    sub.add_parser('dashboard', help='Quick status overview of all active devices')

    # tesla
    p = sub.add_parser('tesla', help='Tesla vehicle controls')
    p.add_argument('action', choices=['battery', 'location', 'destination', 'automations'])

    return parser


def main():
    parser = build_parser()
    args = parser.parse_args()

    if not args.command:
        parser.print_help()
        sys.exit(1)

    commands = {
        'check': cmd_check,
        'entities': cmd_entities,
        'state': cmd_state,
        'camera': cmd_camera,
        'areas': cmd_areas,
        'area-entities': cmd_area_entities,
        'area-of': cmd_area_of,
        'floors': cmd_floors,
        'switch': cmd_switch,
        'light': cmd_light,
        'scene': cmd_scene,
        'script': cmd_script,
        'automation': cmd_automation,
        'climate': cmd_climate,
        'cover': cmd_cover,
        'lock': cmd_lock,
        'fan': cmd_fan,
        'media': cmd_media,
        'vacuum': cmd_vacuum,
        'alarm': cmd_alarm,
        'notify': cmd_notify,
        'presence': cmd_presence,
        'weather': cmd_weather,
        'input': cmd_input,
        'calendar': cmd_calendar,
        'tts': cmd_tts,
        'services': cmd_services,
        'service': cmd_service,
        'template': cmd_template,
        'history': cmd_history,
        'logbook': cmd_logbook,
        'dashboard': cmd_dashboard,
        'tesla': cmd_tesla,
    }

    cmd_func = commands.get(args.command)
    if cmd_func:
        cmd_func(args)
    else:
        parser.print_help()
        sys.exit(1)


if __name__ == '__main__':
    main()
