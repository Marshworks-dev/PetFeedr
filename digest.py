"""Daily digest: one Pushover a day with the last 24 hours of meals.

A ping per meal is noise; a quiet feeder is easier to trust with one look a
day. At PETFEEDR_DIGEST_AT (default 07:30) this sends one notification: a
line per meal, a total, and a picture grid with one tile per feed clip,
taken ~20 s after the food landed, when a cat is usually at the bowl. An
empty tile is the thing to notice (the 12-13 paddle jam was one). Tapping
it opens the reel: that window's clips played back to back on the dashboard
(`/api/camera/reel`).

Off the feed path like the rest of the camera code: it reads the event
journal and the saved clips, takes no lock and imports nothing from the feed
side (a test pins this). A failed send is logged and left; the next one is
tomorrow.
"""

import json
import logging
import math
import os
import re
import subprocess
import threading
import time
from datetime import datetime, timedelta

import camera
import events
import notify
from atomicfile import write_atomic
from DRV8825 import SIMULATION_MODE

log = logging.getLogger('petfeedr')

DEFAULT_AT = '07:30'
WINDOW = timedelta(hours=24)
# A restart or a clock that syncs late still sends, but never hours late
SEND_WITHIN = timedelta(minutes=10)
CHECK_EVERY_S = 30
STATE_FILE = os.path.join('data', 'digest.json')
SOUND = 'gamelan'   # softer than the problem alerts, so the two sound different
TITLE = 'PetFeedr · last 24 h'

# The tile is the clip frame this long after the food landed
TILE_AFTER_S = 20
TILE_WIDTH = 320
GRID_COLUMNS = 4
MAX_TILES = 16
MAX_IMAGE_BYTES = 1024 * 1024

_HHMM_RE = re.compile(r'^([01][0-9]|2[0-3]):([0-5][0-9])$')
_FEED_KINDS = ('dispense', 'graze_pulse', 'failure', 'missed')


def enabled():
    return os.environ.get('PETFEEDR_DIGEST', '').strip().lower() != 'off'


def send_at():
    """(hour, minute) to send; a value that isn't HH:MM falls back to 07:30."""
    raw = os.environ.get('PETFEEDR_DIGEST_AT', DEFAULT_AT).strip()
    m = _HHMM_RE.fullmatch(raw) or _HHMM_RE.fullmatch(DEFAULT_AT)
    return int(m.group(1)), int(m.group(2))


def base_url():
    """Where the dashboard is, from the Pi's .env, or None (no link sent)."""
    raw = os.environ.get('PETFEEDR_BASE_URL', '').strip().rstrip('/')
    return raw if raw.startswith(('http://', 'https://')) else None


def _cups(value):
    """Kitchen fractions spelled like view_state.cups: thirds when the amount
    is whole thirds (portions are 1/3 cup), eighths for older history."""
    value = float(value)
    thirds = round(value * 3)
    if thirds % 3 and abs(value * 3 - thirds) < 0.05:
        whole, frac = divmod(thirds, 3)
        return f"{whole or ''}{['', '⅓', '⅔'][frac]} cup{'s' if whole else ''}"
    eighths = int(round(value * 8))
    whole, frac = divmod(eighths, 8)
    text = (str(whole) if whole else '') + ['', '⅛', '¼', '⅜', '½', '⅝', '¾', '⅞'][frac] or '0'
    return f"{text} cup{'' if eighths <= 8 and eighths != 0 else 's'}"


def _hhmm(ts):
    return ts[11:16]


def _clock(hhmm):
    """"16:30" -> "4:30 PM", spelled like the dashboard's times."""
    h, m = int(hhmm[:2]), hhmm[3:5]
    return f"{h % 12 or 12}:{m} {'AM' if h < 12 else 'PM'}"


def _slot(event):
    """The slot a scheduled event belongs to, else the time it happened."""
    slot = event.get('scheduled_for')
    return slot if isinstance(slot, str) and _HHMM_RE.fullmatch(slot) else _hhmm(event['ts'])


def _window_events(start, end):
    """Feed events with start < ts <= end, oldest first. A dev box's simulated
    feeds never show on a real feeder."""
    found = []
    for event in events.read_all():
        if not isinstance(event, dict) or event.get('event') not in _FEED_KINDS:
            continue
        if event.get('sim') and not SIMULATION_MODE:
            continue
        try:
            at = datetime.fromisoformat(event['ts'])
        except (KeyError, TypeError, ValueError):
            continue
        if start < at <= end:
            found.append(event)
    return found


def meals(start, end):
    """The window's meals, oldest first: {'label', 'name', 'when', 'cups',
    'fed', 'clips'} ('name' is the label without the pulse count).
    A graze is one meal however many pulses it had; its clips are the
    pulses'. Failures and missed slots are listed too, as not fed."""
    out = []
    grazing = {}   # slot -> the meal its pulses are building
    for event in _window_events(start, end):
        kind = event['event']
        portion = event.get('portion') if isinstance(event.get('portion'), str) else '?'
        if kind == 'graze_pulse':
            meal = grazing.get(_slot(event))
            if meal is None:
                meal = {'slot': _slot(event), 'portion': portion, 'cups': 0.0, 'fed': False,
                        'pulses': 0, 'clips': [], 'graze': True, 'partial': False}
                grazing[meal['slot']] = meal
                out.append(meal)
            meal['pulses'] += 1
            meal['clips'].append(camera.clip_id_for(event['ts']))
        elif kind == 'dispense' and event.get('source') == 'graze':
            meal = grazing.pop(_slot(event), None)
            if meal is None:   # its pulses were before the window
                meal = {'slot': _slot(event), 'portion': portion, 'pulses': 0, 'clips': [],
                        'graze': True}
                out.append(meal)
            meal.update(cups=float(event.get('cups') or 0), fed=True,
                        partial=bool(event.get('partial')))
        elif kind == 'dispense':
            source = event.get('source')
            suffix = {'manual': ' (manual)', 'porch': ' (Porch)', 'unjam': ' (unjam)'}.get(source, '')
            slot = _slot(event) if source == 'scheduled' else _hhmm(event['ts'])
            clip = camera.clip_id_for(event['ts']) if camera.clip_window(event) else None
            out.append({'label': f"{_clock(slot)} {portion}{suffix}", 'when': _clock(slot),
                        'cups': float(event.get('cups') or 0), 'fed': True,
                        'clips': [clip] if clip else []})
        else:
            word = 'FAILED' if kind == 'failure' else 'missed'
            out.append({'label': f"{_clock(_slot(event))} {portion} {word}",
                        'when': _clock(_slot(event)), 'cups': 0.0, 'fed': False, 'clips': []})
    for meal in out:
        if meal.get('graze'):
            pulses = meal['pulses']
            meal['when'] = _clock(meal['slot'])
            meal['name'] = f"{meal['when']} {meal['portion']} graze"
            label = meal['name']
            if pulses:
                label += f" · {pulses} pulse{'s' if pulses != 1 else ''}"
            if meal['partial']:
                label += ' · cut short'
            elif not meal['fed']:
                label += ' · in progress'
            meal['label'] = label
    return [{'label': m['label'], 'name': m.get('name', m['label']), 'when': m['when'],
             'cups': m['cups'], 'fed': m['fed'], 'clips': m['clips']} for m in out]


def message(found):
    """The notification's text: a line per meal, then the total."""
    if not any(m['fed'] for m in found):
        lines = [m['label'] for m in found]
        return '\n'.join(lines + ['No meals in the last 24 h'])
    saved = set(camera.clip_ids())
    lines = []
    for m in found:
        no_video = m['fed'] and not any(c in saved for c in m['clips'])
        lines.append(m['label'] + (' · no video' if no_video else ''))
    fed = [m for m in found if m['fed']]
    total = sum(m['cups'] for m in fed)
    lines.append(f"{len(fed)} meal{'s' if len(fed) != 1 else ''} · {_cups(total)}")
    return '\n'.join(lines)


def tile_path(clip_id):
    """The clip frame TILE_AFTER_S after the food landed (or its last frame)."""
    info = camera.clip_info(clip_id)
    if info is None:
        return None
    index = min(info['landed'] + int(TILE_AFTER_S / camera.CLIP_STEP_S), info['frames'] - 1)
    return camera.clip_frame_path(clip_id, index)


def grid(clip_ids):
    """One JPEG with a tile per clip, oldest first, or None. ffmpeg reads the
    tiles as one MJPEG stream on stdin, so no path reaches its arguments."""
    tiles = []
    for clip_id in clip_ids[:MAX_TILES]:
        path = tile_path(clip_id)
        if not path:
            continue
        try:
            with open(path, 'rb') as f:
                tiles.append(f.read())
        except OSError:
            continue
    if not tiles:
        return None
    columns = min(GRID_COLUMNS, len(tiles))
    rows = math.ceil(len(tiles) / columns)
    argv = ['ffmpeg', '-hide_banner', '-loglevel', 'error', '-nostdin',
            '-f', 'mjpeg', '-i', '-',
            '-vf', f'scale={TILE_WIDTH}:-2,tile={columns}x{rows}:padding=4:color=white',
            '-q:v', '5', '-frames:v', '1', '-f', 'mjpeg', '-']
    try:
        out = subprocess.run(argv, input=b''.join(tiles), capture_output=True, timeout=60).stdout
    except (OSError, subprocess.TimeoutExpired) as e:
        log.warning(f"Digest picture failed: ffmpeg couldn't run ({e})")
        return None
    if not out.startswith(b'\xff\xd8'):
        log.warning("Digest picture failed: ffmpeg gave no image")
        return None
    if len(out) > MAX_IMAGE_BYTES:
        log.warning(f"Digest picture skipped: {len(out)} bytes is over the limit")
        return None
    return out


def reel_link(end):
    base = base_url()
    return f"{base}/#reel={end.strftime(camera.CLIP_ID_FORMAT)}" if base else None


def send_digest(now):
    """Build and send the digest for the 24 h ending at `now`. Returns
    whether Pushover took it."""
    end = now.replace(second=0, microsecond=0)
    found = meals(end - WINDOW, end)
    clips = [c for m in found for c in m['clips']]
    sent = notify.send(message(found), title=TITLE, sound=SOUND,
                       url=reel_link(end) if clips else None, url_title='Watch the reel',
                       attachment=grid(clips))
    log.info(f"Daily digest {'sent' if sent else 'not sent'}: "
             f"{sum(1 for m in found if m['fed'])} meals, {len(clips)} clips")
    return sent


# ----- The reel -----

def parse_end(text, now=None):
    """The window end a reel link names (a clip-id-shaped time within the
    last 14 days), else None."""
    if not isinstance(text, str) or not camera._CLIP_ID_RE.fullmatch(text):
        return None
    try:
        end = datetime.strptime(text, camera.CLIP_ID_FORMAT)
    except ValueError:
        return None
    now = now or datetime.now()
    if not now - timedelta(days=camera.KEEP_DAYS) <= end <= now + timedelta(minutes=1):
        return None
    return end


def reel(end):
    """The window's saved clips for the reel, oldest first: each
    {'id', 'frames', 'landed', 'title', 'short'}. Only clips the folder
    holds. `short` labels the jump buttons ("10:00 AM (1/2)")."""
    start = end - WINDOW
    clips = []
    for meal in meals(start, end):
        count = len(meal['clips'])
        name, when = meal['name'], meal['when']   # "10:00 AM small graze", "10:00 AM"
        for n, clip_id in enumerate(meal['clips'], 1):
            info = camera.clip_info(clip_id)
            if info is None:
                continue
            if count == 1:
                title, short = meal['label'], when
            else:
                title, short = f"{name} · pulse {n} of {count}", f"{when} ({n}/{count})"
            clips.append({'id': clip_id, **info, 'title': title, 'short': short})
    return {'start': start.strftime(camera.CLIP_ID_FORMAT),
            'end': end.strftime(camera.CLIP_ID_FORMAT), 'clips': clips}


# ----- When to send -----

def _last_sent():
    try:
        with open(STATE_FILE) as f:
            return json.load(f).get('last_sent')
    except (OSError, ValueError, AttributeError):
        return None


def due(now, last_sent, at):
    """Whether to send now: inside SEND_WITHIN of today's send time, and not
    sent today yet."""
    target = now.replace(hour=at[0], minute=at[1], second=0, microsecond=0)
    return target <= now < target + SEND_WITHIN and last_sent != now.date().isoformat()


def tick(now):
    """One check; sends at most once a day. Never raises."""
    try:
        if not enabled() or not due(now, _last_sent(), send_at()):
            return False
        # Marked before sending: a failed send is logged once, not retried
        # every 30 s, and a restart in the window doesn't send it twice
        os.makedirs(os.path.dirname(STATE_FILE), exist_ok=True)
        write_atomic(STATE_FILE, json.dumps({'last_sent': now.date().isoformat()}))
        send_digest(now)
        return True
    except Exception:
        log.exception("Daily digest failed — feeding is unaffected")
        return False


def run_forever(sleep=time.sleep, clock=datetime.now):
    while True:
        tick(clock())
        sleep(CHECK_EVERY_S)


def start():
    thread = threading.Thread(target=run_forever, name='digest', daemon=True)
    thread.start()
    return thread
