"""Promise: "If a meal is late or missed, PetFeedr tells you as soon as it's
back on and online."

Each test starts the real PetFeedr.run() on a made-up clock, with a phone
that can be out of reach, and reads what the phone got.
"""

import json
import os
import schedule
import tempfile
import unittest
from contextlib import ExitStack
from datetime import date, datetime, timedelta
from unittest.mock import patch

import events
import feeder_core
import meal_alerts
import notify
import PetFeedr

REAL_CAN_SEND, REAL_START = notify.can_send, meal_alerts.start
DAY = date(2026, 3, 10)
MEALS = ('06:00', '14:00', '22:00')


class StopLoop(Exception):
    pass


class World(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        old = os.getcwd()
        os.chdir(stack.enter_context(tempfile.TemporaryDirectory()))
        stack.callback(os.chdir, old)
        self.addCleanup(schedule.clear)
        schedule.clear()

        world = self
        self.now = datetime.combine(DAY, datetime.min.time())
        self.online = True
        self.phone = []
        self.fed = []
        self.jammed = False

        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return world.now

        class Today(date):
            @classmethod
            def today(cls):
                return world.now.date()

        def motor(portion, source):
            if world.jammed:
                raise RuntimeError('jam')
            world.fed.append(world.now)
            return 0.3

        def post(message, **kwargs):
            if world.online:
                world.phone.append(message)
            return world.online

        for target, value in (('feeder_core.datetime', Clock), ('feeder_core.date', Today),
                              ('PetFeedr.date', Today), ('events.datetime', Clock),
                              ('meal_alerts.datetime', Clock), ('feeder_core.trigger_servo', motor),
                              ('notify.send', post), ('notify.can_send', lambda: True)):
            stack.enter_context(patch(target, value))
        for name in ('camera.start', 'digest.start', 'meal_alerts.start', 'wait_for_clock_sync'):
            self.addCleanup(patch.stopall)
            patch(f'PetFeedr.{name}').start()
        # The tests read the phone, not the log
        stack.enter_context(patch.object(feeder_core.log, 'disabled', True))
        self.reboot()

        with open('feeding_schedules.txt', 'w') as f:
            f.write(''.join(f'{t},small,fixed\n' for t in MEALS))

    def at(self, hhmm, day=0):
        self.now = datetime.combine(DAY + timedelta(days=day), datetime.strptime(hhmm, '%H:%M').time())

    def start(self, then=None):
        """Power on. `then` runs once, between two turns of the main loop."""
        turns = []

        def sleep(_):
            turns.append(1)
            if len(turns) == 1 and then:
                return then()
            raise StopLoop

        self.reboot()
        with patch('PetFeedr.time.sleep', sleep), self.assertRaises(StopLoop):
            PetFeedr.run()

    def reboot(self):
        """Forget everything a fresh process wouldn't know."""
        schedule.clear()
        feeder_core._told_through = feeder_core._unsaved = feeder_core._save_failed_on = None
        feeder_core._unreadable_told_on = None
        meal_alerts._pending = None
        meal_alerts._sending.clear()

    def midnights(self, days):
        """The main loop crossing into each of the next days, with nothing else going on."""
        left = [days]

        def sleep(_):
            if not left[0]:
                raise StopLoop
            left[0] -= 1
            self.now = datetime.combine(self.now.date() + timedelta(days=1), datetime.min.time())

        with patch('PetFeedr.time.sleep', sleep), self.assertRaises(StopLoop):
            PetFeedr.run()

    def ate(self, *meals, day=0):
        """Meals given on time before the power went, with that day's schedule rolled."""
        keep = self.now
        self.at('00:01', day)
        feeder_core.generate_todays_schedule()
        for meal in meals:
            self.at(meal, day)
            events.record('dispense', portion='small', source='scheduled', scheduled_for=meal, base_time=meal)
        self.now = keep

    def told(self, *words):
        for word in words:
            self.assertTrue(any(word in m for m in self.phone), f'nobody was told about {word!r}: {self.phone}')


class TestLateMealsAreTold(World):
    def test_a_quiet_day_says_nothing(self):
        self.ate('06:00')
        self.at('13:00')
        self.start()
        self.assertEqual((self.phone, self.fed), ([], []))

    def test_a_late_meal_is_given_and_told(self):
        self.ate('06:00')
        self.at('14:20')
        self.start()
        self.assertEqual(len(self.fed), 1)
        self.told('Gave the 2:00 PM feeding 20 min late')

    def test_a_missed_meal_is_told_once_and_not_given(self):
        self.ate('06:00')
        self.at('17:00')
        self.start()
        self.start()
        self.assertEqual(self.fed, [])
        self.told('Missed a feeding: 2:00 PM (small)')
        self.assertEqual(len(self.phone), 1)

    def test_every_missed_meal_is_named(self):
        self.ate()
        self.at('17:00')
        self.start()
        self.told('6:00 AM', '2:00 PM')

    def test_every_minute_of_lateness_is_told(self):
        self.ate('06:00')
        for minutes in list(range(1, 63)) + [120, 300]:
            with self.subTest(minutes=minutes):
                self.phone.clear()
                open('feeding_events.jsonl', 'w').close()
                self.ate('06:00')
                self.at('14:00')
                self.now += timedelta(minutes=minutes)
                self.start()
                self.told('2:00 PM')

    def test_an_outage_past_midnight_is_told(self):
        self.ate('06:00', '14:00')
        self.at('01:00', day=1)
        self.start()
        self.assertEqual(self.fed, [])
        self.told('Tue 10:00 PM (small)')

    def test_last_nights_miss_does_not_cost_tonights_meal(self):
        self.ate('06:00', '14:00')
        self.at('01:00', day=1)
        self.start()
        self.at('22:00', day=1)
        feeder_core.scheduled_feed('small', '22:00', '22:00')
        self.assertEqual(len(self.fed), 1)

    def test_days_off_are_told(self):
        self.ate('06:00')
        self.at('01:00', day=4)
        self.start()
        self.told('Tue 2:00 PM', 'Tue 10:00 PM', '3 full days')

    def test_a_restart_after_midnight_with_nothing_missed_is_quiet(self):
        self.ate(*MEALS)
        self.at('01:00', day=1)
        self.start()
        self.assertEqual(self.phone, [])

    def test_a_jammed_meal_is_told(self):
        self.ate('06:00')
        self.jammed = True
        self.at('14:20')
        self.start()
        self.told('Feeding FAILED')


class TestClockJumps(World):
    """The Pi can start on a stale clock and jump when the network returns."""

    def test_a_jump_within_the_day(self):
        self.ate('06:00')
        self.at('14:30')
        feeder_core.scheduled_feed('small', '14:00', '14:00')
        self.assertEqual(len(self.fed), 1)
        self.told('Gave the 2:00 PM feeding 30 min late')
        self.at('23:30')
        feeder_core.scheduled_feed('small', '22:00', '22:00')
        self.assertEqual(len(self.fed), 1)
        self.told('Missed a feeding: 10:00 PM')

    def test_a_jump_past_midnight(self):
        self.ate('06:00', '14:00')
        self.at('21:00')

        def jump():
            self.at('06:30', day=1)
            for job in schedule.jobs:   # overdue now, as the real clock would make them
                job.next_run = datetime(2000, 1, 1)

        self.start(then=jump)
        self.told('Tue 10:00 PM (small)', 'Gave the 6:00 AM feeding 30 min late')
        self.assertEqual(len(self.fed), 1)


class TestOffline(World):
    def test_told_once_the_network_is_back(self):
        self.ate('06:00')
        self.at('17:00')
        self.online = False
        self.start()
        self.assertEqual(self.phone, [])
        self.start()   # a restart in between must not lose it
        self.assertEqual(meal_alerts.flush(), 1)
        self.online = True
        self.assertEqual(meal_alerts.flush(), 0)
        self.told('Missed a feeding: 2:00 PM')
        meal_alerts.flush()
        self.assertEqual(len(self.phone), 1)

    def test_a_late_and_a_jammed_meal_wait_too(self):
        self.ate('06:00')
        self.online = False
        self.at('14:20')
        self.start()
        self.jammed = True
        self.at('22:00')
        feeder_core.scheduled_feed('small', '22:00', '22:00')
        self.online = True
        meal_alerts.flush()
        self.told('Gave the 2:00 PM', 'Feeding FAILED')

    def test_the_retry_loop_runs_and_survives_an_error(self):
        waits = []

        def sleep(seconds):
            waits.append(seconds)
            if len(waits) == 3:
                raise StopLoop

        with patch('meal_alerts.flush', side_effect=[2, OSError('disk'), 0]), self.assertRaises(StopLoop):
            meal_alerts.run_forever(sleep)
        self.assertLessEqual(max(waits), 600)

    def test_startup_starts_the_retry_loop(self):
        self.ate()
        self.start()
        PetFeedr.meal_alerts.start.assert_called()

    def test_an_unwritable_file_still_tries_once_and_never_breaks_the_feed(self):
        self.ate('06:00')
        self.at('14:20')
        self.online = False
        with patch('meal_alerts.write_atomic', side_effect=OSError('full')):
            feeder_core.catch_up_missed()
            self.online = True
            for _ in range(5):
                meal_alerts.flush()
        self.assertEqual(len(self.fed), 1)
        self.told('Gave the 2:00 PM')
        self.assertEqual(len(self.phone), 1)

    def test_an_alert_pushover_refuses_does_not_hold_up_the_rest(self):
        self.online = False
        meal_alerts.tell('refused')
        meal_alerts.tell('fine')
        with patch('notify.send', side_effect=lambda m, **k: self.phone.append(m) or 'refused' not in m):
            self.assertEqual(meal_alerts.flush(), 1)
        self.told('fine')

    def test_one_damaged_entry_does_not_cost_the_others(self):
        self.online = False
        meal_alerts.tell('fine')
        with open(meal_alerts.PENDING_FILE) as f:
            saved = json.load(f)
        with open(meal_alerts.PENDING_FILE, 'w') as f:
            json.dump([{**saved[0], 'at': 7}, 'junk', *saved], f)
        self.reboot()
        self.online = True
        self.assertEqual(meal_alerts.flush(), 0)
        self.told('fine')

    def test_the_clock_and_empty_schedule_alerts_wait_too(self):
        self.online = False
        feeder_core.wait_for_clock_sync(timeout_s=0, is_pi=True, flag='/nonexistent/flag')
        open('feeding_schedules.txt', 'w').close()
        feeder_core.generate_todays_schedule()
        self.online = True
        meal_alerts.flush()
        self.told('without a synced clock', 'No feedings are scheduled')

    def test_the_real_thread_and_the_real_on_switch(self):
        with patch('meal_alerts.run_forever') as loop:
            REAL_START().join(5)
        loop.assert_called_once()
        with patch('notify.SIMULATION_MODE', False), \
             patch.dict(os.environ, {'PUSHOVER_TOKEN': 'x', 'PUSHOVER_USER': 'y'}):
            self.assertTrue(REAL_CAN_SEND())


class TestCheckFails(World):
    def test_a_crash_while_checking_is_told(self):
        self.ate()
        for name in ('catch_up_missed', 'tell_missed_days'):
            with self.subTest(name), patch(f'PetFeedr.{name}', side_effect=RuntimeError('bad file')):
                self.phone.clear()
                self.start()
                self.told("couldn't check for missed meals")


class TestTrouble(World):
    """A bad card or file must not stop the meals without a word."""

    def test_a_full_card_still_feeds_and_is_told_each_day(self):
        self.ate(*MEALS)
        self.at('23:00')
        with patch('feeder_core.write_atomic', side_effect=OSError('full')):
            self.midnights(3)
            self.assertEqual(len(schedule.jobs), 3)
        self.assertEqual(len([m for m in self.phone if 'memory card' in m]), 3)

    def test_a_full_card_at_boot(self):
        self.at('01:00')
        with patch('feeder_core.write_atomic', side_effect=OSError('full')):
            self.start()
        self.assertEqual(len(schedule.jobs), 3)
        self.told('memory card')

    def test_a_bad_schedule_line_costs_only_its_own_meal(self):
        with open('feeding_schedules.txt', 'ab') as f:
            f.write(b'\xff\xfe:zz,small\n')
        self.at('01:00')
        self.start()
        self.assertEqual(len(schedule.jobs), 3)
        self.told("can't be read")

    def test_garbage_in_the_records(self):
        self.ate('06:00')
        for name in ('feeding_events.jsonl', 'feeding_log.txt'):
            with open(name, 'ab') as f:
                f.write(b'\xff\xfe\n')
        self.at('17:00')
        self.start()
        self.told('Missed a feeding: 2:00 PM')

    def test_a_day_that_cannot_be_built_keeps_the_old_meals_and_is_told_once(self):
        self.ate(*MEALS)
        self.at('23:00')
        turns = []

        def sleep(_):
            turns.append(1)
            self.at('00:00', day=1)
            if len(turns) == 1:
                patch('feeder_core.generate_todays_schedule', side_effect=RuntimeError('bad')).start()
            if len(turns) == 5:
                raise StopLoop

        with patch('PetFeedr.time.sleep', sleep), self.assertRaises(StopLoop):
            PetFeedr.run()
        self.assertEqual(len(schedule.jobs), 3)
        self.assertEqual(len([m for m in self.phone if "couldn't set up today's meals" in m]), 1)

    def test_a_failed_check_at_midnight_does_not_build_the_day_again(self):
        self.ate(*MEALS)
        self.at('23:00')
        with patch('feeder_core.catch_up_missed', side_effect=RuntimeError('bad')), \
             patch('feeder_core.generate_todays_schedule', wraps=feeder_core.generate_todays_schedule) as build:
            self.midnights(1)
        self.assertEqual(build.call_count, 1)
        self.told("couldn't check for missed meals")

    def test_changing_a_meal_near_its_time_does_not_skip_it(self):
        import schedule_routes
        for old, new, now in (('14:20', '14:00', '14:10'), ('14:00', '13:40', '13:50')):
            with self.subTest(old=old, new=new):
                self.at(now)
                feeder_core.save_todays_schedule([{'base_time': '14:00', 'actual_time': old, 'portion': 'small',
                                                   'is_fixed': new != '14:00', 'randomized': old != '14:00'}])
                with patch('schedule_routes._now', lambda: self.now), \
                     patch('schedule_routes.apply_random_offset', return_value=new):
                    actual, _ = schedule_routes.replace_today_entry('14:00', 'small', new == '14:00')
                self.assertEqual(actual, old)


if __name__ == '__main__':
    unittest.main()
