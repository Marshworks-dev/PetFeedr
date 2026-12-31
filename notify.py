"""Pushover notifications — fail-soft, stdlib only.

Credentials come from the environment (PUSHOVER_TOKEN / PUSHOVER_USER,
loaded via the systemd unit's EnvironmentFile on the Pi). Unconfigured
or failing notifications must never break a feeding, so send() never
raises.
"""

import logging
import os
import urllib.parse
import urllib.request
import uuid

from DRV8825 import SIMULATION_MODE

log = logging.getLogger('petfeedr')

PUSHOVER_URL = 'https://api.pushover.net/1/messages.json'
# Pushover's stock sound grated (12-13); one of its built-in names
ALERT_SOUND = 'magic'


def _multipart(fields, jpeg):
    """multipart/form-data body with the fields and one JPEG as 'attachment'.
    Hand-rolled: the stdlib has no form encoder for uploads, and this is a
    dozen lines against adding requests to a stdlib-only module."""
    boundary = f'petfeedr-{uuid.uuid4().hex}'
    parts = []
    for name, value in fields.items():
        parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n'
                     f'{value}\r\n'.encode())
    parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="attachment"; '
                 f'filename="feeds.jpg"\r\nContent-Type: image/jpeg\r\n\r\n'.encode())
    parts.append(jpeg)
    parts.append(f'\r\n--{boundary}--\r\n'.encode())
    return b''.join(parts), f'multipart/form-data; boundary={boundary}'


def can_send():
    """Whether an alert has anywhere to go: set up, and not a simulation."""
    if SIMULATION_MODE and os.environ.get('PETFEEDR_NOTIFY_IN_SIM', '').lower() != 'true':
        return False
    return bool(os.environ.get('PUSHOVER_TOKEN') and os.environ.get('PUSHOVER_USER'))


def send(message, title='PetFeedr', priority=0, sound=ALERT_SOUND,
         url=None, url_title=None, attachment=None):
    """Send a Pushover notification. Returns True on success, False if
    suppressed, unconfigured, or the request failed. `attachment` is JPEG
    bytes shown in the notification; `url` is where tapping it goes."""
    # Dev machines can have real Pushover creds in the shell env — a sim
    # run must never page a phone (learned when a mocked-jam test did).
    if SIMULATION_MODE and os.environ.get('PETFEEDR_NOTIFY_IN_SIM', '').lower() != 'true':
        log.info(f"[SIM] Suppressed notification: {title}: {message}")
        return False

    token = os.environ.get('PUSHOVER_TOKEN')
    user = os.environ.get('PUSHOVER_USER')
    if not token or not user:
        log.debug("Pushover not configured (PUSHOVER_TOKEN/PUSHOVER_USER unset) - skipping notification")
        return False

    fields = {
        'token': token,
        'user': user,
        'title': title,
        'message': message,
        'priority': priority,
        'sound': sound,
    }
    if url:
        fields['url'] = url
        fields['url_title'] = url_title or url
    try:
        if attachment:
            # A picture has to go as multipart; plain alerts stay a simple form
            data, content_type = _multipart(fields, attachment)
            request = urllib.request.Request(PUSHOVER_URL, data=data,
                                             headers={'Content-Type': content_type})
            timeout = 20
        else:
            request = PUSHOVER_URL
            data = urllib.parse.urlencode(fields).encode()
            timeout = 5
        with urllib.request.urlopen(request, data=data, timeout=timeout) as resp:
            if resp.status == 200:
                return True
            log.warning(f"Pushover returned HTTP {resp.status}")
            return False
    except Exception as e:
        log.warning(f"Pushover notification failed: {e}")
        return False
