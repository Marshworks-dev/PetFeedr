"""Schedule-editing routes: add, delete, toggle fixed or graze, change portion.

Each writes feeding_schedules.txt and today's schedule under STATE_LOCK,
then resyncs the job registry so the edit takes effect immediately.
"""

from datetime import date, datetime
from flask import Blueprint, request

from feeder_core import (load_todays_schedule, save_todays_schedule, slot_outcome, todays_records,
                         apply_random_offset, resync_today, STATE_LOCK, log)
from responses import error_response, success_response
from servo_controller import PORTION_SIZES, DEFAULT_PORTION
import graze_rules
import schedule_store

# Blueprint: keeps this group in its own file while URLs stay unchanged
schedule_bp = Blueprint('schedule', __name__)


def valid_hhmm(value):
    """Strict zero-padded HH:MM — the scheduler and the file format both assume it."""
    try:
        return datetime.strptime(value, "%H:%M").strftime("%H:%M") == value
    except (TypeError, ValueError):
        return False


def _now():
    return datetime.now()


def replace_today_entry(base_time, portion, is_fixed, graze=False):
    """Re-roll one entry in today's schedule (or add it). Caller holds STATE_LOCK.
    Returns (actual_time, feeds_today).

    A slot that is new to today and whose time has already passed stays out
    of today's schedule. Its job can't fire before tomorrow, and listed today
    it reads as a missed meal: to the dashboard, to the startup catch-up
    (which would journal the miss) and to an outside watchdog. It joins at
    midnight, when the day's schedule is rebuilt from the file.
    """
    current = load_todays_schedule() or []
    before = next((s['actual_time'] for s in current if s['base_time'] == base_time), None)
    was_today = before is not None
    todays_schedule = [s for s in current if s['base_time'] != base_time]
    if is_fixed:
        actual_time = base_time
    else:
        busy = [(datetime.strptime(s['actual_time'], "%H:%M"), s.get('graze', False))
                for s in todays_schedule]
        actual_time = apply_random_offset(base_time, graze_rules.VARY_MIN, busy, graze)
    # Same minute counts as passed: the scheduler registers a time that is
    # not still ahead for tomorrow
    now = _now().strftime("%H:%M")
    if was_today and actual_time <= now < before:
        # The new time has already passed and the old one hasn't: taking it
        # would skip the meal, so today keeps the time it had
        actual_time = before
    feeds_today = was_today or actual_time > now
    if feeds_today:
        todays_schedule.append({
            'base_time': base_time,
            'actual_time': actual_time,
            'portion': portion,
            'is_fixed': is_fixed,
            'randomized': actual_time != base_time,
            'graze': graze,
        })
    save_todays_schedule(todays_schedule)
    resync_today()
    return actual_time, feeds_today


@schedule_bp.route('/add', methods=['POST'])
def add_job():
    feeding_time = request.form.get('feeding_time', '')
    portion = request.form.get('portion', DEFAULT_PORTION)
    # Randomize is ON by default; if unchecked, the time is fixed
    is_fixed = request.form.get('randomize') != 'on'

    # A size that doesn't exist is refused, never quietly turned into another
    if portion not in PORTION_SIZES:
        return error_response('Unknown portion size', 400)
    # A malformed time in the file would crash tomorrow's schedule generation
    if not valid_hhmm(feeding_time):
        return error_response('Feeding time must be HH:MM', 400)

    try:
        with STATE_LOCK:
            entries = schedule_store.read_entries()
            if any(e['time'] == feeding_time for e in entries):
                return error_response('Feeding time already exists', 409)
            problem = graze_rules.spacing_problem(feeding_time, False, entries)
            if problem:
                return error_response(problem, 409)
            entries.append({'time': feeding_time, 'portion': portion, 'is_fixed': is_fixed})
            schedule_store.write_entries(entries)
            actual_time, feeds_today = replace_today_entry(feeding_time, portion, is_fixed)

        feeding_time_12h = datetime.strptime(feeding_time, "%H:%M").strftime("%I:%M %p").lstrip("0")
        actual_time_12h = datetime.strptime(actual_time, "%H:%M").strftime("%I:%M %p").lstrip("0")

        # Appended, so a log reader matching "Added feeding time: <time>" still does
        when = '' if feeds_today else ', starts tomorrow'
        if is_fixed:
            log.info(f"Added feeding time: {feeding_time_12h} ({portion} portion) (fixed){when}")
        else:
            log.info(f"Added feeding time: {feeding_time_12h} → {actual_time_12h} ({portion} portion){when}")

        return success_response(f'Added {feeding_time_12h} feeding'
                                + ('' if feeds_today else ', starting tomorrow'))

    except Exception as e:
        log.error(f"Error adding feeding time: {e}")
        return error_response('Error adding feeding time', 500)


@schedule_bp.route('/delete', methods=['POST'])
def delete_job():
    base_time = request.form.get('base_time', '')
    try:
        with STATE_LOCK:
            entries = schedule_store.read_entries()
            schedule_store.write_entries([e for e in entries if e['time'] != base_time])

            todays_schedule = [s for s in load_todays_schedule() or [] if s['base_time'] != base_time]
            save_todays_schedule(todays_schedule)
            resync_today()

        log.info(f"Deleted feeding time: {base_time}")
        return success_response('Feeding deleted')
    except Exception as e:
        log.error(f"Error deleting feeding time: {e}")
        return error_response('Error deleting feeding time', 500)


@schedule_bp.route('/toggle_fixed', methods=['POST'])
def toggle_fixed():
    """Toggle the fixed status of a feeding time."""
    base_time = request.form.get('base_time', '')
    try:
        with STATE_LOCK:
            entries = schedule_store.read_entries()
            target = next((e for e in entries if e['time'] == base_time), None)
            if target is None:
                return error_response('Feeding time not found', 404)
            # Fixed → ±30 lets a graze roll half an hour later, past midnight
            problem = target['is_fixed'] and target['graze'] and \
                graze_rules.midnight_problem(base_time, is_fixed=False)
            if problem:
                return error_response(problem, 409)
            target['is_fixed'] = not target['is_fixed']
            schedule_store.write_entries(entries)
            todays_schedule = load_todays_schedule() or []
            todays_entry = next((s for s in todays_schedule if s['base_time'] == base_time), None)
            today = date.today()
            if todays_entry and slot_outcome(todays_entry['actual_time'], today,
                                             *todays_records(today))[0]:
                # Already handled today: a re-rolled time would register a
                # second meal, so the change starts tomorrow
                todays_entry['is_fixed'] = target['is_fixed']
                save_todays_schedule(todays_schedule)
                resync_today()
            else:
                replace_today_entry(base_time, target['portion'], target['is_fixed'],
                                    target.get('graze', False))

        status = 'fixed' if target['is_fixed'] else 'randomized'
        return success_response(f'Feeding set to {status}')
    except Exception as e:
        log.error(f"Error toggling fixed status: {e}")
        return error_response('Error toggling fixed status', 500)


@schedule_bp.route('/toggle_graze', methods=['POST'])
def toggle_graze():
    """Graze is switched off: every feeding is given all at once, so there
    is nothing to switch on. The route stays so an older open page gets a
    plain answer instead of a 404."""
    return error_response('Graze is switched off. Feedings are given all at once.', 400)


@schedule_bp.route('/update_portion', methods=['POST'])
def update_portion():
    """Update the portion size for an existing feeding time."""
    base_time = request.form.get('base_time', '')
    new_portion = request.form.get('portion', DEFAULT_PORTION)

    if new_portion not in PORTION_SIZES:
        return error_response('Unknown portion size', 400)

    try:
        with STATE_LOCK:
            entries = schedule_store.read_entries()
            for entry in entries:
                if entry['time'] == base_time:
                    entry['portion'] = new_portion
            schedule_store.write_entries(entries)

            # Keep today's schedule in step so the already-registered job
            # dispenses the new portion today, not tomorrow
            todays_schedule = load_todays_schedule() or []
            for entry in todays_schedule:
                if entry['base_time'] == base_time:
                    entry['portion'] = new_portion
            save_todays_schedule(todays_schedule)
            resync_today()

        log.info(f"Updated portion for {base_time} to {new_portion}")
        return success_response(f'Portion updated to {new_portion}')
    except Exception as e:
        log.error(f"Error updating portion: {e}")
        return error_response('Error updating portion', 500)
