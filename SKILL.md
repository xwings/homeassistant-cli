---
name: py-homeassistant-cli
description: >
  Tiny Python CLI to inspect and control Home Assistant devices, automations, and cameras via the REST API.
  Camera commands reject cached alert footage and capture only sources verified as live.
license: MIT
homepage: https://github.com/xwings/py-homeassistant-cli
compatibility: Requires Python 3.6+ and network access to Home Assistant. Camera capture also requires ffmpeg.
metadata: {"author": "xwings", "openclaw": { env: ["HA_URL", "HA_TOKEN"],"bins": ["python3 {baseDir}/scripts/homeassistant-cli.py"]}}
---

# Home Assistant Skill

Control smart home devices via the Home Assistant REST API using the Python CLI tool at `{baseDir}/scripts/homeassistant-cli.py`. Core commands use only the Python standard library; camera capture also requires `ffmpeg`.

## Setup

Configure via environment variables or command-line arguments (args take priority):

```bash
# Optional: Environment variables
export HA_URL="http://10.0.0.10:8123"
export HA_TOKEN="your_long_lived_access_token"

# pass via args (overrides env vars)
python3 {baseDir}/scripts/homeassistant-cli.py --server http://10.0.0.10:8123 --token YOUR_TOKEN check
```

Use `--help` on any command for details: `python3 {baseDir}/scripts/homeassistant-cli.py light --help`

## Safety Rules

**Always confirm with the user before:** locking/unlocking **locks**, arming/disarming **alarm panels**, opening/closing **garage doors** or **gates**, disabling **security automations**.

## Command Reference

All commands follow: `python3 {baseDir}/scripts/homeassistant-cli.py [--server URL] [--token TOKEN] <command> [args]`

### Discovery & Status

```bash
check                                          # Check API connectivity
entities                                       # List all entities
entities --domain light                        # List entities by domain (light, switch, sensor, etc.)
state <entity_id>                              # Get full entity state JSON
areas                                          # List all areas
area-entities <area> [--domain light]          # Entities in an area, optionally filtered
area-of <entity_id>                            # Find which area an entity belongs to
floors                                         # List all floors and their areas
services [--domain light]                      # List available services
dashboard                                      # Quick overview: lights on, doors, temps, locks, presence
presence [--trackers]                          # Who is home (--trackers for device trackers)
weather [--forecast daily|hourly] [-e entity]  # Current weather or forecast
```

### Cameras

```bash
camera source <entity_id> [--max-age 900]                  # Classify source as live, event_cache, or unverified
camera alerts [entity_id ...] [--max-age 900] [--only-fresh]  # Report latest motion alert and its age per camera
camera event-clip <entity_id> --output /new/path/clip.mp4 [--max-age 900] [--no-audio]
camera snapshot <entity_id> --output /new/path/image.jpg   # Fetch a current image only from a verified-live source
camera record <entity_id> --duration 10 --output /new/path/video.mp4
```

Always run `camera source` immediately before camera capture or upload. Each camera command first asks Home Assistant to refresh the entity. Camera capture is fail-closed: the command exits with status 2 and creates no file when Home Assistant exposes recorded alert media or cannot verify a live source. Xiaomi MIoT `MotionCameraEntity` sources are alert recordings even when they advertise stream support; capture uses their declared parent only when that parent passes the live-source check. It never follows Xiaomi/Mi Home `stream_address` event URLs and never overwrites an existing output file.

#### Alert Age

Many Xiaomi/Mi Home cameras expose **no live stream at all** — their only media is the latest recorded motion alert, which Home Assistant keeps serving unchanged until the next trigger. Re-reading that source therefore returns old footage, not the current view. `camera source` and `camera alerts` report how old that alert is so a caller can discard stale ones:

| Field | Meaning |
|-------|---------|
| `event_time_reported` | Raw device timestamp, local wall clock, no offset |
| `event_time_utc` | Same moment resolved to absolute UTC |
| `event_age_seconds` | Age of the alert recording at inspection time |
| `event_is_fresh` | `event_age_seconds` is within `--max-age` (default 900 = 15 min) |
| `age_confidence` | `resolved`, `unresolved`, `no_event`, or `clock_skew` |
| `event_type` | Trigger kind, e.g. `PeopleMotion`, `Pass:Stay` |

`motion_video_time` is a naive local timestamp, so age is computed against the timezone from Home Assistant's `/api/config`, falling back to its current UTC offset via `/api/template`. **Freshness is fail-closed**: if the timestamp cannot be resolved, is unparseable, or is in the future, `event_is_fresh` is `false`. It is metadata only and never sets `capture_allowed` — a fresh alert is still cached footage, not a live view.

Use `camera alerts --only-fresh` to list just the cameras with a recent trigger. Report an alert only when `event_is_fresh` is true **and** its `event_time_utc` is newer than the last one already reported, otherwise an unchanged alert is re-sent on every poll.

#### Downloading The Alert Clip

`camera event-clip` saves the recorded footage of the latest motion alert. It is **recorded footage of a past event, never a current view**, and it refuses to run unless that alert is fresh — so an unchanged alert cannot be re-sent as if it were new.

```bash
camera event-clip camera.front_door --output /new/path/clip.mp4          # 15-minute window
camera event-clip camera.front_door --output /new/path/clip.mp4 --max-age 300
```

It exits 2 and writes nothing when the alert is stale, its age is unresolved, or the camera exposes no alert recording. Success returns `capture_kind: "alert_recording"` with `is_live_view: false`, plus `event_time_utc`, `event_age_seconds`, and `segments_downloaded`/`segments_total`. Always caption the result with the event's age and never describe it as live.

Each Xiaomi segment is a standalone MP4 with its own moov atom, so ffmpeg cannot read the playlist in a single pass — it stops silently after the first segment, yielding a few seconds of a much longer clip. Segments are therefore fetched individually and concatenated, then re-encoded once to H.264/AAC at `--max-width` (default 1280). That re-encode is not cosmetic: this footage is HEVC at up to 4K with a frame rate that varies between segments, which many players and chat clients reject. Check `segments_downloaded` against `segments_total` to confirm the clip is complete.

Do not use `state` output, `entity_picture`, `/api/camera_proxy`, `/api/camera_proxy_stream`, or a generic `camera.record` service call to bypass this gate. Those Home Assistant paths may proxy the same latest motion-event clip. Treat `motion_video_time`, `motion_video_type`, and Xiaomi `business.smartcamera.api.io.mi.com/common/app/m3u8` URLs as alert metadata/cache, not the current view.

### Device Control

```bash
switch <turn_on|turn_off|toggle> <entity_id>
light <turn_on|turn_off> <entity_id> [--brightness 80] [--rgb 255,150,50] [--color-temp 300]
fan <turn_on|turn_off> <entity_id> [--percentage 50]
cover <open|close|set_position> <entity_id> [--position 50]
lock <lock|unlock> <entity_id>
media <play_pause|volume> <entity_id> [--level 0.5]
vacuum <start|dock> <entity_id>
climate <state|set_temp|set_mode> <entity_id> [--temperature 72] [--mode auto]
alarm <arm_home|disarm> <entity_id> [--code 1234]
scene <entity_id>
```

### Automations & Scripts

```bash
automation <list|trigger|enable|disable> [entity_id]
script <list|run> [entity_id] [--variables '{"key": "value"}']
```

### Notifications

```bash
notify list                                                    # List notification targets
notify send <service> "message" [--title "title"]              # Send notification
```

### Input Helpers

```bash
input boolean <entity_id>                   # Toggle
input number <entity_id> <value>            # Set number
input select <entity_id> "option"           # Set selection
input text <entity_id> "value"              # Set text
input datetime <entity_id> "07:30:00"       # Set time
```

### Calendar & TTS

```bash
calendar list                                              # List calendars
calendar events <entity_id> [--days 14]                    # Upcoming events
tts <tts_entity> <media_player_entity> "message"           # Text-to-speech
```

### Templates, History & Logbook

```bash
template '{{ states.light | list | count }} lights'                                    # Evaluate Jinja2
history <entity_id> [--start ISO8601] [--end ISO8601]                                  # State history
logbook [--entity entity_id] [--limit 20]                                              # Logbook entries
```

Template functions: `states()`, `is_state()`, `state_attr()`, `areas()`, `area_entities()`, `area_name()`, `floors()`, `floor_areas()`, `labels()`, `label_entities()`, `devices()`, `device_entities()`, `now()`, `relative_time()`.

### Generic Service Call

```bash
service <domain> <service> --data '{"entity_id": "light.living_room"}'

# Batch: pass array of entity_ids
service light turn_off --data '{"entity_id": ["light.room1", "light.room2"]}'
```

## Tesla

Entities: `sensor.mao_dou_battery`, `device_tracker.mao_dou_location_tracker`, `device_tracker.mao_dou_destination_location_tracker`, `automation.tesla_battery_below_20`

```bash
tesla battery        # Battery level
tesla location       # GPS coordinates, heading, speed
tesla destination    # Destination location
tesla automations    # List Tesla-related entities
```

## Entity Domains

| Domain | Examples | Domain | Examples |
|--------|----------|--------|----------|
| `switch.*` | Smart plugs | `light.*` | Lights (Hue, LIFX) |
| `climate.*` | Thermostats, AC | `cover.*` | Blinds, garage doors |
| `lock.*` | Smart locks | `fan.*` | Fans, ventilation |
| `media_player.*` | TVs, speakers | `vacuum.*` | Robot vacuums |
| `alarm_control_panel.*` | Security systems | `scene.*` | Pre-configured scenes |
| `script.*` | Action sequences | `automation.*` | Automations |
| `sensor.*` | Temp, humidity, power | `binary_sensor.*` | Motion, door/window |
| `person.*` | Presence tracking | `device_tracker.*` | Device locations |
| `weather.*` | Weather/forecasts | `calendar.*` | Calendar events |
| `notify.*` | Notification targets | `tts.*` | Text-to-speech |
| `input_boolean.*` | Virtual toggles | `input_number.*` | Numeric sliders |
| `input_select.*` | Dropdown selectors | `input_text.*` | Text inputs |
| `input_datetime.*` | Date/time inputs | | |

## HTTP Status Codes

| Code | Meaning |
|------|---------|
| 200 | Success |
| 400 | Bad request (malformed JSON) |
| 401 | Unauthorized (bad/missing token) |
| 404 | Entity or endpoint not found |
| 503 | HA starting up or unavailable |

## Notes

- Long-lived tokens don't expire — store securely
- Test entity IDs with `entities --domain` first
- Use `service` command for any operation not covered by dedicated commands
- Service calls return JSON arrays of affected entity states; errors print to stderr
- Never label camera media as live unless a `camera snapshot` or `camera record` command succeeded for that invocation
