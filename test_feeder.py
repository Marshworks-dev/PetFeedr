"""Tests for schedule parsing, randomization, and log-parsing stats.

Run: python3 -m unittest
"""

import json
import os
import shutil
import subprocess
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta, date
from unittest.mock import MagicMock, patch

import schedule

import feeder_core
import feeding_stats
from feeder_core import apply_random_offset
from schedule_store import parse_line as parse_schedule_line


class TestParseScheduleLine(unittest.TestCase):
    def test_full_line(self):
        self.assertEqual(parse_schedule_line("08:00,medium,fixed"), ("08:00", "medium", True, False))

    def test_time_only_defaults(self):
        self.assertEqual(parse_schedule_line("08:00"), ("08:00", "small", False, False))

    def test_unknown_portion_falls_back(self):
        self.assertEqual(parse_schedule_line("08:00,bogus"), ("08:00", "small", False, False))

    def test_randomized_with_portion(self):
        self.assertEqual(parse_schedule_line("21:30,large"), ("21:30", "large", False, False))

    def test_whitespace_tolerated(self):
        self.assertEqual(parse_schedule_line(" 08:00 , medium , FIXED \n"), ("08:00", "medium", True, False))

    def test_legacy_fixed_in_portion_slot_is_fixed(self):
        # One parser now: the scheduler honors "HH:MM,fixed" the way the UI
        # always displayed it (they used to disagree).
        self.assertEqual(parse_schedule_line("08:00,fixed"), ("08:00", "small", True, False))


class TestApplyRandomOffset(unittest.TestCase):
    def test_offset_applied(self):
        with patch('feeder_core.random.randint', return_value=15):
            self.assertEqual(apply_random_offset("08:00", 30, []), "08:15")

    def test_negative_offset(self):
        with patch('feeder_core.random.randint', return_value=-30):
            self.assertEqual(apply_random_offset("08:00", 30, []), "07:30")

    def test_backward_past_midnight_clamps_to_base(self):
        with patch('feeder_core.random.randint', return_value=-30):
            self.assertEqual(apply_random_offset("00:10", 30, []), "00:10")

    def test_forward_past_midnight_clamps_to_base(self):
        # A forward roll from 23:45 used to land at 00:05, before the day's
        # earlier meals
        with patch('feeder_core.random.randint', return_value=20):
            self.assertEqual(apply_random_offset("23:45", 30, []), "23:45")

    def test_conflict_avoidance_retries(self):
        # First offset lands within 10 min of an existing time, second is clear.
        existing = [(datetime.strptime("08:15", "%H:%M"), False)]
        with patch('feeder_core.random.randint', side_effect=[10, -20]):
            self.assertEqual(apply_random_offset("08:00", 30, existing), "07:40")

    def test_exact_collision_is_a_conflict(self):
        existing = [(datetime.strptime("08:15", "%H:%M"), False)]
        with patch('feeder_core.random.randint', side_effect=[15, -20]):
            self.assertEqual(apply_random_offset("08:00", 30, existing), "07:40")

    def test_gives_up_after_ten_tries(self):
        existing = [(datetime.strptime("08:03", "%H:%M"), False)]
        with patch('feeder_core.random.randint', return_value=5):
            self.assertEqual(apply_random_offset("08:00", 30, existing), "08:00")

    def test_graze_is_busy_for_its_whole_span(self):
        # A graze from 08:00 runs to 08:30: 08:35 is inside its buffer, 08:40 clear
        graze = [(datetime.strptime("08:00", "%H:%M"), True)]
        with patch('feeder_core.random.randint', side_effect=[-25, -20]):
            self.assertEqual(apply_random_offset("09:00", 30, graze), "08:40")

    def test_a_rolling_graze_keeps_clear_ahead(self):
        # This slot is the graze: from 07:55 it would run into an 08:30 meal
        meal = [(datetime.strptime("08:30", "%H:%M"), False)]
        with patch('feeder_core.random.randint', side_effect=[-5, -20]):
            self.assertEqual(apply_random_offset("08:00", 30, meal, graze=True), "07:40")


class TestGrazeRules(unittest.TestCase):
    def test_cutoffs(self):
        import graze_rules
        self.assertIsNone(graze_rules.midnight_problem("23:29", True))
        self.assertIsNone(graze_rules.midnight_problem("22:59", False))
        self.assertIn("before 11:30 PM", graze_rules.midnight_problem("23:30", True))
        self.assertIn("Set this one to Fixed, or move it before 11:00 PM",
                      graze_rules.midnight_problem("23:00", False))
        # Past both cutoffs, Fixed wouldn't help, so it isn't offered
        self.assertNotIn("Fixed", graze_rules.midnight_problem("23:45", False))

    def test_cutoff_matches_the_run_time_midnight_check(self):
        # The editor's limit and the feeder's all-at-once fallback must agree
        import graze_rules
        last = graze_rules.latest_graze_start(True)
        start = datetime(2026, 11, 15, last // 60, last % 60, 59)
        self.assertFalse(feeder_core.graze_crosses_midnight(start))
        self.assertTrue(feeder_core.graze_crosses_midnight(start + timedelta(seconds=1)))

    def test_spacing(self):
        import graze_rules
        entries = [{'time': '17:30', 'is_fixed': False, 'graze': True},
                   {'time': '08:00', 'is_fixed': False, 'graze': False}]
        self.assertIn("Too close to 5:30 PM", graze_rules.spacing_problem("18:05", False, entries))
        self.assertIsNone(graze_rules.spacing_problem("18:10", False, entries))
        # Two plain meals keep the old 10-minute rule, not this one
        self.assertIsNone(graze_rules.spacing_problem("08:20", False, entries))
        self.assertIn("8:00 AM", graze_rules.spacing_problem("08:20", True, entries))

    def test_spacing_wraps_midnight(self):
        import graze_rules
        entries = [{'time': '23:50', 'is_fixed': True, 'graze': False}]
        self.assertIn("11:50 PM", graze_rules.spacing_problem("00:10", True, entries))


# Real log line shapes: every historical format plus the current schema
NEW_MANUAL = "2026-07-22 14:00:00,430 - INFO - Feeding completed in 0.31s (small portion, manual)"
NEW_SCHEDULED = "2026-07-22 06:00:00,101 - INFO - Feeding completed in 0.62s (medium portion, scheduled)"
LEGACY_COMPLETED = "2026-05-10 04:00:00,391 - INFO - Feeding completed in 0.31s (small portion)"
SIM_COMPLETED = "2026-03-22 00:21:34,508 - INFO - [SIM] ✅ Feeding completed in 0.92s (medium portion)"
SIM_NEW = "2026-07-22 15:09:01,195 - INFO - [SIM] ✅ Feeding completed in 0.94s (medium portion, manual)"
PLAIN_COMPLETED = "2026-04-15 07:15:07 - Feeding completed in 0.31s (small portion)"
FAILED = "2026-07-22 08:00:01,001 - ERROR - Feeding failed (large portion, scheduled): jam"
LEGACY_MANUAL_TRIGGERED = "2026-07-11 21:32:23,525 - INFO - Manual feeding triggered (small portion)"
LEGACY_FEEDING_AT = "2026-04-15 07:15:07 - Feeding at 07:15 AM (small portion)"
WERKZEUG = '2026-04-29 12:34:44,239 - INFO - 192.168.1.10 - - [29/Apr/2026 12:34:44] "GET /sw.js HTTP/1.1" 200 -'


class TestLogPatterns(unittest.TestCase):
    def test_completed_matrix(self):
        cases = [
            (NEW_MANUAL, ("2026-07-22", "14:00:00", "small", "manual")),
            (NEW_SCHEDULED, ("2026-07-22", "06:00:00", "medium", "scheduled")),
            (LEGACY_COMPLETED, ("2026-05-10", "04:00:00", "small", None)),
            (SIM_COMPLETED, ("2026-03-22", "00:21:34", "medium", None)),
            (SIM_NEW, ("2026-07-22", "15:09:01", "medium", "manual")),
            (PLAIN_COMPLETED, ("2026-04-15", "07:15:07", "small", None)),
        ]
        for line, expected in cases:
            m = feeding_stats.COMPLETED_RE.match(line)
            self.assertIsNotNone(m, line)
            self.assertEqual((m['date'], m['time'], m['portion'], m['source']), expected, line)

    def test_failed_line_matches_failed_only(self):
        m = feeding_stats.FAILED_RE.match(FAILED)
        self.assertEqual((m['portion'], m['source']), ("large", "scheduled"))
        self.assertIsNone(feeding_stats.COMPLETED_RE.match(FAILED))

    def test_non_dispense_lines_never_match(self):
        # Legacy trigger/announce lines had companion completed lines —
        # counting them would double-count. Werkzeug noise must never match.
        for line in (LEGACY_MANUAL_TRIGGERED, LEGACY_FEEDING_AT, WERKZEUG):
            self.assertIsNone(feeding_stats.COMPLETED_RE.match(line), line)


def _line(days_ago, time_str, kind, portion):
    d = (datetime.now() - timedelta(days=days_ago)).strftime("%Y-%m-%d")
    if kind == 'legacy':
        return f"{d} {time_str},391 - INFO - Feeding completed in 0.31s ({portion} portion)\n"
    return f"{d} {time_str},391 - INFO - Feeding completed in 0.31s ({portion} portion, {kind})\n"


class TestWeeklyStats(unittest.TestCase):
    def test_aggregates_by_day_and_portion(self):
        lines = [
            _line(0, "06:00:00", 'scheduled', 'small'),
            _line(0, "18:00:00", 'scheduled', 'medium'),
            _line(1, "07:00:00", 'manual', 'large'),
        ]
        stats = feeding_stats.parse_weekly_stats(lines=lines)
        self.assertEqual(len(stats), 7)
        today = stats[-1]
        self.assertTrue(today['is_today'])
        self.assertEqual((today['small'], today['medium'], today['total_feedings']), (1, 1, 2))
        self.assertAlmostEqual(today['total_cups'], 0.75)
        yesterday = stats[-2]
        self.assertEqual((yesterday['large'], yesterday['manual_count']), (1, 1))

    def test_legacy_lines_count_as_scheduled(self):
        stats = feeding_stats.parse_weekly_stats(lines=[_line(0, "06:00:00", 'legacy', 'small')])
        today = stats[-1]
        self.assertEqual((today['total_feedings'], today['manual_count']), (1, 0))

    def test_old_lines_ignored(self):
        stats = feeding_stats.parse_weekly_stats(lines=[_line(10, "06:00:00", 'scheduled', 'small')])
        self.assertEqual(sum(d['total_feedings'] for d in stats), 0)


class TestRecentActivity(unittest.TestCase):
    def test_newest_first_with_types(self):
        lines = [
            _line(1, "07:00:00", 'manual', 'large'),
            _line(0, "06:00:00", 'scheduled', 'small'),
        ]
        activity = feeding_stats.parse_recent_activity(days=14, limit=50, lines=lines)
        self.assertEqual(len(activity), 2)
        self.assertEqual((activity[0]['date'], activity[0]['type']), ("Today", 'scheduled'))
        self.assertEqual((activity[1]['date'], activity[1]['type']), ("Yesterday", 'manual'))

    def test_limit_respected(self):
        lines = [_line(0, f"0{h}:00:00", 'scheduled', 'small') for h in range(1, 6)]
        self.assertEqual(len(feeding_stats.parse_recent_activity(limit=2, lines=lines)), 2)


class TestDayFeedings(unittest.TestCase):
    def test_filters_to_requested_date(self):
        target = (datetime.now() - timedelta(days=1)).strftime("%Y-%m-%d")
        lines = [
            _line(1, "07:00:00", 'manual', 'large'),
            _line(0, "06:00:00", 'scheduled', 'small'),
        ]
        feedings, total = feeding_stats.day_feedings(target, lines=lines)
        self.assertEqual(len(feedings), 1)
        self.assertEqual((feedings[0]['time'], feedings[0]['type']), ("7:00 AM", 'manual'))
        self.assertAlmostEqual(total, 0.75)


class TestTotals(unittest.TestCase):
    def test_daily_total_mixed_portions(self):
        scheds = [{'portion': 'small'}, {'portion': 'medium'}, {'portion': 'large'}, {'portion': 'bogus'}]
        # 1/3 + 2/3 + 1, and an unknown size counts as a small
        self.assertAlmostEqual(feeding_stats.calculate_daily_total(scheds), 2 + 1 / 3)

    def test_week_summary_variants(self):
        empty = feeding_stats.parse_weekly_stats(lines=["\n"])
        self.assertIsNone(feeding_stats.build_week_summary(empty))
        stats = feeding_stats.parse_weekly_stats(lines=[_line(0, "06:00:00", 'scheduled', 'small')])
        self.assertEqual(feeding_stats.build_week_summary(stats), "All feedings on schedule")
        stats = feeding_stats.parse_weekly_stats(lines=[_line(0, "06:00:00", 'manual', 'small')])
        self.assertEqual(feeding_stats.build_week_summary(stats), "1 manual feed this week")

    def test_consumption_rate(self):
        stats = feeding_stats.parse_weekly_stats(lines=[
            _line(0, "06:00:00", 'scheduled', 'medium'),
            _line(1, "06:00:00", 'scheduled', 'medium'),
        ])
        rate = feeding_stats.calculate_consumption_rate(stats)
        self.assertEqual(rate['daily_cups'], 0.5)
        self.assertEqual(rate['weekly_cups'], 3.5)
        self.assertIsNone(feeding_stats.calculate_consumption_rate(
            feeding_stats.parse_weekly_stats(lines=["\n"])))


def _api_state(web_interface):
    """GET /api/state and return its data payload."""
    resp = web_interface.app.test_client().get('/api/state')
    assert resp.status_code == 200, resp.status_code
    body = resp.get_json()
    assert body['success'], body
    return body['data']


def fresh_process():
    """Forget what the running feeder keeps in memory."""
    import manual_limit
    import meal_alerts
    manual_limit._seen.update(day=None, feeds=[])
    meal_alerts._pending = None
    feeder_core._unsaved = None


def clock_at(hhmm):
    """The feeder's clock, a few seconds into today's HH:MM."""
    t = datetime.combine(date.today(), datetime.strptime(hhmm, "%H:%M").time())
    return patch('feeder_core._now', return_value=t + timedelta(seconds=5))


class TempCwd(unittest.TestCase):
    """Run in a scratch directory so tests never touch the repo's runtime files."""

    def setUp(self):
        fresh_process()
        self._olddir = os.getcwd()
        self._tmp = tempfile.TemporaryDirectory()
        os.chdir(self._tmp.name)

    def tearDown(self):
        os.chdir(self._olddir)
        self._tmp.cleanup()


class TestFailureHandling(TempCwd):
    def test_notify_unconfigured_is_noop(self):
        import notify
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop('PUSHOVER_TOKEN', None)
            os.environ.pop('PUSHOVER_USER', None)
            self.assertFalse(notify.send("test"))  # no exception, no network

    def test_sim_mode_suppresses_even_with_creds(self):
        # A dev box with real Pushover creds in the shell env must never
        # page a phone from a simulation run.
        import notify
        with patch.dict(os.environ, {'PUSHOVER_TOKEN': 'x', 'PUSHOVER_USER': 'y'}), \
             patch('notify.SIMULATION_MODE', True), \
             patch('notify.urllib.request.urlopen') as mock_open:
            os.environ.pop('PETFEEDR_NOTIFY_IN_SIM', None)
            self.assertFalse(notify.send("test"))
            mock_open.assert_not_called()

    def test_sim_override_allows_send(self):
        import notify
        from unittest.mock import MagicMock
        resp = MagicMock()
        resp.__enter__.return_value.status = 200
        with patch.dict(os.environ, {'PUSHOVER_TOKEN': 'x', 'PUSHOVER_USER': 'y',
                                     'PETFEEDR_NOTIFY_IN_SIM': 'true'}), \
             patch('notify.SIMULATION_MODE', True), \
             patch('notify.urllib.request.urlopen', return_value=resp) as mock_open:
            self.assertTrue(notify.send("test"))
            mock_open.assert_called_once()

    def test_send_uses_alert_sound_unless_given_one(self):
        import notify
        import urllib.parse
        from unittest.mock import MagicMock
        resp = MagicMock()
        resp.__enter__.return_value.status = 200
        with patch.dict(os.environ, {'PUSHOVER_TOKEN': 'x', 'PUSHOVER_USER': 'y',
                                     'PETFEEDR_NOTIFY_IN_SIM': 'true'}), \
             patch('notify.SIMULATION_MODE', True), \
             patch('notify.urllib.request.urlopen', return_value=resp) as mock_open:
            notify.send("alert")
            notify.send("fed", sound='gamelan')
        sent = [urllib.parse.parse_qs(c.kwargs['data'].decode())['sound'] for c in mock_open.call_args_list]
        self.assertEqual(sent, [['magic'], ['gamelan']])

    def test_feed_pet_failure_returns_false_and_notifies(self):
        with patch('feeder_core.trigger_servo', side_effect=RuntimeError("jam")), \
             patch('feeder_core.notify.send') as mock_send:
            self.assertFalse(feeder_core.feed_pet(portion='large', source='manual'))
            self.assertIn("large portion, manual", mock_send.call_args[0][0])

    def test_feed_pet_success_returns_true_without_notifying(self):
        with patch('feeder_core.trigger_servo', return_value=0.2), \
             patch('feeder_core.notify.send') as mock_send:
            self.assertTrue(feeder_core.feed_pet())
            mock_send.assert_not_called()


class TestResync(unittest.TestCase):
    """Job-registry sync against todays_schedule.json (runs in a temp cwd)."""

    def setUp(self):
        fresh_process()
        self._olddir = os.getcwd()
        self._tmp = tempfile.TemporaryDirectory()
        os.chdir(self._tmp.name)
        schedule.clear()

    def tearDown(self):
        schedule.clear()
        os.chdir(self._olddir)
        self._tmp.cleanup()

    @staticmethod
    def _entry(actual_time, portion='small'):
        return {'base_time': actual_time, 'actual_time': actual_time,
                'portion': portion, 'is_fixed': True, 'randomized': False}

    def test_passed_time_registers_for_tomorrow(self):
        # 00:00 has always passed by the time this runs → next_run is
        # tomorrow, so resyncing after a feeding fired never re-fires it.
        feeder_core.save_todays_schedule([self._entry('00:00')])
        feeder_core.resync_today()
        self.assertEqual(len(schedule.jobs), 1)
        self.assertEqual(schedule.jobs[0].next_run.date(), date.today() + timedelta(days=1))

    def test_resync_fires_due_job_before_clearing(self):
        # A job that came due just before a mutation must fire, not vanish.
        fired = []
        job = schedule.every().day.at("00:00").do(lambda: fired.append(1))
        job.next_run = datetime.now() - timedelta(seconds=1)
        feeder_core.resync_today()
        self.assertEqual(fired, [1])

    def test_resync_replaces_registry_from_file(self):
        schedule.every().day.at("00:00").do(lambda: None)  # stale job
        feeder_core.save_todays_schedule([self._entry('00:00'), self._entry('00:01', 'large')])
        feeder_core.resync_today()
        self.assertEqual(len(schedule.jobs), 2)

    def test_resync_with_no_file_leaves_registry_empty(self):
        schedule.every().day.at("00:00").do(lambda: None)
        feeder_core.resync_today()
        self.assertEqual(schedule.jobs, [])

    def test_ensure_today_preserves_current_schedule(self):
        # Restart fix: today's already-rolled times must NOT be re-randomized.
        entries = [self._entry('00:00', 'medium')]
        feeder_core.save_todays_schedule(entries)
        self.assertEqual(feeder_core.ensure_today(), entries)
        self.assertEqual(len(schedule.jobs), 1)

    def test_ensure_today_regenerates_stale_file(self):
        with open('feeding_schedules.txt', 'w') as f:
            f.write("08:00,medium,fixed\n")
        stale = {'date': (date.today() - timedelta(days=1)).isoformat(),
                 'schedule': [self._entry('09:30')]}
        import json
        with open(feeder_core.TODAYS_SCHEDULE_FILE, 'w') as f:
            json.dump(stale, f)
        result = feeder_core.ensure_today()
        self.assertEqual(len(result), 1)
        self.assertEqual((result[0]['actual_time'], result[0]['portion']), ('08:00', 'medium'))
        self.assertEqual(len(schedule.jobs), 1)

    def test_generate_with_empty_schedules_saves_empty_today(self):
        open('feeding_schedules.txt', 'w').close()
        self.assertEqual(feeder_core.generate_todays_schedule(), [])
        self.assertEqual(feeder_core.load_todays_schedule(), [])


class TestHopper(TempCwd):
    """Hopper learning and low-warning logic."""

    def test_fresh_state_is_learning(self):
        import hopper
        info = hopper.status()
        self.assertTrue(info['learning'])
        self.assertEqual(info['cups_since_refill'], 0.0)
        self.assertIsNone(info['days_left'])

    def test_refill_learns_capacity_and_resets_counter(self):
        import hopper
        for _ in range(4):
            hopper.record_dispense(2.5)  # 10 cups total
        state = hopper.record_refill(25)  # 25% left → consumed 75% → ~13.33 cups
        self.assertAlmostEqual(hopper.capacity_cups(state), 13.33, places=2)
        self.assertEqual(state['cups_since_refill'], 0.0)
        info = hopper.status(daily_avg_cups=1.0)
        self.assertFalse(info['learning'])
        self.assertEqual(info['level'], 1.0)
        self.assertEqual(info['days_left'], 13)

    def test_weighed_refill_learns_cups_per_lb(self):
        import hopper
        for _ in range(4):
            hopper.record_dispense(2.5)  # 10 cups total
        state = hopper.record_refill(25, lbs_added=2.5)  # 10 cups / 2.5 lb
        self.assertEqual(hopper.cups_per_lb(state), 4.0)
        self.assertEqual(hopper.status()['cups_per_lb'], 4.0)
        # 2.5 lb refilled 75% of the hopper → holds ~3.3 lb
        self.assertEqual(hopper.status()['capacity_lbs'], 3.3)

    def test_unweighed_refill_leaves_cups_per_lb_unknown(self):
        import hopper
        hopper.record_dispense(10)
        state = hopper.record_refill(25)
        self.assertIsNone(hopper.cups_per_lb(state))
        self.assertIsNone(hopper.capacity_lbs(state))

    def test_index_shows_capacity_in_lb_and_oz_once_weighed(self):
        import hopper
        import web_interface
        hopper.record_dispense(22.96)
        hopper.record_refill(12.5, lbs_added=7)
        card = _api_state(web_interface)['hopper']
        self.assertEqual(card['capacity_label'], 'Holds ~8 lb (128 oz), ~26.24 cups')
        self.assertEqual((card['headline'], card['lbs_label']), ('~100% full', '· ~8 lb'))
        hopper.record_dispense(13.12)  # half of 26.24 cups
        card = _api_state(web_interface)['hopper']
        self.assertEqual((card['headline'], card['lbs_label']), ('~50% full', '· ~4 lb'))

    def test_index_shows_cups_only_when_never_weighed(self):
        import hopper
        import web_interface
        hopper.record_dispense(10)
        hopper.record_refill(25)
        card = _api_state(web_interface)['hopper']
        self.assertEqual(card['capacity_label'], 'Holds ~13.33 cups')
        self.assertIsNone(card['lbs_label'])

    def test_weighed_refill_after_trivial_consumption_learns_nothing(self):
        import hopper
        hopper.record_dispense(0.5)
        state = hopper.record_refill(10, lbs_added=7)
        self.assertEqual(state['cups_per_lb_estimates'], [])

    def test_refill_without_dispenses_learns_nothing(self):
        import hopper
        state = hopper.record_refill(50)
        self.assertIsNone(hopper.capacity_cups(state))

    def test_refill_after_trivial_consumption_resets_but_learns_nothing(self):
        import hopper
        hopper.record_dispense(0.5)  # below MIN_LEARN_CUPS
        state = hopper.record_refill(10)
        self.assertIsNone(hopper.capacity_cups(state))
        self.assertEqual(state['cups_since_refill'], 0.0)

    def test_refill_at_learning_floor_still_learns(self):
        import hopper
        hopper.record_dispense(hopper.MIN_LEARN_CUPS)
        state = hopper.record_refill(0)  # emptied → capacity = cups dispensed
        self.assertAlmostEqual(hopper.capacity_cups(state), hopper.MIN_LEARN_CUPS)

    def test_capacity_is_median_of_recent_estimates(self):
        import hopper
        for est_source in [(7.5, 25), (10.0, 0), (20.0, 0)]:  # → 10, 10, 20
            cups, pct = est_source
            hopper.record_dispense(cups)
            hopper.record_refill(pct)
        self.assertAlmostEqual(hopper.capacity_cups(hopper.load_state()), 10.0)

    def test_low_warning_fires_once_per_cycle(self):
        import hopper
        hopper.record_dispense(9.0)
        hopper.record_refill(10)  # capacity ~10 cups
        hopper.record_dispense(9.0)  # 10% left → low
        self.assertIsNotNone(hopper.check_low(daily_avg_cups=1.0))
        self.assertIsNone(hopper.check_low(daily_avg_cups=1.0))  # already notified
        hopper.record_refill(10)  # reset re-arms the warning
        hopper.record_dispense(9.5)
        self.assertIsNotNone(hopper.check_low(daily_avg_cups=1.0))

    def test_corrupt_state_file_resets(self):
        import hopper
        with open(hopper.HOPPER_FILE, 'w') as f:
            f.write("not json{")
        info = hopper.status()
        self.assertTrue(info['learning'])

    def test_index_preselects_refill_guess_near_estimated_level(self):
        import hopper
        import web_interface
        hopper.record_dispense(9.0)
        hopper.record_refill(10)     # capacity ~10 cups
        hopper.record_dispense(4.0)  # level 0.6 → nearest choice is 50
        self.assertEqual(_api_state(web_interface)['hopper']['refill_default'], 50)

    def test_index_refill_guess_defaults_to_10_while_learning(self):
        import web_interface
        self.assertEqual(_api_state(web_interface)['hopper']['refill_default'], 10)

    def test_refill_route_validates_percentage(self):
        import web_interface
        client = web_interface.app.test_client()
        for bad in ('abc', '', '120', '-5'):
            r = client.post('/refill', data={'remaining_pct': bad},
                            headers={'Accept': 'application/json'})
            self.assertEqual(r.status_code, 400, bad)
            self.assertFalse(r.get_json()['success'])
        r = client.post('/refill', data={'remaining_pct': '25'},
                        headers={'Accept': 'application/json'})
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.get_json()['success'])

    def test_refill_route_validates_lbs_added(self):
        import hopper
        import web_interface
        client = web_interface.app.test_client()
        hopper.record_dispense(10)
        for bad in ('abc', '0', '-2', '700', 'nan', 'inf'):
            r = client.post('/refill', data={'remaining_pct': '25', 'lbs_added': bad},
                            headers={'Accept': 'application/json'})
            self.assertEqual(r.status_code, 400, bad)
        # A rejected weight must not have recorded the refill
        self.assertEqual(hopper.load_state()['cups_since_refill'], 10)
        r = client.post('/refill', data={'remaining_pct': '25', 'lbs_added': ' 2.5 '},
                        headers={'Accept': 'application/json'})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(hopper.cups_per_lb(hopper.load_state()), 4.0)

    def test_refill_route_treats_blank_lbs_as_unweighed(self):
        import hopper
        import web_interface
        client = web_interface.app.test_client()
        hopper.record_dispense(10)
        r = client.post('/refill', data={'remaining_pct': '25', 'lbs_added': ''},
                        headers={'Accept': 'application/json'})
        self.assertEqual(r.status_code, 200)
        self.assertIsNone(hopper.cups_per_lb(hopper.load_state()))


if __name__ == '__main__':
    unittest.main()


class TestEventJournal(TempCwd):
    """feeding_events.jsonl: the durable per-event record."""

    def test_dispense_event_carries_numbers_and_hopper_counter(self):
        import events
        with patch('feeder_core.trigger_servo', return_value=0.31), \
             patch('feeder_core.notify.send'):
            feeder_core.feed_pet(portion='medium', base_time='07:00', scheduled_for='07:28')
        (ev,) = events.read_all()
        self.assertEqual(ev['event'], 'dispense')
        self.assertEqual(ev['portion'], 'medium')
        self.assertAlmostEqual(ev['cups'], 2 / 3, places=3)
        self.assertEqual(ev['source'], 'scheduled')
        self.assertEqual(ev['duration_s'], 0.31)
        self.assertEqual((ev['base_time'], ev['scheduled_for']), ('07:00', '07:28'))
        self.assertAlmostEqual(ev['hopper_cups'], 2 / 3, places=3)
        self.assertTrue(ev['sim'])  # test box has no GPIO — analysis must be able to filter this
        datetime.fromisoformat(ev['ts'])

    def test_manual_dispense_has_no_schedule_times(self):
        import events
        with patch('feeder_core.trigger_servo', return_value=0.2), \
             patch('feeder_core.notify.send'):
            feeder_core.feed_pet(portion='small', source='manual')
        (ev,) = events.read_all()
        self.assertEqual(ev['source'], 'manual')
        self.assertIsNone(ev['base_time'])
        self.assertIsNone(ev['scheduled_for'])

    def test_failure_event_records_error(self):
        import events
        with patch('feeder_core.trigger_servo', side_effect=RuntimeError("jam")), \
             patch('feeder_core.notify.send'):
            feeder_core.feed_pet(portion='large', source='manual')
        (ev,) = events.read_all()
        self.assertEqual(ev['event'], 'failure')
        self.assertEqual(ev['error'], 'jam')
        self.assertEqual(ev['portion'], 'large')

    def test_refill_event_records_estimate(self):
        import events, hopper
        for _ in range(4):
            hopper.record_dispense(2.5)
        hopper.record_refill(25)
        ev = events.read_all()[-1]
        self.assertEqual(ev['event'], 'refill')
        self.assertEqual(ev['remaining_pct'], 25)
        self.assertEqual(ev['cups_before'], 10.0)
        self.assertEqual(ev['capacity_estimate'], 13.33)
        self.assertEqual(ev['capacity'], 13.33)

    def test_refill_after_trivial_consumption_records_no_estimate(self):
        import events, hopper
        hopper.record_dispense(0.5)
        hopper.record_refill(50)
        ev = events.read_all()[-1]
        self.assertIsNone(ev['capacity_estimate'])
        self.assertIsNone(ev['capacity'])

    def test_low_event_written_once_per_cycle(self):
        import events, hopper
        with open(hopper.HOPPER_FILE, 'w') as f:
            # 7 of 8 cups gone → level 0.125 (exact in binary, so days_left is a clean 2)
            json.dump({'last_refill': '2026-01-01', 'cups_since_refill': 7.0,
                       'capacity_estimates': [8.0], 'low_notified': False}, f)
        self.assertIsNotNone(hopper.check_low(daily_avg_cups=0.5))
        self.assertIsNone(hopper.check_low(daily_avg_cups=0.5))
        lows = [e for e in events.read_all() if e['event'] == 'hopper_low']
        self.assertEqual(len(lows), 1)
        self.assertEqual(lows[0]['level'], 0.12)
        self.assertEqual(lows[0]['days_left'], 2)

    def test_write_failure_does_not_break_feeding(self):
        import events
        with patch('events.open', side_effect=OSError("disk full")), \
             patch('feeder_core.trigger_servo', return_value=0.2), \
             patch('feeder_core.notify.send'):
            self.assertTrue(feeder_core.feed_pet())

    def test_read_all_skips_malformed_lines(self):
        import events
        events.record('dispense', portion='small')
        with open(events.EVENTS_FILE, 'a') as f:
            f.write('not json\n')
        events.record('refill', remaining_pct=10)
        self.assertEqual([e['event'] for e in events.read_all()], ['dispense', 'refill'])

    def test_missing_file_reads_empty(self):
        import events
        self.assertEqual(events.read_all(), [])

    def test_unserializable_field_does_not_break_feeding(self):
        import events
        with patch('feeder_core.trigger_servo', return_value=object()), \
             patch('feeder_core.notify.send'):
            self.assertTrue(feeder_core.feed_pet())
        (ev,) = events.read_all()
        self.assertIsNone(ev['duration_s'])


class TestScheduleStore(TempCwd):
    """feeding_schedules.txt round-trips and crash-safe writes."""

    def test_round_trip_normalizes_legacy_lines(self):
        import schedule_store
        with open('feeding_schedules.txt', 'w') as f:
            f.write("08:00,fixed\n\n 12:00 , large \n")
        schedule_store.write_entries(schedule_store.read_entries())
        with open('feeding_schedules.txt') as f:
            self.assertEqual(f.read(), "08:00,small,fixed\n12:00,large\n")

    def test_missing_file_reads_empty(self):
        import schedule_store
        self.assertEqual(schedule_store.read_entries(), [])

    def test_failed_write_leaves_original_and_no_debris(self):
        # The power-cut case: if the swap never happens, the old file survives intact
        import atomicfile
        with open('state.txt', 'w') as f:
            f.write("original")
        with patch('atomicfile.os.replace', side_effect=OSError("power cut")):
            with self.assertRaises(OSError):
                atomicfile.write_atomic('state.txt', "new")
        with open('state.txt') as f:
            self.assertEqual(f.read(), "original")
        self.assertEqual(os.listdir('.'), ['state.txt'])

    def test_missing_schedule_file_pages(self):
        with patch('feeder_core.notify.send') as mock_send:
            self.assertEqual(feeder_core.generate_todays_schedule(), [])
        self.assertIn("No feedings", mock_send.call_args[0][0])
        self.assertTrue(os.path.isfile('feeding_schedules.txt'))

    def test_nonempty_schedule_does_not_page(self):
        with open('feeding_schedules.txt', 'w') as f:
            f.write("08:00,small,fixed\n")
        with patch('feeder_core.notify.send') as mock_send:
            feeder_core.generate_todays_schedule()
        mock_send.assert_not_called()


class TestScheduleRoutes(TempCwd):
    def setUp(self):
        super().setUp()
        schedule.clear()
        import web_interface
        self.client = web_interface.app.test_client()
        self.json = {'Accept': 'application/json'}

    def tearDown(self):
        schedule.clear()
        super().tearDown()

    def _file(self):
        with open('feeding_schedules.txt') as f:
            return f.read()

    def test_add_rejects_malformed_time_without_writing(self):
        for bad in ['7:5', '25:00', 'noon', '']:
            resp = self.client.post('/add', data={'feeding_time': bad}, headers=self.json)
            self.assertEqual(resp.status_code, 400, bad)
        self.assertFalse(os.path.exists('feeding_schedules.txt'))

    def test_add_then_duplicate_conflicts(self):
        resp = self.client.post('/add', data={'feeding_time': '23:58', 'portion': 'large'},
                                headers=self.json)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(self._file(), "23:58,large,fixed\n")
        resp = self.client.post('/add', data={'feeding_time': '23:58'}, headers=self.json)
        self.assertEqual(resp.status_code, 409)

    def test_toggle_legacy_fixed_line_randomizes_it(self):
        with open('feeding_schedules.txt', 'w') as f:
            f.write("08:00,fixed\n")
        self.client.post('/toggle_fixed', data={'base_time': '08:00'}, headers=self.json)
        self.assertEqual(self._file(), "08:00,small\n")

    def test_toggle_fixed_after_fed_keeps_todays_time(self):
        # Fed early at 17:10; fixing it must not set up a second meal at 17:30
        import events
        with open('feeding_schedules.txt', 'w') as f:
            f.write("17:30,medium\n")
        feeder_core.save_todays_schedule([{'base_time': '17:30', 'actual_time': '17:10', 'portion': 'medium',
                                           'is_fixed': False, 'randomized': True, 'graze': False}])
        events.record('dispense', portion='medium', cups=0.5, source='scheduled',
                      base_time='17:30', scheduled_for='17:10')
        self.client.post('/toggle_fixed', data={'base_time': '17:30'}, headers=self.json)
        self.assertEqual(self._file(), "17:30,medium,fixed\n")
        today = feeder_core.load_todays_schedule()[0]
        self.assertEqual((today['actual_time'], today['is_fixed']), ('17:10', True))

    def test_toggle_unknown_time_is_404(self):
        resp = self.client.post('/toggle_fixed', data={'base_time': '09:00'}, headers=self.json)
        self.assertEqual(resp.status_code, 404)

    def test_update_portion_and_delete(self):
        with open('feeding_schedules.txt', 'w') as f:
            f.write("08:00,small,fixed\n12:00,small\n")
        self.client.post('/update_portion', data={'base_time': '08:00', 'portion': 'large'},
                         headers=self.json)
        self.client.post('/delete', data={'base_time': '12:00'}, headers=self.json)
        self.assertEqual(self._file(), "08:00,large,fixed\n")

    def test_edits_return_fresh_state(self):
        resp = self.client.post('/add', data={'feeding_time': '23:58', 'portion': 'large'},
                                headers=self.json)
        rows = resp.get_json()['state']['schedule']
        # No graze fields: the editor has nothing to offer there
        self.assertEqual(rows, [{'base_time': '23:58', 'time': '11:58 PM',
                                 'portion': 'large', 'is_fixed': True}])
        resp = self.client.post('/update_portion', data={'base_time': '23:58', 'portion': 'small'},
                                headers=self.json)
        self.assertEqual(resp.get_json()['state']['schedule'][0]['portion'], 'small')
        resp = self.client.post('/delete', data={'base_time': '23:58'}, headers=self.json)
        self.assertEqual(resp.get_json()['state']['schedule'], [])

    def test_edit_still_succeeds_when_state_snapshot_fails(self):
        # The write landed; a broken snapshot must not report it as failed
        with patch('responses.view_state.build', side_effect=RuntimeError('boom')):
            resp = self.client.post('/add', data={'feeding_time': '23:58'}, headers=self.json)
        body = resp.get_json()
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(body['success'])
        self.assertNotIn('state', body)
        self.assertIn('23:58', self._file())

    def test_form_posts_without_json_still_redirect(self):
        resp = self.client.post('/add', data={'feeding_time': '23:58'})
        self.assertEqual(resp.status_code, 302)

    def test_api_state_is_json_safe_and_read_only(self):
        import web_interface
        with open('feeding_schedules.txt', 'w') as f:
            f.write("08:00,small,fixed\n")
        before = self._file()
        state = _api_state(web_interface)
        self.assertEqual(self._file(), before)
        self.assertEqual(state['schedule'][0]['time'], '8:00 AM')
        self.assertEqual([p['letter'] for p in state['portions']], ['S', 'M', 'L'])
        self.assertEqual(state['asset_version'], web_interface.view_state.ASSET_VERSION)

    def test_index_embeds_initial_state_and_sw_is_version_stamped(self):
        import web_interface
        html = self.client.get('/').get_data(as_text=True)
        self.assertIn('id="initial-state"', html)
        sw = self.client.get('/sw.js').get_data(as_text=True)
        self.assertIn(web_interface.view_state.ASSET_VERSION, sw)
        self.assertNotIn('__ASSET_VERSION__', sw)

    def test_dashboard_loads_nothing_off_box(self):
        # The fonts once came from Google: every dashboard open called out,
        # and the page lost its fonts whenever the internet was down.
        import re
        html = self.client.get('/').get_data(as_text=True)
        css = self.client.get('/static/styles.css').get_data(as_text=True)
        for name, body in (('index.html', html), ('styles.css', css)):
            refs = re.findall(r'(?:src|href)\s*=\s*["\'](https?:)?//|url\(\s*["\']?(?:https?:)?//', body)
            self.assertEqual(refs, [], f'{name} references an outside host')

    def _footer(self):
        import re
        html = self.client.get('/').get_data(as_text=True)
        return re.search(r'<footer class="status-footer">(.*?)</footer>', html, re.S).group(1)

    def test_footer_credits_marshworks_once_as_plain_text(self):
        import re
        footer = self._footer()
        self.assertIn('Made by <img', footer)
        self.assertIn('alt="MarshWorks"', footer)
        # A screen reader hears the name once: the alt, nowhere else
        spoken = re.sub(r'<!--.*?-->', '', footer, flags=re.S)
        spoken = re.sub(r'<img[^>]*alt="([^"]*)"[^>]*>', r' \1 ', spoken)
        spoken = re.sub(r'<[^>]+>', ' ', spoken)
        self.assertEqual(spoken.count('MarshWorks'), 1)
        # Plain for now: the marshworks.dev link waits for its certificate
        self.assertNotIn('<a', footer)

    def test_footer_credit_is_in_the_page_not_drawn_by_script(self):
        # footer.js replaces #status-items on each state, and draws nothing
        # until state arrives (or ever, offline). The credit must sit outside it.
        footer = self._footer()
        self.assertIn('<span class="status-items" id="status-items"></span>', footer)
        self.assertIn('footer-credit', footer.split('id="status-items"></span>', 1)[1])

    def test_footer_credit_has_its_own_line_and_no_divider(self):
        # A divider beside the credit dangled at the start or end of a line
        # whenever the footer wrapped, at 320px and in real use at 390px
        import re
        here = os.path.dirname(os.path.abspath(__file__))
        with open(os.path.join(here, 'static/js/cards/footer.js')) as f:
            js = f.read()
        self.assertNotRegex(js, r'footer-divider">·</span>`\);')
        with open(os.path.join(here, 'static/styles.css')) as f:
            css = f.read()
        credit = re.search(r'\n\.footer-credit \{(.*?)\}', css, re.S).group(1)
        self.assertIn('flex-basis: 100%', credit)
        self.assertNotIn('.footer-credit::before', css)

    def test_wordmark_sizes_to_keep_the_hopper_centred(self):
        # The header is brand | hopper | actions in 1fr auto 1fr columns. A
        # wordmark wider than its column grew it and pushed the hopper right
        # (24px off at 360px). Measured: brand width = 5.38 x font + 9.6px
        import re
        here = os.path.dirname(os.path.abspath(__file__))
        with open(os.path.join(here, 'static/styles.css')) as f:
            css = f.read()
        self.assertIn('container-type: inline-size', re.search(r'\n\.dashboard-header \{(.*?)\}', css, re.S).group(1))
        size = re.search(r'\n\.dashboard-header h1 \{(.*?)\}', css, re.S).group(1)
        cqi, px = map(float, re.search(r'calc\(([0-9.]+)cqi - ([0-9.]+)px\)', size).groups())
        for header in range(328, 440, 4):  # 360-429px phones, 16px gutters
            font = cqi * header / 100 - px
            brand = 5.38 * font + 9.6
            room = (header - 56 - 16) / 2
            self.assertLessEqual(brand, room, f'{header}px header: brand {brand:.0f} > {room:.0f}')

    def test_footer_logo_is_served_offline_and_calls_nowhere(self):
        import re
        with self.client.get('/static/brand/marshworks-logo-espresso.svg') as svg:
            self.assertEqual(svg.status_code, 200)
            body = svg.get_data(as_text=True)
        self.assertIn('aria-label="MarshWorks"', body)
        # The only URL in the kit's file is the SVG namespace
        urls = set(re.findall(r'https?://[^"\s)]+', body))
        self.assertEqual(urls, {'http://www.w3.org/2000/svg'})
        sw = self.client.get('/sw.js').get_data(as_text=True)
        self.assertIn("'/static/brand/marshworks-logo-espresso.svg',", sw)

    def test_every_precached_file_is_served(self):
        # cache.addAll rejects the whole install if one entry 404s, which
        # would leave the phone with no offline copy at all.
        import re
        sw = self.client.get('/sw.js').get_data(as_text=True)
        paths = re.findall(r"^\s*'(/[^']*)',", sw, re.M)
        self.assertIn('/static/fonts/fredoka-latin.woff2', paths)
        for path in paths:
            self.assertEqual(self.client.get(path).status_code, 200, path)


def _theme_tokens(css, selector):
    """The --color-* custom properties set in one theme block of styles.css."""
    import re
    block = re.search(re.escape(selector) + r'\s*\{(.*?)\n\}', css, re.S).group(1)
    return dict(re.findall(r'--(color-[a-z-]+):\s*(#[0-9a-fA-F]{6})\s*;', block))


def _luminance(hex_colour):
    """WCAG relative luminance of a #rrggbb colour."""
    channels = [int(hex_colour[i:i + 2], 16) / 255 for i in (1, 3, 5)]
    linear = [c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4 for c in channels]
    return 0.2126 * linear[0] + 0.7152 * linear[1] + 0.0722 * linear[2]


def _hue_gap(a, b):
    """Degrees between two #rrggbb colours' hues, 0-180."""
    import colorsys
    def hue(c):
        return colorsys.rgb_to_hls(*(int(c[i:i + 2], 16) / 255 for i in (1, 3, 5)))[0] * 360
    gap = abs(hue(a) - hue(b)) % 360
    return min(gap, 360 - gap)


def _contrast(fg, bg):
    """WCAG contrast ratio of two #rrggbb colours."""
    light, dark = sorted((_luminance(fg), _luminance(bg)), reverse=True)
    return (light + 0.05) / (dark + 0.05)


class TestSlateLook(unittest.TestCase):
    """The Slate palette: readable text in both themes, status colours that
    don't read as the accent, and no teal or Kibble left over."""

    # (text, background) token pairs the dashboard actually draws
    TEXT_PAIRS = [
        ('color-text', 'color-bg'), ('color-text', 'color-surface'),
        ('color-text-muted', 'color-bg'), ('color-text-muted', 'color-surface'),
        ('color-primary', 'color-surface'), ('color-on-primary', 'color-primary'),
        ('color-on-brand', 'color-brand'), ('color-on-ink', 'color-ink'),
        ('color-brand', 'color-ink'), ('color-accent-dark', 'color-surface'),
        ('color-danger', 'color-surface'), ('color-on-danger', 'color-danger'),
        ('color-text', 'color-brand-soft'),
    ]

    @classmethod
    def setUpClass(cls):
        here = os.path.dirname(os.path.abspath(__file__))
        with open(os.path.join(here, 'static', 'styles.css')) as f:
            css = f.read()
        light = _theme_tokens(css, ':root')
        cls.themes = {'light': light, 'dark': {**light, **_theme_tokens(css, '[data-theme="dark"]')}}

    def test_text_pairs_pass_aa_in_both_themes(self):
        for theme, tokens in self.themes.items():
            for fg, bg in self.TEXT_PAIRS:
                ratio = _contrast(tokens[fg], tokens[bg])
                self.assertGreaterEqual(ratio, 4.5, f'{theme}: {fg} on {bg} is {ratio:.2f}:1')

    def test_contrast_check_catches_a_failing_pair(self):
        # Breaker: yellow text on cream is the mistake this guards against
        self.assertLess(_contrast('#f2b632', '#faf4ea'), 4.5)
        self.assertAlmostEqual(_contrast('#000000', '#ffffff'), 21.0, places=1)

    def test_toasts_follow_an_open_dialog(self):
        # A modal <dialog> covers the page and makes it inert: a toast left
        # outside the schedule sheet was neither seen nor announced
        here = os.path.dirname(os.path.abspath(__file__))
        with open(os.path.join(here, 'static/js/toast.js')) as f:
            body = f.read()
        self.assertIn("document.querySelector('dialog[open]')", body)
        self.assertIn('host.appendChild(container)', body)

    def test_status_colours_dont_read_as_the_accent(self):
        # "Late" and "missed" must stay clear of the accent by hue, not just
        # by contrast (Berry's coral sat next to red on the wheel)
        for theme, tokens in self.themes.items():
            for status in ('color-warning', 'color-danger'):
                gap = _hue_gap(tokens[status], tokens['color-accent'])
                self.assertGreaterEqual(gap, 20, f'{theme}: {status} is {gap:.0f}° from the accent')

    def test_hue_gap_catches_red_beside_coral(self):
        # Breaker: Kibble's dark danger beside Berry's dark coral, set aside for this
        self.assertLess(_hue_gap('#ff8a80', '#ff8a7a'), 20)
        self.assertAlmostEqual(_hue_gap('#ff0000', '#00ffff'), 180, places=0)

    def test_portion_colours_step_down_in_lightness(self):
        # Tiny, small, medium, large read apart without colour vision
        for theme, tokens in self.themes.items():
            sizes = [tokens[f'color-portion-{s}'] for s in ('tiny', 'small', 'medium', 'large')]
            for lighter, darker in zip(sizes, sizes[1:]):
                self.assertGreater(_luminance(lighter), _luminance(darker), f'{theme}: {lighter} vs {darker}')
                self.assertGreaterEqual(_contrast(lighter, darker), 1.3, f'{theme}: {lighter} vs {darker}')

    def test_kibble_colours_are_gone(self):
        # The food keeps its kibble-tan; the espresso, cream and yellow go
        here = os.path.dirname(os.path.abspath(__file__))
        old = ('#faf4ea', '#2b1d14', '#f2b632', '#1a130e', '#e8762c', '#fffaf2', '43, 29, 20', '43,29,20')
        for rel in ('static/styles.css', 'static/icon.svg', 'static/logo.svg',
                    'static/manifest.json', 'templates/index.html',
                    'static/js/theme.js', 'static/js/cards/next.js'):
            with open(os.path.join(here, rel)) as f:
                body = f.read().lower()
            for colour in old:
                self.assertNotIn(colour, body, f'{rel} still has {colour}')

    def test_chrome_colour_matches_the_page(self):
        # The status bar takes --color-bg; a stale one shows as a band at the top
        import re
        here = os.path.dirname(os.path.abspath(__file__))
        with open(os.path.join(here, 'static/js/theme.js')) as f:
            chrome = dict(re.findall(r"(light|dark): '(#[0-9a-f]{6})'", f.read()))
        self.assertEqual(chrome['light'], self.themes['light']['color-bg'])
        self.assertEqual(chrome['dark'], self.themes['dark']['color-bg'])

    def test_old_teal_and_coral_are_gone(self):
        here = os.path.dirname(os.path.abspath(__file__))
        old = ('#00838f', '#005f66', '#00acc1', '#00767f', '#f0f4f4', '#0d2224',
               '#f08080', '#e06666', '0,131,143', '240,128,128', '0, 84, 92')
        for rel in ('static/styles.css', 'static/icon.svg', 'static/logo.svg',
                    'static/manifest.json', 'templates/index.html',
                    'static/js/theme.js', 'static/js/cards/next.js'):
            with open(os.path.join(here, rel)) as f:
                body = f.read().lower()
            for colour in old:
                self.assertNotIn(colour, body, f'{rel} still has {colour}')


def _font_size_px(css, selector):
    """The smallest px font-size any rule naming exactly this selector sets, or None.
    Resolves the --fs-* scale tokens from :root."""
    import re
    tokens = dict(re.findall(r'--(fs-[a-z]+):\s*([0-9.]+rem)', css))
    sizes = []
    for sel, body in re.findall(r'([^{}]+)\{([^{}]*)\}', css):
        if selector not in [s.strip() for s in sel.split(',')]:
            continue
        for value in re.findall(r'font-size:\s*([^;]+);', body):
            value = re.sub(r'var\(--(fs-[a-z]+)\)', lambda t: tokens[t.group(1)], value.strip())
            size = re.fullmatch(r'([0-9.]+)(rem|px)', value)
            if size:
                sizes.append(float(size.group(1)) * (16 if size.group(2) == 'rem' else 1))
    return min(sizes) if sizes else None


class TestInputsDontZoom(unittest.TestCase):
    """iOS Safari zooms the page when a field under 16px takes focus."""

    FIELDS = ('.form-group input', '.form-group select', '.refill-form input',
              '.refill-form select', '.add-row input[type="time"]', '.lock-dialog input')

    def test_every_field_is_at_least_16px(self):
        here = os.path.dirname(os.path.abspath(__file__))
        with open(os.path.join(here, 'static', 'styles.css')) as f:
            css = f.read()
        for field in self.FIELDS:
            size = _font_size_px(css, field)
            self.assertIsNotNone(size, f'{field} sets no font-size; the browser default is ~13px')
            self.assertGreaterEqual(size, 16, f'{field} is {size}px')

    # Glyphs sized to fit inside a dot or crumb, not text anyone reads
    GLYPHS = {'.dot-badge', '.crumb.stopped', '.mark-missed', '.mark-failed'}

    def test_no_text_under_12px(self):
        import re
        here = os.path.dirname(os.path.abspath(__file__))
        with open(os.path.join(here, 'static', 'styles.css')) as f:
            css = re.sub(r'/\*.*?\*/', '', f.read(), flags=re.S)
        for sel, _ in re.findall(r'([^{}]+)\{([^{}]*)\}', css):
            for one in (s.strip() for s in sel.split(',')):
                if one in self.GLYPHS:
                    continue
                size = _font_size_px(css, one)
                if size is not None:
                    self.assertGreaterEqual(size, 12, f'{one} is {size}px')

    def test_size_check_catches_a_small_field(self):
        # Breaker: the refill form shipped with no size, and the add form at 0.9rem
        self.assertIsNone(_font_size_px('.refill-form input { padding: 8px; }', '.refill-form input'))
        self.assertEqual(_font_size_px('.a input, .a select { font-size: 0.9rem; }', '.a select'), 14.4)
        # A later rule that shrinks the field still counts, and so does a token
        later = ':root { --fs-sm: 0.875rem; } .a input { font-size: 1rem; } .a input { font-size: var(--fs-sm); }'
        self.assertEqual(_font_size_px(later, '.a input'), 14)


def _dead_media_overrides(css):
    """(selector, property) pairs a @media rule sets that a later plain rule
    for the same selector sets again: same specificity, so the later one wins
    and the media rule never applies."""
    import re
    css = re.sub(r'/\*.*?\*/', '', css, flags=re.S)
    plain, media = [], []  # (position, selector, property)
    depth, start, at_media = 0, 0, []
    for i, ch in enumerate(css):
        if ch == '{':
            head = css[start:i].strip()
            at_media.append(head.startswith('@media'))
            depth += 1
            start = i + 1
            rule_head = head
        elif ch == '}':
            if not at_media.pop():
                in_media = any(at_media)
                props = re.findall(r'([a-z-]+)\s*:', css[start:i])
                for sel in (s.strip() for s in rule_head.split(',')):
                    for prop in props:
                        (media if in_media else plain).append((i, sel, prop))
            depth -= 1
            start = i + 1
    return sorted({(sel, prop) for pos, sel, prop in media
                   for later, psel, pprop in plain
                   if later > pos and (psel, pprop) == (sel, prop)})


class TestNarrowHeader(unittest.TestCase):
    """At 320px the brand override sat before the base rule and never applied,
    which pushed the theme button off screen."""

    def test_no_media_override_is_cancelled_by_a_later_rule(self):
        here = os.path.dirname(os.path.abspath(__file__))
        with open(os.path.join(here, 'static', 'styles.css')) as f:
            self.assertEqual(_dead_media_overrides(f.read()), [])

    def test_check_catches_the_shipped_order(self):
        # Breaker: the order that shipped
        shipped = ('@media (max-width: 379px) { .h h1 { font-size: 1.45rem; } }\n'
                   '.h h1 { font-size: 2rem; }')
        self.assertEqual(_dead_media_overrides(shipped), [('.h h1', 'font-size')])
        fixed = '.h h1 { font-size: 2rem; }\n@media (max-width: 359px) { .h h1 { font-size: 1.2rem; } }'
        self.assertEqual(_dead_media_overrides(fixed), [])


def _load_check_live():
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        'check_live', os.path.join(os.path.dirname(os.path.abspath(__file__)), 'ops', 'check_live.py'))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class TestShipLiveCheck(TempCwd):
    """ship.sh's simulation guard, run against real /api/state output — so a
    change to the state shape fails here instead of blinding the smoke test."""

    def setUp(self):
        super().setUp()
        self.check = _load_check_live()

    def _state_body(self, simulation):
        import web_interface
        with patch('view_state.SIMULATION_MODE', simulation):
            return web_interface.app.test_client().get('/api/state').get_data(as_text=True)

    def test_live_state_passes(self):
        ok, reason = self.check.state_is_live(self._state_body(False))
        self.assertTrue(ok, reason)

    def test_simulation_state_fails(self):
        ok, _ = self.check.state_is_live(self._state_body(True))
        self.assertFalse(ok)

    def test_state_fails_closed_on_anything_unproven(self):
        for body in ['', 'not json', '{}', '{"success": true, "data": {}}',
                     '{"success": false, "data": {"app": {"simulation": false}}}',
                     '{"success": true, "data": {"app": {"simulation": "false"}}}',
                     '{"success": true, "data": {"app": {"simulation": null}}}']:
            self.assertFalse(self.check.state_is_live(body)[0], body)

    def test_env_check(self):
        self.assertTrue(self.check.env_is_live('READABLE\n')[0])
        self.assertTrue(self.check.env_is_live('READABLE\nPETFEEDR_SIMULATE=false\n')[0])
        self.assertFalse(self.check.env_is_live('READABLE\nPETFEEDR_SIMULATE=True\n')[0])
        self.assertFalse(self.check.env_is_live('')[0])  # couldn't read: fail closed
        self.assertFalse(self.check.env_is_live('PETFEEDR_SIMULATE=false\n')[0])


class TestLearnedCupsPerLb(unittest.TestCase):
    def test_consumption_uses_learned_ratio(self):
        week = [{'total_cups': 2.0, 'total_feedings': 4}]
        self.assertEqual(feeding_stats.calculate_consumption_rate(week)['daily_lbs'], 0.5)
        self.assertEqual(feeding_stats.calculate_consumption_rate(
            week, cups_per_lb=5.0)['daily_lbs'], 0.4)


class TestManualFeedGuards(TempCwd):
    def setUp(self):
        super().setUp()
        import web_interface
        self.wi = web_interface
        web_interface._last_manual_feed = None
        self.client = web_interface.app.test_client()
        self.json = {'Accept': 'application/json'}
        with open('feeding_schedules.txt', 'w') as f:
            f.write("08:00,medium\n17:00,medium\n20:00,small\n")  # 1 2/3 cups → allowance 2/3 (floor)

    def _log_manual(self, portion, n, thirds=False):
        """thirds=False writes the line as feeds were logged before sizes became thirds."""
        stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        mark = ', thirds' if thirds else ''
        with open('feeding_log.txt', 'a') as f:
            for _ in range(n):
                f.write(f"{stamp},100 - INFO - Feeding completed in 0.31s ({portion} portion, manual{mark})\n")

    def test_allowance_is_half_schedule_with_floor(self):
        import manual_limit
        # Half of 1 2/3 cups is 5/6: rounded down to whole thirds, the 2/3 floor
        self.assertAlmostEqual(manual_limit.allowance_cups(), 2 / 3)
        with open('feeding_schedules.txt', 'w') as f:
            f.write("06:00,large\n12:00,large\n18:00,large\n")  # 3 cups
        self.assertAlmostEqual(manual_limit.allowance_cups(), 1 + 1 / 3)  # 1.5, in whole thirds
        with open('feeding_schedules.txt', 'w') as f:
            f.write("")
        self.assertAlmostEqual(manual_limit.allowance_cups(), 2 / 3)

    def test_feed_within_allowance_dispenses(self):
        with patch('web_interface.feed_pet', return_value=True) as mock_feed:
            resp = self.client.post('/feed', data={'portion': 'small'}, headers=self.json)
        self.assertEqual(resp.status_code, 200)
        mock_feed.assert_called_once()
        self.assertIn('feed', resp.get_json()['state'])  # UI updates in place from this

    def test_failed_dispense_is_an_error_without_state(self):
        with patch('web_interface.feed_pet', return_value=False):
            resp = self.client.post('/feed', data={'portion': 'small'}, headers=self.json)
        self.assertEqual(resp.status_code, 500)
        self.assertFalse(resp.get_json()['success'])
        self.assertNotIn('state', resp.get_json())

    def test_feed_over_allowance_refused_without_dispensing(self):
        self._log_manual('medium', 1, thirds=True)  # 2/3 used of 2/3
        with patch('web_interface.feed_pet') as mock_feed:
            resp = self.client.post('/feed', data={'portion': 'small'}, headers=self.json)
        self.assertEqual(resp.status_code, 429)
        self.assertIn('⅔ cup of ⅔ cup used today', resp.get_json()['message'])
        mock_feed.assert_not_called()

    def test_two_smalls_fit_the_floor_and_a_third_does_not(self):
        # Thirds as floats: 1/3 + 1/3 against 2/3 must not be refused by rounding
        self._log_manual('small', 1, thirds=True)
        with patch('web_interface.feed_pet', return_value=True) as mock_feed:
            resp = self.client.post('/feed', data={'portion': 'small'}, headers=self.json)
        self.assertEqual(resp.status_code, 200)
        mock_feed.assert_called_once()
        self._log_manual('small', 1, thirds=True)
        self.wi._last_manual_feed = None
        with patch('web_interface.feed_pet') as mock_feed:
            resp = self.client.post('/feed', data={'portion': 'small'}, headers=self.json)
        self.assertEqual(resp.status_code, 429)
        mock_feed.assert_not_called()

    def test_a_large_by_hand_is_over_the_floor(self):
        # Nothing given yet: a large (1 cup) is still more than the 2/3 cup of extras
        with patch('web_interface.feed_pet') as mock_feed:
            resp = self.client.post('/feed', data={'portion': 'large'}, headers=self.json)
        self.assertEqual(resp.status_code, 429)
        self.assertIn('Manual limit reached', resp.get_json()['message'])
        mock_feed.assert_not_called()

    def test_unknown_size_is_refused_not_fed(self):
        for portion in ('tiny', 'teeny'):
            with patch('web_interface.feed_pet') as mock_feed:
                resp = self.client.post('/feed', data={'portion': portion}, headers=self.json)
            self.assertEqual(resp.status_code, 400, portion)
            mock_feed.assert_not_called()

    def test_scheduled_feeds_do_not_count_toward_manual_cap(self):
        stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with open('feeding_log.txt', 'w') as f:
            f.write(f"{stamp},1 - INFO - Feeding completed in 0.3s (large portion, scheduled)\n" * 3)
        with patch('web_interface.feed_pet', return_value=True):
            resp = self.client.post('/feed', data={'portion': 'small'}, headers=self.json)
        self.assertEqual(resp.status_code, 200)

    def test_second_feed_within_cooldown_refused(self):
        with patch('web_interface.feed_pet', return_value=True) as mock_feed:
            self.client.post('/feed', data={'portion': 'small'}, headers=self.json)
            resp = self.client.post('/feed', data={'portion': 'small'}, headers=self.json)
        self.assertEqual(resp.status_code, 429)
        self.assertEqual(mock_feed.call_count, 1)

    def test_failed_feed_does_not_start_cooldown(self):
        with patch('web_interface.feed_pet', side_effect=[False, True]) as mock_feed:
            self.client.post('/feed', data={'portion': 'small'}, headers=self.json)
            resp = self.client.post('/feed', data={'portion': 'small'}, headers=self.json)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(mock_feed.call_count, 2)

    def test_cross_origin_post_refused(self):
        with patch('web_interface.feed_pet') as mock_feed:
            resp = self.client.post('/feed', data={'portion': 'small'},
                                    headers={**self.json, 'Origin': 'https://evil.example'})
        self.assertEqual(resp.status_code, 403)
        mock_feed.assert_not_called()

    def test_same_origin_and_originless_posts_allowed(self):
        with patch('web_interface.feed_pet', return_value=True):
            resp = self.client.post('/feed', data={'portion': 'small'},
                                    headers={**self.json, 'Origin': 'http://localhost'})
        self.assertEqual(resp.status_code, 200)
        resp = self.client.post('/add', data={'feeding_time': '23:59'}, headers=self.json)
        self.assertEqual(resp.status_code, 200)

    def test_rebound_host_refused(self):
        # DNS rebinding: the attacker's name, same-origin, still refused.
        with patch('web_interface.feed_pet') as mock_feed:
            resp = self.client.post('/feed', data={'portion': 'small'},
                                    headers={**self.json, 'Host': 'evil.example:5000',
                                             'Origin': 'http://evil.example:5000'})
        self.assertEqual(resp.status_code, 421)
        mock_feed.assert_not_called()
        self.assertEqual(self.client.get('/api/state', headers={'Host': 'evil.example:5000'}).status_code, 421)

    def test_own_hosts_allowed(self):
        from web_interface import own_host
        for host in ('localhost:5000', 'petfeedr:5000', 'petfeedr.local:5000',
                     'petfeedr.tail0000.ts.net', '192.168.1.40:5000', '100.64.0.9:5000', '[::1]:5000'):
            self.assertTrue(own_host(host), host)
        for host in ('evil.example', 'petfeedr.evil.example', 'ts.net.evil.example', '[::1', ''):
            self.assertFalse(own_host(host), host)


class TestGpioLoading(unittest.TestCase):
    def test_off_pi_missing_gpio_simulates(self):
        import DRV8825
        _, sim = DRV8825.load_gpio(force_simulate=False, is_pi=False)
        self.assertTrue(sim)  # RPi.GPIO isn't installed on the dev box

    def test_on_pi_missing_gpio_refuses_to_simulate(self):
        import DRV8825
        with self.assertRaises(ImportError):
            DRV8825.load_gpio(force_simulate=False, is_pi=True)

    def test_forced_simulation_wins_on_pi(self):
        import DRV8825
        _, sim = DRV8825.load_gpio(force_simulate=True, is_pi=True)
        self.assertTrue(sim)


class TestCatchUp(TempCwd):
    """Startup catch-up of feedings that came due while the process was down."""
    NOW = datetime.combine(date.today(), datetime.strptime("14:20", "%H:%M").time())

    def setUp(self):
        super().setUp()
        feeder_core.save_todays_schedule([
            {'base_time': t, 'actual_time': t, 'portion': 'small', 'is_fixed': True, 'randomized': False}
            for t in ('06:00', '14:00', '18:00')])

    def _journal(self, *entries):
        with open('feeding_events.jsonl', 'w') as f:
            for e in entries:
                f.write(json.dumps({'ts': f"{date.today().isoformat()}T{e[1]}:01", 'event': e[0],
                                    'scheduled_for': e[1]}) + '\n')

    def _run(self):
        with patch('feeder_core.feed_pet', return_value=True) as mock_feed, \
             patch('feeder_core.notify.send') as mock_send:
            result = feeder_core.catch_up_missed(now=self.NOW)
        return result, mock_feed, mock_send

    def test_recent_miss_is_caught_up_once(self):
        self._journal(('dispense', '06:00'))
        result, mock_feed, mock_send = self._run()
        self.assertEqual(result, ['14:00'])
        self.assertEqual(mock_feed.call_args.kwargs,
                         {'portion': 'small', 'base_time': '14:00', 'scheduled_for': '14:00',
                          'late_by_min': 20})
        self.assertEqual(mock_send.call_args.kwargs, {'priority': -1})

    def test_already_dispensed_is_not_refed(self):
        self._journal(('dispense', '06:00'), ('dispense', '14:00'))
        result, mock_feed, _ = self._run()
        self.assertEqual(result, [])
        mock_feed.assert_not_called()

    def test_log_line_counts_when_journal_write_failed(self):
        # The journal is fail-soft; a lost event must not become a second meal
        self._journal(('dispense', '06:00'))
        with open('feeding_log.txt', 'w') as f:
            f.write(f"{date.today().isoformat()} 14:00:01,277 - INFO - "
                    "Feeding completed in 0.31s (small portion, scheduled)\n")
        result, mock_feed, _ = self._run()
        self.assertEqual(result, [])

    def test_manual_feed_near_slot_does_not_count(self):
        self._journal(('dispense', '06:00'))
        with open('feeding_log.txt', 'w') as f:
            f.write(f"{date.today().isoformat()} 14:00:30,1 - INFO - "
                    "Feeding completed in 0.31s (small portion, manual)\n")
        result, _, _ = self._run()
        self.assertEqual(result, ['14:00'])

    def test_failure_is_not_retried(self):
        self._journal(('dispense', '06:00'), ('failure', '14:00'))
        result, mock_feed, _ = self._run()
        mock_feed.assert_not_called()

    def test_old_miss_is_left_to_watchdog(self):
        # 06:00 is 8h late and unfed: too late to dispense automatically
        self._journal(('dispense', '14:00'))
        result, mock_feed, _ = self._run()
        self.assertEqual(result, [])
        mock_feed.assert_not_called()

    def test_failed_catch_up_does_not_notify_success(self):
        self._journal(('dispense', '06:00'))
        with patch('feeder_core.feed_pet', return_value=False), \
             patch('feeder_core.notify.send') as mock_send:
            self.assertEqual(feeder_core.catch_up_missed(now=self.NOW), [])
        mock_send.assert_not_called()

    def test_real_dispense_records_lateness_in_journal(self):
        self._journal(('dispense', '06:00'))
        with patch('feeder_core.trigger_servo', return_value=0.3), \
             patch('feeder_core.notify.send'):
            feeder_core.catch_up_missed(now=self.NOW)
        with open('feeding_events.jsonl') as f:
            last = json.loads(f.readlines()[-1])
        self.assertEqual((last['scheduled_for'], last['late_by_min']), ('14:00', 20))

    def test_second_restart_does_not_refeed_a_caught_up_slot(self):
        # Journal lost, but the log shows the catch-up already ran (its
        # "completed" line is late, outside the normal match window)
        self._journal(('dispense', '06:00'))
        with open('feeding_log.txt', 'w') as f:
            f.write(f"{date.today().isoformat()} 14:19:58,1 - INFO - Catching up missed 14:00 feeding (19 min late)\n"
                    f"{date.today().isoformat()} 14:19:59,1 - INFO - Feeding completed in 0.31s (small portion, scheduled)\n")
        result, mock_feed, _ = self._run()
        mock_feed.assert_not_called()

    def test_sim_journal_events_still_count(self):
        with open('feeding_events.jsonl', 'w') as f:
            for t in ('06:00', '14:00'):
                f.write(json.dumps({'ts': f"{date.today().isoformat()}T14:19:00", 'event': 'dispense',
                                    'scheduled_for': t, 'sim': True}) + '\n')
        result, mock_feed, _ = self._run()
        mock_feed.assert_not_called()


class TestSlotOutcome(unittest.TestCase):
    TODAY = date(2026, 9, 29)

    def _ev(self, kind, slot, **kw):
        return {'ts': f'2026-09-29T{slot}:01', 'event': kind, 'scheduled_for': slot, **kw}

    def test_journal_outcomes(self):
        so = feeder_core.slot_outcome
        self.assertEqual(so('06:00', self.TODAY, [self._ev('dispense', '06:00')], []), ('fed', None))
        self.assertEqual(so('06:00', self.TODAY, [self._ev('dispense', '06:00', late_by_min=12)], []),
                         ('late', 12))
        self.assertEqual(so('06:00', self.TODAY, [self._ev('failure', '06:00')], []), ('failed', None))
        self.assertEqual(so('06:00', self.TODAY, [self._ev('missed', '06:00', late_by_min=90)], []),
                         ('missed', 90))
        self.assertEqual(so('06:00', self.TODAY, [], []), (None, None))

    def test_dispense_wins_over_failure(self):
        evs = [self._ev('failure', '06:00'), self._ev('dispense', '06:00')]
        self.assertEqual(feeder_core.slot_outcome('06:00', self.TODAY, evs, [])[0], 'fed')

    def test_log_fallbacks(self):
        catch = ["2026-09-29 06:20:00,1 - INFO - Catching up missed 06:00 feeding (20 min late)\n"]
        self.assertEqual(feeder_core.slot_outcome('06:00', self.TODAY, [], catch), ('late', 20))
        done = ["2026-09-29 06:00:02,1 - INFO - Feeding completed in 0.3s (small portion, scheduled)\n"]
        self.assertEqual(feeder_core.slot_outcome('06:00', self.TODAY, [], done), ('fed', None))


class TestCatchUpRecordsMisses(TempCwd):
    def test_too_late_slot_is_journaled_as_missed_once(self):
        feeder_core.save_todays_schedule([{'base_time': '06:00', 'actual_time': '06:00',
                                           'portion': 'small', 'is_fixed': True, 'randomized': False}])
        noon = datetime.combine(date.today(), datetime.strptime("12:00", "%H:%M").time())
        with patch('feeder_core.feed_pet') as mock_feed:
            feeder_core.catch_up_missed(now=noon)
            feeder_core.catch_up_missed(now=noon)  # second restart: already recorded
        mock_feed.assert_not_called()
        import events
        missed = [e for e in events.read_all() if e['event'] == 'missed']
        self.assertEqual(len(missed), 1)
        self.assertEqual((missed[0]['scheduled_for'], missed[0]['late_by_min']), ('06:00', 360))


class TestLateAddStartsTomorrow(TempCwd):
    """A feeding added after its time has passed is tomorrow's. Nothing was
    due today, so nothing shows or records it as missed."""

    def setUp(self):
        super().setUp()
        schedule.clear()
        import web_interface
        self.web = web_interface
        self.client = web_interface.app.test_client()
        self.json = {'Accept': 'application/json'}

    def tearDown(self):
        schedule.clear()
        super().tearDown()

    def _at(self, hhmm):
        return datetime.combine(date.today(), datetime.strptime(hhmm, "%H:%M").time())

    def _post(self, path, at, **form):
        with patch('schedule_routes._now', return_value=self._at(at)):
            return self.client.post(path, data=form, headers=self.json)

    def _todays(self):
        return [(s['base_time'], s['actual_time']) for s in feeder_core.load_todays_schedule()]

    def _slot(self, time, **kw):
        return {'base_time': time, 'actual_time': time, 'portion': 'small',
                'is_fixed': True, 'randomized': False, 'graze': False, **kw}

    def test_added_after_its_time_stays_out_of_today_and_no_restart_calls_it_missed(self):
        import events
        with open('feeding_schedules.txt', 'w') as f:
            f.write("04:00,small,fixed\n")
        feeder_core.save_todays_schedule([self._slot('04:00')])
        events.record('dispense', portion='small', cups=0.25, source='scheduled',
                      base_time='04:00', scheduled_for='04:00')

        with self.assertLogs('petfeedr', level='INFO') as logged:
            resp = self._post('/add', '13:12', feeding_time='10:00')
        self.assertEqual(resp.status_code, 200)
        self.assertIn("Added feeding time: 10:00 AM (small portion) (fixed), starts tomorrow",
                      '\n'.join(logged.output))
        self.assertEqual(resp.get_json()['message'], 'Added 10:00 AM feeding, starting tomorrow')
        with open('feeding_schedules.txt') as f:
            self.assertEqual(f.read(), "04:00,small,fixed\n10:00,small,fixed\n")
        self.assertEqual(self._todays(), [('04:00', '04:00')])

        # The restart that journaled a false miss: a deploy later the same day
        with patch('feeder_core.feed_pet') as feed:
            feeder_core.catch_up_missed(now=self._at('17:05'))
        feed.assert_not_called()
        self.assertEqual([e for e in events.read_all() if e['event'] == 'missed'], [])

    def test_added_before_its_time_still_feeds_today(self):
        resp = self._post('/add', '13:12', feeding_time='14:00')
        self.assertEqual(resp.get_json()['message'], 'Added 2:00 PM feeding')
        self.assertEqual(self._todays(), [('14:00', '14:00')])
        # The same minute has passed: the scheduler would register it for tomorrow
        resp = self._post('/add', '13:12', feeding_time='13:12')
        self.assertEqual(resp.get_json()['message'], 'Added 1:12 PM feeding, starting tomorrow')
        self.assertEqual(self._todays(), [('14:00', '14:00')])

    def test_dashboard_says_starts_tomorrow_and_a_real_miss_still_says_missed(self):
        import dashboard
        import view_state
        with open('feeding_schedules.txt', 'w') as f:
            f.write("06:00,small,fixed\n10:00,small,fixed,graze\n")
        feeder_core.save_todays_schedule([self._slot('06:00')])  # 06:00 was due and nothing came out
        rows = dashboard.attach_outcomes(
            dashboard.mark_past_feedings(dashboard.read_schedules_with_details()), now=self._at('17:05'))
        by_time = {r['base_time_24h']: r for r in rows}
        self.assertEqual({t: r['status'] for t, r in by_time.items()},
                         {'06:00': 'missed', '10:00': 'tomorrow'})
        late_add = by_time['10:00']
        self.assertEqual((late_add['is_past'], late_add['is_next']), (False, False))
        self.assertEqual(view_state._status_text(late_add), 'Starts tomorrow')
        self.assertIsNone(view_state._status_badge(late_add))
        self.assertEqual(view_state._status_badge(by_time['06:00']), '!')

        slot = next(s for s in _api_state(self.web)['timeline']['slots'] if s['key'] == '10:00')
        self.assertEqual((slot['status'], slot['status_text'], slot['badge']),
                         ('tomorrow', 'Starts tomorrow', None))

    def test_a_tomorrow_slot_is_not_todays_next_or_unfinished_business(self):
        import dashboard
        done = {'actual_time_24h': '00:00', 'in_today': True, 'is_past': True}
        tomorrow = {'actual_time_24h': '23:59', 'in_today': False, 'is_past': False}
        self.assertTrue(dashboard.all_fed_today([done, tomorrow]))
        self.assertFalse(dashboard.all_fed_today([tomorrow]))
        # Still ahead on the clock, but nothing fires from it today
        self.assertIs(dashboard.get_next_feeding([done, tomorrow]), done)

    def test_no_schedule_for_today_yet_is_not_starts_tomorrow(self):
        import dashboard
        with open('feeding_schedules.txt', 'w') as f:
            f.write("06:00,small,fixed\n")
        (row,) = dashboard.read_schedules_with_details()   # todays_schedule.json not rolled yet
        self.assertTrue(row['in_today'])

    def test_toggle_fixed_does_not_pull_a_tomorrow_slot_into_today(self):
        with open('feeding_schedules.txt', 'w') as f:
            f.write("10:00,small,fixed\n")
        feeder_core.save_todays_schedule([])
        with patch('schedule_routes.apply_random_offset', return_value='10:20'):
            self._post('/toggle_fixed', '13:12', base_time='10:00')
        self.assertEqual(self._todays(), [])

    def test_toggle_fixed_keeps_an_unfed_slot_that_was_due_today(self):
        # It was in today's schedule and nothing came out: that is a real
        # miss, and re-rolling it must not hide it as "starts tomorrow"
        with open('feeding_schedules.txt', 'w') as f:
            f.write("10:00,small,fixed\n")
        feeder_core.save_todays_schedule([self._slot('10:00')])
        with patch('schedule_routes.apply_random_offset', return_value='10:20'):
            self._post('/toggle_fixed', '13:12', base_time='10:00')
        self.assertEqual(self._todays(), [('10:00', '10:20')])


class TestOnTimeSummary(unittest.TestCase):
    TODAY = date(2026, 9, 29)

    @staticmethod
    def _ev(day, kind='dispense', **kw):
        return {'ts': f'2026-09-{day:02d}T06:00:01', 'event': kind, 'scheduled_for': '06:00', **kw}

    def test_streak_counts_back_from_today(self):
        evs = [self._ev(d) for d in (26, 27, 28, 29)]
        s = feeding_stats.on_time_summary(evs, self.TODAY)
        self.assertEqual((s['streak_days'], s['week_on_time'], s['week_total']), (4, 4, 4))

    def test_empty_today_neither_extends_nor_breaks(self):
        s = feeding_stats.on_time_summary([self._ev(d) for d in (27, 28)], self.TODAY)
        self.assertEqual(s['streak_days'], 2)

    def test_late_missed_or_failed_breaks_streak(self):
        for bad in (self._ev(28, late_by_min=10), self._ev(28, 'missed'), self._ev(28, 'failure')):
            evs = [self._ev(27), self._ev(28), bad, self._ev(29)]
            s = feeding_stats.on_time_summary(evs, self.TODAY)
            self.assertEqual(s['streak_days'], 1, bad)
            self.assertEqual((s['week_on_time'], s['week_total']), (3, 4))

    def test_manual_feeds_are_ignored(self):
        manual = {'ts': '2026-09-29T12:00:00', 'event': 'dispense', 'source': 'manual', 'scheduled_for': None}
        s = feeding_stats.on_time_summary([manual], self.TODAY)
        self.assertEqual((s['streak_days'], s['week_total']), (0, 0))


class TestRhythmWeek(unittest.TestCase):
    TODAY = date(2026, 9, 29)
    ENTRIES = [{'time': '06:00', 'portion': 'small', 'is_fixed': True},
               {'time': '18:00', 'portion': 'medium', 'is_fixed': False}]

    @staticmethod
    def _ev(ts, kind='dispense', **kw):
        return {'ts': ts, 'event': kind, **kw}

    def test_graze_sits_at_its_start_with_a_trail(self):
        from servo_controller import graze_pulse_count
        evs = [self._ev('2026-09-29T18:30:05', portion='medium', cups=0.5, source='graze',
                        scheduled_for='18:00'),
               self._ev('2026-09-28T18:20:00', portion='medium', cups=0.375, source='graze',
                        scheduled_for='18:00', partial=True, pulses=3)]
        r = feeding_stats.rhythm_week(evs, self.TODAY, self.ENTRIES, pulse_count=graze_pulse_count)
        (done,) = r['days'][-1]['marks']
        self.assertEqual((done['kind'], done['pct']), ('grazed', feeding_stats._day_pct('18:00')))
        self.assertEqual((done['pulses'], done['landed'], done['cut_short']), (4, 4, False))
        self.assertEqual(done['label'], '6:00 PM · medium · grazed')
        (stopped,) = r['days'][-2]['marks']
        self.assertEqual((stopped['landed'], stopped['cut_short']), (3, True))
        self.assertIn('stopped after 3 of 4', stopped['label'])

    def test_late_graze_keeps_its_tail(self):
        from servo_controller import graze_pulse_count
        evs = [self._ev('2026-09-29T19:10:00', portion='small', cups=0.25, source='graze',
                        scheduled_for='18:00', late_by_min=40)]
        (mark,) = feeding_stats.rhythm_week(evs, self.TODAY, self.ENTRIES,
                                            pulse_count=graze_pulse_count)['days'][-1]['marks']
        self.assertEqual(mark['pct'], feeding_stats._day_pct('18:40'))
        self.assertEqual(mark['from_pct'], feeding_stats._day_pct('18:00'))

    def test_graze_without_a_pulse_count_draws_as_fed(self):
        evs = [self._ev('2026-09-29T18:30:05', portion='medium', cups=0.5, source='graze',
                        scheduled_for='18:00')]
        (mark,) = feeding_stats.rhythm_week(evs, self.TODAY, self.ENTRIES)['days'][-1]['marks']
        self.assertEqual(mark['kind'], 'fed')

    def test_marks_land_on_the_right_day_and_time(self):
        evs = [self._ev('2026-09-29T06:00:01', portion='small', cups=0.25, source='scheduled'),
               self._ev('2026-09-28T12:00:00', portion='large', cups=0.75, source='manual'),
               self._ev('2026-09-22T06:00:00', portion='small', cups=0.25)]  # 7 days ago: off the chart
        r = feeding_stats.rhythm_week(evs, self.TODAY, self.ENTRIES)
        self.assertEqual([d['date'] for d in r['days']][0], '2026-09-23')
        today, yesterday = r['days'][-1], r['days'][-2]
        self.assertEqual((today['day_label'], today['total_cups']), ('Today', 0.25))
        self.assertEqual([(m['kind'], m['pct']) for m in today['marks']], [('fed', 25.0)])
        self.assertEqual([(m['kind'], m['portion']) for m in yesterday['marks']], [('manual', 'large')])
        self.assertEqual(sum(d['total_cups'] for d in r['days']), 1.0)

    def test_late_missed_failed_and_upcoming(self):
        evs = [self._ev('2026-09-29T06:30:00', portion='small', cups=0.25, scheduled_for='06:00', late_by_min=30),
               self._ev('2026-09-28T07:00:00', 'missed', scheduled_for='06:00'),
               self._ev('2026-09-27T06:00:00', 'failure', portion='small')]
        r = feeding_stats.rhythm_week(evs, self.TODAY, self.ENTRIES, upcoming_times=['18:00'])
        late, upcoming = r['days'][-1]['marks']
        self.assertEqual((late['kind'], late['from_pct'], late['pct']), ('late', 25.0, 27.08))
        self.assertEqual(upcoming['kind'], 'upcoming')
        self.assertEqual(r['days'][-2]['marks'][0]['kind'], 'missed')
        self.assertEqual(r['days'][-2]['marks'][0]['pct'], 25.0)  # at the slot, not when it was noticed
        self.assertEqual((r['days'][-3]['marks'][0]['kind'], r['days'][-3]['total_cups']), ('failed', 0))

    def test_guides_widen_for_randomized_slots(self):
        g = feeding_stats.rhythm_week([], self.TODAY, self.ENTRIES)['guides']
        self.assertEqual([(x['pct'], x['half_width']) for x in g], [(25.0, 0), (75.0, 2.08)])

    def test_junk_events_are_skipped_not_raised(self):
        evs = [{'event': 'dispense'}, {'ts': '2026-09-29Tbroken', 'event': 'dispense'},
               self._ev('2026-09-29T08:00:00', 'refill')]
        r = feeding_stats.rhythm_week(evs, self.TODAY, [])
        self.assertTrue(all(not d['marks'] for d in r['days']))


class TestDashboardExtras(TempCwd):
    def test_manual_status_marks_portions_that_no_longer_fit(self):
        import manual_limit
        with open('feeding_schedules.txt', 'w') as f:
            f.write("08:00,small\n")  # allowance hits the 2/3 floor
        st = manual_limit.status()
        self.assertEqual(st['fits'], {'small': True, 'medium': True, 'large': False})
        stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with open('feeding_log.txt', 'w') as f:
            f.write(f"{stamp},1 - INFO - Feeding completed in 0.3s (small portion, manual, thirds)\n")
        st = manual_limit.status()
        self.assertAlmostEqual(st['used'], 1 / 3)
        self.assertAlmostEqual(st['remaining'], 1 / 3)
        self.assertEqual(st['fits'], {'small': True, 'medium': False, 'large': False})
        with open('feeding_log.txt', 'a') as f:
            f.write(f"{stamp},2 - INFO - Feeding completed in 0.3s (small portion, manual, thirds)\n")
        self.assertEqual(manual_limit.status()['fits'], {'small': False, 'medium': False, 'large': False})

    def test_cups_formatter(self):
        import view_state
        f = view_state.cups
        self.assertEqual([f(0), f(0.25), f(0.5), f(1), f(1.25), f(2)],
                         ['0 cups', '¼ cup', '½ cup', '1 cup', '1¼ cups', '2 cups'])
        # A tiny is ⅛ cup: it must never round away to "0 cups"
        self.assertEqual([f(0.125), f(0.375), f(1.125)], ['⅛ cup', '⅜ cup', '1⅛ cups'])

    def test_refill_by_date_leaves_low_alert_margin(self):
        import dashboard
        import hopper
        with patch('dashboard.hopper.status', return_value={
                'last_refill': '2026-09-17', 'level': 0.5, 'days_left': 10}):
            card = dashboard.hopper_card({'daily_cups': 1.25})
        refill_by = date.today() + timedelta(days=10 - hopper.LOW_DAYS)
        self.assertIn(f"{refill_by:%b} {refill_by.day}", card['refill_by_label'])

    def test_refill_by_today_when_nearly_empty(self):
        import dashboard
        with patch('dashboard.hopper.status', return_value={
                'last_refill': '2026-09-17', 'level': 0.05, 'days_left': 1}):
            self.assertEqual(dashboard.hopper_card({'daily_cups': 1.25})['refill_by_label'], 'today')

    def test_index_renders_every_slot_status(self):
        import web_interface
        slots = ['00:01', '00:02', '00:03', '00:04', '23:59']
        with open('feeding_schedules.txt', 'w') as f:
            f.writelines(f"{s},small,fixed\n" for s in slots)
        feeder_core.save_todays_schedule([{'base_time': s, 'actual_time': s, 'portion': 'small',
                                           'is_fixed': True, 'randomized': False} for s in slots])
        t = date.today().isoformat()
        with open('feeding_events.jsonl', 'w') as f:
            for kind, slot, extra in (('dispense', '00:01', {}), ('dispense', '00:02', {'late_by_min': 7}),
                                      ('failure', '00:03', {})):
                f.write(json.dumps({'ts': f'{t}T{slot}:01', 'event': kind, 'scheduled_for': slot, **extra}) + '\n')
        state = _api_state(web_interface)
        slots_by_key = {s['key']: s for s in state['timeline']['slots']}
        self.assertEqual([slots_by_key[k]['status'] for k in slots],
                         ['fed', 'late', 'failed', 'missed', 'upcoming'])
        self.assertEqual(slots_by_key['00:02']['badge'], '+7m')
        self.assertEqual(slots_by_key['00:03']['status_text'], 'Failed — check for a jam')
        today_marks = {m['kind'] for m in state['stats']['days'][-1]['marks']}
        self.assertEqual(today_marks, {'fed', 'late', 'failed', 'upcoming'})
        self.assertEqual(len(state['stats']['guides']), len(slots))


class TestGrazeTrail(unittest.TestCase):
    SLOT = {'actual_time_24h': '17:30', 'portion': 'medium'}

    @staticmethod
    def _ev(kind, **kw):
        return {'ts': '2026-11-15T17:30:00', 'event': kind, 'scheduled_for': '17:30', **kw}

    def _trail(self, *evs, slot=None):
        import dashboard
        return dashboard.graze_trail(slot or self.SLOT, list(evs))

    def test_upcoming_running_and_finished(self):
        self.assertEqual(self._trail(), {'pulses': 4, 'landed': 0, 'cut_short': False})
        pulses = [self._ev('graze_pulse', pulse=i, of=4) for i in (1, 2)]
        self.assertEqual(self._trail(*pulses)['landed'], 2)
        done = self._trail(*pulses, self._ev('dispense', source='graze'))
        self.assertEqual(done, {'pulses': 4, 'landed': 4, 'cut_short': False})

    def test_stopped_early(self):
        pulses = [self._ev('graze_pulse', pulse=i, of=4) for i in (1, 2, 3)]
        partial = self._ev('dispense', source='graze', partial=True, pulses=3)
        self.assertEqual(self._trail(*pulses, partial), {'pulses': 4, 'landed': 3, 'cut_short': True})
        failed = self._trail(pulses[0], self._ev('failure', source='graze'))
        self.assertTrue(failed['cut_short'])
        # Failing on the first pulse is a failed slot, not a cut-short trail
        self.assertFalse(self._trail(self._ev('failure', source='graze'))['cut_short'])

    def test_fed_all_at_once_has_no_trail(self):
        # The midnight fallback feeds a graze slot whole
        self.assertIsNone(self._trail(self._ev('dispense', source='scheduled')))

    def test_journal_count_wins_over_an_edited_portion(self):
        pulses = [self._ev('graze_pulse', pulse=1, of=6)]
        self.assertEqual(self._trail(*pulses, slot={**self.SLOT, 'portion': 'small'})['pulses'], 6)

    def test_other_slots_events_are_ignored(self):
        other = {**self._ev('graze_pulse', pulse=3, of=4), 'scheduled_for': '08:00'}
        self.assertEqual(self._trail(other)['landed'], 0)

    def test_bar_end_pads_for_a_late_graze(self):
        import dashboard
        trail = {'pulses': 6, 'landed': 6, 'cut_short': False}
        def slots(graze_trail, portion='large'):
            return [{'actual_time_24h': '06:00', 'graze_trail': None, 'portion': 'small'},
                    {'actual_time_24h': '20:00', 'graze_trail': graze_trail, 'portion': portion}]
        _, plain_end, _ = dashboard.build_timeline(slots(None))
        self.assertEqual(plain_end, 21 * 60)
        start, end, _ = dashboard.build_timeline(slots(trail))
        # The large trail's px on the narrowest bar fit between the slot and the end
        trail_share = (dashboard.TRAIL_LEAD_PX + 4 * dashboard.TRAIL_GAP_PX) / dashboard.NARROWEST_BAR_PX
        self.assertGreaterEqual((end - 20 * 60) / (end - start), trail_share)
        # A late graze runs the bar past midnight rather than off its end,
        # and the hour labels wrap
        late = [{'actual_time_24h': '06:00', 'graze_trail': None, 'portion': 'small'},
                {'actual_time_24h': '23:20', 'graze_trail': trail, 'portion': 'large'}]
        start, end, hours = dashboard.build_timeline(late)
        self.assertGreaterEqual((end - (23 * 60 + 20)) / (end - start), trail_share)
        self.assertIn('12a', [h['label'] for h in hours])
        # A slot still flagged graze but with no trail (graze is off) is a plain slot
        _, plain_late, _ = dashboard.build_timeline([{'actual_time_24h': '23:20', 'graze': True,
                                                      'graze_trail': None, 'portion': 'large'}])
        self.assertEqual(plain_late, 1439)


def _element_html(page, element_id, tag=None):
    """The markup inside one element, found by id (or the first `tag`),
    following real nesting: a stray close tag ends it where a browser would."""
    from html.parser import HTMLParser
    voids = {'meta', 'link', 'img', 'input', 'br', 'hr', 'source'}

    class Finder(HTMLParser):
        def __init__(self):
            super().__init__(convert_charrefs=False)
            self.depth = None
            self.start = self.end = None

        def handle_starttag(self, name, attrs):
            if name in voids:
                return
            if self.depth is None and (dict(attrs).get('id') == element_id if element_id else name == tag):
                self.depth, self.start = 0, self.getpos()
            if self.depth is not None and self.end is None:
                self.depth += 1

        def handle_endtag(self, name):
            if name in voids or self.depth is None or self.end is not None:
                return
            self.depth -= 1
            if self.depth == 0:
                self.end = self.getpos()

    finder = Finder()
    finder.feed(page)
    lines = page.split('\n')
    (l1, c1), (l2, c2) = finder.start, finder.end
    if l1 == l2:
        return lines[l1 - 1][c1:c2]
    return '\n'.join([lines[l1 - 1][c1:]] + lines[l1:l2 - 1] + [lines[l2 - 1][:c2]])


class TestShipGrazeGuard(unittest.TestCase):
    def test_guard_covers_the_whole_graze(self):
        # It was hardcoded to 21 minutes; grazes went to 30 and the guard didn't follow
        here = os.path.dirname(os.path.abspath(__file__))
        script = os.path.join(here, 'ship.sh')
        with open(script) as f:
            body = f.read()
        self.assertNotRegex(body, r'GRAZE_GUARD_MIN=\d')
        guard = body[body.index('GRAZE_SPAN_S=$('):body.index('GRAZE_GUARD_MIN=$((')]
        import subprocess
        # $0 is "bash" here, so the script's dirname is the working directory
        out = subprocess.run(['bash', '-c', guard + 'echo "$GRAZE_SPAN_S"'], cwd=here,
                             capture_output=True, text=True)
        from servo_controller import GRAZE_SPAN_S
        self.assertEqual(out.stdout.strip(), str(GRAZE_SPAN_S))


class TestHopperPanel(TempCwd):
    """The hopper in the header is the feed button; Today's bar shows extras."""

    def setUp(self):
        super().setUp()
        import web_interface
        self.web = web_interface
        self.client = web_interface.app.test_client()

    def _events(self, *evs):
        with open('feeding_events.jsonl', 'w') as f:
            f.writelines(json.dumps(e) + '\n' for e in evs)

    def test_extras_show_on_todays_bar(self):
        with open('feeding_schedules.txt', 'w') as f:
            f.write("08:00,small,fixed\n18:00,small,fixed\n")
        today = date.today().isoformat()
        self._events({'ts': f'{today}T12:05:00', 'event': 'dispense', 'source': 'manual', 'portion': 'small'},
                     {'ts': f'{today}T13:40:00', 'event': 'dispense', 'source': 'porch', 'portion': 'small'},
                     {'ts': f'{today}T08:00:02', 'event': 'dispense', 'source': 'scheduled', 'portion': 'small'},
                     {'ts': '2001-01-01T12:00:00', 'event': 'dispense', 'source': 'manual', 'portion': 'large'},
                     {'ts': 'not a time', 'event': 'dispense', 'source': 'manual'})
        timeline = _api_state(self.web)['timeline']
        self.assertEqual([x['label'] for x in timeline['extras']],
                         ['12:05 PM, extra small feed', '1:40 PM, extra small feed from the porch'])
        self.assertTrue(all(0 < x['pct'] < 100 for x in timeline['extras']))
        self.assertEqual(len({x['key'] for x in timeline['extras']}), 2)

    def test_an_extra_outside_the_schedule_widens_the_bar(self):
        with open('feeding_schedules.txt', 'w') as f:
            f.write("12:00,small,fixed\n")
        self._events({'ts': f'{date.today().isoformat()}T05:30:00', 'event': 'dispense',
                      'source': 'manual', 'portion': 'small'})
        timeline = _api_state(self.web)['timeline']
        self.assertLessEqual(timeline['start'], 5 * 60 + 30)
        self.assertGreaterEqual(timeline['extras'][0]['pct'], 0)

    def test_no_extras_is_an_empty_list(self):
        with open('feeding_schedules.txt', 'w') as f:
            f.write("12:00,small,fixed\n")
        self.assertEqual(_api_state(self.web)['timeline']['extras'], [])

    def test_feed_and_hopper_cards_moved_into_the_panel(self):
        page = self.client.get('/').get_data(as_text=True)
        self.assertNotIn('feed-card', page)
        self.assertNotIn('hopper-card', page)
        self.assertIn('aria-controls="feed-panel"', page)
        self.assertIn('aria-expanded="false"', page)
        panel = _element_html(page, 'feed-panel')
        # It drops from the header, so it lives inside it
        self.assertIn('id="feed-panel"', _element_html(page, None, tag='header'))
        for control in ('feed-circle-btn', 'id="feed-portions"', 'id="extras-chip"', 'id="grazing-note"',
                        'id="hopper-body"', 'refill-form', 'id="refill-toggle"'):
            self.assertIn(control, panel)
        # Hidden until the hopper is tapped; the Feed button stays inert until feed.js loads
        self.assertIn('id="feed-panel" hidden', page)
        self.assertIn('class="feed-circle-btn" disabled', page)

    def test_every_module_is_precached(self):
        # A module the service worker doesn't cache breaks the app offline
        import re
        here = os.path.dirname(os.path.abspath(__file__))
        sw = self.client.get('/sw.js').get_data(as_text=True)
        cached = set(re.findall(r"'(/static/js/[^']+)'", sw))
        for root, _, files in os.walk(os.path.join(here, 'static', 'js')):
            for name in files:
                rel = '/' + os.path.relpath(os.path.join(root, name), here).replace(os.sep, '/')
                self.assertIn(rel, cached, f'{rel} is not precached')

    def test_panel_animates_out_as_it_came_in(self):
        here = os.path.dirname(os.path.abspath(__file__))
        with open(os.path.join(here, 'static/js/cards/feedpanel.js')) as f:
            body = f.read()
        self.assertIn('animate(panel, [TUCKED, SHOWN]', body)
        self.assertIn('animate(panel, [SHOWN, TUCKED]', body)

    def test_learning_hopper_shows_no_bare_question_mark(self):
        # Before the first refill there's no level; a lone "?" told nobody anything
        here = os.path.dirname(os.path.abspath(__file__))
        with open(os.path.join(here, 'static/js/cards/hopper.js')) as f:
            body = f.read()
        self.assertIn('badge.hidden = Boolean(hopper.learning)', body)
        self.assertNotIn("'?'", body)

    def test_pour_only_follows_a_change_and_respects_reduced_motion(self):
        here = os.path.dirname(os.path.abspath(__file__))
        with open(os.path.join(here, 'static/js/pour.js')) as f:
            body = f.read()
        # The first state is the baseline: nothing pours on load
        self.assertIn('if (previous) {', body)
        self.assertIn('reducedMotion() || document.hidden', body)


class TestGrazingDisplay(TempCwd):
    """A running graze reads as grazing on the dashboard; the feeder still sees it handled."""

    def setUp(self):
        super().setUp()
        self.now = datetime.now().replace(second=0, microsecond=0)
        self.slot_dt = self.now - timedelta(minutes=10)
        # The graze runs 30 minutes from its slot; that must end today too
        if self.slot_dt.date() != (self.slot_dt + timedelta(minutes=30)).date():
            self.skipTest("too close to midnight")
        self.slot = self.slot_dt.strftime("%H:%M")
        with open('feeding_schedules.txt', 'w') as f:
            f.write(f"{self.slot},medium,fixed,graze\n")
        feeder_core.save_todays_schedule([{'base_time': self.slot, 'actual_time': self.slot,
                                           'portion': 'medium', 'is_fixed': True,
                                           'randomized': False, 'graze': True}])

    def _ev(self, kind, at, **kw):
        return {'ts': at.isoformat(timespec='seconds'), 'event': kind, 'scheduled_for': self.slot, **kw}

    def _write(self, *evs):
        with open('feeding_events.jsonl', 'w') as f:
            f.writelines(json.dumps(e) + '\n' for e in evs)

    def _until_12h(self):
        return (self.slot_dt + timedelta(minutes=30)).strftime("%I:%M %p").lstrip("0")

    def test_running_graze_shows_grazing_on_timeline_and_feed_card(self):
        import web_interface
        self._write(self._ev('graze_pulse', self.slot_dt, pulse=1, of=4))
        state = _api_state(web_interface)
        slot = state['timeline']['slots'][0]
        self.assertEqual(slot['status'], 'grazing')
        self.assertEqual(slot['status_text'], f"Grazing · until {self._until_12h()}")
        self.assertEqual(state['feed']['grazing_label'], f"Grazing now, done at {self._until_12h()}")
        # Display only: the feeder's answer is untouched, so no catch-up or re-fire
        today = self.now.date()
        self.assertEqual(feeder_core.slot_outcome(self.slot, today, *feeder_core.todays_records(today)),
                         ('fed', None))

    def test_trail_reads_on_the_dot(self):
        import web_interface
        self._write(self._ev('graze_pulse', self.slot_dt, pulse=1, of=4),
                    self._ev('graze_pulse', self.slot_dt, pulse=2, of=4))
        slot = _api_state(web_interface)['timeline']['slots'][0]
        self.assertEqual(slot['trail'], {'pulses': 4, 'landed': 2, 'cut_short': False})
        self.assertEqual(slot['trail_text'], 'graze, 2 of 4 pulses so far')

    def test_finished_graze_reads_fed_and_clears_the_note(self):
        import web_interface
        self._write(self._ev('graze_pulse', self.slot_dt, pulse=1, of=4),
                    self._ev('dispense', self.slot_dt + timedelta(minutes=30), source='graze', cups=0.5))
        state = _api_state(web_interface)
        self.assertEqual(state['timeline']['slots'][0]['status'], 'fed')
        self.assertEqual(state['feed']['grazing_label'], '')

    def test_cut_short_or_failed_graze_never_shows_grazing(self):
        import dashboard
        pulse = self._ev('graze_pulse', self.slot_dt, pulse=2, of=4)
        partial = self._ev('dispense', self.slot_dt, source='graze', partial=True, cups=0.25)
        failed = self._ev('failure', self.slot_dt, source='graze')
        for closing in (partial, failed):
            self.assertIsNone(dashboard.grazing_until(self.slot, [pulse, closing], self.now))
        self.assertIsNone(dashboard.grazing_until(self.slot, [], self.now))

    def test_graze_with_no_closing_record_stops_showing_after_its_span(self):
        import dashboard
        pulse = self._ev('graze_pulse', self.slot_dt, pulse=1, of=4)
        end = self.slot_dt + timedelta(minutes=30)
        self.assertEqual(dashboard.grazing_until(self.slot, [pulse], end), end)
        late = end + timedelta(minutes=dashboard.GRAZING_STALE_MIN + 1)
        self.assertIsNone(dashboard.grazing_until(self.slot, [pulse], late))


class TestScheduledFeedIdempotent(TempCwd):
    def setUp(self):
        super().setUp()
        schedule.clear()
        clock = clock_at('03:00')
        clock.start()
        self.addCleanup(clock.stop)

    def tearDown(self):
        schedule.clear()
        super().tearDown()

    def test_unfed_slot_dispenses(self):
        with patch('feeder_core.feed_pet', return_value=True) as mock_feed:
            self.assertTrue(feeder_core.scheduled_feed('small', '03:00', '03:00'))
        mock_feed.assert_called_once_with(portion='small', base_time='03:00', scheduled_for='03:00')

    def test_slot_already_fed_today_is_skipped(self):
        with open('feeding_events.jsonl', 'w') as f:
            f.write(json.dumps({'ts': f'{date.today().isoformat()}T03:00:01', 'event': 'dispense',
                                'scheduled_for': '03:00'}) + '\n')
        with patch('feeder_core.feed_pet') as mock_feed:
            self.assertFalse(feeder_core.scheduled_feed('small', '03:00', '03:00'))
        mock_feed.assert_not_called()

    def test_yesterdays_feed_does_not_block_today(self):
        yesterday = (date.today() - timedelta(days=1)).isoformat()
        with open('feeding_events.jsonl', 'w') as f:
            f.write(json.dumps({'ts': f'{yesterday}T03:00:01', 'event': 'dispense',
                                'scheduled_for': '03:00'}) + '\n')
        with patch('feeder_core.feed_pet', return_value=True) as mock_feed:
            feeder_core.scheduled_feed('small', '03:00', '03:00')
        mock_feed.assert_called_once()

    def test_power_cut_replay_does_not_double_feed(self):
        # 2026-09-30: fed at 03:00, power cut, Pi boots on a clock 38 min slow.
        # 03:00 looks upcoming again, gets registered, and fires when NTP jumps
        # the clock forward. The motor must run once, not twice.
        feeder_core.save_todays_schedule([{'base_time': '03:00', 'actual_time': '03:00',
                                           'portion': 'small', 'is_fixed': True, 'randomized': False}])
        with patch('feeder_core.trigger_servo', return_value=0.3) as motor, \
             patch('feeder_core.notify.send'):
            feeder_core.resync_today()
            schedule.jobs[0].run()   # the real 03:00 feed, before the outage
            feeder_core.resync_today()  # reboot on the stale clock re-registers it
            schedule.jobs[0].run()   # clock jumps; the overdue job fires
        self.assertEqual(motor.call_count, 1)


class TestTinyPortion(TempCwd):
    """A tiny (~1/8 cup) is one jiggled graze pulse, can't graze, and counts 0.125 cup."""

    def setUp(self):
        super().setUp()
        schedule.clear()
        import web_interface
        self.client = web_interface.app.test_client()
        self.json = {'Accept': 'application/json'}

    def tearDown(self):
        schedule.clear()
        super().tearDown()

    def _write(self, text):
        with open('feeding_schedules.txt', 'w') as f:
            f.write(text)

    def _file(self):
        with open('feeding_schedules.txt') as f:
            return f.read()

    def test_schedule_line_round_trips(self):
        # A saved tiny line reads as a small, and is saved back as one
        self.assertEqual(parse_schedule_line("08:00,tiny,fixed"), ("08:00", "small", True, False))
        import schedule_store
        self._write("08:00,tiny,fixed\n09:00,small\n")
        schedule_store.write_entries(schedule_store.read_entries())
        self.assertEqual(self._file(), "08:00,small,fixed\n09:00,small\n")

    def test_a_tiny_reaching_the_feed_path_is_fed_and_logged_as_a_small(self):
        import events
        with patch('feeder_core.trigger_servo', return_value=0.3) as servo, \
             patch('feeder_core.notify.send'), \
             self.assertLogs('petfeedr', level='WARNING'):
            self.assertTrue(feeder_core.feed_pet(portion='tiny', base_time='03:00', scheduled_for='03:00'))
        servo.assert_called_once_with(portion='small', source='scheduled')
        (ev,) = events.read_all()
        self.assertEqual(ev['portion'], 'small')
        self.assertAlmostEqual(ev['cups'], 1 / 3, places=3)

    def test_tiny_counts_an_eighth_of_a_cup(self):
        stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        line = f"{stamp},5 - INFO - Feeding completed in 0.1s (tiny portion, scheduled)"
        today = feeding_stats.parse_weekly_stats(lines=[line])[-1]
        self.assertEqual((today['tiny'], today['total_cups'], today['total_feedings']), (1, 0.125, 1))

    def test_tiny_is_refused_by_add_and_update_portion(self):
        resp = self.client.post('/add', data={'feeding_time': '13:00', 'portion': 'tiny'}, headers=self.json)
        self.assertEqual(resp.status_code, 400)
        self.assertFalse(os.path.exists('feeding_schedules.txt') and self._file())
        self._write("07:00,medium,fixed\n")
        resp = self.client.post('/update_portion', data={'base_time': '07:00', 'portion': 'tiny'},
                                headers=self.json)
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(self._file(), "07:00,medium,fixed\n")

    def test_tiny_is_not_offered(self):
        import web_interface
        self.assertEqual([p['name'] for p in _api_state(web_interface)['portions']],
                         ['small', 'medium', 'large'])

    def test_unknown_portion_is_refused_not_saved_as_a_small(self):
        resp = self.client.post('/add', data={'feeding_time': '13:00', 'portion': 'teeny'}, headers=self.json)
        self.assertEqual(resp.status_code, 400)
        self.assertFalse(os.path.exists('feeding_schedules.txt') and self._file())

    def test_tiny_slot_from_before_the_change_is_fed_once_as_a_small(self):
        # todays_schedule.json written by the older build, earlier the same day
        feeder_core.save_todays_schedule([{'base_time': '03:00', 'actual_time': '03:00',
                                           'portion': 'tiny', 'is_fixed': True, 'randomized': False}])
        with patch('feeder_core.trigger_servo', return_value=0.1) as motor, \
             patch('feeder_core.notify.send'), clock_at('03:00'):
            feeder_core.resync_today()
            schedule.jobs[0].run()
            feeder_core.resync_today()
            schedule.jobs[0].run()
        self.assertEqual(motor.call_count, 1)
        self.assertEqual(motor.call_args.args[0] if motor.call_args.args else motor.call_args.kwargs['portion'],
                         'small')

    def test_extras_left_while_only_a_small_fits(self):
        import view_state
        card = view_state._feed_card({'manual': {'fits': {'small': True, 'medium': False, 'large': False},
                                                 'remaining': 1 / 3, 'allowance': 2 / 3, 'unjams_left': 3},
                                      'grazing_until': None})
        self.assertFalse(card['no_extras'])
        self.assertEqual(card['extras_label'], '⅓ cup of extras left today')
        self.assertEqual(card['allowance_title'], 'Manual feeds are capped at ⅔ cup a day')
        card = view_state._feed_card({'manual': {'fits': dict.fromkeys(('small', 'medium', 'large'), False),
                                                 'remaining': 0, 'allowance': 2 / 3, 'unjams_left': 0},
                                      'grazing_until': None})
        self.assertTrue(card['no_extras'])
        self.assertEqual(card['unjams_left'], 0)


class TestClockWait(unittest.TestCase):
    def test_off_pi_returns_immediately(self):
        sleeps = []
        self.assertTrue(feeder_core.wait_for_clock_sync(is_pi=False, flag='/nonexistent', sleep=sleeps.append))
        self.assertEqual(sleeps, [])

    def test_already_synced_returns_immediately(self):
        with tempfile.NamedTemporaryFile() as flag:
            self.assertTrue(feeder_core.wait_for_clock_sync(is_pi=True, flag=flag.name,
                                                            sleep=lambda s: self.fail("slept")))

    def test_waits_until_flag_appears(self):
        with tempfile.TemporaryDirectory() as d:
            flag = os.path.join(d, 'synchronized')
            ticks = []

            def fake_sleep(seconds):
                ticks.append(seconds)
                if len(ticks) == 3:
                    open(flag, 'w').close()

            self.assertTrue(feeder_core.wait_for_clock_sync(
                is_pi=True, flag=flag, sleep=fake_sleep, monotonic=lambda: len(ticks) * 5))
            self.assertEqual(len(ticks), 3)

    def test_timeout_proceeds_and_alerts(self):
        ticks = []
        with patch('feeder_core.notify.send') as mock_send:
            synced = feeder_core.wait_for_clock_sync(
                timeout_s=20, is_pi=True, flag='/nonexistent/flag',
                sleep=ticks.append, monotonic=lambda: len(ticks) * 5)
        self.assertFalse(synced)  # feeds anyway — no network must not mean no food
        self.assertEqual(len(ticks), 4)
        self.assertIn("without a synced clock", mock_send.call_args[0][0])


class TestGraze(TempCwd):
    """Graze: a portion dispensed as pulses spread over GRAZE_SPAN_S."""

    def setUp(self):
        super().setUp()
        schedule.clear()
        self.today = date.today()

    def tearDown(self):
        schedule.clear()
        super().tearDown()

    def _slot(self, slot='17:30'):
        return feeder_core.slot_outcome(slot, self.today, *feeder_core.todays_records(self.today))

    def test_saved_graze_flag_is_read_and_dropped(self):
        import schedule_store
        self.assertEqual(parse_schedule_line("17:30,medium,graze"), ("17:30", "medium", False, False))
        self.assertEqual(parse_schedule_line("17:30,medium,graze,fixed"), ("17:30", "medium", True, False))
        self.assertEqual(parse_schedule_line("08:00,fixed,graze"), ("08:00", "small", True, False))
        with open('feeding_schedules.txt', 'w') as f:
            f.write("07:00,medium\n17:30,medium,graze,fixed\n")
        self.assertEqual([e['graze'] for e in schedule_store.read_entries()], [False, False])
        schedule_store.write_entries(schedule_store.read_entries())
        with open('feeding_schedules.txt') as f:
            self.assertEqual(f.read(), "07:00,medium\n17:30,medium,fixed\n")

    def test_old_grazes_keep_the_pulse_counts_they_had(self):
        from servo_controller import graze_pulse_count
        for portion, pulses in [('tiny', 1), ('small', 2), ('medium', 4), ('large', 6)]:
            self.assertEqual(graze_pulse_count(portion), pulses)

    def test_old_graze_in_the_history_draws_with_its_pulses(self):
        day = self.today.isoformat()
        evs = [{'ts': f'{day}T17:30:00', 'event': 'dispense', 'portion': 'medium', 'cups': 0.5,
                'source': 'graze', 'scheduled_for': '17:00'},
               {'ts': f'{day}T09:30:00', 'event': 'dispense', 'portion': 'large', 'cups': 0.25,
                'source': 'graze', 'scheduled_for': '09:00', 'partial': True, 'pulses': 2}]
        from servo_controller import graze_pulse_count
        row = feeding_stats.rhythm_week(evs, self.today, [], pulse_count=graze_pulse_count)['days'][-1]
        marks = {m['portion']: m for m in row['marks']}
        self.assertEqual((marks['medium']['kind'], marks['medium']['pulses'], marks['medium']['landed']),
                         ('grazed', 4, 4))
        self.assertEqual((marks['large']['pulses'], marks['large']['landed'], marks['large']['cut_short']),
                         (6, 2, True))
        self.assertEqual(row['total_cups'], 0.75)  # the amounts the journal recorded then

    def test_full_graze_spreads_pulses_and_records_once(self):
        import events
        jiggles, sleeps, lock_free = [], [], []

        def fake_sleep(seconds):
            sleeps.append(seconds)
            # Between pulses another thread must be able to take the lock
            # (a manual feed, a schedule edit) — it's never held across a gap
            from threading import Thread
            t = Thread(target=lambda: lock_free.append(feeder_core.STATE_LOCK.acquire(timeout=1)
                                                       and feeder_core.STATE_LOCK.release() is None))
            t.start()
            t.join()

        with patch('feeder_core.trigger_pulse', side_effect=lambda jiggle: jiggles.append(jiggle)), \
             patch('feeder_core.notify.send'), \
             self.assertLogs('petfeedr', 'INFO') as logs:
            self.assertTrue(feeder_core.run_graze('medium', '17:30', '17:30', sleep=fake_sleep))

        self.assertEqual(jiggles, [True, True, True, True])  # 12-11: unjiggled pulses dropped nothing live
        self.assertEqual(sleeps, [600.0, 600.0, 600.0])  # first pulse at the slot, last at +30 min
        self.assertEqual(lock_free, [True, True, True])
        completed = [l for l in logs.output if 'Feeding completed' in l]
        self.assertEqual(len(completed), 1)
        self.assertIn('(medium portion, graze)', completed[0])
        dispenses = [e for e in events.read_all() if e['event'] == 'dispense']
        self.assertEqual(len(dispenses), 1)
        self.assertEqual((dispenses[0]['cups'], dispenses[0]['source']), (0.5, 'graze'))
        self.assertEqual(dispenses[0]['hopper_cups'], 0.5)
        self.assertEqual(len([e for e in events.read_all() if e['event'] == 'graze_pulse']), 4)
        self.assertEqual(self._slot(), ('fed', None))

    def test_completed_line_parses_as_one_scheduled_style_feeding(self):
        line = "2026-11-14 17:40:00,123 - INFO - Feeding completed in 600.12s (medium portion, graze)"
        m = feeding_stats.COMPLETED_RE.match(line)
        self.assertEqual((m['portion'], m['source']), ('medium', 'graze'))

    def test_failed_pulse_stops_graze_and_records_partial(self):
        import events
        with patch('feeder_core.trigger_pulse', side_effect=[0.3, 0.3, RuntimeError("jam")]) as pulse, \
             patch('feeder_core.notify.send') as mock_send:
            self.assertFalse(feeder_core.run_graze('medium', '17:30', '17:30', sleep=lambda s: None))
        self.assertEqual(pulse.call_count, 3)  # no grinding on after the jam
        self.assertIn("FAILED", mock_send.call_args_list[0][0][0])
        kinds = [e['event'] for e in events.read_all()]
        self.assertEqual(kinds, ['graze_pulse', 'graze_pulse', 'failure', 'dispense'])
        partial = events.read_all()[-1]
        self.assertEqual((partial['cups'], partial['partial'], partial['pulses']), (0.25, True, 2))
        self.assertEqual(self._slot(), ('failed', None))

    def test_restart_mid_graze_records_what_came_out_and_never_refires(self):
        import events, hopper
        for n in (1, 2):  # the process died after pulse 2 of 4
            events.record('graze_pulse', portion='medium', base_time='17:30',
                          scheduled_for='17:30', pulse=n, of=4)
        with patch('feeder_core.notify.send'), self.assertLogs('petfeedr', 'WARNING') as logs:
            self.assertEqual(feeder_core.reconcile_grazes(self.today), ['17:30'])
        self.assertIn('stopped after 2/4 pulses', logs.output[0])
        self.assertNotIn('Feeding completed', logs.output[0])  # not a whole portion
        partial = events.read_all()[-1]
        self.assertEqual((partial['event'], partial['cups']), ('dispense', 0.25))
        self.assertEqual(hopper.load_state()['cups_since_refill'], 0.25)
        self.assertEqual(self._slot(), ('fed', None))
        self.assertEqual(feeder_core.reconcile_grazes(self.today), [])  # idempotent

        # The slot's job, if it ran again (clock jump), must not start another graze
        with patch('feeder_core.start_graze') as start:
            self.assertFalse(feeder_core.scheduled_feed('medium', '17:30', '17:30', graze=True))
        start.assert_not_called()

    def test_graze_under_way_counts_as_handled(self):
        import events
        events.record('graze_pulse', portion='small', base_time='17:30',
                      scheduled_for='17:30', pulse=1, of=2)
        self.assertEqual(self._slot(), ('fed', None))

    def test_log_pulse_line_marks_slot_when_journal_is_missing(self):
        stamp = f"{self.today.isoformat()} 17:30:01,100"
        lines = [f"{stamp} - INFO - Graze pulse 1/4 for 17:30 slot\n"]
        self.assertEqual(feeder_core.slot_outcome('17:30', self.today, [], lines), ('fed', None))
        self.assertEqual(feeder_core.slot_outcome('07:00', self.today, [], lines), (None, None))

    def test_graze_finishing_near_another_slot_does_not_claim_it(self):
        # A 17:30 graze completes ~17:50; a 17:50 slot is still unfed
        d = self.today.isoformat()
        lines = [f"{d} 17:30:00,100 - INFO - Graze pulse 1/4 for 17:30 slot\n",
                 f"{d} 17:50:02,100 - INFO - Feeding completed in 1202.00s (medium portion, graze)\n"]
        self.assertEqual(feeder_core.slot_outcome('17:50', self.today, [], lines), (None, None))
        self.assertEqual(feeder_core.slot_outcome('17:30', self.today, [], lines), ('fed', None))

    def test_graze_flagged_slot_feeds_once_all_at_once(self):
        with patch('feeder_core.start_graze') as start, \
             patch('feeder_core.trigger_servo', return_value=0.3) as servo, \
             patch('feeder_core.trigger_pulse') as pulse, patch('feeder_core.notify.send'), clock_at('17:34'):
            self.assertTrue(feeder_core.scheduled_feed('large', '17:30', '17:34', graze=True))
            # Handled: a second firing of the same slot does nothing
            feeder_core.scheduled_feed('large', '17:30', '17:34', graze=True)
        start.assert_not_called()
        pulse.assert_not_called()
        servo.assert_called_once_with(portion='large', source='scheduled')
        self.assertFalse([t for t in threading.enumerate() if t.name.startswith('graze-')])

    def test_graze_entry_from_before_the_change_loads_as_a_plain_feed(self):
        # todays_schedule.json written by the older build, earlier the same day
        feeder_core.save_todays_schedule([{'base_time': '00:00', 'actual_time': '00:00',
                                           'portion': 'small', 'is_fixed': True,
                                           'randomized': False, 'graze': True}])
        (entry,) = feeder_core.load_todays_schedule()
        self.assertFalse(entry['graze'])
        feeder_core.resync_today()
        self.assertFalse(schedule.jobs[0].job_func.keywords['graze'])

    def test_catch_up_feeds_a_missed_graze_slot_all_at_once(self):
        slot = (datetime.now() - timedelta(minutes=5)).strftime("%H:%M")
        if slot > datetime.now().strftime("%H:%M"):
            self.skipTest("too close to midnight")
        feeder_core.save_todays_schedule([{'base_time': slot, 'actual_time': slot, 'portion': 'small',
                                           'is_fixed': True, 'randomized': False, 'graze': True}])
        with patch('feeder_core.start_graze') as start, \
             patch('feeder_core.trigger_servo', return_value=0.3) as servo, \
             patch('feeder_core.trigger_pulse') as pulse, patch('feeder_core.notify.send'):
            self.assertEqual(feeder_core.catch_up_missed(), [slot])
            self.assertEqual(feeder_core.catch_up_missed(), [])  # once
        start.assert_not_called()
        pulse.assert_not_called()
        servo.assert_called_once_with(portion='small', source='scheduled')

    def test_graze_crossing_midnight_is_detected(self):
        d = self.today
        self.assertTrue(feeder_core.graze_crosses_midnight(datetime.combine(d, datetime.strptime("23:50", "%H:%M").time())))
        self.assertFalse(feeder_core.graze_crosses_midnight(datetime.combine(d, datetime.strptime("23:29", "%H:%M").time())))

    def test_late_graze_slot_feeds_all_at_once(self):
        # Pulses after midnight would mark tomorrow's 23:50 as fed — every other day unfed
        with patch('feeder_core.graze_crosses_midnight', return_value=True), \
             patch('feeder_core.start_graze') as start, \
             patch('feeder_core.feed_pet', return_value=True) as feed, clock_at('23:50'):
            self.assertTrue(feeder_core.scheduled_feed('medium', '23:50', '23:50', graze=True))
        start.assert_not_called()
        feed.assert_called_once_with(portion='medium', base_time='23:50', scheduled_for='23:50')

    def test_late_graze_catch_up_feeds_all_at_once(self):
        feeder_core.save_todays_schedule([{'base_time': '23:50', 'actual_time': '23:50', 'portion': 'small',
                                           'is_fixed': True, 'randomized': False, 'graze': True}])
        now = datetime.combine(self.today, datetime.strptime("23:55", "%H:%M").time())
        with patch('feeder_core.start_graze') as start, \
             patch('feeder_core.feed_pet', return_value=True) as feed, \
             patch('feeder_core.notify.send'):
            self.assertEqual(feeder_core.catch_up_missed(now=now), ['23:50'])
        start.assert_not_called()
        self.assertEqual(feed.call_args.kwargs['late_by_min'], 5)


class TestGrazeRoute(TempCwd):
    def setUp(self):
        super().setUp()
        schedule.clear()
        import web_interface
        self.client = web_interface.app.test_client()
        self.json = {'Accept': 'application/json'}

    def tearDown(self):
        schedule.clear()
        super().tearDown()

    def test_turning_graze_on_is_refused_and_saves_nothing(self):
        with open('feeding_schedules.txt', 'w') as f:
            f.write("17:30,medium\n")
        feeder_core.save_todays_schedule([{'base_time': '17:30', 'actual_time': '17:47',
                                           'portion': 'medium', 'is_fixed': False, 'randomized': True}])
        resp = self.client.post('/toggle_graze', data={'base_time': '17:30'}, headers=self.json)
        self.assertEqual(resp.status_code, 400)
        self.assertIn('switched off', resp.get_json()['message'])
        with open('feeding_schedules.txt') as f:
            self.assertEqual(f.read(), "17:30,medium\n")
        (today,) = feeder_core.load_todays_schedule()
        self.assertFalse(today.get('graze'))

    def test_an_edit_saves_an_old_graze_line_as_a_plain_feed(self):
        with open('feeding_schedules.txt', 'w') as f:
            f.write("17:30,medium,graze\n")
        # Before 17:30, so the slot is still one of today's whenever this runs
        with patch('schedule_routes._now', return_value=datetime(2026, 1, 1, 9, 0)):
            self.client.post('/toggle_fixed', data={'base_time': '17:30'}, headers=self.json)
        with open('feeding_schedules.txt') as f:
            self.assertEqual(f.read(), "17:30,medium,fixed\n")
        self.assertFalse(feeder_core.load_todays_schedule()[0]['graze'])

    def _write(self, text):
        with open('feeding_schedules.txt', 'w') as f:
            f.write(text)

    def _file(self):
        with open('feeding_schedules.txt') as f:
            return f.read()

    def test_late_old_graze_line_can_vary_like_any_plain_feed(self):
        # Its graze is gone, so the rule that kept a late graze fixed no longer applies
        self._write("23:15,small,fixed,graze\n")
        resp = self.client.post('/toggle_fixed', data={'base_time': '23:15'}, headers=self.json)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(self._file(), "23:15,small\n")

    def test_old_graze_line_no_longer_blocks_a_nearby_feeding(self):
        self._write("17:30,medium,graze\n")
        resp = self.client.post('/add', data={'feeding_time': '18:10'}, headers=self.json)
        self.assertEqual(resp.status_code, 200)

    def test_old_graze_line_loads_and_the_editor_offers_no_graze(self):
        import web_interface
        self._write("23:45,medium,graze\n")
        page = self.client.get('/')
        self.assertEqual(page.status_code, 200)
        self.assertNotIn('Graze spreads', page.get_data(as_text=True))
        (row,) = _api_state(web_interface)['schedule']
        self.assertNotIn('graze', row)
        self.assertEqual(self._file(), "23:45,medium,graze\n")  # reading changes nothing
        (slot,) = _api_state(web_interface)['timeline']['slots']
        self.assertIsNone(slot['trail'])  # drawn as a plain feed
        with open(os.path.join(os.path.dirname(web_interface.__file__), 'static/js/cards/sheet.js')) as f:
            self.assertNotIn('graze', f.read().lower())

    def test_daily_roll_steers_around_a_later_fixed_slot(self):
        self._write("08:00,small\n08:20,small,fixed\n")
        with patch('feeder_core.random.randint', side_effect=[15, -20]):
            schedule_today = feeder_core.generate_todays_schedule()
        self.assertEqual([s['actual_time'] for s in schedule_today], ['07:40', '08:20'])

    def test_cross_origin_toggle_graze_refused(self):
        with open('feeding_schedules.txt', 'w') as f:
            f.write("17:30,medium\n")
        resp = self.client.post('/toggle_graze', data={'base_time': '17:30'},
                                headers={**self.json, 'Origin': 'https://evil.example'})
        self.assertEqual(resp.status_code, 403)
        with open('feeding_schedules.txt') as f:
            self.assertEqual(f.read(), "17:30,medium\n")


JPEG = b'\xff\xd8\xff\xe0 a frame\xff\xd9'


class FakeCamera:
    """Stands in for the long-running ffmpeg: a pipe of frames.

    `frames` are written up front; the pipe then stays open, like a live
    stream between frames, until kill() or end() closes it."""

    def __init__(self, frames=30, body=JPEG, garbage=b''):
        read_fd, self._write_fd = os.pipe()
        self.stdout = os.fdopen(read_fd, 'rb', buffering=0)
        os.write(self._write_fd, body * frames + garbage)
        self.killed = False

    def end(self):
        if self._write_fd is not None:
            os.close(self._write_fd)
            self._write_fd = None

    def kill(self):
        self.killed = True
        self.end()

    def wait(self, timeout=None):
        return -9

    def close(self):
        self.end()
        self.stdout.close()


class CameraCase(TempCwd):
    """A camera that exists: an ordinary file stands in for /dev/video0."""

    def setUp(self):
        super().setUp()
        import camera
        self.camera = camera
        open('video0', 'w').close()
        self.pause = MagicMock()
        self.spawned = []
        for p in (patch.object(camera, 'DEVICE', os.path.abspath('video0')),
                  patch('camera.on_raspberry_pi', return_value=True),
                  # The wait before a retry; no test sits through it
                  patch.object(camera, '_pause', self.pause),
                  patch.object(camera, '_stream', None),
                  patch.object(camera, '_MIN_FRAME_BYTES', 0),   # the test frame is a few bytes
                  # No test starts a real ffmpeg
                  patch.object(camera, '_spawn', side_effect=AssertionError("no camera set up")),
                  # Bowl readings have their own tests; here they'd decode the fake frames
                  patch.object(camera.bowl_watch, 'WATCH', MagicMock()),
                  # Previews have their own tests (TestFramePreviews); no real ffmpeg here
                  patch.object(camera, 'shrink', side_effect=lambda jpeg: b'\xff\xd8 small'),
                  patch.object(camera, '_preview_failing', False)):
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(lambda: [c.close() for c in self.spawned])

    def _cameras(self, *cameras):
        """Each stream start gets the next of these; an exception is raised instead."""
        queue = list(cameras)

        def spawn():
            nxt = queue.pop(0)
            if isinstance(nxt, BaseException):
                raise nxt
            self.spawned.append(nxt)
            return nxt

        return patch.object(self.camera, '_spawn', side_effect=spawn)

    def _frame(self, when, body=JPEG):
        os.makedirs(self.camera.FRAMES_DIR, exist_ok=True)
        path = os.path.join(self.camera.FRAMES_DIR, when.strftime(self.camera.NAME_FORMAT))
        with open(path, 'wb') as f:
            f.write(body)
        return path


class TestCamera(CameraCase):
    def test_a_shot_saves_the_streams_newest_frame_named_by_local_time(self):
        newest = b'\xff\xd8\xff\xe0 newest\xff\xd9'
        cam = FakeCamera(frames=25)
        os.write(cam._write_fd, newest)
        cam.end()   # so the reader has seen every frame before the shot is taken
        with self._cameras(cam):
            self.assertFalse(self.camera.snap(False, datetime(2026, 11, 14, 16, 4, 30)))
        with open(os.path.join('data', 'frames', '2026-11-14T160430.jpg'), 'rb') as f:
            self.assertEqual(f.read(), newest)
        self.assertEqual(os.listdir(self.camera.FRAMES_DIR), ['2026-11-14T160430.jpg'])  # no .part left

    def test_stream_command_is_a_list_at_720p_from_the_camera(self):
        argv = self.camera._stream_argv()
        self.assertIsInstance(argv, list)   # no shell
        self.assertEqual(argv[0], 'ffmpeg')
        self.assertIn('1280x720', argv)
        self.assertIn(self.camera.DEVICE, argv)
        # Passed through, not re-encoded: that is what keeps it cheap on the Pi
        self.assertEqual(argv[argv.index('-c') + 1], 'copy')

    def test_one_stream_serves_every_shot(self):
        # The webcam jams on stop-then-start, so a healthy stream is never restarted
        with self._cameras(FakeCamera()) as spawn:
            failing = False
            for minute in (4, 9, 14):
                failing = self.camera.snap(failing, datetime(2026, 11, 14, 16, minute, 30))
        self.assertFalse(failing)
        self.assertEqual(spawn.call_count, 1)
        self.assertFalse(self.spawned[0].killed)
        self.assertEqual(len(self.camera.frame_names()), 3)

    def test_no_shot_from_a_stream_that_is_still_warming_up(self):
        # The webcam opens dark; its first frames must not be saved
        with patch.object(self.camera, 'START_WAIT_S', 0.2), \
             self._cameras(FakeCamera(frames=self.camera.WARMUP_FRAMES - 1),
                           FakeCamera(frames=self.camera.WARMUP_FRAMES - 1)), \
             self.assertLogs('petfeedr', 'WARNING'):
            self.assertTrue(self.camera.snap(False))
        self.assertEqual(self.camera.frame_names(), [])

    def test_a_stalled_stream_is_killed_and_restarted(self):
        clock = [1000.0]
        with patch.object(self.camera, '_now', side_effect=lambda: clock[0]), \
             self._cameras(FakeCamera(), FakeCamera()) as spawn:
            self.assertFalse(self.camera.snap(False, datetime(2026, 11, 14, 16, 4, 30)))
            clock[0] += self.camera.STALL_AFTER_S + 1   # frames stopped arriving
            self.assertFalse(self.camera.snap(False, datetime(2026, 11, 14, 16, 9, 30)))
        self.assertEqual(spawn.call_count, 2)
        self.assertTrue(self.spawned[0].killed)     # no stray process holding the webcam
        self.assertFalse(self.spawned[1].killed)
        self.assertEqual(len(self.camera.frame_names()), 2)

    def test_a_stream_that_died_is_restarted(self):
        dead = FakeCamera(frames=0)
        dead.end()
        with self._cameras(dead, FakeCamera()) as spawn, \
             patch.object(self.camera.log, 'warning') as warning:
            self.assertFalse(self.camera.snap(False))
        warning.assert_not_called()
        self.assertEqual(spawn.call_count, 2)
        self.pause.assert_called_once_with(self.camera.RETRY_AFTER_S)   # a pause between tries
        self.assertEqual(len(self.camera.frame_names()), 1)

    def test_junk_on_the_stream_is_never_saved_as_a_frame(self):
        junk = FakeCamera(frames=0, garbage=b'not a jpeg' * 5000)
        junk.end()
        with self._cameras(junk, FakeCamera(frames=0, garbage=b'\xff\xd9\xff\xd8' * 50)), \
             patch.object(self.camera, 'START_WAIT_S', 0.2), \
             patch.object(self.camera, '_MIN_FRAME_BYTES', 2048), \
             self.assertLogs('petfeedr', 'WARNING'):
            self.assertTrue(self.camera.snap(False))
        self.assertEqual(self.camera.frame_names(), [])

    def test_a_shot_every_five_minutes_just_ahead_of_the_mark(self):
        nxt = self.camera.seconds_until_next_shot
        on_the_hour = datetime(2026, 11, 14, 16, 0, 0).timestamp()
        self.assertEqual(nxt(on_the_hour), 270)          # → 16:04:30
        self.assertEqual(nxt(on_the_hour + 269), 1)
        self.assertEqual(nxt(on_the_hour + 270), 300)    # just shot; next is 16:09:30
        self.assertEqual(nxt(on_the_hour + 275), 295)

    def test_loop_shoots_at_start_then_after_each_sleep(self):
        order = []

        def sleep(seconds):
            order.append(('sleep', seconds))
            if len(order) >= 6:
                raise StopIteration

        with patch.object(self.camera, 'snap', side_effect=lambda failing: order.append('snap') or False):
            with self.assertRaises(StopIteration):
                self.camera.run_forever(sleep=sleep, clock=lambda: 0.0)
        self.assertEqual(order[:5], ['snap', ('sleep', 270), 'snap', ('sleep', 270), 'snap'])

    def test_frames_older_than_14_days_are_pruned(self):
        now = datetime(2026, 11, 14, 12, 0, 0)
        old = self._frame(now - timedelta(days=14, minutes=1))
        kept = self._frame(now - timedelta(days=13, hours=23))
        with open(os.path.join(self.camera.FRAMES_DIR, 'notes.txt'), 'w') as f:
            f.write("not a frame")
        self.assertEqual(self.camera.prune(now), 1)
        self.assertFalse(os.path.exists(old))
        self.assertTrue(os.path.exists(kept))
        # Only files named like frames are ever deleted
        self.assertTrue(os.path.exists(os.path.join(self.camera.FRAMES_DIR, 'notes.txt')))

    def test_each_tick_prunes(self):
        now = datetime(2026, 11, 14, 12, 0, 0)
        old = self._frame(now - timedelta(days=20))
        with self._cameras(FakeCamera()):
            self.assertFalse(self.camera.snap(False, now))
        self.assertFalse(os.path.exists(old))
        self.assertEqual(self.camera.frame_names(), ['2026-11-14T120000.jpg'])

    def test_unplugged_camera_warns_once_per_outage_and_recovers(self):
        os.remove('video0')
        with self.assertLogs('petfeedr', 'INFO') as logs:
            failing = False
            for _ in range(3):
                failing = self.camera.snap(failing)   # must not raise, starts nothing
            self.assertTrue(failing)
            open('video0', 'w').close()
            with self._cameras(FakeCamera()):
                failing = self.camera.snap(failing)
        self.assertFalse(failing)
        warnings = [r for r in logs.records if r.levelname == 'WARNING']
        self.assertEqual(len(warnings), 1)
        self.assertIn('Camera offline', warnings[0].getMessage())
        self.assertEqual([r.getMessage() for r in logs.records if r.levelname == 'INFO'], ['Camera is back'])
        self.assertEqual(len(self.camera.frame_names()), 1)

    def test_a_stream_that_wont_start_warns_once_and_saves_nothing(self):
        def dead():
            cam = FakeCamera(frames=0)
            cam.end()
            return cam

        for label, cameras in (("ffmpeg exits at once", [dead() for _ in range(4)]),
                               ("ffmpeg not installed", [FileNotFoundError("ffmpeg")] * 2)):
            with self.subTest(label), self.assertLogs('petfeedr', 'WARNING') as logs:
                with self._cameras(*cameras):
                    failing = self.camera.snap(self.camera.snap(False))
                self.assertTrue(failing)
                self.assertEqual(len(logs.records), 1)
        self.assertEqual(self.camera.frame_names(), [])
        # Nothing left running after a failed start
        self.assertTrue(all(c.killed for c in self.spawned))

    def test_a_bug_in_capture_is_logged_once_and_never_escapes(self):
        with self._cameras(ZeroDivisionError("bug"), ZeroDivisionError("bug")), \
             self.assertLogs('petfeedr', 'ERROR') as logs:
            self.assertTrue(self.camera.snap(self.camera.snap(False)))
        self.assertEqual(len(logs.records), 1)

    def test_feed_runs_on_time_while_the_camera_is_stuck(self):
        import threading
        # A stream that starts and then says nothing: the shot waits on it
        silent = FakeCamera(frames=0)
        with self._cameras(silent, FakeCamera(frames=0)), \
             patch.object(self.camera, 'START_WAIT_S', 3):
            shot = threading.Thread(target=self.camera.snap, args=(False,), daemon=True)
            shot.start()
            try:
                # The waiting camera holds no feeder lock, so a feed goes straight through
                self.assertTrue(feeder_core.STATE_LOCK.acquire(blocking=False))
                feeder_core.STATE_LOCK.release()
                with patch('feeder_core.notify.send'):
                    self.assertTrue(feeder_core.feed_pet(portion='small', source='manual'))
                self.assertTrue(shot.is_alive())
            finally:
                silent.end()
                shot.join(10)

    def test_camera_code_is_apart_from_the_feed_path(self):
        from pathlib import Path
        repo = Path(self.camera.__file__).parent
        for module in ('camera.py', 'bowl_watch.py', 'bowl_history.py', 'digest.py'):
            source = (repo / module).read_text()
            self.assertNotIn('STATE_LOCK', source, module)
            self.assertNotIn('feeder_core', source, module)
        for feed_module in ('feeder_core.py', 'servo_controller.py', 'schedule_routes.py', 'hopper.py'):
            source = (repo / feed_module).read_text()
            self.assertNotIn('camera', source, feed_module)
            self.assertNotIn('bowl_watch', source, feed_module)
            self.assertNotIn('bowl_history', source, feed_module)
            self.assertNotIn('digest', source, feed_module)


class TestMicOff(unittest.TestCase):
    """The webcam's microphone never becomes a device on the Pi."""

    def setUp(self):
        from pathlib import Path
        self.repo = Path(__file__).parent

    def test_the_usb_audio_driver_is_refused_not_just_blacklisted(self):
        conf = (self.repo / 'ops/modprobe/petfeedr-no-usb-audio.conf').read_text().splitlines()
        self.assertIn('blacklist snd_usb_audio', conf)
        # A blacklist alone still lets a by-hand modprobe load it
        self.assertIn('install snd_usb_audio /bin/false', conf)

    def test_setup_installs_it_and_the_service_cannot_gain_privileges(self):
        setup = (self.repo / 'setup-pi.sh').read_text()
        self.assertIn('ops/modprobe/petfeedr-no-usb-audio.conf" /etc/modprobe.d/', setup)
        unit = setup[setup.index('[Service]'):setup.index('[Install]')]
        self.assertIn('\nNoNewPrivileges=yes\n', unit)

    def test_the_prod_smoke_checks_both(self):
        ship = (self.repo / 'ship.sh').read_text()
        self.assertIn('test ! -e /sys/module/snd_usb_audio', ship)
        self.assertIn('-p NoNewPrivileges --value', ship)


class TestCameraOffPi(TempCwd):
    def test_no_camera_off_a_pi(self):
        import camera
        import view_state
        env = {k: v for k, v in os.environ.items() if k != 'PETFEEDR_CAMERA'}
        with patch.dict(os.environ, env, clear=True), \
             patch('camera.on_raspberry_pi', return_value=False), \
             patch('camera._spawn') as run:
            self.assertIsNone(camera.start())
            self.assertIsNone(camera.status())
            self.assertIsNone(view_state.build()['camera'])
        run.assert_not_called()
        self.assertFalse(os.path.exists('data'))


class TestCameraDashboard(CameraCase):
    def setUp(self):
        super().setUp()
        import web_interface
        import view_state
        self.view_state = view_state
        self.client = web_interface.app.test_client()

    def test_404_before_the_first_frame(self):
        self.assertEqual(self.client.get('/camera/latest.jpg').status_code, 404)

    def test_serves_the_newest_frame_only(self):
        now = datetime(2026, 11, 14, 16, 0, 0)
        self._frame(now - timedelta(minutes=5), b'\xff\xd8 older')
        self._frame(now, b'\xff\xd8 newest')
        # Sorts after every frame name, but isn't one
        with open(os.path.join(self.camera.FRAMES_DIR, 'zzz.jpg'), 'wb') as f:
            f.write(b'not a frame')
        resp = self.client.get('/camera/latest.jpg')
        self.assertEqual((resp.status_code, resp.mimetype), (200, 'image/jpeg'))
        self.assertEqual(resp.data, b'\xff\xd8 newest')
        self.assertEqual(resp.headers['Cache-Control'], 'no-cache')
        resp.close()

    def test_request_cannot_pick_the_file(self):
        now = datetime(2026, 11, 14, 16, 0, 0)
        older = self._frame(now - timedelta(minutes=5), b'\xff\xd8 older')
        self._frame(now, b'\xff\xd8 newest')
        with open('feeding_schedules.txt', 'w') as f:
            f.write("08:00,small\n")
        for query in ('?t=' + os.path.basename(older), '?t=../../feeding_schedules.txt',
                      '?file=feeding_schedules.txt', '?path=/etc/passwd'):
            resp = self.client.get('/camera/latest.jpg' + query)
            self.assertEqual(resp.data, b'\xff\xd8 newest', query)
            resp.close()
        for path in ('/camera/' + os.path.basename(older), '/camera/zzz.jpg', '/camera/',
                     '/camera/..%2f..%2ffeeding_schedules.txt', '/camera/latest.jpg/../../feeding_schedules.txt',
                     '/data/frames/' + os.path.basename(older)):
            self.assertEqual(self.client.get(path).status_code, 404, path)

    def test_route_is_read_only_and_host_checked(self):
        self._frame(datetime(2026, 11, 14, 16, 0, 0))
        self.assertEqual(self.client.post('/camera/latest.jpg').status_code, 405)
        resp = self.client.get('/camera/latest.jpg', headers={'Host': 'evil.example:5000'})
        self.assertEqual(resp.status_code, 421)

    def test_card_shows_fresh_frame_and_its_time(self):
        now = datetime(2026, 11, 14, 16, 8, 0)
        self._frame(datetime(2026, 11, 14, 16, 4, 30))
        card = self.view_state._camera_card(now)
        self.assertEqual(card, {'online': True, 'src': '/camera/latest.jpg?t=2026-11-14T160430.jpg',
                                'label': '4:04 PM', 'alt': 'Camera view of the feeding bowl, 4:04 PM'})

    def test_card_says_offline_when_frames_stop(self):
        now = datetime(2026, 11, 14, 16, 30, 0)
        self._frame(datetime(2026, 11, 14, 16, 4, 30))
        card = self.view_state._camera_card(now)
        self.assertEqual((card['online'], card['label']), (False, 'Camera offline · last frame 4:04 PM'))
        self.assertTrue(card['src'])
        # Yesterday's frame carries its date
        card = self.view_state._camera_card(now + timedelta(days=1))
        self.assertEqual(card['label'], 'Camera offline · last frame Nov 14, 4:04 PM')

    def test_a_stray_file_with_an_impossible_time_is_not_a_frame(self):
        # Shaped like a frame name and sorts last, but no such time exists
        os.makedirs(self.camera.FRAMES_DIR)
        with open(os.path.join(self.camera.FRAMES_DIR, '2026-13-45T999999.jpg'), 'wb') as f:
            f.write(b'junk')
        self._frame(datetime(2026, 11, 14, 16, 4, 30))
        card = self.view_state._camera_card(datetime(2026, 11, 14, 16, 8, 0))
        self.assertEqual(card['label'], '4:04 PM')
        resp = self.client.get('/camera/latest.jpg')
        self.assertEqual(resp.data, JPEG)
        resp.close()
        self.assertIn('camera', self.view_state.build())

    def test_no_frames_means_no_picture(self):
        # No blank panel: the Feed card is drawn as it was before the camera
        self.assertIsNone(self.view_state._camera_card(datetime(2026, 11, 14, 16, 30, 0)))
        self.assertIsNone(self.view_state.build()['camera'])


class BufferedStream:
    """Stands in for a running Stream: frames every 0.5 s across a time span,
    each body naming its wall time, and optionally a live newest frame."""

    def __init__(self, start=None, end=None, live=None):
        self.frames = []
        if start is not None:
            at = start
            while at <= end:
                self.frames.append((at, b'\xff\xd8 frame at %.1f' % at))
                at += 0.5
        self.live = live

    def frames_between(self, start, end):
        return [(at, f) for at, f in self.frames if start <= at <= end]

    def latest_with_time(self):
        return self.live


class TestFeedClips(CameraCase):
    """A clip of the bowl around every dispense and graze pulse."""

    FED = datetime(2026, 11, 15, 15, 30, 1)

    def _journal(self, **event):
        with open('feeding_events.jsonl', 'a') as f:
            f.write(json.dumps(event) + '\n')

    def _stream_around(self, at=None):
        t = (at or self.FED).timestamp()
        return BufferedStream(t - 60, t + 60)

    def test_a_dispense_gets_a_clip_from_10s_before_to_30s_after(self):
        t = self.FED.timestamp()
        with patch.object(self.camera, '_stream', self._stream_around()):
            watcher = self.camera.ClipWatcher()
            self._journal(ts=self.FED.isoformat(), event='dispense', source='scheduled', duration_s=2.0)
            # The window is still open: nothing yet
            self.assertEqual(watcher.poll(now=t + 20), [])
            self.assertEqual(watcher.poll(now=t + 31), ['2026-11-15T153001'])
        info = self.camera.clip_info('2026-11-15T153001')
        # 2 s of dispensing + 10 s before + 30 s after, 2 frames a second
        self.assertEqual(info['frames'], 85)
        first = self.camera.clip_frame_path('2026-11-15T153001', 0)
        with open(first, 'rb') as f:
            self.assertEqual(f.read(), b'\xff\xd8 frame at %.1f' % (t - 12))
        # The player's "after" frame is the first one once the dispense ended
        self.assertEqual(info['landed'], 24)
        self.assertEqual(os.listdir(self.camera.CLIPS_DIR), ['2026-11-15T153001'])   # no .part left

    def test_events_from_before_the_camera_started_get_no_clip(self):
        self._journal(ts=self.FED.isoformat(), event='dispense', source='scheduled', duration_s=0.3)
        with patch.object(self.camera, '_stream', self._stream_around()):
            watcher = self.camera.ClipWatcher()
            self.assertEqual(watcher.poll(now=self.FED.timestamp() + 60), [])
        self.assertEqual(self.camera.clip_ids(), [])

    def test_each_graze_pulse_gets_its_own_whole_clip_and_the_closing_dispense_none(self):
        second = self.FED + timedelta(seconds=5)
        with patch.object(self.camera, '_stream', self._stream_around()):
            watcher = self.camera.ClipWatcher()
            self._journal(ts=self.FED.isoformat(), event='graze_pulse', pulse=1, of=2)
            self._journal(ts=second.isoformat(), event='graze_pulse', pulse=2, of=2)
            self._journal(ts=second.isoformat(), event='dispense', source='graze', duration_s=1800.3)
            saved = watcher.poll(now=self.FED.timestamp() + 31)
            saved += watcher.poll(now=self.FED.timestamp() + 37)
        self.assertEqual(saved, ['2026-11-15T153001', '2026-11-15T153006'])
        # The second pulse's clip runs its full 40 s; the first one's end didn't cut it
        for clip_id in saved:
            self.assertEqual(self.camera.clip_info(clip_id)['frames'], 81)

    def test_a_line_still_being_written_waits_for_the_next_read(self):
        with patch.object(self.camera, '_stream', self._stream_around()):
            watcher = self.camera.ClipWatcher()
            line = json.dumps({'ts': self.FED.isoformat(), 'event': 'dispense', 'source': 'manual'})
            with open('feeding_events.jsonl', 'a') as f:
                f.write(line[:20])
            self.assertEqual(watcher.poll(now=self.FED.timestamp() + 31), [])
            with open('feeding_events.jsonl', 'a') as f:
                f.write(line[20:] + '\n')
            self.assertEqual(watcher.poll(now=self.FED.timestamp() + 31), ['2026-11-15T153001'])

    def test_no_camera_means_no_clip_one_warning_and_an_untouched_journal(self):
        watcher = self.camera.ClipWatcher()
        self._journal(ts=self.FED.isoformat(), event='dispense', source='scheduled', duration_s=0.3)
        later = self.FED + timedelta(hours=1)
        self._journal(ts=later.isoformat(), event='dispense', source='scheduled', duration_s=0.3)
        with open('feeding_events.jsonl') as f:
            journal = f.read()
        with self.assertLogs('petfeedr', 'WARNING') as logs:
            self.assertEqual(watcher.poll(now=later.timestamp() + 60), [])
        self.assertEqual(len(logs.records), 1)
        self.assertIn('feeding is unaffected', logs.records[0].getMessage())
        self.assertEqual(self.camera.clip_ids(), [])
        with open('feeding_events.jsonl') as f:
            self.assertEqual(f.read(), journal)
        # Frames coming back: the next feed gets its clip, and no new warning
        third = later + timedelta(hours=1)
        with patch.object(self.camera, '_stream', self._stream_around(third)):
            self._journal(ts=third.isoformat(), event='dispense', source='manual', duration_s=0.3)
            self.assertEqual(watcher.poll(now=third.timestamp() + 31), ['2026-11-15T173001'])

    def test_a_watcher_bug_is_logged_and_never_escapes(self):
        watcher = MagicMock()
        watcher.poll.side_effect = [ZeroDivisionError("bug"), None]
        sleeps = []

        def sleep(seconds):
            sleeps.append(seconds)
            if len(sleeps) >= 2:
                raise StopIteration

        with self.assertLogs('petfeedr', 'ERROR') as logs, self.assertRaises(StopIteration):
            self.camera.watch_forever(watcher, sleep=sleep)
        self.assertEqual(len(logs.records), 1)
        self.assertEqual(watcher.poll.call_count, 2)   # kept watching after the bug

    def test_the_stream_keeps_a_frame_every_half_second_for_clips(self):
        stream = object.__new__(self.camera.Stream)
        stream._lock = __import__('threading').Lock()
        stream._frame, stream._at, stream._wall_at, stream._count = None, 0.0, 0.0, 0
        stream._recent = __import__('collections').deque(maxlen=120)
        stream._ready = MagicMock()
        clock = [1000.0]
        with patch.object(self.camera, '_wall', side_effect=lambda: clock[0]):
            for _ in range(self.camera.WARMUP_FRAMES + 25):   # 5 a second for 5 s once settled
                stream._keep(JPEG)
                clock[0] += 0.2
        kept = [at for at, _ in stream._recent]
        self.assertEqual(len(kept), 9)
        self.assertTrue(all(b - a >= 0.5 - 1e-9 for a, b in zip(kept, kept[1:])))

    def test_clips_older_than_14_days_are_pruned(self):
        now = datetime(2026, 11, 29, 16, 0, 0)
        for clip_id in ('2026-11-15T155959', '2026-11-15T160001'):
            os.makedirs(os.path.join(self.camera.CLIPS_DIR, clip_id))
        os.makedirs(os.path.join(self.camera.CLIPS_DIR, 'notes'))
        self.assertEqual(self.camera.prune(now), 1)
        self.assertEqual(sorted(os.listdir(self.camera.CLIPS_DIR)), ['2026-11-15T160001', 'notes'])


class TestFeedClipRoutes(CameraCase):
    def setUp(self):
        super().setUp()
        import web_interface
        import view_state
        self.view_state = view_state
        self.client = web_interface.app.test_client()
        t = datetime(2026, 11, 15, 15, 30, 1).timestamp()
        self.camera.save_clip('2026-11-15T153001', [(t, b'\xff\xd8 zero'), (t + 0.5, b'\xff\xd8 one')], t)

    def test_serves_a_clip_frame(self):
        resp = self.client.get('/camera/clips/2026-11-15T153001/1.jpg')
        self.assertEqual((resp.status_code, resp.mimetype, resp.data), (200, 'image/jpeg', b'\xff\xd8 one'))
        resp.close()

    def test_only_a_real_clip_name_and_frame_index_reach_a_file(self):
        with open('feeding_schedules.txt', 'w') as f:
            f.write("08:00,small\n")
        for path in ('/camera/clips/2026-11-15T153001/2.jpg',          # past the last frame
                     '/camera/clips/2026-11-15T153001/-1.jpg',
                     '/camera/clips/2026-11-15T153001/clip.json',
                     '/camera/clips/2026-11-15T153001/x.jpg',
                     '/camera/clips/2026-13-45T999999/0.jpg',           # shaped right, no such time
                     '/camera/clips/2026-11-15T153002/0.jpg',           # no such clip
                     '/camera/clips/..%2f..%2ffeeding_schedules.txt/0.jpg',
                     '/camera/clips/../../feeding_schedules.txt',
                     '/camera/clips/.2026-11-15T153001.part/0.jpg',
                     '/data/clips/2026-11-15T153001/000.jpg'):
            self.assertEqual(self.client.get(path).status_code, 404, path)
        self.assertIsNone(self.camera.clip_frame_path('../../feeding_schedules', 0))
        # The name check stands on its own, not on strptime catching a trailing newline
        self.assertIsNone(self.camera._CLIP_ID_RE.fullmatch('2026-11-15T153001\n'))
        self.assertIsNone(self.camera.clip_frame_path('2026-11-15T153001\n', 0))
        self.assertIsNone(self.camera.clip_frame_path('2026-11-15T153001', '0'))

    def test_route_is_read_only_and_host_checked(self):
        self.assertEqual(self.client.post('/camera/clips/2026-11-15T153001/0.jpg').status_code, 405)
        resp = self.client.get('/camera/clips/2026-11-15T153001/0.jpg', headers={'Host': 'evil.example:5000'})
        self.assertEqual(resp.status_code, 421)

    def test_the_panel_shows_the_live_frame_while_the_stream_runs(self):
        taken = datetime(2026, 11, 15, 16, 4, 12, 500000)
        live = BufferedStream(live=(b'\xff\xd8 live', taken.timestamp()))
        self._frame(datetime(2026, 11, 15, 15, 59, 30), b'\xff\xd8 saved')
        with patch.object(self.camera, '_stream', live):
            resp = self.client.get('/camera/latest.jpg')
            self.assertEqual(resp.data, b'\xff\xd8 live')
            self.assertEqual(resp.headers['Cache-Control'], 'no-cache')
            resp.close()
            card = self.view_state._camera_card(taken)
        self.assertEqual((card['online'], card['label']), (True, '4:04 PM'))
        self.assertEqual(card['src'], '/camera/latest.jpg?t=2026-11-15T160412.jpg')
        # Stream not delivering: back to the newest saved frame
        with patch.object(self.camera, '_stream', BufferedStream(live=None)):
            resp = self.client.get('/camera/latest.jpg')
            self.assertEqual(resp.data, b'\xff\xd8 saved')
            resp.close()

    def test_a_fed_slot_lists_its_clips_and_says_when_one_is_missing(self):
        fed = [{'ts': '2026-11-15T15:30:01', 'event': 'graze_pulse', 'pulse': 1, 'of': 2},
               {'ts': '2026-11-15T16:00:01', 'event': 'graze_pulse', 'pulse': 2, 'of': 2}]
        out = self.view_state._clips(fed, '3:30 PM', now=datetime(2026, 11, 15, 17, 0))
        self.assertEqual(out['clips'], [{'id': '2026-11-15T153001', 'title': '3:30 PM graze, pulse 1 of 2',
                                         'frames': 2, 'landed': 0}])
        self.assertEqual(out['clip_note'], 'Some pulses have no clip')
        # Just fed: the clip is still being cut, not missing
        out = self.view_state._clips(fed, '3:30 PM', now=datetime(2026, 11, 15, 16, 0, 20))
        self.assertEqual(out['clip_note'], 'Saving the clip…')
        out = self.view_state._clips(fed[1:], '3:30 PM', now=datetime(2026, 11, 15, 17, 0))
        self.assertEqual((out['clips'], out['clip_note']), ([], 'No clip for this feed'))
        # Not fed yet: nothing to say
        self.assertEqual(self.view_state._clips([], '10:00 PM'), {'clips': [], 'clip_note': None})

    def test_a_manual_feed_on_the_bar_carries_its_clip(self):
        now = datetime.now().replace(microsecond=0)
        t = now.timestamp()
        clip_id = now.strftime(self.camera.CLIP_ID_FORMAT)
        self.camera.save_clip(clip_id, [(t, b'\xff\xd8 a'), (t + 0.5, b'\xff\xd8 b')], t)
        with open('feeding_events.jsonl', 'w') as f:
            f.write(json.dumps({'ts': now.isoformat(), 'event': 'dispense', 'source': 'manual',
                                'portion': 'small', 'duration_s': 0.3}) + '\n')
        extras = self.view_state.build()['timeline']['extras']
        self.assertEqual([c['id'] for c in extras[0]['clips']], [clip_id])

    def test_no_camera_no_clip_buttons(self):
        with patch('camera.on_raspberry_pi', return_value=False), \
             patch.dict(os.environ, {k: v for k, v in os.environ.items() if k != 'PETFEEDR_CAMERA'}, clear=True):
            out = self.view_state._clips([{'ts': '2026-11-15T15:30:01', 'event': 'dispense'}], '3:30 PM')
        self.assertEqual(out, {'clips': [], 'clip_note': None})


class TestThirds(TempCwd):
    """Sizes are whole swings of the wheel, 1/3 cup each. A "Feeding completed"
    line says which era it is from, so older feeds keep the amounts they had."""

    def setUp(self):
        super().setUp()
        import web_interface
        self.wi = web_interface
        web_interface._last_manual_feed = None
        self.client = web_interface.app.test_client()
        self.json = {'Accept': 'application/json'}
        self.today = date.today()
        self.stamp = datetime.now().strftime("%Y-%m-%d")

    def _log(self, *feeds):
        """feeds: (HH:MM, 'small portion, scheduled, thirds') pairs, written as today's log."""
        with open('feeding_log.txt', 'a') as f:
            for hhmm, what in feeds:
                f.write(f"{self.stamp} {hhmm}:00,100 - INFO - Feeding completed in 0.31s ({what})\n")

    def test_sizes_are_one_two_three_thirds(self):
        cups = feeding_stats.PORTION_CUPS
        self.assertEqual(list(cups), ['small', 'medium', 'large'])
        self.assertAlmostEqual(cups['small'] * 3, 1)
        self.assertAlmostEqual(cups['medium'] * 3, 2)
        self.assertEqual(cups['large'], 1.0)
        import web_interface
        self.assertEqual([p['desc'] for p in _api_state(web_interface)['portions']],
                         ['~1/3 cup', '~2/3 cup', '~1 cup'])

    def test_cups_read_in_thirds(self):
        import view_state
        import digest
        for fmt in (view_state.cups, digest._cups):
            self.assertEqual(fmt(1 / 3), '⅓ cup')
            self.assertEqual(fmt(2 / 3), '⅔ cup')
            self.assertEqual(fmt(1 / 3 + 1 / 3 + 1 / 3), '1 cup')
            self.assertEqual(fmt(4 / 3), '1⅓ cups')
            self.assertEqual(fmt(0.33), '⅓ cup')    # consumption averages are rounded to 2 places
            self.assertEqual(fmt(0.667), '⅔ cup')   # the journal rounds to 3
            self.assertEqual(fmt(1.33), '1⅓ cups')
            self.assertEqual(fmt(1.67), '1⅔ cups')
            self.assertNotEqual(fmt(1 / 3), '⅜ cup')
            # Older amounts still read in eighths
            self.assertEqual(fmt(0.125), '⅛ cup')
            self.assertEqual(fmt(0.75), '¾ cup')
            self.assertEqual(fmt(1.25), '1¼ cups')
            self.assertEqual(fmt(0), '0 cups')

    def test_schedule_total_and_new_feeds_read_in_thirds_on_the_dashboard(self):
        with open('feeding_schedules.txt', 'w') as f:
            f.write("05:00,small,fixed\n13:00,small,fixed\n21:00,small,fixed\n")
        with patch('feeder_core.trigger_servo', return_value=0.3), patch('feeder_core.notify.send'):
            feeder_core.feed_pet(portion='small', base_time='05:00', scheduled_for='05:00')
            feeder_core.feed_pet(portion='small', base_time='13:00', scheduled_for='13:00')
        state = _api_state(self.wi)
        self.assertEqual(state['daily_total_label'], '1 cup')
        today = state['stats']['days'][-1]
        self.assertEqual(today['cups_short'], '⅔')
        self.assertIn('⅔ cup', today['aria'])
        import hopper
        self.assertAlmostEqual(hopper.load_state()['cups_since_refill'], 2 / 3, places=2)

    def test_three_smalls_leave_the_hopper_a_whole_cup_down(self):
        import hopper
        for _ in range(3):
            hopper.record_dispense(feeding_stats.PORTION_CUPS['small'])
        self.assertAlmostEqual(hopper.load_state()['cups_since_refill'], 1.0, places=2)

    def test_consumption_label_reads_in_thirds(self):
        import view_state
        week = [{'total_cups': 1.0, 'total_feedings': 3}, {'total_cups': 5 / 3, 'total_feedings': 5}]
        rate = feeding_stats.calculate_consumption_rate(week)
        self.assertEqual(rate['daily_cups'], 1.33)
        self.assertEqual(view_state.cups(rate['daily_cups']), '1⅓ cups')

    def test_new_line_is_marked_and_older_lines_keep_their_amounts(self):
        self._log(('04:00', 'small portion, scheduled'),          # before the change: 1/4
                  ('10:00', 'medium portion'),                     # oldest shape, no source: 1/2
                  ('12:00', 'tiny portion, unjam'),                # 1/8
                  ('16:30', 'small portion, scheduled, thirds'),   # 1/3
                  ('22:00', 'large portion, manual, thirds'))      # 1
        feedings, total = feeding_stats.day_feedings(self.stamp)
        self.assertEqual([f['portion'] for f in feedings], ['small', 'medium', 'tiny', 'small', 'large'])
        self.assertEqual([f['type'] for f in feedings],
                         ['scheduled', 'scheduled', 'unjam', 'scheduled', 'manual'])
        expected = 0.25 + 0.5 + 0.125 + 1 / 3 + 1
        self.assertAlmostEqual(total, expected)
        today = feeding_stats.parse_weekly_stats()[-1]
        self.assertAlmostEqual(today['total_cups'], expected)
        self.assertEqual(today['total_feedings'], 5)
        # A tiny written since the change is a size that era never had: not counted
        self._log(('23:00', 'tiny portion, manual, thirds'))
        self.assertAlmostEqual(feeding_stats.day_feedings(self.stamp)[1], expected)

    def test_manual_cap_adds_up_a_day_with_both_kinds_of_line(self):
        import manual_limit
        self._log(('09:00', 'small portion, manual'),           # 1/4, before the change
                  ('15:00', 'small portion, manual, thirds'))   # 1/3
        self.assertAlmostEqual(manual_limit.used_today_cups(), 0.25 + 1 / 3)
        # 1/12 cup is left of the 2/3: nothing fits
        self.assertEqual(manual_limit.status()['fits'], {'small': False, 'medium': False, 'large': False})

    def test_day_view_never_shows_a_repeating_decimal(self):
        self._log(('04:00', 'small portion, scheduled'),
                  ('16:30', 'small portion, scheduled, thirds'),
                  ('22:00', 'medium portion, scheduled, thirds'))
        data = self.client.get(f'/api/day-detail/{self.stamp}').get_json()
        self.assertEqual([f['cups_label'] for f in data['feedings']], ['¼ cup', '⅓ cup', '⅔ cup'])
        self.assertEqual(data['total_cups_label'], '1¼ cups')
        self.assertNotIn('3333', json.dumps(data))
        self.assertNotIn('6666', json.dumps(data))
        with open(os.path.join(os.path.dirname(self.wi.__file__), 'static/js/cards/stats.js')) as f:
            js = f.read()
        self.assertIn('total_cups_label', js)
        self.assertNotIn('${f.cups}', js)

    def test_slot_outcome_reads_a_marked_line_as_fed(self):
        day = self.today.isoformat()
        lines = [f"{day} 17:30:02,100 - INFO - Feeding completed in 1.31s (small portion, scheduled, thirds)"]
        self.assertEqual(feeder_core.slot_outcome('17:30', self.today, [], lines), ('fed', None))
        self.assertEqual(feeder_core.slot_outcome('07:00', self.today, [], lines), (None, None))
        # A hand feed at the slot's minute is not the slot's feed
        manual = [f"{day} 17:30:02,100 - INFO - Feeding completed in 1.31s (small portion, manual, thirds)"]
        self.assertEqual(feeder_core.slot_outcome('17:30', self.today, [], manual), (None, None))

    def test_fed_slot_is_not_fed_again_after_a_restart_that_lost_the_journal(self):
        feeder_core.save_todays_schedule([{'base_time': '03:00', 'actual_time': '03:00', 'portion': 'small',
                                           'is_fixed': True, 'randomized': False}])
        self._log(('03:00', 'small portion, scheduled, thirds'))
        with patch('feeder_core.trigger_servo', return_value=0.1) as motor, patch('feeder_core.notify.send'):
            feeder_core.scheduled_feed('small', '03:00', '03:00')
        motor.assert_not_called()

    def test_feed_card_offers_only_the_three_sizes(self):
        with open('feeding_schedules.txt', 'w') as f:
            f.write("05:00,small,fixed\n")
        feed = _api_state(self.wi)['feed']
        self.assertEqual(feed['fits'], {'small': True, 'medium': True, 'large': False})
        self.assertEqual(feed['extras_label'], '⅔ cup of extras left today')
        self._log(('09:00', 'medium portion, manual, thirds'))
        feed = _api_state(self.wi)['feed']
        self.assertTrue(feed['no_extras'])  # the Feed button goes off with it (feed.js)
        self.assertEqual(feed['extras_label'], 'No extras left today')


class TestUnjam(TempCwd):
    """A slow rock of the paddle wheel frees a wedged kernel (12-13, 12-14 jams).
    It drops about a small's worth and is counted as one, outside the extras."""

    def setUp(self):
        super().setUp()
        import web_interface
        import servo_controller
        self.wi = web_interface
        self.servo = servo_controller
        for p in (patch.object(web_interface, '_last_unjam', None),
                  patch.object(web_interface, '_last_manual_feed', None)):
            p.start()
            self.addCleanup(p.stop)
        self.client = web_interface.app.test_client()
        self.json = {'Accept': 'application/json'}
        with open('feeding_schedules.txt', 'w') as f:
            f.write("04:00,small,fixed\n16:30,small,fixed\n")  # allowance: the 2/3 floor

    def _moves(self, motor):
        return [(c.kwargs['Dir'], c.kwargs['steps'], c.kwargs['stepdelay'])
                for c in motor.return_value.TurnStep.call_args_list]

    def _log_extra(self, portion, source, n=1):
        stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with open('feeding_log.txt', 'a') as f:
            for _ in range(n):
                f.write(f"{stamp},1 - INFO - Feeding completed in 0.3s ({portion} portion, {source})\n")

    # --- the motor

    def test_every_size_is_whole_wide_swings_at_the_slow_rate(self):
        self.assertEqual(self.servo.STEP_DELAY, 0.002)
        swing = [('backward', 100, 0.002), ('forward', 125, 0.002)]
        for portion, swings in (('small', 1), ('medium', 2), ('large', 3)):
            with patch('servo_controller._motor') as motor, patch('servo_controller.time.sleep') as sleep, \
                 self.assertLogs('petfeedr', level='INFO') as logs:
                self.servo.trigger_servo(portion, 'manual')
            # No other move: not the old 40-step jiggle, not a 50-step pulse
            self.assertEqual(self._moves(motor), swing * swings, portion)
            # Each swing stands alone: the motor is released and the kibble
            # given time to settle before the next, and released at the end
            rests = [c for c in sleep.call_args_list if c.args == (self.servo.SWING_REST_S,)]
            self.assertEqual(len(rests), swings - 1, portion)
            self.assertEqual(motor.return_value.Stop.call_count, swings, portion)
            self.assertGreaterEqual(self.servo.SWING_REST_S, 2)
            completed = [l for l in logs.output if 'Feeding completed' in l]
            self.assertEqual(len(completed), 1)
            self.assertIn(f'({portion} portion, manual, thirds)', completed[0])

    def test_motor_is_released_when_a_swing_fails(self):
        with patch('servo_controller._motor') as motor, patch('servo_controller.time.sleep'):
            motor.return_value.TurnStep.side_effect = RuntimeError('stall')
            with self.assertRaises(RuntimeError):
                self.servo.trigger_servo('medium', 'scheduled')
        motor.return_value.Stop.assert_called_once()

    def test_a_feed_never_uses_the_pulse(self):
        with patch('servo_controller.trigger_pulse') as pulse, patch('servo_controller._motor'), \
             patch('servo_controller.time.sleep'):
            for portion in ('small', 'medium', 'large'):
                self.servo.trigger_servo(portion, 'scheduled')
        pulse.assert_not_called()
        self.assertEqual(list(self.servo.PORTION_SIZES), ['small', 'medium', 'large'])

    def test_unjam_rocks_back_then_forward_and_logs_a_small(self):
        with patch('servo_controller._motor') as motor, patch('servo_controller.time.sleep'), \
             self.assertLogs('petfeedr', level='INFO') as logs:
            self.servo.trigger_unjam()
        self.assertEqual(self._moves(motor), [('backward', 100, 0.002), ('forward', 100, 0.002)])
        motor.return_value.Stop.assert_called_once()
        completed = [l for l in logs.output if 'Feeding completed' in l]
        self.assertEqual(len(completed), 1)
        self.assertIn('(small portion, unjam, thirds)', completed[0])

    def test_motor_is_stopped_when_the_rock_fails(self):
        with patch('servo_controller._motor') as motor, patch('servo_controller.time.sleep'):
            motor.return_value.TurnStep.side_effect = RuntimeError('gpio')
            with self.assertRaises(RuntimeError):
                self.servo.trigger_unjam()
        motor.return_value.Stop.assert_called_once()

    def test_simulation_rocks_without_gpio(self):
        import DRV8825
        if not DRV8825.SIMULATION_MODE:
            self.skipTest('real GPIO here')
        with patch('servo_controller.time.sleep'), self.assertLogs('petfeedr', level='INFO') as logs:
            self.servo.trigger_unjam()
        self.assertTrue(any('[SIM]' in l and '(small portion, unjam, thirds)' in l for l in logs.output))

    # --- counting it

    def test_unjam_is_counted_as_a_small_in_the_journal_and_hopper(self):
        with patch('feeder_core.trigger_unjam', return_value=0.5) as rock, \
             patch('feeder_core.trigger_servo') as servo, \
             patch('feeder_core._track_hopper', return_value=21.125) as hopper_track:
            self.assertTrue(feeder_core.unjam())
        rock.assert_called_once()
        servo.assert_not_called()
        hopper_track.assert_called_once_with(1 / 3)
        import events
        (ev,) = [e for e in events.read_all() if e['event'] == 'dispense']
        self.assertEqual((ev['source'], ev['portion']), ('unjam', 'small'))
        self.assertAlmostEqual(ev['cups'], 1 / 3, places=3)

    def test_unjam_is_counted_as_a_small_in_the_stats(self):
        self._log_extra('small', 'unjam, thirds')
        today = feeding_stats.parse_weekly_stats()[-1]
        self.assertAlmostEqual(today['total_cups'], 1 / 3)
        self.assertEqual((today['small'], today['manual_count']), (1, 1))

    def test_unjam_does_not_use_the_extras_allowance(self):
        import manual_limit
        self._log_extra('small', 'unjam, thirds', 3)
        self.assertEqual(manual_limit.used_today_cups(), 0)
        self.assertFalse(manual_limit.extra_given_today())  # Porch's one extra is still there
        self.assertTrue(manual_limit.status()['fits']['medium'])
        with patch('web_interface.feed_pet', return_value=True) as feed:
            resp = self.client.post('/feed', data={'portion': 'medium'}, headers=self.json)
        self.assertEqual(resp.status_code, 200)
        feed.assert_called_once()

    def test_unjam_near_a_slot_is_not_that_slots_meal(self):
        line = ["2026-09-29 06:00:30,1 - INFO - Feeding completed in 0.8s (tiny portion, unjam)\n"]
        self.assertEqual(feeder_core.slot_outcome('06:00', date(2026, 9, 29), [], line), (None, None))

    def test_failed_rock_pages_like_a_failed_feed(self):
        with patch('feeder_core.trigger_unjam', side_effect=RuntimeError('jam')), \
             patch('feeder_core.notify.send') as send:
            self.assertFalse(feeder_core.unjam())
        self.assertIn('small portion, unjam', send.call_args[0][0])

    # --- the route

    def test_route_rocks_and_answers_with_state(self):
        with patch('web_interface.unjam', return_value=True) as rock:
            resp = self.client.post('/unjam', headers=self.json)
        self.assertEqual(resp.status_code, 200)
        rock.assert_called_once_with()
        self.assertIn('feed', resp.get_json()['state'])

    def test_second_rock_within_two_minutes_refused(self):
        with patch('web_interface.unjam', return_value=True) as rock:
            self.client.post('/unjam', headers=self.json)
            resp = self.client.post('/unjam', headers=self.json)
        self.assertEqual(resp.status_code, 429)
        self.assertIn('try again in 120s', resp.get_json()['message'])
        self.assertEqual(rock.call_count, 1)
        with patch('web_interface.unjam', return_value=True) as rock, \
             patch('web_interface.time.monotonic', return_value=time.monotonic() + 121):
            self.assertEqual(self.client.post('/unjam', headers=self.json).status_code, 200)

    def test_its_cooldown_is_its_own(self):
        with patch('web_interface.unjam', return_value=True), \
             patch('web_interface.feed_pet', return_value=True):
            self.assertEqual(self.client.post('/feed', data={'portion': 'small'}, headers=self.json).status_code, 200)
            self.assertEqual(self.client.post('/unjam', headers=self.json).status_code, 200)

    def test_used_up_extras_do_not_block_an_unjam(self):
        self._log_extra('medium', 'manual, thirds')  # 2/3 of 2/3
        with patch('web_interface.unjam', return_value=True) as rock:
            resp = self.client.post('/unjam', headers=self.json)
        self.assertEqual(resp.status_code, 200)
        rock.assert_called_once()

    def test_fourth_unjam_of_the_day_is_refused(self):
        import manual_limit
        self._log_extra('small', 'unjam, thirds', 2)
        self.assertEqual(manual_limit.unjams_left(), 1)
        self.assertEqual(_api_state(self.wi)['feed']['unjams_left'], 1)
        with patch('web_interface.unjam', return_value=True) as rock:
            self.assertEqual(self.client.post('/unjam', headers=self.json).status_code, 200)
        self._log_extra('small', 'unjam, thirds')
        self.assertEqual(_api_state(self.wi)['feed']['unjams_left'], 0)
        with patch('web_interface.unjam') as rock, \
             patch('web_interface.time.monotonic', return_value=time.monotonic() + 121):
            resp = self.client.post('/unjam', headers=self.json)
        self.assertEqual(resp.status_code, 429)
        self.assertIn('Unjam limit reached', resp.get_json()['message'])
        rock.assert_not_called()

    def test_button_follows_the_unjam_limit_not_the_extras(self):
        with open(os.path.join(os.path.dirname(self.wi.__file__), 'static/js/cards/feed.js')) as f:
            js = f.read()
        self.assertIn('unjamFits = feed.unjams_left > 0', js)
        self.assertNotIn('fits.tiny', js)

    def test_failed_rock_is_a_500_and_starts_no_cooldown(self):
        with patch('web_interface.unjam', side_effect=[False, True]) as rock:
            first = self.client.post('/unjam', headers=self.json)
            second = self.client.post('/unjam', headers=self.json)
        self.assertEqual((first.status_code, second.status_code), (500, 200))
        self.assertEqual(rock.call_count, 2)

    def test_cross_origin_rock_refused(self):
        with patch('web_interface.unjam') as rock:
            resp = self.client.post('/unjam', headers={**self.json, 'Origin': 'https://evil.example'})
        self.assertEqual(resp.status_code, 403)
        rock.assert_not_called()

    def test_page_has_the_button_and_its_note(self):
        page = self.client.get('/').get_data(as_text=True)
        self.assertIn('id="unjam-btn"', page)
        self.assertIn('Rocks the wheel to free stuck food. Drops about a small.', page)


class PasscodeCase(TempCwd):
    def setUp(self):
        super().setUp()
        import passcode
        import web_interface
        self.passcode = passcode
        self.web = web_interface
        self.clock = [1000.0]
        for p in (patch.object(passcode, '_failures', 0),
                  patch.object(passcode, '_wait_until', 0.0),
                  patch.object(passcode, '_cache', (None, None)),
                  patch.object(passcode, '_ROUNDS', 10),          # fast hashing for tests
                  patch.object(passcode, '_now', side_effect=lambda: self.clock[0]),
                  patch.object(web_interface, '_last_manual_feed', None)):
            p.start()
            self.addCleanup(p.stop)
        self.json = {'Accept': 'application/json'}
        self.client = web_interface.app.test_client()

    def _writes(self):
        """Every route that changes something, with a body that would succeed."""
        return [('/feed', {'portion': 'small'}),
                ('/refill', {'remaining_pct': '10'}),
                ('/add', {'time': '07:30', 'portion': 'small'}),
                ('/delete', {'time': '07:30'}),
                ('/toggle_fixed', {'time': '07:30'}),
                ('/toggle_graze', {'time': '07:30'}),
                ('/update_portion', {'time': '07:30', 'portion': 'large'}),
                ('/unjam', {})]


class TestPorchKey(PasscodeCase):
    """Porch's feed-only key: one small extra a day, and nothing else."""
    KEY = 'porch-test-key-9f3a'

    def setUp(self):
        super().setUp()
        env = patch.dict(os.environ, {'PORCH_FEED_KEY': self.KEY})
        env.start()
        self.addCleanup(env.stop)
        self.porch = {'Accept': 'application/json', 'X-Porch-Key': self.KEY}

    def _feed(self, data=None, headers=None):
        with patch('web_interface.feed_pet', return_value=True) as feed:
            resp = self.client.post('/feed', data={'portion': 'small'} if data is None else data,
                                    headers=headers or self.porch)
        return resp, feed

    def _log_extra(self, source):
        stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with open('feeding_log.txt', 'a') as f:
            f.write(f"{stamp},1 - INFO - Feeding completed in 0.3s (small portion, {source})\n")

    def test_key_feeds_a_small_portion_past_the_lock_as_porch(self):
        self.passcode.set_passcode('4821')
        resp, feed = self._feed()
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(feed.call_args.kwargs, {'portion': 'small', 'source': 'porch'})

    def test_key_opens_no_other_write(self):
        self.passcode.set_passcode('4821')
        with patch('hopper.record_refill') as refill:
            for path, data in self._writes()[1:] + [('/lock', {}), ('/passcode', {'passcode': '1111'})]:
                with self.subTest(path=path):
                    resp = self.client.post(path, data=data, headers=self.porch)
                    self.assertEqual(resp.status_code, 401)
                    self.assertTrue(resp.get_json()['locked'])
        refill.assert_not_called()
        # /unlock stays open to everyone, and the key is no passcode
        resp = self.client.post('/unlock', data={'passcode': self.KEY}, headers=self.porch)
        self.assertEqual(resp.status_code, 401)
        self.assertNotIn('Set-Cookie', resp.headers)

    def test_only_small_and_never_coerced(self):
        for data in ({'portion': 'large'}, {'portion': 'medium'}, {'portion': 'tiny'},
                     {'portion': 'huge'}, {}):
            with self.subTest(data=data):
                resp, feed = self._feed(data)
                self.assertEqual(resp.status_code, 400)
                feed.assert_not_called()

    def test_refused_once_any_extra_was_given_today(self):
        for source in ('manual', 'porch'):
            with self.subTest(source=source):
                with open('feeding_log.txt', 'w'):
                    pass
                self._log_extra(source)
                resp, feed = self._feed()
                self.assertEqual(resp.status_code, 429)
                self.assertIn('already given today', resp.get_json()['message'])
                feed.assert_not_called()

    def test_cooldown_still_applies(self):
        self.web._last_manual_feed = time.monotonic()
        resp, feed = self._feed()
        self.assertEqual(resp.status_code, 429)
        feed.assert_not_called()

    def test_wrong_missing_or_unset_key_is_just_locked(self):
        self.passcode.set_passcode('4821')
        for headers in ({'Accept': 'application/json', 'X-Porch-Key': self.KEY + 'x'},
                        {'Accept': 'application/json', 'X-Porch-Key': ''},
                        self.json):
            with self.subTest(headers=headers):
                resp, feed = self._feed(headers=headers)
                self.assertEqual(resp.status_code, 401)
                feed.assert_not_called()
        with patch.dict(os.environ, {'PORCH_FEED_KEY': ''}):
            resp, feed = self._feed()
        self.assertEqual(resp.status_code, 401)
        feed.assert_not_called()

    def test_with_no_passcode_a_wrong_key_is_a_plain_manual_feed(self):
        # Exactly as today: no passcode means the page's own feeds are open
        resp, feed = self._feed(headers={'Accept': 'application/json', 'X-Porch-Key': 'nope'})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(feed.call_args.kwargs['source'], 'manual')
        # ...but a valid key always gets Porch's rules
        resp, feed = self._feed({'portion': 'large'})
        self.assertEqual(resp.status_code, 400)

    def test_host_and_origin_checks_run_first(self):
        resp, feed = self._feed(headers={**self.porch, 'Origin': 'https://evil.example'})
        self.assertEqual(resp.status_code, 403)
        with patch('web_interface.feed_pet') as feed:
            resp = self.client.post('/feed', data={'portion': 'small'}, headers=self.porch,
                                    base_url='http://evil.example:5000')
        self.assertEqual(resp.status_code, 421)
        feed.assert_not_called()

    def test_key_never_reaches_logs_state_or_responses(self):
        self.passcode.set_passcode('4821')
        with self.assertLogs('petfeedr', 'INFO') as logs:
            bodies = [self._feed()[0].get_data(as_text=True)]
            self._log_extra('porch')
            bodies.append(self._feed()[0].get_data(as_text=True))
            bodies.append(self.client.post('/refill', data={'remaining_pct': '10'},
                                           headers=self.porch).get_data(as_text=True))
            bodies.append(self.client.get('/api/state').get_data(as_text=True))
            bodies.append(self.client.get('/').get_data(as_text=True))
            log_text = '\n'.join(logs.output)
        for text in bodies + [log_text]:
            self.assertNotIn(self.KEY, text)

    def test_porch_feed_counts_as_an_extra_everywhere(self):
        import manual_limit
        self._log_extra('porch')
        today = date.today()
        feedings, _ = feeding_stats.day_feedings(today.isoformat())
        self.assertEqual(feedings[0]['type'], 'porch')
        self.assertEqual(manual_limit.used_today_cups(), 0.25)
        self.assertTrue(manual_limit.extra_given_today())
        self.assertEqual(feeding_stats.parse_weekly_stats()[-1]['manual_count'], 1)
        mark = feeding_stats.rhythm_week([{'ts': f"{today.isoformat()}T12:00:00", 'event': 'dispense',
                                           'portion': 'small', 'cups': 0.25, 'source': 'porch'}],
                                         today, [])['days'][-1]['marks'][0]
        self.assertEqual(mark['kind'], 'manual')
        # Never a scheduled slot's meal, however close to the slot it lands
        slot = datetime.now().strftime("%H:%M")
        self.assertEqual(feeder_core.slot_outcome(slot, today, [], feeder_core.read_all_log_lines()),
                         (None, None))


class TestPasscodeStore(PasscodeCase):
    def test_nothing_is_set_until_someone_sets_it(self):
        self.assertFalse(self.passcode.is_set())
        self.assertEqual(self.passcode.try_unlock('1234'), (None, 0))
        self.assertFalse(self.passcode.unlocked('anything'))

    def test_only_a_salted_hash_reaches_the_disk(self):
        token = self.passcode.set_passcode('4821')
        with open(self.passcode.PATH) as f:
            raw = f.read()
        self.assertNotIn('4821', raw)
        self.assertNotIn(token, raw)            # nor a working unlock token
        self.assertEqual(os.stat(self.passcode.PATH).st_mode & 0o777, 0o600)
        self.assertEqual([n for n in os.listdir('data') if n != 'passcode.json'], [])  # no temp left
        # Salted: the same passcode never hashes the same twice
        first = json.loads(raw)['hash']
        self.passcode.set_passcode('4821')
        with open(self.passcode.PATH) as f:
            self.assertNotEqual(json.load(f)['hash'], first)

    def test_passcode_must_be_4_to_12_digits(self):
        for bad in ('', '123', 'abcd', '12 34', '1' * 13, '1234\n', '١٢٣٤', None):
            with self.subTest(bad=bad), self.assertRaises(self.passcode.PasscodeError):
                self.passcode.set_passcode(bad)
        self.assertFalse(self.passcode.is_set())

    def test_right_passcode_unlocks_for_30_days(self):
        self.passcode.set_passcode('4821')
        token, wait = self.passcode.try_unlock('4821')
        self.assertTrue(token)
        self.assertEqual(wait, 0)
        self.assertTrue(self.passcode.unlocked(token))
        day = 86400
        with patch.object(self.passcode, '_wall', return_value=time.time() + 29 * day):
            self.assertTrue(self.passcode.unlocked(token))
        with patch.object(self.passcode, '_wall', return_value=time.time() + 31 * day):
            self.assertFalse(self.passcode.unlocked(token))

    def test_made_up_tokens_never_unlock(self):
        self.passcode.set_passcode('4821')
        for forged in ('', None, 'x', 'A' * 43):
            self.assertFalse(self.passcode.unlocked(forged))

    def test_locking_ends_that_device_only(self):
        self.passcode.set_passcode('4821')
        phone, _ = self.passcode.try_unlock('4821')
        laptop, _ = self.passcode.try_unlock('4821')
        self.passcode.lock(phone)
        self.assertFalse(self.passcode.unlocked(phone))
        self.assertTrue(self.passcode.unlocked(laptop))

    def test_changing_the_passcode_ends_every_other_unlock(self):
        self.passcode.set_passcode('4821')
        old, _ = self.passcode.try_unlock('4821')
        new = self.passcode.set_passcode('9000')
        self.assertFalse(self.passcode.unlocked(old))
        self.assertTrue(self.passcode.unlocked(new))
        self.assertEqual(self.passcode.try_unlock('4821')[0], None)

    def test_wrong_guesses_meet_growing_waits(self):
        self.passcode.set_passcode('4821')
        waits = []
        for _ in range(12):
            token, wait = self.passcode.try_unlock('0000')
            self.assertIsNone(token)
            waits.append(wait)
            self.clock[0] += wait   # the guesser waits it out each time
        self.assertEqual(waits[:4], [0, 0, 0, 0])
        self.assertEqual(waits[4:], [30, 60, 120, 240, 480, 900, 900, 900])

    def test_the_right_passcode_is_refused_during_a_wait(self):
        # Otherwise the wait would not slow a guesser down at all
        self.passcode.set_passcode('4821')
        for _ in range(5):
            self.passcode.try_unlock('0000')
        token, wait = self.passcode.try_unlock('4821')
        self.assertIsNone(token)
        self.assertEqual(wait, 30)
        self.clock[0] += 31
        self.assertTrue(self.passcode.try_unlock('4821')[0])
        # A right passcode clears the count
        self.assertEqual(self.passcode.try_unlock('0000'), (None, 0))

    def test_running_through_every_code_takes_months(self):
        self.passcode.set_passcode('9999')
        started = self.clock[0]
        for guess in range(300):
            _, wait = self.passcode.try_unlock(f'{guess:04d}')
            self.clock[0] += wait
        per_guess = (self.clock[0] - started) / 300
        self.assertGreater(per_guess * 10000 / 86400, 90)   # days for all 10,000

    def test_a_damaged_file_means_locked_not_open(self):
        self.passcode.set_passcode('4821')
        with open(self.passcode.PATH, 'w') as f:
            f.write('{not json')
        self.assertTrue(self.passcode.is_set())
        self.assertEqual(self.passcode.try_unlock('4821')[0], None)
        self.assertEqual(self.passcode.try_unlock('')[0], None)

    def test_deleting_the_file_is_the_reset(self):
        token = self.passcode.set_passcode('4821')
        os.remove(self.passcode.PATH)
        self.assertFalse(self.passcode.is_set())
        self.assertFalse(self.passcode.unlocked(token))

    def test_passcode_file_stays_out_of_git_and_deploys(self):
        from pathlib import Path
        repo = Path(self.passcode.__file__).parent
        self.assertTrue(self.passcode.PATH.startswith('data' + os.sep))
        self.assertIn('data/', (repo / '.gitignore').read_text().splitlines())
        deploy = (repo / 'deploy.sh').read_text()
        self.assertIn("--exclude 'data/'", deploy)
        self.assertIn("--exclude 'data/passcode.json'", deploy)   # the backup copy too


class TestPasscodeGate(PasscodeCase):
    def _unlock(self, code='4821'):
        return self.client.post('/unlock', data={'passcode': code}, headers=self.json)

    def test_with_no_passcode_everything_works_as_before(self):
        with patch('web_interface.feed_pet', return_value=True) as feed:
            resp = self.client.post('/feed', data={'portion': 'small'}, headers=self.json)
        self.assertEqual(resp.status_code, 200)
        feed.assert_called_once()
        self.assertEqual(resp.get_json()['state']['lock'], {'set': False, 'unlocked': False})
        self.assertEqual(self._unlock().status_code, 400)   # nothing to unlock

    def test_every_write_is_refused_while_locked(self):
        self.passcode.set_passcode('4821')
        with patch('web_interface.feed_pet') as feed, patch('hopper.record_refill') as refill:
            for path, data in self._writes():
                with self.subTest(path=path):
                    resp = self.client.post(path, data=data, headers=self.json)
                    self.assertEqual(resp.status_code, 401)
                    self.assertTrue(resp.get_json()['locked'])
                    self.assertEqual(self.client.post(path, data=data).status_code, 401)   # plain form too
        feed.assert_not_called()
        refill.assert_not_called()
        self.assertFalse(os.path.exists('feeding_schedules.txt') and open('feeding_schedules.txt').read().strip())

    def test_the_test_above_covers_every_write_route(self):
        # A new POST route must be added to _writes(), so it can't ship ungated by accident
        posts = {str(r) for r in self.web.app.url_map.iter_rules() if 'POST' in r.methods}
        self.assertEqual(posts - {'/unlock', '/lock', '/passcode'}, {p for p, _ in self._writes()})

    def test_reading_stays_open_while_locked(self):
        self.passcode.set_passcode('4821')
        self.assertEqual(self.client.get('/').status_code, 200)
        state = self.client.get('/api/state').get_json()['data']
        self.assertEqual(state['lock'], {'set': True, 'unlocked': False})
        self.assertEqual(self.client.get('/api/day-detail/2026-11-14').status_code, 200)
        self.assertEqual(self.client.get('/camera/latest.jpg').status_code, 404)   # open; just no frame

    def test_nothing_about_the_passcode_reaches_the_page(self):
        token = self.passcode.set_passcode('4821')
        with open(self.passcode.PATH) as f:
            saved = json.load(f)
        for body in (self.client.get('/').get_data(as_text=True),
                     self.client.get('/api/state').get_data(as_text=True)):
            for secret in ('4821', token, saved['hash'], saved['salt'], *saved['sessions']):
                self.assertNotIn(secret, body)

    def test_right_passcode_unlocks_this_device(self):
        self.passcode.set_passcode('4821')
        resp = self._unlock()
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json()['state']['lock'], {'set': True, 'unlocked': True})
        cookie = resp.headers['Set-Cookie']
        self.assertIn('HttpOnly', cookie)
        self.assertIn('SameSite=Strict', cookie)
        self.assertIn('Max-Age=2592000', cookie)   # 30 days
        with patch('web_interface.feed_pet', return_value=True) as feed:
            self.assertEqual(self.client.post('/feed', data={'portion': 'small'}, headers=self.json).status_code, 200)
        feed.assert_called_once()
        # Another device, with no cookie, is still locked
        other = self.web.app.test_client()
        self.assertEqual(other.post('/feed', data={'portion': 'small'}, headers=self.json).status_code, 401)

    def test_cookie_is_secure_over_https(self):
        self.passcode.set_passcode('4821')
        resp = self.client.post('/unlock', data={'passcode': '4821'}, headers=self.json,
                                base_url='https://petfeedr.example.ts.net')
        self.assertIn('Secure', resp.headers['Set-Cookie'])

    def test_wrong_passcode_says_only_that(self):
        self.passcode.set_passcode('4821')
        with self.assertLogs('petfeedr', 'WARNING') as logs:
            near = self._unlock('4820')
            far = self._unlock('0000')
        self.assertEqual((near.status_code, far.status_code), (401, 401))
        self.assertEqual(near.get_json(), far.get_json())      # no hint of how close
        self.assertNotIn('Set-Cookie', near.headers)
        for record in logs.records:                            # the guess is never logged
            self.assertNotIn('4820', record.getMessage())
            self.assertNotIn('0000', record.getMessage())

    def test_too_many_wrong_tries_are_told_to_wait(self):
        self.passcode.set_passcode('4821')
        with self.assertLogs('petfeedr', 'WARNING'):
            for _ in range(4):
                self._unlock('0000')
            resp = self._unlock('0000')
            self.assertEqual(resp.status_code, 429)
            self.assertIn('wait 30s', resp.get_json()['message'])
            self.assertEqual(self._unlock('4821').status_code, 429)   # right, but still waiting

    def test_lock_ends_the_unlock_on_the_server(self):
        self.passcode.set_passcode('4821')
        token = self._unlock().headers['Set-Cookie'].split(';')[0].split('=', 1)[1]
        resp = self.client.post('/lock', headers=self.json)
        self.assertEqual(resp.get_json()['state']['lock'], {'set': True, 'unlocked': False})
        # A copy of the old cookie is dead too, not just cleared from this browser
        thief = self.web.app.test_client()
        thief.set_cookie(self.passcode.COOKIE, token)
        self.assertEqual(thief.post('/feed', data={'portion': 'small'}, headers=self.json).status_code, 401)

    def test_first_passcode_is_set_from_the_dashboard_and_unlocks_the_setter(self):
        mismatch = self.client.post('/passcode', data={'passcode': '4821', 'confirm': '4812'}, headers=self.json)
        self.assertEqual(mismatch.status_code, 400)
        short = self.client.post('/passcode', data={'passcode': '12', 'confirm': '12'}, headers=self.json)
        self.assertEqual(short.status_code, 400)
        self.assertFalse(self.passcode.is_set())
        with self.assertLogs('petfeedr', 'INFO') as logs:
            resp = self.client.post('/passcode', data={'passcode': '4821', 'confirm': '4821'}, headers=self.json)
        self.assertEqual(resp.get_json()['state']['lock'], {'set': True, 'unlocked': True})
        self.assertNotIn('4821', ' '.join(r.getMessage() for r in logs.records))
        with patch('web_interface.feed_pet', return_value=True):
            self.assertEqual(self.client.post('/feed', data={'portion': 'small'}, headers=self.json).status_code, 200)

    def test_changing_the_passcode_needs_an_unlocked_device(self):
        self.passcode.set_passcode('4821')
        stranger = self.web.app.test_client()
        resp = stranger.post('/passcode', data={'passcode': '0000', 'confirm': '0000'}, headers=self.json)
        self.assertEqual(resp.status_code, 401)
        self._unlock()
        other = self.web.app.test_client()
        other.post('/unlock', data={'passcode': '4821'}, headers=self.json)
        resp = self.client.post('/passcode', data={'passcode': '7777', 'confirm': '7777'}, headers=self.json)
        self.assertEqual(resp.status_code, 200)
        # The changer stays unlocked; every other device is locked out
        with patch('web_interface.feed_pet', return_value=True):
            self.assertEqual(self.client.post('/feed', data={'portion': 'small'}, headers=self.json).status_code, 200)
        self.assertEqual(other.post('/feed', data={'portion': 'small'}, headers=self.json).status_code, 401)

    def test_cross_site_and_unknown_host_are_refused_before_the_passcode_is_looked_at(self):
        self.passcode.set_passcode('4821')
        for path in ('/unlock', '/lock', '/passcode'):
            data = {'passcode': '4821', 'confirm': '4821'}
            with self.subTest(path=path), self.assertLogs('petfeedr', 'WARNING'):
                cross = self.client.post(path, data=data, headers={**self.json, 'Origin': 'http://evil.example'})
                self.assertEqual(cross.status_code, 403)
                rebound = self.client.post(path, data=data, headers={**self.json, 'Host': 'evil.example:5000'})
                self.assertEqual(rebound.status_code, 421)
        # Five refused cross-site tries used none of the free guesses
        self.assertEqual(self.passcode._failures, 0)

    def test_scheduled_feeds_and_grazes_need_no_unlock(self):
        self.passcode.set_passcode('4821')
        from pathlib import Path
        repo = Path(self.passcode.__file__).parent
        # The feed path never looks at the passcode: nothing to unlock at 4 AM
        for module in ('feeder_core.py', 'servo_controller.py', 'PetFeedr.py', 'hopper.py', 'manual_limit.py'):
            self.assertNotIn('passcode', (repo / module).read_text(), module)
        with patch('feeder_core.notify.send'):
            self.assertTrue(feeder_core.feed_pet(portion='small', source='scheduled'))

    def test_deploy_smoke_only_reads(self):
        from pathlib import Path
        repo = Path(self.passcode.__file__).parent
        for script in ('ship.sh', 'ops/check_live.py'):
            text = (repo / script).read_text()
            self.assertNotIn('-X POST', text, script)
            self.assertNotIn('--data', text, script)


class TestShipWaitsForCI(unittest.TestCase):
    """ship.sh's wait_for_ci, run against a stand-in `gh` on PATH."""

    def _run(self, checks_appear_after):
        import re, subprocess, tempfile
        here = os.path.dirname(os.path.abspath(__file__))
        with open(os.path.join(here, 'ship.sh')) as f:
            fn = re.search(r'^wait_for_ci\(\) \{.*?^\}', f.read(), re.S | re.M).group(0)
        import shutil
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp)
        gh = os.path.join(tmp, 'gh')
        with open(gh, 'w') as f:
            # Reports 0 checks until called N times, like a PR whose CI run hasn't registered
            f.write(f'''#!/bin/bash
calls=$(( $(cat "{tmp}/calls" 2>/dev/null || echo 0) + 1 )); echo $calls > "{tmp}/calls"
ready=$([ $calls -gt {checks_appear_after} ] && echo 1 || echo 0)
case "$*" in
  *--watch*) [ $ready = 1 ] || {{ echo "no checks reported" >&2; exit 1; }}; echo watched;;
  *) echo $ready;;
esac
''')
        os.chmod(gh, 0o700)
        env = {**os.environ, 'PATH': tmp + os.pathsep + os.environ['PATH'],
               'CI_POLL_SEC': '0', 'CI_POLL_TRIES': '5'}
        return subprocess.run(['bash', '-c', fn + '\nwait_for_ci kibble'],
                              env=env, capture_output=True, text=True)

    def test_waits_for_a_late_ci_run_then_watches_it(self):
        result = self._run(checks_appear_after=2)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('watched', result.stdout)

    def test_gives_up_when_no_ci_run_ever_appears(self):
        result = self._run(checks_appear_after=99)
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn('watched', result.stdout)
        self.assertIn('no CI run appeared', result.stderr)


def _private_terms(root):
    """Owner-specific terms (one regex per line) from the PRIVATE_TERMS env
    var (CI secret) or a gitignored .private-terms file. Never in the repo:
    a list of what to hide would itself say it."""
    text = os.environ.get('PRIVATE_TERMS', '')
    path = os.path.join(root, '.private-terms')
    if not text and os.path.exists(path):
        with open(path) as f:
            text = f.read()
    return [line.strip() for line in text.splitlines() if line.strip() and not line.startswith('#')]


SKIP_DIRS = {'.git', '.venv', 'venv', '__pycache__', 'data'}
TEXT_SUFFIXES = {'.py', '.sh', '.md', '.txt', '.html', '.css', '.js', '.json', '.yml', '.yaml', '.svg', ''}


def find_personal_markers(root, private_terms=None):
    """(path, match) for each email address, home path, tailnet host or
    private term in the repo's text files. The repo is public; the owner's
    own setup lives outside it."""
    import re
    shapes = [
        # A real mailbox; user@host deploy targets (pi@petfeedr.local) and
        # example domains are fine
        re.compile(r'\b[\w.+-]+@(?!example\.)[\w-]+\.(?:com|net|org|me|io|dev|city|co|us)\b'),
        re.compile(r'/Users/[a-z]\w*'),
        re.compile(r'/home/(?!pi\b|<)[a-z]\w*'),
        re.compile(r'\b[a-z0-9-]+\.(?!example\.|tail0000\.)[a-z0-9-]+\.ts\.net\b'),
    ]
    terms = _private_terms(root) if private_terms is None else private_terms
    shapes += [re.compile(t, re.I) for t in terms]
    hits = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
        for name in filenames:
            path = os.path.join(dirpath, name)
            if (os.path.splitext(name)[1] not in TEXT_SUFFIXES or name.endswith('.env')
                    or name == '.private-terms'):
                continue
            try:
                with open(path, encoding='utf-8') as f:
                    text = f.read()
            except UnicodeDecodeError:
                continue
            rel = os.path.relpath(path, root)
            for shape in shapes:
                hits += [(rel, m.group(0)) for m in shape.finditer(text)]
    return hits


class TestNoPersonalSetup(unittest.TestCase):
    def test_repo_names_no_personal_address_path_or_host(self):
        root = os.path.dirname(os.path.abspath(__file__))
        self.assertEqual(find_personal_markers(root), [])

    def test_scan_catches_planted_markers(self):
        # Breaker: every shape, and a private term, must be seen
        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, 'deploy.sh'), 'w') as f:
                # Fake values, split so this file doesn't match its own scan
                f.write('# alice.smith@' + 'gmail.com\nrsync /Us' + 'ers/alice/x /ho' + 'me/alice/y\n'
                        'ssh feeder.tail' + '1234.ts.net\nZebraCorp\n')
            found = [m for _, m in find_personal_markers(tmp, private_terms=['zebracorp'])]
            self.assertEqual(len(found), 5, found)

    def test_scan_allows_generic_examples(self):
        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, 'README.md'), 'w') as f:
                f.write('PI_HOST=pi@petfeedr.local /home/pi/PetFeedr /home/<user>/x '
                        'a@example.com petfeedr.example.ts.net\n')
            self.assertEqual(find_personal_markers(tmp, private_terms=[]), [])


class TestBowlHistory(CameraCase):
    """The day view behind the history timeline: frames, feeds, bowl readings."""

    def setUp(self):
        super().setUp()
        import web_interface
        import bowl_history
        self.history = bowl_history
        self.client = web_interface.app.test_client()
        self.today = date.today()
        self.day = self.today.isoformat()
        d = self.day
        os.makedirs(self.camera.FRAMES_DIR)
        for name in (f'{d}T082500.jpg', f'{d}T083000.jpg', f'{d}T090000.jpg',
                     f'{(self.today - timedelta(days=1)).isoformat()}T120000.jpg',
                     f'{d}T083000.jpg.part', 'notes.txt'):
            with open(os.path.join(self.camera.FRAMES_DIR, name), 'wb') as f:
                f.write(b'\xff\xd8 ' + name.encode())
        t = datetime.fromisoformat(f'{d}T08:30:01').timestamp()
        self.camera.save_clip(f'{d}T083001', [(t - 1, b'\xff\xd8 a'), (t, b'\xff\xd8 b')], t)
        self.events = [
            {'ts': f'{d}T08:30:01', 'event': 'dispense', 'portion': 'small', 'source': 'scheduled',
             'duration_s': 5, 'scheduled_for': '08:30'},
            {'ts': f'{d}T12:00:00', 'event': 'missed', 'portion': 'small', 'scheduled_for': '12:00'},
            {'ts': f'{d}T13:00:00', 'event': 'refill', 'remaining_pct': 10},      # not a feed
            {'ts': f'{(self.today - timedelta(days=1)).isoformat()}T08:30:01', 'event': 'dispense'},
        ]
        self._write_events(self.events)
        self.readings = [
            {'ts': f'{d}T08:25:00', 'kind': 'frame', 'frame': f'{d}T082500.jpg', 'view': 'clear', 'bowl': 'empty'},
            {'ts': f'{d}T08:30:00', 'kind': 'frame', 'frame': f'{d}T083000.jpg', 'view': 'dark', 'bowl': 'unknown'},
            {'ts': f'{d}T08:30:01', 'kind': 'before', 'feed': f'{d}T083001',
             'frame': f'clips/{d}T083001/000.jpg', 'view': 'clear', 'bowl': 'empty'},
            {'ts': f'{d}T09:00:00', 'kind': 'after', 'feed': f'{d}T083001',
             'frame': f'{d}T090000.jpg', 'view': 'clear', 'bowl': 'food'},
            {'ts': f'{d}T10:00:00', 'kind': 'camera', 'view': 'blocked', 'alert': 'sent'},
            {'ts': f'{d}T10:05:00<b>', 'kind': 'camera', 'view': 'dark', 'alert': 'sent'},   # odd ts: dropped
        ]
        self._write_readings(self.readings)

    def _write_events(self, rows):
        with open('feeding_events.jsonl', 'w') as f:
            f.write(''.join(json.dumps(r) + '\n' for r in rows))

    def _write_readings(self, rows, extra=''):
        os.makedirs('data', exist_ok=True)
        with open(self.history.bowl_watch.READINGS_FILE, 'w') as f:
            f.write(''.join(json.dumps(r) + '\n' for r in rows) + extra)

    def _day(self, date_str=None):
        return self.client.get(f'/api/camera/day/{date_str or self.day}')

    def test_a_day_has_its_frames_feeds_and_readings(self):
        resp = self._day()
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()['data']
        d = self.day
        self.assertEqual(data['frames'], [f'{d}T082500.jpg', f'{d}T083000.jpg', f'{d}T090000.jpg'])
        self.assertEqual([f['event'] for f in data['feeds']], ['dispense', 'missed'])
        meal = data['feeds'][0]
        self.assertEqual(meal['clip'], {'id': f'{d}T083001', 'frames': 2, 'landed': 1})
        self.assertEqual(meal['before'], {'view': 'clear', 'bowl': 'empty',
                                          'picture': {'clip': f'{d}T083001', 'index': 0}})
        self.assertEqual(meal['after'], {'view': 'clear', 'bowl': 'food',
                                         'picture': {'frame': f'{d}T090000.jpg'}})
        self.assertIsNone(data['feeds'][1]['clip'])
        self.assertEqual([r['view'] for r in data['frame_readings']], ['clear', 'dark'])
        self.assertEqual(data['camera_alerts'], [{'ts': f'{d}T10:00:00', 'view': 'blocked'}])

    def test_a_late_feeds_after_reading_the_next_day_still_matches(self):
        yesterday = (self.today - timedelta(days=1)).isoformat()
        self._write_events([{'ts': f'{yesterday}T23:50:00', 'event': 'dispense', 'duration_s': 5}])
        self._write_readings([{'ts': f'{self.day}T00:20:00', 'kind': 'after', 'feed': f'{yesterday}T235000',
                               'frame': f'{self.day}T002000.jpg', 'view': 'clear', 'bowl': 'empty'}])
        feed = self._day(yesterday).get_json()['data']['feeds'][0]
        self.assertEqual(feed['after']['bowl'], 'empty')

    def test_bad_or_out_of_range_dates_are_a_400(self):
        for bad in ('yesterday', '2026-13-01', '2026-02-30', '2026-1-1', ' ' + self.day,
                    (self.today + timedelta(days=1)).isoformat(),
                    (self.today - timedelta(days=7)).isoformat(), 'x' * 300):
            with self.subTest(bad=bad):
                self.assertEqual(self._day(bad).status_code, 400)
        self.assertIsNone(self.history.parse_day(self.day + '\n'))
        self.assertEqual(self._day((self.today - timedelta(days=6)).isoformat()).status_code, 200)

    def test_torn_or_odd_lines_are_skipped_not_a_500(self):
        d = self.day
        odd = [
            {'ts': f'{d}T08:35:00', 'kind': 'frame', 'frame': '../../feeding_schedules.txt', 'view': 'clear'},
            {'ts': f'{d}T08:40:00', 'kind': 'frame', 'frame': f'{d}T084000.jpg', 'view': '<b>x</b>', 'bowl': 7},
            {'ts': 12, 'kind': 'frame', 'frame': f'{d}T084500.jpg'},
            ['not', 'a', 'dict'],
            {'ts': f'{d}T08:30:01', 'kind': 'before', 'feed': f'{d}T083001',
             'frame': '/etc/passwd', 'view': 'clear', 'bowl': 'empty'},
        ]
        self._write_readings(odd, extra='{"ts": "' + d + 'T09:0')     # torn by a power cut
        self._write_events(self.events + [
            'not json', {'ts': 'garbage', 'event': 'dispense'}, {'event': 'dispense'},
            {'ts': f'{d}T14:00:00', 'event': 'dispense', 'portion': {'nested': True}, 'pulse': True},
        ])
        with open('feeding_events.jsonl', 'a') as f:
            f.write('{"ts": "' + d + 'T15:0\n')
        with self.assertLogs('petfeedr', 'WARNING'):     # read_all says it skipped lines
            resp = self._day()
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()['data']
        self.assertEqual(data['frame_readings'], [{'frame': f'{d}T084000.jpg', 'view': 'unknown', 'bowl': 'unknown'}])
        self.assertIsNone(data['feeds'][0]['before']['picture'])
        odd_feed = data['feeds'][-1]
        self.assertEqual((odd_feed['ts'], odd_feed['portion'], odd_feed['pulse']), (f'{d}T14:00:00', None, None))

    def test_no_readings_file_or_journal_is_an_empty_day(self):
        os.remove(self.history.bowl_watch.READINGS_FILE)
        os.remove('feeding_events.jsonl')
        data = self._day().get_json()['data']
        self.assertEqual((data['feeds'], data['frame_readings'], data['camera_alerts']), ([], [], []))

    def test_a_dev_boxs_simulated_feeds_never_show_on_a_real_feeder(self):
        self._write_events([{**self.events[0], 'sim': True}])
        with patch.object(self.history, 'SIMULATION_MODE', False):
            self.assertEqual(self._day().get_json()['data']['feeds'], [])
        with patch.object(self.history, 'SIMULATION_MODE', True):
            self.assertEqual(len(self._day().get_json()['data']['feeds']), 1)

    def test_serves_a_saved_frame_by_its_exact_listed_name(self):
        name = f'{self.day}T083000.jpg'
        resp = self.client.get(f'/camera/frame/{name}')
        self.assertEqual((resp.status_code, resp.mimetype, resp.data),
                         (200, 'image/jpeg', b'\xff\xd8 ' + name.encode()))
        self.assertIn('private', resp.headers['Cache-Control'])
        resp.close()

    def test_only_a_listed_frame_name_reaches_a_file(self):
        with open('feeding_schedules.txt', 'w') as f:
            f.write("08:00,small\n")
        d = self.day
        for path in (f'/camera/frame/{d}T083000.jpg.part',
                     f'/camera/frame/{d}T083100.jpg',                 # shaped right, no such file
                     '/camera/frame/notes.txt',
                     '/camera/frame/..%2f..%2ffeeding_schedules.txt',
                     '/camera/frame/../../feeding_schedules.txt',
                     '/camera/frame/%2e%2e%2ffeeding_schedules.txt',
                     f'/camera/frame/{d}T083000.jpg%00',
                     '/camera/frame/'):
            self.assertEqual(self.client.get(path).status_code, 404, path)
        self.assertIsNone(self.camera.saved_frame_path(f'{d}T083000.jpg\n'))
        self.assertIsNone(self.camera.saved_frame_path(None))

    def test_routes_are_read_only_and_host_checked(self):
        self.assertEqual(self.client.post(f'/camera/frame/{self.day}T083000.jpg').status_code, 405)
        self.assertEqual(self.client.post(f'/api/camera/day/{self.day}').status_code, 405)
        resp = self.client.get(f'/api/camera/day/{self.day}', headers={'Host': 'evil.example:5000'})
        self.assertEqual(resp.status_code, 421)


class TestFramePreviews(CameraCase):
    """The small copy of each frame the timeline shows while it's dragged."""

    def setUp(self):
        import camera
        self._real_shrink = camera.shrink   # CameraCase swaps in a fake
        super().setUp()
        import web_interface
        self.client = web_interface.app.test_client()
        self.now = datetime(2026, 11, 14, 12, 0, 0)

    def test_each_shot_saves_a_preview_beside_its_frame(self):
        with self._cameras(FakeCamera()):
            self.assertFalse(self.camera.snap(False, self.now))
        name = '2026-11-14T120000.jpg'
        self.assertEqual(self.camera.frame_names(), [name])
        self.assertEqual(self.camera.preview_names(), [name])
        with open(os.path.join(self.camera.PREVIEWS_DIR, name), 'rb') as f:
            self.assertEqual(f.read(), b'\xff\xd8 small')
        self.assertEqual([n for n in os.listdir(self.camera.PREVIEWS_DIR) if n.endswith('.part')], [])

    def test_a_preview_that_fails_never_stops_the_frame_and_logs_once(self):
        with patch.object(self.camera, 'shrink', side_effect=self.camera.PreviewError("ffmpeg gave no preview")), \
                self._cameras(FakeCamera()), self.assertLogs('petfeedr', 'INFO') as logs:
            for minute in (0, 5, 10):
                self.assertFalse(self.camera.snap(False, self.now + timedelta(minutes=minute)))
        self.assertEqual(len(self.camera.frame_names()), 3)
        self.assertEqual(self.camera.preview_names(), [])
        self.assertEqual(sum('preview not made' in line for line in logs.output), 1)
        # The bowl reading still ran for every frame
        self.assertEqual(self.camera.bowl_watch.WATCH.frame_saved.call_count, 3)
        # A crash in the preview code is caught the same way
        with patch.object(self.camera, 'shrink', side_effect=RuntimeError("bug")):
            self.assertFalse(self.camera._preview_quietly('2026-11-14T121500.jpg', b'x'))
        with self.assertLogs('petfeedr', 'INFO') as logs:
            self.assertTrue(self.camera._preview_quietly('2026-11-14T122000.jpg', b'x'))
        self.assertIn('being made again', logs.output[0])

    def test_previews_are_pruned_with_their_frames(self):
        old = self._frame(self.now - timedelta(days=14, minutes=1))
        kept = self._frame(self.now - timedelta(days=13))
        for path in (old, kept):
            self.camera.save_preview(os.path.basename(path), b'jpeg')
        with open(os.path.join(self.camera.PREVIEWS_DIR, 'notes.txt'), 'w') as f:
            f.write("not a preview")
        self.camera.prune(self.now)
        self.assertEqual(self.camera.preview_names(), [os.path.basename(kept)])
        self.assertTrue(os.path.exists(os.path.join(self.camera.PREVIEWS_DIR, 'notes.txt')))

    def test_save_preview_takes_only_a_frame_name(self):
        for name in ('../feeding_schedules.txt', 'x.jpg', '2026-11-14T120000.jpg/../../a'):
            with self.assertRaises(self.camera.PreviewError):
                self.camera.save_preview(name, b'jpeg')
        self.assertFalse(os.path.exists(self.camera.PREVIEWS_DIR))

    def test_serves_a_preview_only_for_a_listed_frame_that_has_one(self):
        with_preview = os.path.basename(self._frame(self.now))
        without = os.path.basename(self._frame(self.now + timedelta(minutes=5)))
        self.camera.save_preview(with_preview, b'jpeg')
        # A preview whose frame is gone (pruned between listings) isn't served
        orphan = '2026-11-14T113000.jpg'
        self.camera.save_preview(orphan, b'jpeg')
        resp = self.client.get(f'/camera/preview/{with_preview}')
        self.assertEqual((resp.status_code, resp.mimetype, resp.data), (200, 'image/jpeg', b'\xff\xd8 small'))
        self.assertIn('private', resp.headers['Cache-Control'])
        resp.close()
        with open('feeding_schedules.txt', 'w') as f:
            f.write("08:00,small\n")
        for path in (f'/camera/preview/{without}', f'/camera/preview/{orphan}',
                     f'/camera/preview/{with_preview}.part',
                     '/camera/preview/..%2f..%2ffeeding_schedules.txt',
                     '/camera/preview/../../feeding_schedules.txt',
                     '/camera/preview/'):
            self.assertEqual(self.client.get(path).status_code, 404, path)
        self.assertEqual(self.client.post(f'/camera/preview/{with_preview}').status_code, 405)

    def test_serving_a_preview_writes_nothing(self):
        name = os.path.basename(self._frame(self.now))
        missing = os.path.basename(self._frame(self.now + timedelta(minutes=5)))
        self.camera.save_preview(name, b'jpeg')
        self.camera.shrink.reset_mock()
        before = sorted(os.listdir('.')), self.camera.preview_names()
        resp = self.client.get(f'/camera/preview/{name}')
        self.assertEqual(resp.status_code, 200)
        resp.close()
        # A frame with no preview gets a 404, never one made on the spot
        self.assertEqual(self.client.get(f'/camera/preview/{missing}').status_code, 404)
        self.assertEqual((sorted(os.listdir('.')), self.camera.preview_names()), before)
        self.camera.shrink.assert_not_called()

    def test_the_day_view_lists_which_frames_have_previews(self):
        import bowl_history
        a = os.path.basename(self._frame(datetime.combine(date.today(), datetime.min.time()) + timedelta(hours=8)))
        b = os.path.basename(self._frame(datetime.combine(date.today(), datetime.min.time()) + timedelta(hours=9)))
        self.camera.save_preview(b, b'jpeg')
        view = bowl_history.day_view(date.today())
        self.assertEqual((view['frames'], view['previews']), ([a, b], [b]))

    def test_backfill_makes_missing_previews_once(self):
        frames = [os.path.basename(self._frame(self.now + timedelta(minutes=m))) for m in (0, 5, 10)]
        self.camera.save_preview(frames[0], b'jpeg')
        self.camera.shrink.reset_mock()
        self.assertEqual(self.camera.backfill_previews(), (2, 0))
        self.assertEqual(self.camera.shrink.call_count, 2)
        self.assertEqual(self.camera.preview_names(), frames)
        self.assertEqual(self.camera.backfill_previews(), (0, 0))   # second run: nothing to do
        self.assertEqual(self.camera.shrink.call_count, 2)
        # Frames are only read, never changed
        for name in frames:
            with open(os.path.join(self.camera.FRAMES_DIR, name), 'rb') as f:
                self.assertEqual(f.read(), JPEG)

    def test_backfill_counts_a_frame_it_cannot_shrink_and_carries_on(self):
        frames = [os.path.basename(self._frame(self.now + timedelta(minutes=m))) for m in (0, 5)]
        calls = iter([self.camera.PreviewError("ffmpeg gave no preview"), b'\xff\xd8 small'])

        def shrink(jpeg):
            nxt = next(calls)
            if isinstance(nxt, Exception):
                raise nxt
            return nxt

        with patch.object(self.camera, 'shrink', side_effect=shrink), self.assertLogs('petfeedr', 'WARNING'):
            self.assertEqual(self.camera.backfill_previews(), (1, 1))
        self.assertEqual(self.camera.preview_names(), [frames[1]])

    @unittest.skipUnless(shutil.which('ffmpeg'), 'ffmpeg not installed')
    def test_shrink_makes_a_small_jpeg_with_real_ffmpeg(self):
        big = subprocess.run(['ffmpeg', '-loglevel', 'error', '-f', 'lavfi', '-i', 'testsrc=size=1280x720',
                              '-frames:v', '1', '-f', 'mjpeg', '-'], capture_output=True, check=True).stdout
        small = self._real_shrink(big)
        self.assertTrue(small.startswith(b'\xff\xd8'))
        self.assertLess(len(small), len(big) / 3)
        probe = subprocess.run(['ffprobe', '-loglevel', 'error', '-show_entries', 'stream=width,height',
                                '-of', 'csv=p=0', '-'], input=small, capture_output=True, check=True).stdout
        self.assertEqual(probe.decode().strip(), '320,180')
        with self.assertRaises(self.camera.PreviewError):
            self._real_shrink(b'not a jpeg')


class TestCameraHistoryGate(PasscodeCase):
    """Past pictures, clips and bowl readings need the unlock; the latest picture doesn't."""

    def _private_urls(self):
        today = date.today().isoformat()
        # The first two answer 200 once unlocked; the rest 404 (no such file)
        return [f'/api/camera/day/{today}', f'/api/camera/reel?end={today}T000000',
                f'/camera/frame/{today}T083000.jpg',
                '/camera/clips/2026-11-15T153001/0.jpg', f'/camera/preview/{today}T083000.jpg']

    def test_with_no_passcode_the_history_is_open(self):
        self.assertEqual(self.client.get(f'/api/camera/day/{date.today().isoformat()}').status_code, 200)

    def test_history_is_refused_while_locked(self):
        self.passcode.set_passcode('4821')
        for url in self._private_urls():
            with self.subTest(url=url):
                resp = self.client.get(url, headers=self.json)
                self.assertEqual(resp.status_code, 401)
                self.assertTrue(resp.get_json()['locked'])
                self.assertEqual(self.client.get(url).status_code, 401)           # an <img> request
                self.assertEqual(self.client.head(url).status_code, 401)
        self.assertEqual(self.client.get('/camera/latest.jpg').status_code, 404)   # open; just no frame

    def test_unlocked_device_sees_the_history(self):
        self.passcode.set_passcode('4821')
        self.assertEqual(self.client.post('/unlock', data={'passcode': '4821'}, headers=self.json).status_code, 200)
        for url in self._private_urls()[:2]:
            self.assertEqual(self.client.get(url).status_code, 200)
        for url in self._private_urls()[2:]:
            self.assertEqual(self.client.get(url).status_code, 404)   # through the gate; no such file

    def test_a_doubled_slash_or_odd_spelling_is_still_gated(self):
        self.passcode.set_passcode('4821')
        today = date.today().isoformat()
        for url in (f'/camera//frame/{today}T083000.jpg', f'/api/camera//day/{today}',
                    '/camera/clips//2026-11-15T153001/0.jpg', '/camera/latest.jpg/../frame/x.jpg'):
            self.assertIn(self.client.get(url).status_code, (401, 404), url)
            self.assertNotEqual(self.client.get(url).status_code, 200, url)

    def test_every_camera_read_route_is_gated_but_the_latest_picture(self):
        # A new /camera/ or /api/camera/ route starts locked; going open takes
        # an edit to lock_routes._OPEN_CAMERA_READS, which this test pins
        import lock_routes
        self.assertEqual(lock_routes._OPEN_CAMERA_READS, {'/camera/latest.jpg'})
        self.passcode.set_passcode('4821')
        camera_rules = [r for r in self.web.app.url_map.iter_rules()
                        if r.rule.startswith(('/camera', '/api/camera')) and 'GET' in r.methods]
        self.assertGreaterEqual(len(camera_rules), 4)
        for rule in camera_rules:
            values = {a: 0 if 'int' in type(rule._converters[a]).__name__.lower() else 'x'
                      for a in rule.arguments}
            with self.web.app.test_request_context():
                from flask import url_for
                url = url_for(rule.endpoint, **values)
            status = self.client.get(url).status_code
            if rule.rule == '/camera/latest.jpg':
                self.assertNotEqual(status, 401, url)
            else:
                self.assertEqual(status, 401, url)


class TestHistoryModelJS(unittest.TestCase):
    """The bowl history's front-end arithmetic has node:test tests
    (test_history.mjs); this runs them, so one unittest run covers both."""

    def test_node_tests_pass(self):
        import shutil
        import subprocess
        node = shutil.which('node')
        if not node:
            # CI must run them; a box without node (the Pi) skips
            if os.environ.get('CI'):
                self.fail('node is not installed on CI')
            self.skipTest('node not installed')
        here = os.path.dirname(os.path.abspath(__file__))
        run = subprocess.run([node, '--test', 'test_history.mjs'], cwd=here,
                             capture_output=True, text=True, timeout=60)
        self.assertEqual(run.returncode, 0, run.stdout[-3000:] + run.stderr[-2000:])


class TestSizePies(TempCwd):
    """Each size shows a pie of its thirds beside its name (static/js/pie.js)."""

    HERE = os.path.dirname(os.path.abspath(__file__))

    def test_node_tests_pass(self):
        import shutil
        import subprocess
        node = shutil.which('node')
        if not node:
            if os.environ.get('CI'):
                self.fail('node is not installed on CI')
            self.skipTest('node not installed')
        run = subprocess.run([node, '--test', 'test_pie.mjs'], cwd=self.HERE,
                             capture_output=True, text=True, timeout=60)
        self.assertEqual(run.returncode, 0, run.stdout[-3000:] + run.stderr[-2000:])

    def test_every_size_picker_draws_the_pie_and_keeps_its_words(self):
        with open(os.path.join(self.HERE, 'static/js/cards/feed.js')) as f:
            feed = f.read()
        # One builder makes the buttons for the feed card and the schedule editor
        self.assertIn('trusted(pieSvg(p.cups))', feed)
        self.assertIn('<span class="sr-only">${p.label}, ${p.desc}</span>', feed)
        with open(os.path.join(self.HERE, 'static/js/cards/sheet.js')) as f:
            sheet = f.read()
        self.assertEqual(sheet.count('portionRadios(portions,'), 2)  # each row, and the add form
        with open(os.path.join(self.HERE, 'static/styles.css')) as f:
            self.assertIn('.size-pie {', f.read())

    def test_the_page_loads_the_pie_module_and_keeps_it_offline(self):
        import web_interface
        client = web_interface.app.test_client()
        self.assertIn('/static/js/pie.js', client.get('/').get_data(as_text=True))
        self.assertIn("'/static/js/pie.js'", client.get('/sw.js').get_data(as_text=True))
        self.assertEqual(client.get('/static/js/pie.js').status_code, 200)

    def test_sizes_reach_the_page_with_the_amounts_the_pies_read(self):
        import web_interface
        portions = _api_state(web_interface)['portions']
        self.assertEqual([round(p['cups'] * 3) for p in portions], [1, 2, 3])
        self.assertEqual([(p['label'], p['desc']) for p in portions],
                         [('Small', '~1/3 cup'), ('Medium', '~2/3 cup'), ('Large', '~1 cup')])


class TestHistoryDialogKeepsItsSize(unittest.TestCase):
    """Dragging the bowl history must never resize the dialog: content that
    comes and goes with the slider sits in fixed-height slots. Pins those
    rules (and that the panel is never hidden), so a later edit can't
    quietly bring the jumping back."""

    def setUp(self):
        here = os.path.dirname(os.path.abspath(__file__))
        with open(os.path.join(here, 'static/styles.css')) as f:
            self.css = f.read()
        with open(os.path.join(here, 'templates/index.html')) as f:
            self.page = f.read()
        with open(os.path.join(here, 'static/js/cards/history.js')) as f:
            self.js = f.read()

    def _rule(self, selector):
        import re
        m = re.search(re.escape(selector) + r'\s*\{([^}]*)\}', self.css)
        self.assertIsNotNone(m, selector)
        return m.group(1)

    def test_each_slot_has_a_fixed_height(self):
        self.assertIn('height: 2.8em', self._rule('.history-feed-text'))
        self.assertIn('-webkit-line-clamp: 2', self._rule('.history-feed-text'))
        self.assertIn('height: 44px', self._rule('.history-feed-actions'))
        self.assertIn('flex-wrap: nowrap', self._rule('.history-feed-actions'))
        self.assertIn('height: 1.4em', self._rule('.history-status'))
        self.assertIn('white-space: nowrap', self._rule('.history-status'))

    def test_the_feed_panel_is_never_hidden(self):
        self.assertIn('<div class="history-feed" id="history-feed">', self.page)
        self.assertNotIn("$('#history-feed').hidden", self.js)
