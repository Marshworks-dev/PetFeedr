"""Shared core: logging, feeding, and schedule generation.

Imported by both the scheduler entry point (PetFeedr.py) and the web
interface — a plain module avoids the double-import trap of importing
the entry script itself (which would run twice as __main__ and PetFeedr).
"""

import os
import random
import re
import json
import schedule
import logging
import threading
import time
from logging.handlers import TimedRotatingFileHandler
from datetime import datetime, timedelta, date
from servo_controller import (trigger_servo, trigger_pulse, trigger_unjam, log_completed,
                              graze_pulse_count, DEFAULT_PORTION, GRAZE_JIGGLE_EVERY, GRAZE_SPAN_S,
                              PORTION_SIZES, UNJAM_PORTION, UNJAM_SOURCE)
from DRV8825 import on_raspberry_pi
from feeding_stats import (PORTION_CUPS, LEGACY_PORTION_CUPS, COMPLETED_RE, parse_weekly_stats,
                           calculate_consumption_rate, read_all_log_lines)
import hopper
import manual_limit
import meal_alerts
import notify
import events
import schedule_store
import graze_rules
from atomicfile import write_atomic

# One lock for everything that touches the schedule files, the job registry,
# or the motor. The `schedule` library has no thread safety of its own, and
# Flask request threads mutate state while the main loop runs jobs. RLock:
# resync_today() runs pending jobs, and feed_pet re-acquires under it.
STATE_LOCK = threading.RLock()

# App logger: owns feeding_log.txt. propagate=False keeps werkzeug/root
# noise out of the feed log; root still gets a console handler so HTTP
# access lines reach stderr (journald under systemd).
log = logging.getLogger('petfeedr')

LOG_FILE = 'feeding_log.txt'


def setup_logging(console_only=False):
    """Configure the petfeedr logger. Idempotent; called from entry points
    only (not at import) so tests and tooling don't touch the log file.

    console_only: dev/standalone mode — skip the file handler so a second
    process can never race the service's midnight rotation.
    """
    if log.handlers:
        return
    log.setLevel(logging.INFO)
    log.propagate = False
    formatter = logging.Formatter('%(asctime)s - %(levelname)s - %(message)s')

    console_handler = logging.StreamHandler()
    console_handler.setFormatter(formatter)
    log.addHandler(console_handler)

    if not console_only:
        # 'midnight' (not 'D') so rotation aligns with calendar days —
        # the daily stats assume file boundaries fall at 00:00.
        file_handler = TimedRotatingFileHandler(LOG_FILE, when='midnight', backupCount=14)
        file_handler.setFormatter(formatter)
        log.addHandler(file_handler)

    # Root catches everything else (werkzeug) on stderr only.
    logging.basicConfig(level=logging.INFO)

# File to store today's randomized schedule (for web UI display)
TODAYS_SCHEDULE_FILE = 'todays_schedule.json'


def feed_pet(portion=DEFAULT_PORTION, source='scheduled', base_time=None, scheduled_for=None,
             late_by_min=None):
    """Feed the pet with the specified portion size. Returns True on success.

    Locked so a manual feed (Flask thread) can never drive the motor
    concurrently with a scheduled feed (main thread). The servo's
    "Feeding completed" line is the log record the stats parse; the
    event journal gets the same dispense with its numbers (base_time and
    scheduled_for are the schedule's HH:MM pair, None for manual feeds;
    late_by_min is set only by a startup catch-up).

    A dispense failure is the worst failure mode this device has — a
    silently unfed pet — so it pushes a phone notification, not just a log.
    """
    with STATE_LOCK:
        if portion not in PORTION_SIZES:
            # A size that no longer exists (a "tiny" from an older schedule
            # file): feed the default and record it as what was dispensed
            log.warning(f"Unknown portion {portion!r} — feeding a {DEFAULT_PORTION}")
            portion = DEFAULT_PORTION
        try:
            if source == UNJAM_SOURCE:
                duration = trigger_unjam()
            else:
                duration = trigger_servo(portion=portion, source=source)
        except Exception as e:
            _record_failure(e, portion, source, base_time, scheduled_for)
            return False
        manual_limit.note(source, portion)
        cups = PORTION_CUPS[portion]
        hopper_cups = _track_hopper(cups)
        events.record('dispense', portion=portion, cups=cups, source=source,
                      duration_s=round(duration, 2) if isinstance(duration, (int, float)) else None,
                      base_time=base_time, scheduled_for=scheduled_for,
                      hopper_cups=hopper_cups, late_by_min=late_by_min)
        return True


def unjam():
    """Rock the paddle wheel free (servo_controller.trigger_unjam). Goes
    through feed_pet because the rock drops food: it's locked, counted as a
    small, journaled as a dispense (so it gets a clip like any feed), pages on a
    motor error like any feed. Returns True on success."""
    return feed_pet(portion=UNJAM_PORTION, source=UNJAM_SOURCE)


def _record_failure(error, portion, source, base_time, scheduled_for):
    """Log, page, and journal a dispense failure. Caller holds STATE_LOCK."""
    manual_limit.note(source, portion)
    log.exception(f"Feeding failed ({portion} portion, {source}): {error}")
    meal_alerts.tell(f"Feeding FAILED ({portion} portion, {source}): {error} — "
                     "the motor may be jammed.", priority=1)
    events.record('failure', portion=portion, source=source, error=str(error),
                  base_time=base_time, scheduled_for=scheduled_for)


# One line per graze pulse; a non-countable line (COMPLETED_RE skips it) that
# marks the slot handled in the log the moment the first pulse lands — the
# graze's own "Feeding completed" line comes GRAZE_SPAN_S later
GRAZE_PULSE_RE = re.compile(r'^(?P<date>\d{4}-\d{2}-\d{2}) .* Graze pulse \d+/\d+ for '
                            r'(?P<slot>\d{2}:\d{2}) slot')


def run_graze(portion, base_time, scheduled_for, late_by_min=None, sleep=time.sleep):
    """Dispense a portion as pulses spread over GRAZE_SPAN_S. Returns True
    once every pulse landed.

    Runs on its own thread (start_graze): STATE_LOCK is taken per pulse and
    released across the gaps, so the scheduler, the UI and manual feeds
    carry on while the cats graze. Each pulse is journaled as it lands, so a
    restart mid-graze can still record what came out (reconcile_grazes).
    A failed pulse stops the graze — grinding on against a jam helps no one.
    """
    count = graze_pulse_count(portion)
    gap = GRAZE_SPAN_S / (count - 1)
    started = time.monotonic()
    log.info(f"Grazing {portion} portion for the {scheduled_for} slot: "
             f"{count} pulses over {GRAZE_SPAN_S // 60} min")
    for i in range(count):
        if i:
            sleep(gap)
        with STATE_LOCK:
            try:
                trigger_pulse(jiggle=i % GRAZE_JIGGLE_EVERY == 0)
            except Exception as e:
                _record_failure(e, portion, 'graze', base_time, scheduled_for)
                if i:
                    _record_partial_graze(portion, base_time, scheduled_for, i, count, 'pulse failed')
                return False
            log.info(f"Graze pulse {i + 1}/{count} for {scheduled_for} slot")
            events.record('graze_pulse', portion=portion, base_time=base_time,
                          scheduled_for=scheduled_for, pulse=i + 1, of=count)
    with STATE_LOCK:
        duration = time.monotonic() - started
        log_completed(duration, portion, 'graze', thirds=False)
        cups = LEGACY_PORTION_CUPS.get(portion, 0.25)
        events.record('dispense', portion=portion, cups=cups, source='graze',
                      duration_s=round(duration, 2), base_time=base_time,
                      scheduled_for=scheduled_for, hopper_cups=_track_hopper(cups),
                      late_by_min=late_by_min)
    return True


def graze_crosses_midnight(start):
    """True when a graze starting at `start` would still be pulsing after
    midnight. Those pulses are dated tomorrow, where they'd mark tomorrow's
    same slot as already fed, so such a graze feeds all at once instead."""
    return (start + timedelta(seconds=GRAZE_SPAN_S)).date() != start.date()


def start_graze(portion, base_time, scheduled_for, late_by_min=None):
    """Run a graze in the background. Daemon thread: a shutdown ends it
    between pulses, and main() waits for an in-flight pulse to finish."""
    threading.Thread(target=run_graze, name=f'graze-{scheduled_for}', daemon=True,
                     args=(portion, base_time, scheduled_for, late_by_min)).start()


def _record_partial_graze(portion, base_time, scheduled_for, pulses, count, reason):
    """Record a graze that stopped early. Caller holds STATE_LOCK.

    The journal and the hopper get the exact amount. The log gets a warning,
    not a "Feeding completed" line: that family counts whole portions, and a
    partial graze isn't one, so log-based stats undercount this rare case
    rather than overcount it.
    """
    # Graze pulses were the older motion, so the older amounts price them
    cups = round(LEGACY_PORTION_CUPS.get(portion, 0.25) * pulses / count, 3)
    log.warning(f"Graze for the {scheduled_for} slot stopped after {pulses}/{count} pulses "
                f"(~{cups} cup, {reason})")
    events.record('dispense', portion=portion, cups=cups, source='graze', partial=True,
                  pulses=pulses, base_time=base_time, scheduled_for=scheduled_for,
                  hopper_cups=_track_hopper(cups), late_by_min=None)


def reconcile_grazes(today=None):
    """Startup: a graze cut off by a restart left pulses in the journal but no
    dispense. Record what came out. The rest is dropped on purpose: an unfed
    remainder beats a second meal. Returns the slots reconciled.

    Only today's pulses are read: a graze started within GRAZE_SPAN_S of
    midnight and cut off after it goes unrecorded (no slot that late today)."""
    today = today or date.today()
    with STATE_LOCK:
        todays_events, _ = todays_records(today)
        finished = {e.get('scheduled_for') for e in todays_events
                    if e.get('event') in ('dispense', 'failure')}
        pulses = {}
        for e in todays_events:
            if e.get('event') == 'graze_pulse' and e.get('scheduled_for') not in finished:
                pulses[e['scheduled_for']] = e
        for slot, last in pulses.items():
            _record_partial_graze(last.get('portion'), last.get('base_time'), slot,
                                  last.get('pulse', 0), last.get('of', 1), 'restart')
        return list(pulses)


def _track_hopper(cups):
    """Count the dispense toward hopper level; warn once when running low.
    Returns the counter after this dispense (None if tracking failed).
    Tracking must never break a feeding that already succeeded."""
    try:
        state = hopper.record_dispense(cups)
        rate = calculate_consumption_rate(parse_weekly_stats(), cups_per_lb=hopper.cups_per_lb(state))
        message = hopper.check_low(rate['daily_cups'] if rate else None)
        if message:
            log.info(message)
            notify.send(message)
        return state['cups_since_refill']
    except Exception as e:
        log.warning(f"Hopper tracking failed: {e}")
        return None


def apply_random_offset(time_str, range_minutes, busy, graze=False):
    """Apply a random offset to a time, keeping it clear of other feedings.

    Args:
        time_str: Original time in "HH:MM" format
        range_minutes: Max offset in either direction
        busy: Already-placed feedings to keep clear of, as (start datetime,
            is_graze) pairs. A graze is busy from its start to GRAZE_MIN later.
        graze: Whether this feeding is itself a graze

    Returns:
        New time string in "HH:MM" format. The roll never crosses midnight;
        when no clear time turns up, the original time.
    """
    base_time = datetime.strptime(time_str, "%H:%M")

    def busy_until(start, is_graze):
        return start + timedelta(minutes=graze_rules.GRAZE_MIN if is_graze else 0)

    # Try up to 10 times to find a non-conflicting time
    for _ in range(10):
        offset = random.randint(-range_minutes, range_minutes)
        new_time = base_time + timedelta(minutes=offset)

        # Keep within the same day, either way: a forward roll from 23:45
        # would otherwise land at 00:05, before today's earlier meals
        if new_time.date() != base_time.date():
            new_time = base_time

        # Conflict: less than BUFFER_MIN between the two busy windows (an
        # overlap, or the very same minute, counts)
        new_end = busy_until(new_time, graze)
        conflict = any(
            max((new_time - busy_until(start, is_graze)).total_seconds(),
                (start - new_end).total_seconds()) / 60 < graze_rules.BUFFER_MIN
            for start, is_graze in busy)

        if not conflict:
            return new_time.strftime("%H:%M")

    # If we couldn't find a good time, just use original
    return time_str


_unreadable_told_on = None


def generate_todays_schedule():
    """Read feeding_schedules.txt, roll fresh randomization for non-fixed
    times, and save the result as today's schedule. Does NOT touch the job
    registry — call resync_today() after."""
    global _unreadable_told_on
    # Default randomization range: ±30 minutes
    range_minutes = 30

    with STATE_LOCK:
        entries = schedule_store.read_entries()
        unreadable = schedule_store.unreadable_lines()
        if unreadable and _unreadable_told_on != date.today():
            _unreadable_told_on = date.today()
            log.error(f"Schedule lines that can't be read: {unreadable}")
            meal_alerts.tell(f"{len(unreadable)} line(s) of the feeding schedule can't be read, so those "
                             "meals won't be given. Check the schedule.", priority=1)
        if not entries:
            # A missing or empty schedule means nothing gets fed today. That's
            # never the steady state (a dead SD write, a bad restore), so page.
            if not schedule_store.exists():
                open(schedule_store.SCHEDULES_FILE, 'w').close()
                log.warning(f"{schedule_store.SCHEDULES_FILE} not found. An empty file has been created.")
            else:
                log.warning(f"{schedule_store.SCHEDULES_FILE} is empty. Starting with an empty schedule.")
            meal_alerts.tell("No feedings are scheduled today — check the feeder's schedule.", priority=1)
            save_todays_schedule([])
            return []

        todays_schedule = []
        # Feedings to keep clear of. Fixed ones go in first, so a ±30 roll
        # also steers around a fixed slot later in the file
        busy = [(datetime.strptime(e['time'], "%H:%M"), e['graze'])
                for e in entries if e['is_fixed']]

        for entry in entries:
            time_str, portion, is_fixed = entry['time'], entry['portion'], entry['is_fixed']

            # Apply randomization if not fixed
            if not is_fixed:
                actual_time = apply_random_offset(time_str, range_minutes, busy, entry['graze'])
                busy.append((datetime.strptime(actual_time, "%H:%M"), entry['graze']))
                log.info(f"Randomized: {time_str} → {actual_time} ({portion} portion)")
            else:
                actual_time = time_str
                log.info(f"Fixed time: {actual_time} ({portion} portion)")

            # Store for scheduling and web UI display
            todays_schedule.append({
                'base_time': time_str,
                'actual_time': actual_time,
                'portion': portion,
                'is_fixed': is_fixed,
                'randomized': actual_time != time_str,
                'graze': entry['graze'],
            })

        save_todays_schedule(todays_schedule)
        return todays_schedule


def scheduled_feed(portion, base_time, scheduled_for, graze=False):
    """Job body for a scheduled slot — dispenses at most once per slot per day.

    `graze` is accepted and ignored: graze is switched off, and a slot that
    still carries the flag is fed all at once.

    The Pi has no battery clock: after a power cut it boots on a saved time
    that can be half an hour stale, then jumps forward when NTP syncs. A
    slot fed just before the outage then looks like it's still ahead, gets
    registered again, and would fire a second time. Checking the record
    first makes the job safe against that and any other re-registration.

    That same jump can make a job fire hours after its time. It gets the
    startup catch-up's rule: fed up to CATCH_UP_WINDOW_MIN late, missed after
    that, and said out loud either way.
    """
    with STATE_LOCK:
        now = _now()
        today = now.date()
        late_min = _minutes_late(scheduled_for, now)
        if late_min < -1:
            # Yesterday's job, fired by a jump past midnight. Feeding it now
            # would mark today's slot as done; tell_missed_days reports it
            log.warning(f"Skipping {scheduled_for} feeding — it belongs to an earlier day (clock jump)")
            return False
        status, _ = slot_outcome(scheduled_for, today, *todays_records(today))
        if status:
            log.warning(f"Skipping {scheduled_for} feeding — already recorded as {status} today "
                        "(clock jump or restart)")
            return False
        if late_min > CATCH_UP_WINDOW_MIN:
            _miss([{'actual_time': scheduled_for, 'base_time': base_time, 'portion': portion}], now)
            return False
        if late_min >= 1:
            return _feed_late(portion, base_time, scheduled_for, late_min)
        return feed_pet(portion=portion, base_time=base_time, scheduled_for=scheduled_for)


# systemd-timesyncd creates this on its first sync after boot (/run is tmpfs)
CLOCK_SYNC_FLAG = '/run/systemd/timesync/synchronized'
CLOCK_WAIT_S = 600


def wait_for_clock_sync(timeout_s=CLOCK_WAIT_S, flag=CLOCK_SYNC_FLAG, is_pi=None,
                        sleep=time.sleep, monotonic=time.monotonic):
    """Hold the scheduler until the system clock is NTP-synced. Returns True
    once synced (or off a Pi, where it doesn't apply), False on timeout.

    Scheduling on the stale boot-time clock is what sets up a double feed,
    so wait — but not forever: with no network the pet still has to eat, so
    after timeout_s the feeder runs on the saved time and says so loudly.
    """
    if is_pi is None:
        is_pi = on_raspberry_pi()
    if not is_pi or os.path.exists(flag):
        return True
    log.warning(f"System clock isn't NTP-synced yet (no battery clock on this Pi) — "
                f"holding the scheduler for up to {timeout_s // 60} min")
    started = monotonic()
    while monotonic() - started < timeout_s:
        sleep(5)
        if os.path.exists(flag):
            log.info(f"Clock synced after {int(monotonic() - started)}s — starting the scheduler")
            return True
    log.error("Clock still not synced — scheduling on the saved time, which may be off")
    meal_alerts.tell("Feeder started without a synced clock (no network?). Feed times may be off "
                     "until it syncs.", priority=1)
    return False


def resync_today():
    """Rebuild the job registry from todays_schedule.json.

    Call after any mutation of today's schedule. run_pending() first: a job
    coming due in the sub-second window before clear() would otherwise be
    silently lost — the library zeroes seconds, so re-registering a time
    that just passed lands tomorrow. Same property is what makes this safe:
    already-fired feedings re-register for tomorrow, never again today.
    """
    with STATE_LOCK:
        schedule.run_pending()
        schedule.clear()
        for entry in load_todays_schedule() or []:
            schedule.every().day.at(entry['actual_time']).do(
                scheduled_feed, portion=entry['portion'],
                base_time=entry['base_time'], scheduled_for=entry['actual_time'],
                graze=entry.get('graze', False))


def ensure_today():
    """Startup/day-change entry: reuse today's already-rolled times if the
    file is current — re-randomizing on every restart could re-fire an
    already-dispensed feeding later the same day — else generate fresh.
    Either way, sync the job registry."""
    with STATE_LOCK:
        todays = load_todays_schedule()
        if todays is None:
            todays = generate_todays_schedule()
        resync_today()
        return todays


CATCH_UP_WINDOW_MIN = 60  # later than this, a meal shifts the pet's day — leave it to a human
FED_MATCH_MIN = 2         # a scheduled "completed" line this close to a slot counts as that slot
# Written just before a catch-up dispense; its "completed" line lands late,
# outside FED_MATCH_MIN, so this line is what marks the slot handled in the log
CATCH_UP_RE = re.compile(r'^(?P<date>\d{4}-\d{2}-\d{2}) .* Catching up missed '
                         r'(?P<slot>\d{2}:\d{2}) feeding \((?P<late>\d+) min late\)')


def slot_outcome(actual_time, today, todays_events, log_lines):
    """What happened to one of today's slots: (status, late_min).

    status is 'fed', 'late' (caught up after a restart), 'failed',
    'missed' (too late to catch up), or None when nothing is recorded yet.
    One definition shared by the startup catch-up and the dashboard, so
    what the timeline shows is what the feeder believes.

    The journal is checked first; the log is the fallback because journal
    writes are fail-soft, and a missing event must never turn into a
    second meal.
    """
    found = {}
    for e in todays_events:
        if e.get('scheduled_for') == actual_time:
            found.setdefault(e.get('event'), e)
    if 'dispense' in found and not found['dispense'].get('partial'):
        late = found['dispense'].get('late_by_min')
        return ('late', late) if late else ('fed', None)
    if 'failure' in found:
        return 'failed', None
    # A graze under way, or one a restart cut short: handled either way
    if 'dispense' in found or 'graze_pulse' in found:
        return 'fed', None
    if 'missed' in found:
        return 'missed', found['missed'].get('late_by_min')

    for line in log_lines:
        m = CATCH_UP_RE.match(line)
        if m and m['date'] == today.isoformat() and m['slot'] == actual_time:
            return 'late', int(m['late'])
        m = GRAZE_PULSE_RE.match(line)
        if m and m['date'] == today.isoformat() and m['slot'] == actual_time:
            return 'fed', None
    slot = datetime.combine(today, datetime.strptime(actual_time, "%H:%M").time())
    for line in log_lines:
        m = COMPLETED_RE.match(line.strip())
        # Only a scheduled dispense (or a legacy line with no source) can be
        # a slot's meal. An extra (manual, porch, unjam) near a slot isn't, and a
        # graze's line lands GRAZE_SPAN_S after its own slot, which its
        # pulse lines already match
        if not m or m['date'] != today.isoformat() or m['source'] not in (None, 'scheduled'):
            continue
        fed_at = datetime.strptime(f"{m['date']} {m['time']}", "%Y-%m-%d %H:%M:%S")
        if abs(fed_at - slot) <= timedelta(minutes=FED_MATCH_MIN):
            return 'fed', None
    return None, None


def todays_records(today):
    """(today's journal events, all log lines) — the inputs slot_outcome reads."""
    todays_events = [e for e in events.read_all() if e.get('ts', '').startswith(today.isoformat())]
    return todays_events, read_all_log_lines()


def _now():
    return datetime.now()


def _minutes_late(actual_time, now):
    """Whole minutes from today's slot to now; negative when it's still ahead."""
    slot = datetime.combine(now.date(), datetime.strptime(actual_time, "%H:%M").time())
    return int((now - slot).total_seconds() // 60)


def _feed_late(portion, base_time, scheduled_for, late_min):
    """Give a meal late and say so. A failed one sends its own alert."""
    if not feed_pet(portion=portion, base_time=base_time, scheduled_for=scheduled_for,
                    late_by_min=late_min):
        return False
    if late_min >= 1:
        meal_alerts.tell(f"Gave the {_clock(scheduled_for)} feeding {late_min} min late.", priority=-1)
    return True


def _clock(hhmm):
    return datetime.strptime(hhmm, "%H:%M").strftime("%-I:%M %p")


def _miss(entries, now):
    """Today's meals that are too late to give: tell someone, then record them."""
    if not entries:
        return
    for entry in entries:
        log.warning(f"Missed {entry['actual_time']} feeding ({_minutes_late(entry['actual_time'], now)} "
                    "min ago) — too late to catch up automatically")
    # Told before it's recorded: a power cut in between repeats the alert,
    # the other order would lose it
    _tell_missed([f"{_clock(e['actual_time'])} ({e['portion']})" for e in entries])
    for entry in entries:
        # Recorded so the dashboard and streak show the miss honestly
        events.record('missed', portion=entry['portion'], base_time=entry['base_time'],
                      scheduled_for=entry['actual_time'],
                      late_by_min=_minutes_late(entry['actual_time'], now))


def _tell_missed(meals):
    meal_alerts.tell(f"Missed {'a feeding' if len(meals) == 1 else f'{len(meals)} feedings'}: "
                     f"{', '.join(meals)}. No food was given for "
                     f"{'it' if len(meals) == 1 else 'them'}.", priority=1)


_told_through = None   # the last day tell_missed_days reported, so a retry stays quiet


def tell_missed_days(now=None):
    """Meals missed on days before today: an outage that ran past midnight.
    Call before today's schedule is generated, which replaces the only record
    of what was due. Returns what was told.

    Not journaled: a 'missed' event stamped today would mark today's slot at
    the same time as handled, and it would never be fed."""
    global _told_through
    now = now or _now()
    with STATE_LOCK:
        try:
            data = _unsaved
            if data is None:
                with open(TODAYS_SCHEDULE_FILE) as f:
                    data = json.load(f)
            last_day = date.fromisoformat(data['date'])
        except FileNotFoundError:
            return []
        if last_day >= now.date() or last_day == _told_through:
            return []
        day_events, log_lines = todays_records(last_day)
        missed = [f"{last_day.strftime('%a')} {_clock(e['actual_time'])} ({e['portion']})"
                  for e in data.get('schedule', [])
                  if slot_outcome(e['actual_time'], last_day, day_events, log_lines)[0] is None]
        # Whole days off never had a schedule rolled, so the set times stand in
        days_off = (now.date() - last_day).days - 1
        meals_a_day = len(schedule_store.read_entries())
        if days_off and meals_a_day:
            missed.append(f"every meal for {days_off} full day{'' if days_off == 1 else 's'} after that")
        if missed:
            log.warning(f"Missed on an earlier day: {', '.join(missed)}")
            meal_alerts.tell(f"Missed on an earlier day: {', '.join(missed)}. "
                             "No food was given for them.", priority=1)
        _told_through = last_day
        return missed


def start_new_day():
    """Midnight, or a clock that jumped past it. Old jobs are dropped before
    the new ones run: one still pending would feed at yesterday's rolled time,
    and again at today's. They stay if today's can't be built, so meals go on."""
    with STATE_LOCK:
        try:
            tell_missed_days()
        except Exception:
            log.exception("Checking the last day for missed meals failed")
        generate_todays_schedule()
        schedule.clear()
        resync_today()
        # The day is built by now: raising would build it again, new times
        # and all, every second
        try:
            catch_up_missed()
        except Exception:
            log.exception("Catch-up on the new day failed")
            meal_alerts.tell("The feeder couldn't check for missed meals. Look at the bowl.", priority=1)


def catch_up_missed(now=None):
    """Startup: dispense today's feedings that came due while the process
    was down (restart, deploy, power blip). resync_today() re-registers a
    passed time for tomorrow, so without this a restart at 07:02 silently
    skips breakfast. Only within CATCH_UP_WINDOW_MIN; an older miss is left
    to a person. Both are told (PROMISES.md).
    Returns the list of actual_times that were caught up."""
    now = now or _now()
    today = now.date()
    caught_up, missed = [], []
    with STATE_LOCK:
        todays_events, log_lines = todays_records(today)
        for entry in load_todays_schedule() or []:
            slot = datetime.combine(today, datetime.strptime(entry['actual_time'], "%H:%M").time())
            # Any recorded outcome — including a failure or an earlier
            # catch-up attempt — means hands off: never a second meal
            if now <= slot or slot_outcome(entry['actual_time'], today, todays_events, log_lines)[0]:
                continue
            if now - slot > timedelta(minutes=CATCH_UP_WINDOW_MIN):
                missed.append(entry)
                continue
            late_min = _minutes_late(entry['actual_time'], now)
            log.info(f"Catching up missed {entry['actual_time']} feeding ({late_min} min late)")
            if _feed_late(entry['portion'], entry['base_time'], entry['actual_time'], late_min):
                caught_up.append(entry['actual_time'])
        _miss(missed, now)
    return caught_up


_unsaved = None        # today's schedule, when the SD card wouldn't take it
_save_failed_on = None


def save_todays_schedule(schedule_data):
    """Save today's schedule. When the card is full or read-only it's kept in
    memory instead: without it no job is registered and nothing gets fed."""
    global _unsaved, _save_failed_on
    data = {
        'date': date.today().isoformat(),
        'schedule': schedule_data
    }
    try:
        write_atomic(TODAYS_SCHEDULE_FILE, json.dumps(data, indent=2))
        _unsaved = None
    except Exception as e:
        log.error(f"Error saving today's schedule: {e}")
        _unsaved = data
        if _save_failed_on != data['date']:
            _save_failed_on = data['date']
            meal_alerts.tell("The feeder can't save to its memory card. Meals go on for now, but it may "
                             "forget what it has fed if it restarts. Check the card.", priority=1)


def _current_entry(entry):
    """A today's-schedule entry as this build feeds it. A file written by
    an older build, earlier the same day, can hold a size that is gone or a
    graze flag: such a slot is fed as the default size, all at once."""
    if entry.get('portion') in PORTION_SIZES and not entry.get('graze'):
        return entry
    entry = dict(entry, graze=False)
    if entry.get('portion') not in PORTION_SIZES:
        entry['portion'] = DEFAULT_PORTION
    return entry


def load_todays_schedule():
    """Load today's schedule. Returns None if needs regeneration."""
    if _unsaved and _unsaved['date'] == date.today().isoformat():
        return [_current_entry(dict(e)) for e in _unsaved['schedule']]
    if not os.path.exists(TODAYS_SCHEDULE_FILE):
        return None

    try:
        with open(TODAYS_SCHEDULE_FILE, 'r') as f:
            data = json.load(f)

        # Check if it's from today
        if data.get('date') == date.today().isoformat():
            return [_current_entry(e) for e in data.get('schedule', [])]
        else:
            return None  # Needs regeneration for new day
    except Exception as e:
        log.error(f"Error loading today's schedule: {e}")
        return None
