"""Promise: "However many times someone taps, extra feedings and Unjam each
stop at a daily limit."

Taps go through the real pages, limits and log, down to the motor. Food is
counted at the motor, so nothing the app says about itself is trusted.
"""

import ast
import glob
import logging
import os
import random
import tempfile
import threading
import unittest
from itertools import count
from unittest.mock import patch

import feeder_core
import manual_limit
import servo_controller
import web_interface

THIRD = 1 / 3
JSON = {'Accept': 'application/json'}


class Motor:
    """Counts what the wheel drops: one forward swing is a third of a cup."""

    def __init__(self):
        self.swings = self.rocks = 0
        self.fail_after = None   # swings before each dispense dies

    def __call__(self):
        self.done = 0
        return self

    def TurnStep(self, Dir, steps, stepdelay):
        if Dir != 'forward':
            return
        if steps == servo_controller.UNJAM_STEPS:
            self.rocks += 1
        else:
            self.swings += 1
        self.done += 1
        if self.fail_after is not None and self.done >= self.fail_after:
            raise RuntimeError('stalled')

    def Stop(self):
        pass


class TestDailyLimit(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(tmp.name)
        handler = logging.FileHandler(feeder_core.LOG_FILE)
        handler.setFormatter(logging.Formatter('%(asctime)s - %(levelname)s - %(message)s'))
        log = feeder_core.log
        old = (log.level, log.propagate)
        log.setLevel(logging.INFO)
        log.propagate = False
        log.addHandler(handler)
        self.addCleanup(handler.close)
        self.addCleanup(log.removeHandler, handler)
        self.addCleanup(lambda: (log.setLevel(old[0]), setattr(log, 'propagate', old[1])))

        self.fresh_process()
        self.motor = Motor()
        ticks = count(1000, 3600)   # every tap lands an hour after the last, so no cooldown helps
        for p in (patch('servo_controller._motor', self.motor), patch('servo_controller.time.sleep'),
                  patch('web_interface.time.monotonic', lambda: next(ticks)),
                  patch('notify.send', return_value=True),
                  patch.object(web_interface, '_last_manual_feed', None),
                  patch.object(web_interface, '_last_unjam', None),
                  patch.dict(os.environ, {'PORCH_FEED_KEY': 'k' * 32})):
            p.start()
            self.addCleanup(p.stop)
        self.client = web_interface.app.test_client()
        self.schedule('08:00,medium\n17:00,small\n')

    def fresh_process(self):
        manual_limit._seen.update(day=None, feeds=[])

    def schedule(self, text):
        with open('feeding_schedules.txt', 'w') as f:
            f.write(text)

    def feed(self, portion, porch=False):
        headers = {**JSON, 'X-Porch-Key': 'k' * 32} if porch else JSON
        return self.client.post('/feed', data={'portion': portion}, headers=headers)

    def unjam(self):
        return self.client.post('/unjam', headers=JSON)

    def test_any_mix_of_taps_stops_at_both_limits(self):
        # schedule, and the extras it allows: half of it in whole thirds, at least 2/3 cup
        for text, allowed in (('', 2), ('08:00,small\n', 2), ('08:00,large\n12:00,large\n18:00,large\n', 4)):
            for seed in range(4):
                with self.subTest(schedule=text, seed=seed):
                    open(feeder_core.LOG_FILE, 'w').close()
                    self.fresh_process()
                    self.motor.swings = self.motor.rocks = 0
                    self.schedule(text)
                    rng = random.Random(seed)
                    for _ in range(40):
                        if rng.random() < 0.4:
                            self.unjam()
                        else:
                            porch = rng.random() < 0.3
                            self.feed('small' if porch else rng.choice(['small', 'medium', 'large']), porch)
                    self.assertEqual(self.motor.rocks, 3)
                    self.assertLessEqual(self.motor.swings, allowed)
                    self.feed('small')
                    self.assertLessEqual(self.motor.swings, allowed)

    def test_the_limit_can_be_reached(self):
        self.assertEqual([self.feed('small').status_code for _ in range(3)], [200, 200, 429])
        self.assertEqual([self.unjam().status_code for _ in range(4)], [200, 200, 200, 429])

    def test_taps_at_the_same_moment(self):
        def tap():
            client = web_interface.app.test_client()
            client.post('/feed', data={'portion': 'small'}, headers=JSON)
            client.post('/unjam', headers=JSON)

        threads = [threading.Thread(target=tap) for _ in range(12)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual((self.motor.swings, self.motor.rocks), (2, 3))

    def test_a_motor_that_dies_partway_still_reaches_the_limit(self):
        # Food fell each time, and no "completed" line was written
        self.motor.fail_after = 1
        for _ in range(20):
            self.feed('small')
            self.unjam()
            self.fresh_process()   # and a restart leaves only the journal to go by
        self.assertLessEqual(self.motor.swings, 2)
        self.assertLessEqual(self.motor.rocks, 3)

    def test_a_restart_does_not_reset_the_limits(self):
        for _ in range(5):
            self.feed('small')
            self.unjam()
            web_interface._last_manual_feed = web_interface._last_unjam = None
            self.fresh_process()
        self.assertEqual((self.motor.swings, self.motor.rocks), (2, 3))

    def test_a_full_card_does_not_remove_the_limits(self):
        feeder_core.log.disabled = True
        self.addCleanup(setattr, feeder_core.log, 'disabled', False)
        with patch('events.record'):
            for _ in range(20):
                self.feed('small')
                self.unjam()
        self.assertEqual((self.motor.swings, self.motor.rocks), (2, 3))

    def test_nothing_else_reaches_the_motor(self):
        """A new way to feed has to be added here, and to the limits first."""
        core, servo = 'feeder_core.', 'servo_controller.'
        doors = {'scheduled_feed': {core + 'resync_today'},
                 '_feed_late': {core + 'scheduled_feed', core + 'catch_up_missed'},
                 'catch_up_missed': {core + 'start_new_day', 'PetFeedr.run'},
                 'start_graze': set(),
                 'run_graze': {core + 'start_graze'},
                 'trigger_pulse': {core + 'run_graze'},
                 # bench_dispense is run by hand on the Pi with a scale, never from a page
                 '_motor': {servo + 'trigger_pulse', servo + 'trigger_servo', servo + 'trigger_unjam',
                            'bench_dispense.run_pattern'},
                 'feed_pet': {'feeder_core.unjam', 'feeder_core.scheduled_feed', 'feeder_core._feed_late',
                              'web_interface.trigger_feeding'},
                 'unjam': {'web_interface.unjam_wheel'},
                 'trigger_servo': {'feeder_core.feed_pet'},
                 'trigger_unjam': {'feeder_core.feed_pet'}}
        found = {name: set() for name in doors}
        here = os.path.dirname(os.path.abspath(__file__))
        for path in glob.glob(os.path.join(here, '*.py')):
            module = os.path.basename(path)[:-3]
            if module.startswith('test_'):
                continue
            with open(path) as f:
                tree = ast.parse(f.read())
            for node in ast.walk(tree):
                if isinstance(node, (ast.Import, ast.ImportFrom)):
                    renamed = [a.name for a in node.names if a.asname and a.name in doors]
                    self.assertEqual(renamed, [], f'{module} renames a way to the motor')
            for scope in [n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)]:
                for node in ast.walk(scope):
                    name = getattr(node, 'id', None) if isinstance(node, ast.Name) else getattr(node, 'attr', None)
                    if name in doors:
                        found[name].add(f'{module}.{scope.name}')
        self.assertEqual(found, doors)


if __name__ == '__main__':
    unittest.main()
