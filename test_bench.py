"""Tests for bench_dispense.py. Off a Pi the motor is the simulation stub."""

import json
import os
import random
import tempfile
import unittest
from datetime import datetime
from unittest.mock import MagicMock, patch

import bench_dispense as bench


def _schedule(day, *entries):
    return {'date': day, 'schedule': [
        {'actual_time': t, 'graze': graze} for t, graze in entries]}


class TestPatterns(unittest.TestCase):
    def test_patterns_keep_the_step_counts_weighed_on_12_16(self):
        # A record of what was weighed: it doesn't follow the feeder's sizes
        import servo_controller
        self.assertEqual(bench.PATTERNS['current'][0], [('backward', 40), ('forward', 140)])
        self.assertEqual(bench.PATTERNS['wide-rock'][0], [('backward', 100), ('forward', 200)])
        self.assertEqual(bench.PATTERNS['slow'], ([('backward', 40), ('forward', 140)], 0.004))
        self.assertEqual(bench.PATTERNS['double-rock'][0],
                         [('backward', 40), ('forward', 40), ('backward', 40), ('forward', 140)])
        self.assertNotEqual(bench.PATTERNS['current'][0],
                            [('backward', servo_controller.SWING_BACK_STEPS),
                             ('forward', servo_controller.SWING_FORWARD_STEPS)])

    def test_every_pattern_turns_the_wheel_as_far_as_one_small(self):
        for name in bench.PATTERNS:
            self.assertEqual(bench.net_steps(name), bench.NET_STEPS, name)

    def test_no_pattern_changes_the_step_mode(self):
        # The HAT's DIP switches set the step mode; a pattern that asked for
        # another one in software would turn the wheel a different distance
        motor = MagicMock()
        with patch.object(bench, '_motor', return_value=motor), patch.object(bench.time, 'sleep'):
            for name in bench.PATTERNS:
                bench.run_pattern(name)
        motor.SetMicroStep.assert_not_called()
        self.assertEqual(motor.Stop.call_count, len(bench.PATTERNS))

    def test_plan_gives_each_pattern_its_runs_spread_across_blocks(self):
        runs = bench.plan_runs(random.Random(1))
        self.assertEqual(len(runs), len(bench.PATTERNS) * bench.RUNS_PER_PATTERN)
        size = len(bench.PATTERNS)
        for start in range(0, len(runs), size):
            block = {r['pattern'] for r in runs[start:start + size]}
            self.assertEqual(block, set(bench.PATTERNS))


class TestFeedGuard(unittest.TestCase):
    now = datetime(2026, 12, 16, 14, 0)
    day = '2026-12-16'

    def test_clear_when_nothing_is_near(self):
        data = _schedule(self.day, ('10:30', True), ('17:00', True), ('12:00', False))
        self.assertIsNone(bench.feed_nearby(self.now, data))

    def test_busy_just_before_and_after_a_plain_feed(self):
        self.assertEqual(bench.feed_nearby(self.now, _schedule(self.day, ('14:02', False))), '14:02')
        self.assertEqual(bench.feed_nearby(self.now, _schedule(self.day, ('13:58', False))), '13:58')
        self.assertIsNone(bench.feed_nearby(self.now, _schedule(self.day, ('13:50', False))))

    def test_busy_for_a_whole_graze(self):
        # 13:35 graze runs to 14:05: its last pulse is still to come
        self.assertEqual(bench.feed_nearby(self.now, _schedule(self.day, ('13:35', True))),
                         '13:35 (graze)')
        self.assertIsNone(bench.feed_nearby(self.now, _schedule(self.day, ('13:20', True))))

    def test_a_stale_schedule_is_refused_not_trusted(self):
        with self.assertRaises(bench.BenchError):
            bench.feed_nearby(self.now, _schedule('2026-12-15'))


class TestSession(unittest.TestCase):
    """Runs in a scratch folder with the motor call replaced by a counter."""

    now = datetime(2026, 12, 16, 14, 0)

    def setUp(self):
        self._olddir = os.getcwd()
        self._tmp = tempfile.TemporaryDirectory()
        os.chdir(self._tmp.name)
        self.write_schedule(('17:00', True))
        patcher = patch.object(bench, 'run_pattern', return_value=0.5)
        self.motor = patcher.start()
        self.addCleanup(patcher.stop)
        bench.cmd_plan(seed=7)

    def tearDown(self):
        os.chdir(self._olddir)
        self._tmp.cleanup()

    def write_schedule(self, *entries):
        with open(bench.TODAYS_SCHEDULE_FILE, 'w') as f:
            json.dump(_schedule('2026-12-16', *entries), f)

    def test_next_fires_runs_in_planned_order(self):
        planned = [r['pattern'] for r in bench.load_session()['runs']]
        bench.cmd_next(self.now)
        bench.cmd_next(self.now)
        self.assertEqual([c.args[0] for c in self.motor.call_args_list], planned[:2])
        self.assertEqual(len(bench.unweighed(bench.load_session())), 2)

    def test_next_refuses_near_a_feed_and_the_motor_stays_still(self):
        self.write_schedule(('14:01', False))
        with self.assertRaises(bench.BenchError):
            bench.cmd_next(self.now)
        self.motor.assert_not_called()
        self.assertEqual(bench.unweighed(bench.load_session()), [])

    def test_a_full_round_must_be_weighed_before_the_next_run(self):
        for _ in range(bench.BAGS):
            bench.cmd_next(self.now)
        with self.assertRaises(bench.BenchError):
            bench.cmd_next(self.now)
        self.assertEqual(self.motor.call_count, bench.BAGS)

    def test_a_motor_error_voids_the_run_instead_of_repeating_it(self):
        self.motor.side_effect = RuntimeError('driver fault')
        with self.assertRaises(RuntimeError):
            bench.cmd_next(self.now)
        first = bench.load_session()['runs'][0]
        self.assertEqual(first['void'], 'driver fault')
        self.assertEqual(bench.unweighed(bench.load_session()), [])  # no weight is owed for it
        self.motor.side_effect = None
        bench.cmd_next(self.now)
        self.assertEqual(self.motor.call_count, 2)  # moved on to run 2, not a retry of run 1
        self.assertEqual(len(bench.unweighed(bench.load_session())), 1)

    def test_weigh_refuses_nan_and_negative(self):
        bench.cmd_next(self.now)
        for bad in (float('nan'), float('inf'), -1.0):
            with self.assertRaises(bench.BenchError):
                bench.cmd_weigh([bad])
        self.assertEqual(len(bench.unweighed(bench.load_session())), 1)

    def test_weigh_needs_one_weight_per_waiting_bag(self):
        bench.cmd_next(self.now)
        bench.cmd_next(self.now)
        with self.assertRaises(bench.BenchError):
            bench.cmd_weigh([30.0])
        self.assertEqual(len(bench.unweighed(bench.load_session())), 2)  # nothing recorded
        bench.cmd_weigh([30.0, 32.0])
        runs = bench.load_session()['runs']
        self.assertEqual([r['grams'] for r in runs[:2]], [30.0, 32.0])
        self.assertEqual(bench.unweighed(bench.load_session()), [])

    def test_summary_is_per_pattern(self):
        session = bench.load_session()
        for run in session['runs']:
            run['fired_at'] = 'x'
            run['grams'] = 40.0 if run['pattern'] == 'current' else 30.0
        session['runs'][[r['pattern'] for r in session['runs']].index('current')]['grams'] = 20.0
        summary = bench.summarize(session)
        self.assertEqual(summary['current']['min'], 20.0)
        self.assertEqual(summary['current']['mean'], 36.0)
        self.assertEqual(summary['slow']['sd'], 0.0)

    def test_replanning_keeps_a_session_that_has_data(self):
        bench.cmd_next(self.now)
        bench.cmd_plan(seed=8)
        kept = [n for n in os.listdir('data') if n != 'bench_session.json']
        self.assertEqual(len(kept), 1)
        self.assertEqual(bench.unweighed(bench.load_session()), [])


class TestBenchIsNotAFeed(unittest.TestCase):
    def test_a_real_simulated_run_leaves_no_feed_record(self):
        olddir = os.getcwd()
        with tempfile.TemporaryDirectory() as tmp:
            os.chdir(tmp)
            try:
                with open(bench.TODAYS_SCHEDULE_FILE, 'w') as f:
                    json.dump(_schedule('2026-12-16'), f)
                bench.cmd_plan(seed=1)
                bench.cmd_next(datetime(2026, 12, 16, 14, 0))
                # Only the schedule we wrote and the session folder: no
                # feeding log, event journal or hopper file
                self.assertEqual(sorted(os.listdir('.')), ['data', bench.TODAYS_SCHEDULE_FILE])
                self.assertEqual(os.listdir('data'), ['bench_session.json'])
            finally:
                os.chdir(olddir)


if __name__ == '__main__':
    unittest.main()
