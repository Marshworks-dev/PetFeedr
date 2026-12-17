"""Bench session: compare dispense patterns by weighing what each one drops.

Run by hand on the feeder, between feeds, with someone catching each run in
a numbered bag. Every pattern turns the wheel by the same net angle as one
Small, so the weights are comparable and the food goes back in the hopper.

    python bench_dispense.py plan      # a new session: 4 patterns x 5 runs, shuffled
    python bench_dispense.py next      # fire the next run into the next bag
    python bench_dispense.py weigh 31.2 30.8 29.9 33.0 31.4   # grams, in bag order
    python bench_dispense.py report    # spread per pattern

Bench runs are not feeds. They write no "Feeding completed" line, no event
and no hopper change; the session file (data/bench_session.json) is the
only record.

This is a separate process from the feeder service, so it can't take
STATE_LOCK. Instead `next` reads today's schedule and refuses to run near a
feed or inside a graze. It can't see a manual feed from the dashboard:
don't tap Feed or Unjam while a session is running.
"""

import json
import math
import os
import random
import statistics
import sys
import time
from datetime import datetime, timedelta

from atomicfile import write_atomic
from servo_controller import (GRAZE_SPAN_S,
                              STEP_DELAY, _motor)

SESSION_FILE = os.path.join('data', 'bench_session.json')
TODAYS_SCHEDULE_FILE = 'todays_schedule.json'

RUNS_PER_PATTERN = 5
BAGS = 5            # runs per round: weigh and empty the bags before the next
GUARD_MIN = 3       # keep this far from a scheduled feed, either side

# The 12-16 session's own step counts, written out here: the patterns are a
# record of what was weighed, so they don't follow the feeder's sizes when
# those change
NET_STEPS = 100     # net forward rotation of every pattern
JIGGLE_STEPS = 40   # the short back swing a Small used on 12-16

# Each pattern: its moves in order, then seconds per half pulse. Steps are the
# same units servo_controller counts in; net_steps() checks every pattern
# comes to NET_STEPS. The step mode is left alone: on this driver HAT it is
# set by the DIP switches unless the board was modified, so a pattern that
# changed it in software would silently turn the wheel a different distance.
BACK, FORWARD = 'backward', 'forward'
PATTERNS = {
    # What a Small did on 12-16
    'current': ([(BACK, JIGGLE_STEPS), (FORWARD, NET_STEPS + JIGGLE_STEPS)], STEP_DELAY),
    # The Unjam rock's swing before the push
    'wide-rock': ([(BACK, 100), (FORWARD, NET_STEPS + 100)], STEP_DELAY),
    # Today's moves at half the step rate
    'slow': ([(BACK, JIGGLE_STEPS), (FORWARD, NET_STEPS + JIGGLE_STEPS)], STEP_DELAY * 2),
    # Today's jiggle twice over before the push
    'double-rock': ([(BACK, JIGGLE_STEPS), (FORWARD, JIGGLE_STEPS),
                     (BACK, JIGGLE_STEPS), (FORWARD, NET_STEPS + JIGGLE_STEPS)], STEP_DELAY),
}


class BenchError(Exception):
    """A refusal with a message for the person running the session."""


def net_steps(name):
    moves, _ = PATTERNS[name]
    return sum(steps if direction == FORWARD else -steps for direction, steps in moves)


def plan_runs(rng):
    """RUNS_PER_PATTERN blocks, each a fresh shuffle of every pattern, so the
    hopper emptying over the session can't favour one pattern."""
    order = []
    for _ in range(RUNS_PER_PATTERN):
        block = list(PATTERNS)
        rng.shuffle(block)
        order.extend(block)
    return [{'n': i + 1, 'pattern': name, 'fired_at': None, 'elapsed': None, 'grams': None}
            for i, name in enumerate(order)]


def load_session():
    try:
        with open(SESSION_FILE) as f:
            return json.load(f)
    except FileNotFoundError:
        raise BenchError("No session yet. Run: bench_dispense.py plan")


def save_session(session):
    os.makedirs(os.path.dirname(SESSION_FILE), exist_ok=True)
    write_atomic(SESSION_FILE, json.dumps(session, indent=2))


def feed_nearby(now, schedule_data):
    """The scheduled feed that makes `now` unsafe for a bench run, as text, or
    None when clear. Raises BenchError when the schedule isn't today's: a
    stale file says nothing about what is due."""
    if schedule_data.get('date') != now.date().isoformat():
        raise BenchError("todays_schedule.json isn't today's, so I can't tell what is due. "
                         "Wait for the feeder to rebuild it.")
    guard = timedelta(minutes=GUARD_MIN)
    for entry in schedule_data.get('schedule', []):
        hour, minute = map(int, entry['actual_time'].split(':'))
        start = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        span = timedelta(seconds=GRAZE_SPAN_S) if entry.get('graze') else timedelta(0)
        if start - guard <= now <= start + span + guard:
            return entry['actual_time'] + (' (graze)' if entry.get('graze') else '')
    return None


def read_schedule():
    try:
        with open(TODAYS_SCHEDULE_FILE) as f:
            return json.load(f)
    except FileNotFoundError:
        raise BenchError("No todays_schedule.json here. Run this from the PetFeedr folder.")


def run_pattern(name):
    """Drive the motor through one pattern. Always de-energizes after.
    Returns the elapsed seconds."""
    moves, delay = PATTERNS[name]
    start = time.time()
    motor = None
    try:
        motor = _motor()
        for i, (direction, steps) in enumerate(moves):
            if i:
                time.sleep(0.1)
            motor.TurnStep(Dir=direction, steps=steps, stepdelay=delay)
        return time.time() - start
    finally:
        if motor:
            motor.Stop()


def unweighed(session):
    return [r for r in session['runs']
            if r['fired_at'] and r['grams'] is None and not r.get('void')]


def cmd_plan(seed=None):
    if os.path.exists(SESSION_FILE):
        old = load_session()
        if any(r['fired_at'] for r in old['runs']):
            # Keep a session that has data instead of overwriting it
            kept = SESSION_FILE.replace('.json', '-' + old['created'].replace(':', '') + '.json')
            os.replace(SESSION_FILE, kept)
            print(f"Kept the previous session as {kept}")
    seed = seed if seed is not None else random.randrange(10**6)
    session = {'created': datetime.now().isoformat(timespec='seconds'), 'seed': seed,
               'runs': plan_runs(random.Random(seed))}
    save_session(session)
    print(f"Planned {len(session['runs'])} runs in rounds of {BAGS} bags (seed {seed}).")


def cmd_next(now=None):
    session = load_session()
    if len(unweighed(session)) >= BAGS:
        raise BenchError(f"{BAGS} bags are waiting to be weighed. Run: bench_dispense.py weigh <grams...>")
    todo = [r for r in session['runs'] if not r['fired_at']]
    if not todo:
        raise BenchError("Every run has fired. Weigh the last bags, then: bench_dispense.py report")
    run = todo[0]
    now = now or datetime.now()
    busy = feed_nearby(now, read_schedule())
    if busy:
        raise BenchError(f"Scheduled feed at {busy} is too close. Nothing ran.")

    bag = (run['n'] - 1) % BAGS + 1
    print(f"Run {run['n']}/{len(session['runs'])}: {run['pattern']} into bag {bag}")
    run['fired_at'] = now.isoformat(timespec='seconds')
    try:
        run['elapsed'] = round(run_pattern(run['pattern']), 2)
    except Exception as error:
        # The wheel may have moved before it failed, so the bag can't be
        # trusted and the run can't be repeated like-for-like: void it
        run['void'] = str(error)
        save_session(session)
        print(f"  run {run['n']} failed and is void. Empty bag {bag} back into the hopper; "
              "don't weigh it.", file=sys.stderr)
        raise
    save_session(session)
    print(f"  done in {run['elapsed']}s")


def cmd_weigh(grams):
    session = load_session()
    waiting = unweighed(session)
    if not waiting:
        raise BenchError("No fired runs are waiting for a weight.")
    if len(grams) != len(waiting):
        raise BenchError(f"{len(waiting)} bags are waiting but {len(grams)} weights were given. "
                         "Nothing recorded.")
    for g in grams:
        # float() takes "nan" and "inf"; one of those would poison the report
        if not math.isfinite(g) or g < 0:
            raise BenchError(f"{g} isn't a weight. Nothing recorded.")
    for run, g in zip(waiting, grams):
        run['grams'] = g
    save_session(session)
    for run in waiting:
        print(f"  run {run['n']} ({run['pattern']}): {run['grams']} g")


def summarize(session):
    """{pattern: {'grams': [...], 'mean', 'sd', 'min', 'max'}} for weighed runs."""
    out = {}
    for name in PATTERNS:
        grams = [r['grams'] for r in session['runs'] if r['pattern'] == name and r['grams'] is not None]
        if not grams:
            continue
        out[name] = {
            'grams': grams,
            'mean': statistics.mean(grams),
            'sd': statistics.stdev(grams) if len(grams) > 1 else 0.0,
            'min': min(grams),
            'max': max(grams),
        }
    return out


def cmd_report():
    summary = summarize(load_session())
    if not summary:
        raise BenchError("Nothing weighed yet.")
    for name, s in summary.items():
        print(f"{name:10} n={len(s['grams'])}  mean {s['mean']:.1f} g  sd {s['sd']:.1f}  "
              f"min {s['min']:.1f}  max {s['max']:.1f}   {s['grams']}")


def main(argv):
    if not argv:
        print(__doc__)
        return 2
    command, args = argv[0], argv[1:]
    try:
        if command == 'plan':
            cmd_plan(int(args[0]) if args else None)
        elif command == 'next':
            cmd_next()
        elif command == 'weigh':
            cmd_weigh([float(a) for a in args])
        elif command == 'report':
            cmd_report()
        else:
            print(__doc__)
            return 2
    except BenchError as error:
        print(f"✗ {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
