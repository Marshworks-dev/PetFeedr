#!/usr/bin/env python3

import ipaddress
import os
import time
from datetime import datetime
from pathlib import Path
from urllib.parse import urlparse
from flask import Flask, Response, request, render_template, jsonify, send_file

import bowl_history
import camera
import digest
from feeder_core import feed_pet, unjam, STATE_LOCK, log, setup_logging
from feeding_stats import day_feedings, PORTION_CUPS
import manual_limit
from servo_controller import PORTION_SIZES, DEFAULT_PORTION
from responses import wants_json, error_response, success_response
from schedule_routes import schedule_bp
from lock_routes import lock_bp, require_unlock, porch_feed
import hopper
import view_state
MAX_REFILL_LBS = 50  # sanity bound — a typo like 700 would wreck the cups-per-lb median

# Cooldown between manual feeds (limits live in manual_limit.py). Monotonic
# stamp; in-memory is fine — a restart is a natural reset
_last_manual_feed = None
# Same, for /unjam's own cooldown
_last_unjam = None

# Configurable port - default 5000, override with PETFEEDR_PORT env var
WEB_PORT = int(os.environ.get('PETFEEDR_PORT', 5000))

app = Flask(__name__)
app.secret_key = os.environ.get('FLASK_SECRET_KEY', os.urandom(24).hex())
# Revalidate static files on every load (a 304 on the LAN). Without it,
# browsers heuristically cache the JS modules and could keep running the
# previous release after a deploy
app.config['SEND_FILE_MAX_AGE_DEFAULT'] = 0
app.register_blueprint(schedule_bp)
app.register_blueprint(lock_bp)


# Names this box answers to. DNS rebinding points an attacker's own name at
# the Pi, so its page counts as same-origin and the Origin check passes; the
# Host header still carries the attacker's name, so refusing unknown names
# stops it. IP literals can't be rebound, and only Tailscale serves *.ts.net.
OWN_HOSTS = {'localhost', 'petfeedr', 'petfeedr.local'}


def own_host(host):
    try:
        name = urlparse(f'//{host}').hostname or ''
    except ValueError:      # a malformed Host such as '[::1'
        return False
    if name in OWN_HOSTS or name.endswith('.ts.net'):
        return True
    try:
        ipaddress.ip_address(name)
        return True
    except ValueError:
        return False


@app.before_request
def reject_unknown_hosts():
    if not own_host(request.host):
        log.warning(f"Rejected request for unknown host {request.host!r} {request.method} {request.path}")
        return error_response('Unknown host', 421)
    return None


@app.before_request
def reject_cross_origin_posts():
    """CSRF guard: the UI has no auth, so any web page open on a LAN device
    could otherwise POST /feed. Browsers always send Origin on cross-origin
    POSTs; a missing Origin (curl, scripts) is let through."""
    if request.method != 'POST':
        return None
    origin = request.headers.get('Origin')
    if origin and urlparse(origin).netloc != request.host:
        log.warning(f"Rejected cross-origin POST {request.path} from {origin}")
        return error_response('Cross-origin request refused', 403)
    return None


# After the Host and Origin checks, so a cross-site or rebound request is
# refused before it can even try a passcode
app.before_request(require_unlock)


@app.route('/')
def index():
    """The page is a shell plus the first state snapshot; static/js renders
    every card from it and keeps it current without reloading."""
    return render_template('index.html',
                           initial_state=view_state.build(),
                           asset_version=view_state.ASSET_VERSION)


@app.route('/api/state')
def api_state():
    """Current dashboard state. Polled by the open page; read-only."""
    return jsonify({'success': True, 'data': view_state.build()})


@app.route('/api/day-detail/<date_str>')
def day_detail(date_str):
    """Return feeding details for a specific date (YYYY-MM-DD)."""
    try:
        datetime.strptime(date_str, "%Y-%m-%d")
    except ValueError:
        return jsonify({'success': False, 'error': 'Invalid date format'}), 400

    feedings, total_cups = day_feedings(date_str)
    # Amounts as words: a third of a cup is 0.3333… as a number
    for f in feedings:
        f['cups_label'] = view_state.cups(f['cups'])
        f['cups'] = round(f['cups'], 3)
    return jsonify({
        'success': True,
        'date': date_str,
        'feedings': feedings,
        'total_cups': round(total_cups, 3),
        'total_cups_label': view_state.cups(total_cups),
        'total_feedings': len(feedings)
    })


@app.route('/camera/latest.jpg')
def camera_latest():
    """The newest bowl picture: straight off the running stream when it is
    delivering, else the newest saved frame. Read-only, and nothing in the
    request picks the file: the path is fixed and the frame is chosen here,
    so there is no filename to traverse with."""
    live = camera.live_frame()
    if live:
        response = Response(live[0], mimetype='image/jpeg')
    else:
        path = camera.latest_frame()
        if not path:
            return error_response('No camera frame yet', 404)
        # abspath: send_file resolves relative paths against the app folder, not the cwd
        response = send_file(os.path.abspath(path), mimetype='image/jpeg')
    response.headers['Cache-Control'] = 'no-cache'
    return response


@app.route('/camera/clips/<clip_id>/<int:index>.jpg')
def camera_clip_frame(clip_id, index):
    """One frame of a feed clip. camera.clip_frame_path checks the clip name
    against its exact format and the index against the clip's frame count;
    anything else is a 404, so no request path reaches the filesystem."""
    path = camera.clip_frame_path(clip_id, index)
    if not path:
        return error_response('No such clip frame', 404)
    response = send_file(os.path.abspath(path), mimetype='image/jpeg')
    # A saved clip never changes
    response.headers['Cache-Control'] = 'private, max-age=86400, immutable'
    return response


@app.route('/camera/frame/<name>')
def camera_saved_frame(name):
    """One saved 5-minute frame, for the bowl history. Behind the unlock
    (lock_routes gates every /camera/ read but the latest picture);
    camera.saved_frame_path only answers for a name the folder lists."""
    path = camera.saved_frame_path(name)
    if not path:
        return error_response('No such frame', 404)
    response = send_file(os.path.abspath(path), mimetype='image/jpeg')
    # A saved frame never changes. Private: never kept by a shared cache
    response.headers['Cache-Control'] = 'private, max-age=86400, immutable'
    return response


@app.route('/camera/preview/<name>')
def camera_frame_preview(name):
    """The small copy of a saved frame, shown while the timeline is dragged.
    Gated like the frames (every /camera/ read but the latest picture);
    camera.saved_preview_path only answers for a name both folders list."""
    path = camera.saved_preview_path(name)
    if not path:
        return error_response('No such preview', 404)
    response = send_file(os.path.abspath(path), mimetype='image/jpeg')
    response.headers['Cache-Control'] = 'private, max-age=86400, immutable'
    return response


@app.route('/api/camera/day/<date_str>')
def camera_day(date_str):
    """One day of the bowl history: frames, feeds with their clips and bowl
    readings, blind-camera alerts. Behind the unlock; read-only."""
    day = bowl_history.parse_day(date_str)
    if day is None:
        return jsonify({'success': False, 'error': 'Pick a day in the last 7 days (YYYY-MM-DD)'}), 400
    return jsonify({'success': True, 'data': bowl_history.day_view(day)})


@app.route('/api/camera/reel')
def camera_reel():
    """The daily digest's reel: the feed clips of the 24 h ending at ?end=
    (a clip-id-shaped time; now when absent). Behind the unlock like every
    /api/camera/ read; the clip list comes from the server's own folder."""
    raw = request.args.get('end')
    end = datetime.now() if raw is None else digest.parse_end(raw)
    if end is None:
        return jsonify({'success': False, 'error': 'Not a reel in the last 14 days'}), 400
    return jsonify({'success': True, 'data': digest.reel(end)})


@app.route('/feed', methods=['POST'])
def trigger_feeding():
    global _last_manual_feed
    porch = porch_feed()
    portion = request.form.get('portion', DEFAULT_PORTION)

    if porch:
        # Porch gives one small and nothing else; a wrong size is refused,
        # never quietly changed into a feed nobody asked for
        if portion != 'small' or 'portion' not in request.form:
            return error_response('Porch can only give a small portion', 400)
    elif portion not in PORTION_SIZES:
        # A size that doesn't exist (an older page's "tiny") is refused,
        # never quietly changed into a feed nobody asked for
        return error_response('Unknown portion size', 400)

    # Check-and-dispense under the lock so two racing requests can't both pass
    with STATE_LOCK:
        if porch and manual_limit.extra_given_today():
            log.warning("Porch feed refused: an extra was already given today")
            return error_response('An extra was already given today', 429)
        # None, not 0.0: monotonic() can start near zero, which would refuse
        # every feed for the first minute after boot
        since_last = None if _last_manual_feed is None else time.monotonic() - _last_manual_feed
        if since_last is not None and since_last < manual_limit.COOLDOWN_S:
            return error_response(
                f'Just fed — try again in {int(manual_limit.COOLDOWN_S - since_last) + 1}s', 429)
        refused = _over_manual_cap(PORTION_CUPS[portion], 'Manual feed')
        if refused:
            return refused

        # No separate "Manual feeding triggered" line — the servo's completed
        # line carries the source, and a second line would double-count in stats
        ok = feed_pet(portion=portion, source='porch' if porch else 'manual')
        if ok:
            _last_manual_feed = time.monotonic()

    if ok:
        return success_response(f'Dispensed {portion} portion')
    return error_response('Feeding failed — check the feeder', 500)


def _over_manual_cap(cups, what):
    """The 429 for an extra that would pass today's manual cap, else None.
    Caller holds STATE_LOCK, so the check and the dispense can't be raced."""
    if not manual_limit.over_cap(cups):
        return None
    used = view_state.cups(manual_limit.used_today_cups())
    allowance = view_state.cups(manual_limit.allowance_cups())
    log.warning(f"{what} refused: {used} of {allowance} of extras used today")
    return error_response(
        f'Manual limit reached — {used} of {allowance} used today (resets at midnight)', 429)


@app.route('/unjam', methods=['POST'])
def unjam_wheel():
    """Rock the paddle wheel to free a wedged kernel. It drops about a
    small's worth and is counted as one, but it is a repair, not a treat:
    it doesn't use the extras allowance. It has its own daily limit and
    cooldown. The Porch key doesn't open it (lock_routes.porch_feed is
    /feed only)."""
    global _last_unjam
    with STATE_LOCK:
        since_last = None if _last_unjam is None else time.monotonic() - _last_unjam
        if since_last is not None and since_last < manual_limit.UNJAM_COOLDOWN_S:
            return error_response(
                f'Just rocked it — try again in {int(manual_limit.UNJAM_COOLDOWN_S - since_last) + 1}s', 429)
        if not manual_limit.unjams_left():
            log.warning(f"Unjam refused: {manual_limit.UNJAM_DAILY_LIMIT} already today")
            return error_response(
                f'Unjam limit reached — {manual_limit.UNJAM_DAILY_LIMIT} today (resets at midnight). '
                'If it is still jammed, turn the wheel by hand.', 429)
        ok = unjam()
        if ok:
            _last_unjam = time.monotonic()

    if ok:
        return success_response('Rocked the wheel — watch the bowl')
    return error_response('Unjam failed — check the feeder', 500)


@app.route('/refill', methods=['POST'])
def refill():
    """Record a hopper refill with a rough estimate of what was left."""
    try:
        remaining_pct = float(request.form.get('remaining_pct', ''))
    except ValueError:
        if wants_json():
            return jsonify({'success': False, 'message': 'Invalid percentage'}), 400
        return "Invalid percentage", 400
    if not 0 <= remaining_pct <= 95:
        if wants_json():
            return jsonify({'success': False, 'message': 'Percentage must be between 0 and 95'}), 400
        return "Percentage must be between 0 and 95", 400

    # Weight is optional — blank means "didn't weigh it", not an error
    lbs_raw = request.form.get('lbs_added', '').strip()
    lbs_added = None
    if lbs_raw:
        try:
            lbs_added = float(lbs_raw)
        except ValueError:
            lbs_added = -1  # falls through to the range check below
        if not 0 < lbs_added <= MAX_REFILL_LBS:
            message = f'Pounds added must be between 0 and {MAX_REFILL_LBS}'
            if wants_json():
                return jsonify({'success': False, 'message': message}), 400
            return message, 400

    with STATE_LOCK:
        state = hopper.record_refill(remaining_pct, lbs_added)
    capacity = hopper.capacity_cups(state)
    log.info(f"Hopper refilled (was ~{remaining_pct:.0f}% full"
             + (f", {lbs_added:g} lb added)" if lbs_added else ")"))

    if capacity:
        message = f'Refill recorded — hopper holds ~{capacity} cups'
    else:
        message = 'Refill recorded'
    return success_response(message)


@app.route('/sw.js')
def service_worker():
    """Serve service worker from root scope."""
    # The asset version is stamped into the worker so every deploy changes
    # its bytes: browsers install the new worker and drop the old cache
    # without anyone bumping a cache name by hand
    body = (Path(app.static_folder) / 'sw.js').read_text().replace(
        '__ASSET_VERSION__', view_state.ASSET_VERSION)
    return body, 200, {
        'Content-Type': 'application/javascript',
        'Cache-Control': 'no-cache',
        'Service-Worker-Allowed': '/'
    }


def main():
    """Standalone dev entry — UI only, no scheduler. Console-only logging so
    a dev instance can never race the service's log rotation."""
    setup_logging(console_only=True)
    log.info(f"Starting web interface (standalone dev) on port {WEB_PORT}")
    app.run(host='0.0.0.0', port=WEB_PORT, debug=os.environ.get('FLASK_DEBUG', 'false').lower() == 'true')


if __name__ == '__main__':
    main()
