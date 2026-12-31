"""Every check PROMISES.md names must be able to fail.

Each breaker is a small change that would break a promise. It's made in a
throwaway copy of the repo, where that promise's check has to go red.
"""

import glob
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
LATE, LIMIT = 'test_promise_late_meals', 'test_promise_daily_limit'

# (check, what goes wrong, file, find (occurs once), replace)
BREAKERS = [
    (LATE, 'a late meal is given without a word', 'feeder_core.py',
     '    if late_min >= 1:\n        meal_alerts.tell(', '    if False:\n        meal_alerts.tell('),
    (LATE, 'a missed meal is only recorded', 'feeder_core.py',
     '    _tell_missed([f"', '    str([f"'),
    (LATE, 'an outage past midnight is not checked at start', 'PetFeedr.py',
     '    try:\n        tell_missed_days()', '    try:\n        pass'),
    (LATE, 'meals just under an hour late slip through', 'feeder_core.py',
     '            if now <= slot or', '            if now <= slot or 50 < _minutes_late(entry["actual_time"], now) < 60 or'),
    (LATE, 'whole days off are left out', 'feeder_core.py',
     '        if days_off and meals_a_day:', '        if False:'),
    (LATE, 'a clock jump feeds hours late in silence', 'feeder_core.py',
     '        if late_min >= 1:\n            return _feed_late', '        if False:\n            return _feed_late'),
    (LATE, 'a clock jump past midnight is not checked', 'feeder_core.py',
     '        try:\n            tell_missed_days()', '        try:\n            pass'),
    (LATE, "yesterday's miss marks tonight's meal as handled", 'feeder_core.py',
     '        _told_through = last_day\n',
     "        _told_through = last_day\n        for e in data.get('schedule', []):\n"
     "            events.record('missed', scheduled_for=e['actual_time'])\n"),
    (LATE, 'an alert is tried once and dropped', 'meal_alerts.py',
     '        _pending.append(alert)\n', ''),
    (LATE, 'a waiting alert is forgotten though it was not sent', 'meal_alerts.py',
     '        if sent:\n', '        if True:\n'),
    (LATE, 'a waiting alert is lost in a restart', 'meal_alerts.py',
     '        _pending.append(alert)\n        _save()\n', '        _pending.append(alert)\n'),
    (LATE, 'an alert that was sent stays in line', 'meal_alerts.py',
     "            _pending = [a for a in _pending if a['id'] != alert['id']]\n", ''),
    (LATE, 'one refused alert holds up the rest', 'meal_alerts.py',
     '        left += not _deliver(', '        if left:\n            break\n        left += not _deliver('),
    (LATE, 'the retry thread is never started', 'meal_alerts.py',
     '    thread.start()\n', ''),
    (LATE, 'alerts think they are switched off', 'notify.py',
     "    return bool(os.environ.get('PUSHOVER_TOKEN') and os.environ.get('PUSHOVER_USER'))", '    return False'),
    (LATE, 'the no-clock alert is tried once and dropped', 'feeder_core.py',
     '    meal_alerts.tell("Feeder started without', '    notify.send("Feeder started without'),
    (LATE, 'the empty-schedule alert is tried once and dropped', 'feeder_core.py',
     '            meal_alerts.tell("No feedings', '            notify.send("No feedings'),
    (LATE, 'a full card registers no meals', 'feeder_core.py',
     '        _unsaved = data\n', ''),
    (LATE, 'a full card is only logged', 'feeder_core.py',
     "        if _save_failed_on != data['date']:", '        if False:'),
    (LATE, 'a bad schedule line stops the whole day', 'schedule_store.py',
     '        except ValueError:\n            bad.append', '        except KeyError:\n            bad.append'),
    (LATE, 'a bad schedule line is only logged', 'feeder_core.py',
     '        if unreadable and', '        if False and'),
    (LATE, 'garbage bytes in the journal stop everything', 'events.py',
     "errors='replace'", "errors='strict'"),
    (LATE, 'a day that cannot be built drops the old meals', 'feeder_core.py',
     '        generate_todays_schedule()\n        schedule.clear()', '        schedule.clear()\n        generate_todays_schedule()'),
    (LATE, 'a day that cannot be built is only logged', 'PetFeedr.py',
     '                if told_failed != date.today():', '                if False:'),
    (LATE, 'changing a meal near its time skips it', 'schedule_routes.py',
     '    if was_today and actual_time <= now < before:', '    if False:'),
    (LATE, 'nothing starts the retries', 'PetFeedr.py',
     '        meal_alerts.start()', '        pass'),
    (LATE, 'one error ends the retries', 'meal_alerts.py',
     '        except Exception:\n            log.exception("Resending', '        except ValueError:\n            log.exception("Resending'),
    (LATE, 'a jammed meal is tried once and dropped', 'feeder_core.py',
     '    meal_alerts.tell(f"Feeding FAILED', '    notify.send(f"Feeding FAILED'),
    (LATE, 'a crash while checking is only logged', 'PetFeedr.py',
     '        log.exception("Startup catch-up failed")\n        meal_alerts.tell(CHECK_FAILED, priority=1)',
     '        log.exception("Startup catch-up failed")'),

    (LIMIT, 'extras have no limit', 'manual_limit.py',
     '    return used_today_cups() + cups > allowance_cups() + EPSILON', '    return False'),
    (LIMIT, 'the limit looks at what was used, not what is asked for', 'manual_limit.py',
     '    return used_today_cups() + cups >', '    return used_today_cups() >'),
    (LIMIT, 'Unjam has no limit', 'manual_limit.py',
     '    return max(0, UNJAM_DAILY_LIMIT - unjams_today())', '    return UNJAM_DAILY_LIMIT'),
    (LIMIT, 'dispenses that died partway are not counted', 'manual_limit.py',
     'for f in feedings + failed if', 'for f in feedings if'),
    (LIMIT, 'a full card removes the limits', 'manual_limit.py',
     "    _seen['feeds'].append(", "    [].append("),
    (LIMIT, 'a restart resets the limits', 'manual_limit.py',
     '    return max(recorded, seen, key', '    return max([], seen, key'),
    (LIMIT, "Porch's feeds are not counted", 'feeding_stats.py',
     "CAPPED_SOURCES = ('manual', 'porch')", "CAPPED_SOURCES = ('manual',)"),
    (LIMIT, 'two taps at once both pass the check', 'web_interface.py',
     '    with STATE_LOCK:\n        if porch and', '    if True:\n        if porch and'),
    (LIMIT, 'a new page feeds without the limit', 'web_interface.py',
     "@app.route('/unjam', methods=['POST'])",
     "@app.route('/treat', methods=['POST'])\ndef treat():\n    feed_pet(source='manual')\n    return success_response('ok')\n\n\n"
     "@app.route('/unjam', methods=['POST'])"),
    (LIMIT, 'a new page feeds through the scheduler', 'web_interface.py',
     'def _over_manual_cap(', 'def treat():\n    feeder_core.scheduled_feed("small", "00:00", "00:00")\n\n\ndef _over_manual_cap('),
    (LIMIT, 'a new page feeds under another name', 'web_interface.py',
     'import manual_limit\n', 'import manual_limit\nfrom feeder_core import feed_pet as dispense\n'),
]


class TestPromises(unittest.TestCase):
    def setUp(self):
        with open(os.path.join(HERE, 'PROMISES.md')) as f:
            self.lines = [line for line in f if line.startswith('- ')]

    def test_every_promise_names_checks_that_run_a_broken_in_test(self):
        named = set()
        for line in self.lines:
            checks = re.findall(r'test:([^\s,]+)', line)
            self.assertTrue(checks, line)
            for check in checks:
                with open(os.path.join(HERE, check)) as f:
                    named.add(re.search(r"'(test_promise_\w+)'", f.read()).group(1))
        self.assertEqual(named, {b[0] for b in BREAKERS})

    def test_each_breaker_turns_its_check_red(self):
        for check in (LATE, LIMIT):
            self.assertIsNone(self._run_broken(check), f'{check} fails on an unbroken copy')
        for check, name, file, find, replace in BREAKERS:
            with self.subTest(name):
                self.assertIsNotNone(self._run_broken(check, file, find, replace), f'still passes: {name}')

    def _run_broken(self, check, file=None, find=None, replace=None):
        """The failing output, or None when the check passed."""
        with tempfile.TemporaryDirectory() as copy:
            for path in glob.glob(os.path.join(HERE, '*.py')):
                shutil.copy(path, copy)
            for folder in ('static', 'templates'):
                shutil.copytree(os.path.join(HERE, folder), os.path.join(copy, folder))
            if file:
                path = os.path.join(copy, file)
                with open(path) as f:
                    text = f.read()
                self.assertEqual(text.count(find), 1, f'{file}: {find!r}')
                with open(path, 'w') as f:
                    f.write(text.replace(find, replace))
            run = subprocess.run([sys.executable, '-m', 'unittest', check], cwd=copy,
                                 capture_output=True, text=True, timeout=120)
            if run.returncode == 0:
                return None
            # Red because the test failed, not because the broken copy can't load
            self.assertRegex(run.stderr, r'\nFAILED \(', f'{check} did not run')
            self.assertNotIn('unittest.loader._FailedTest', run.stderr)
            return run.stderr


if __name__ == '__main__':
    unittest.main()
