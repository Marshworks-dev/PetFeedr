"""Daily cap on manual feeds — shared by the /feed route and the dashboard.

Manual feeds are capped per day so a double-tap, a kid with the phone, or a
stray request can't empty the hopper into the bowl. The allowance is half the
scheduled daily total (in whole thirds of a cup), with a floor so a light (or empty) schedule still
leaves room for a real top-up. Resets at midnight.
"""

import math
from datetime import date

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


def _extras_today():
    feedings, _ = day_feedings(date.today().isoformat())
    return [f for f in feedings if f['type'] in CAPPED_SOURCES]


def unjams_today():
    feedings, _ = day_feedings(date.today().isoformat())
    return sum(1 for f in feedings if f['type'] == UNJAM_SOURCE)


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
