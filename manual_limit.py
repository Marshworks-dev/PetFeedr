"""Daily cap on manual feeds — shared by the /feed route and the dashboard.

Manual feeds are capped per day so a double-tap, a kid with the phone, or a
stray request can't empty the hopper into the bowl. The allowance is half the
scheduled daily total (in whole thirds of a cup), with a floor so a light (or empty) schedule still
leaves room for a real top-up. Resets at midnight.
"""

import math
from datetime import date

import events
from feeding_stats import PORTION_CUPS, CAPPED_SOURCES, day_feedings
from servo_controller import UNJAM_SOURCE
import schedule_store

CAP_FRACTION = 0.5
CAP_FLOOR_CUPS = 2 / 3  # two smalls or one medium: sizes are thirds of a cup
# Float sums of thirds land a hair either side of the limit
EPSILON = 1e-9
COOLDOWN_S = 60
# Unjam's own cooldown: long enough to see on the camera whether a rock worked
UNJAM_COOLDOWN_S = 120
# An unjam is a repair, not a treat, so it sits outside the extras cap: a
# jam can always be cleared, however many extras were given. Its own limit
# stops the button becoming a second way to feed
UNJAM_DAILY_LIMIT = 3


def allowance_cups():
    scheduled = sum(PORTION_CUPS[e['portion']] for e in schedule_store.read_entries())
    # Rounded down to whole thirds: an extra is whole swings, so a part of
    # one could never be given anyway
    thirds = math.floor(scheduled * CAP_FRACTION * 3 + EPSILON)
    return max(CAP_FLOOR_CUPS, thirds / 3)


# What this process has seen leave the feeder today. The log and the journal
# are files, and on a full SD card neither grows: counting only them, the
# limits would never be reached
_seen = {'day': None, 'feeds': []}


def note(source, portion):
    """Count a dispense, or one that failed. feed_pet calls it for every one."""
    today = date.today()
    if _seen['day'] != today:
        _seen.update(day=today, feeds=[])
    _seen['feeds'].append({'type': source, 'cups': PORTION_CUPS.get(portion, 0)})


def _given_today(sources):
    """Today's dispenses from these sources, and the ones that failed. A
    motor that stops partway has already dropped food and writes no
    "completed" line, so a failure counts in full: otherwise tapping again
    after each one would never reach the limit."""
    today = date.today().isoformat()
    feedings, _ = day_feedings(today)
    failed = [{'type': e.get('source'), 'cups': PORTION_CUPS.get(e.get('portion'), 0)}
              for e in events.read_all()
              if e.get('event') == 'failure' and e.get('ts', '').startswith(today)]
    recorded = [f for f in feedings + failed if f['type'] in sources]
    seen = [f for f in _seen['feeds'] if f['type'] in sources] if _seen['day'] == date.today() else []
    return max(recorded, seen, key=lambda feeds: sum(f['cups'] for f in feeds))


def _extras_today():
    return _given_today(CAPPED_SOURCES)


def unjams_today():
    return len(_given_today((UNJAM_SOURCE,)))


def unjams_left():
    return max(0, UNJAM_DAILY_LIMIT - unjams_today())


def over_cap(cups):
    """True when an extra of this size would pass today's allowance."""
    return used_today_cups() + cups > allowance_cups() + EPSILON


def used_today_cups():
    return sum(f['cups'] for f in _extras_today())


def extra_given_today():
    """Porch's rule: one extra a day, and any extra already given uses it up."""
    return bool(_extras_today())


def status():
    """Snapshot for the feed card: what's left and which portions still fit."""
    allowance = allowance_cups()
    used = used_today_cups()
    remaining = max(0.0, allowance - used)
    return {
        'allowance': allowance,
        'used': used,
        'remaining': remaining,
        'fits': {name: cups <= remaining + EPSILON for name, cups in PORTION_CUPS.items()},
        'unjams_left': unjams_left(),
    }
