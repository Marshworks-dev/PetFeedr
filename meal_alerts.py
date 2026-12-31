"""Alerts about late, missed and failed meals, kept until they're delivered.

After a power cut the Pi is often up before the router, so one try at
sending isn't enough. Each alert is saved first, tried at once, and then
tried again until Pushover takes it, across restarts too.

Saving or sending must never break a feeding: nothing here raises.
"""

import json
import logging
import os
import threading
import time
import uuid
from datetime import datetime

import notify
from atomicfile import write_atomic

log = logging.getLogger('petfeedr')

PENDING_FILE = os.path.join('data', 'meal_alerts.json')
RETRY_S = 60
RETRY_MAX_S = 600

_lock = threading.Lock()   # guards _pending and the file; never held while sending
# Alerts not delivered yet. This list leads and the file is its copy, so a
# full or read-only SD card can't lose an alert or send one twice
_pending = None
_sending = set()           # ids being sent right now


def _readable(alert):
    """One damaged entry must not cost the others."""
    try:
        datetime.fromisoformat(alert['at'])
        return {'id', 'message', 'priority'} <= alert.keys()
    except (AttributeError, KeyError, TypeError, ValueError):
        return False


def _load():
    global _pending
    if _pending is not None:
        return
    _pending = []
    try:
        with open(PENDING_FILE) as f:
            _pending = [a for a in json.load(f) if _readable(a)]
    except FileNotFoundError:
        pass
    except Exception as e:
        log.error(f"Unsent meal alerts can't be read: {e}")


def _save():
    try:
        os.makedirs(os.path.dirname(PENDING_FILE), exist_ok=True)
        write_atomic(PENDING_FILE, json.dumps(_pending))
    except Exception as e:
        log.error(f"Unsent meal alerts can't be saved: {e}")


def _deliver(alert, message):
    """Send one alert and forget it once it's gone. Never raises."""
    global _pending
    try:
        sent = notify.send(message, priority=alert['priority'])
    except Exception:
        log.exception("Meal alert failed; it will be tried again")
        sent = False
    with _lock:
        _sending.discard(alert['id'])
        if sent:
            _pending = [a for a in _pending if a['id'] != alert['id']]
            _save()
    return sent


def tell(message, priority=0):
    """Send an alert now, or keep it until it can be sent. Returns True when
    it went out at once."""
    if not notify.can_send():
        return notify.send(message, priority=priority)   # logs why nothing goes out
    alert = {'id': uuid.uuid4().hex, 'message': message, 'priority': priority,
             'at': datetime.now().isoformat(timespec='seconds')}
    with _lock:
        _load()
        _sending.add(alert['id'])
        _pending.append(alert)
        _save()
    return _deliver(alert, message)


def flush():
    """Try every alert still waiting, oldest first. Returns how many are left."""
    if not notify.can_send():
        return 0
    with _lock:
        _load()
        waiting = [a for a in _pending if a['id'] not in _sending]
        _sending.update(a['id'] for a in waiting)
    left = 0
    for alert in waiting:   # one Pushover refuses must not hold up the rest
        when = datetime.fromisoformat(alert['at']).strftime('%a %b %-d, %-I:%M %p')
        left += not _deliver(alert, f"{alert['message']} (From {when}; it couldn't be sent then.)")
    return left


def run_forever(sleep=time.sleep):
    delay = RETRY_S
    while True:
        try:
            left = flush()
        except Exception:
            log.exception("Resending meal alerts failed")
            left = 1
        delay = min(delay * 2, RETRY_MAX_S) if left else RETRY_S
        sleep(delay)


def start():
    thread = threading.Thread(target=run_forever, name='meal-alerts', daemon=True)
    thread.start()
    return thread
