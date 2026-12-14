"""The daily digest (digest.py): meal lines, the picture grid, when it sends,
the reel behind its link, and notify.send's picture upload."""

import json
import os
import shutil
import subprocess
import tempfile
import unittest
import urllib.parse
from datetime import datetime, timedelta
from unittest.mock import MagicMock, patch

import camera
import digest
import notify

NOW = datetime(2026, 12, 14, 7, 30, 5)
D0 = '2026-12-13'
D1 = '2026-12-14'


def graze(slot, day, pulses=2, cups=0.25, partial=False):
    h, m = map(int, slot.split(':'))
    start = datetime.fromisoformat(f'{day}T{slot}:01')
    rows = [{'ts': (start + timedelta(minutes=30 * i)).isoformat(), 'event': 'graze_pulse',
             'portion': 'small', 'scheduled_for': slot, 'pulse': i + 1, 'of': pulses}
            for i in range(pulses)]
    rows.append({'ts': rows[-1]['ts'], 'event': 'dispense', 'portion': 'small', 'cups': cups,
                 'source': 'graze', 'scheduled_for': slot, 'partial': partial})
    return rows


class DigestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._old = os.getcwd()
        os.chdir(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)
        self.addCleanup(os.chdir, self._old)
        env = {k: v for k, v in os.environ.items() if not k.startswith(('PETFEEDR_DIGEST', 'PETFEEDR_BASE'))}
        p = patch.dict(os.environ, env, clear=True)
        p.start()
        self.addCleanup(p.stop)

    def write_events(self, rows):
        with open('feeding_events.jsonl', 'w') as f:
            f.write(''.join(json.dumps(r) + '\n' for r in rows))

    def save_clip(self, ts, frames=67, landed=20, body=b'\xff\xd8 frame'):
        """A saved clip for the journal event at ts, like camera.save_clip writes."""
        at = datetime.fromisoformat(ts).timestamp()
        shots = [(at - landed * 0.5 + i * 0.5, body) for i in range(frames)]
        camera.save_clip(camera.clip_id_for(ts), shots, at)

    def a_day(self):
        """The 12-13 schedule: four small grazes, plus a manual tiny and a Porch small."""
        rows = (graze('10:00', D0) + graze('16:30', D0) + graze('22:00', D0) + graze('04:00', D1)
                + [{'ts': f'{D0}T15:16:47', 'event': 'dispense', 'portion': 'tiny', 'cups': 0.125,
                    'source': 'manual', 'duration_s': 0.25},
                   {'ts': f'{D0}T18:05:00', 'event': 'dispense', 'portion': 'small', 'cups': 0.25,
                    'source': 'porch', 'duration_s': 1}])
        rows.sort(key=lambda r: r['ts'])
        return rows


class TestMeals(DigestCase):
    def test_a_graze_is_one_meal_with_its_pulses_clips(self):
        self.write_events(self.a_day())
        found = digest.meals(NOW - digest.WINDOW, NOW)
        self.assertEqual([m['label'] for m in found], [
            '10:00 AM small graze · 2 pulses', '3:16 PM tiny (manual)', '4:30 PM small graze · 2 pulses',
            '6:05 PM small (Porch)', '10:00 PM small graze · 2 pulses', '4:00 AM small graze · 2 pulses'])
        self.assertEqual(found[0]['clips'], [f'{D0}T100001', f'{D0}T103001'])
        self.assertEqual(found[1]['clips'], [f'{D0}T151647'])
        self.assertTrue(all(m['fed'] for m in found))

    def test_only_the_window_counts(self):
        rows = graze('06:00', D0) + graze('08:00', D1) + graze('10:00', D0)
        self.write_events(rows)
        self.assertEqual([m['label'] for m in digest.meals(NOW - digest.WINDOW, NOW)],
                         ['10:00 AM small graze · 2 pulses'])

    def test_failures_missed_and_cut_short_grazes_say_so(self):
        self.write_events(graze('10:00', D0, pulses=1, cups=0.125, partial=True) + [
            {'ts': f'{D0}T16:30:00', 'event': 'failure', 'portion': 'small', 'scheduled_for': '16:30'},
            {'ts': f'{D0}T22:40:00', 'event': 'missed', 'portion': 'small', 'scheduled_for': '22:00'},
            {'ts': f'{D1}T04:00:01', 'event': 'graze_pulse', 'portion': 'small', 'scheduled_for': '04:00'}])
        found = digest.meals(NOW - digest.WINDOW, NOW)
        self.assertEqual([m['label'] for m in found], [
            '10:00 AM small graze · 1 pulse · cut short', '4:30 PM small FAILED', '10:00 PM small missed',
            '4:00 AM small graze · 1 pulse · in progress'])
        self.assertEqual([m['fed'] for m in found], [True, False, False, False])

    def test_simulated_feeds_never_show_on_a_real_feeder(self):
        self.write_events([{'ts': f'{D0}T12:00:00', 'event': 'dispense', 'portion': 'small',
                            'source': 'manual', 'cups': 0.25, 'sim': True}])
        with patch.object(digest, 'SIMULATION_MODE', False):
            self.assertEqual(digest.meals(NOW - digest.WINDOW, NOW), [])

    def test_bad_journal_lines_are_skipped(self):
        with open('feeding_events.jsonl', 'w') as f:
            f.write('{"ts": "garbage", "event": "dispense"}\nnot json\n'
                    + json.dumps(graze('10:00', D0)[0]) + '\n')
        found = digest.meals(NOW - digest.WINDOW, NOW)
        self.assertEqual([m['label'] for m in found], ['10:00 AM small graze · 1 pulse · in progress'])


class TestClock(unittest.TestCase):
    def test_times_read_on_a_twelve_hour_clock(self):
        self.assertEqual([digest._clock(t) for t in ('00:05', '04:00', '11:59', '12:00', '16:30', '23:00')],
                         ['12:05 AM', '4:00 AM', '11:59 AM', '12:00 PM', '4:30 PM', '11:00 PM'])


class TestMessage(DigestCase):
    def test_lines_then_the_total_and_no_video_where_a_clip_is_missing(self):
        self.write_events(graze('10:00', D0) + graze('16:30', D0))
        self.save_clip(f'{D0}T16:30:01')
        text = digest.message(digest.meals(NOW - digest.WINDOW, NOW))
        self.assertEqual(text.splitlines(), ['10:00 AM small graze · 2 pulses · no video',
                                             '4:30 PM small graze · 2 pulses', '2 meals · ½ cup'])

    def test_a_day_without_meals_says_so(self):
        self.write_events([{'ts': f'{D0}T10:40:00', 'event': 'missed', 'portion': 'small',
                            'scheduled_for': '10:00'}])
        self.assertEqual(digest.message(digest.meals(NOW - digest.WINDOW, NOW)).splitlines(),
                         ['10:00 AM small missed', 'No meals in the last 24 h'])
        self.write_events([])
        self.assertEqual(digest.message([]), 'No meals in the last 24 h')


class TestGrid(DigestCase):
    def test_the_tile_is_twenty_seconds_after_landing_or_the_last_frame(self):
        self.save_clip(f'{D0}T10:00:01', frames=67, landed=20)
        self.save_clip(f'{D0}T10:30:01', frames=30, landed=20)
        self.assertTrue(digest.tile_path(f'{D0}T100001').endswith('060.jpg'))
        self.assertTrue(digest.tile_path(f'{D0}T103001').endswith('029.jpg'))
        self.assertIsNone(digest.tile_path('../../etc'))
        self.assertIsNone(digest.tile_path(f'{D0}T110000'))

    def test_ffmpeg_gets_the_tiles_on_stdin_and_never_a_path(self):
        for t in ('10:00:01', '10:30:01', '16:30:01'):
            self.save_clip(f'{D0}T{t}', body=b'\xff\xd8 ' + t.encode())
        run = MagicMock(return_value=MagicMock(stdout=b'\xff\xd8 grid'))
        with patch('digest.subprocess.run', run):
            self.assertEqual(digest.grid([f'{D0}T100001', 'missing', f'{D0}T103001', f'{D0}T163001']),
                             b'\xff\xd8 grid')
        argv, kwargs = run.call_args.args[0], run.call_args.kwargs
        self.assertIn('scale=320:-2,tile=3x1:padding=4:color=white', argv)
        self.assertFalse(any('clips' in a for a in argv))
        self.assertEqual(kwargs['input'], b'\xff\xd8 10:00:01\xff\xd8 10:30:01\xff\xd8 16:30:01')

    def test_no_tiles_bad_output_or_a_huge_image_give_no_picture(self):
        self.assertIsNone(digest.grid([]))
        self.save_clip(f'{D0}T10:00:01')
        clip = [f'{D0}T100001']
        with patch('digest.subprocess.run', return_value=MagicMock(stdout=b'')), \
                self.assertLogs('petfeedr', 'WARNING'):
            self.assertIsNone(digest.grid(clip))
        with patch('digest.subprocess.run', side_effect=OSError('no ffmpeg')), \
                self.assertLogs('petfeedr', 'WARNING'):
            self.assertIsNone(digest.grid(clip))
        huge = b'\xff\xd8' + b'x' * digest.MAX_IMAGE_BYTES
        with patch('digest.subprocess.run', return_value=MagicMock(stdout=huge)), \
                self.assertLogs('petfeedr', 'WARNING'):
            self.assertIsNone(digest.grid(clip))

    @unittest.skipUnless(shutil.which('ffmpeg'), 'ffmpeg not installed')
    def test_a_real_grid_with_ffmpeg(self):
        frame = subprocess.run(['ffmpeg', '-loglevel', 'error', '-f', 'lavfi', '-i', 'testsrc=size=1280x720',
                                '-frames:v', '1', '-f', 'mjpeg', '-'], capture_output=True, check=True).stdout
        ids = []
        for minute in range(5):
            ts = f'{D0}T10:0{minute}:01'
            self.save_clip(ts, body=frame)
            ids.append(camera.clip_id_for(ts))
        out = digest.grid(ids)
        probe = subprocess.run(['ffprobe', '-loglevel', 'error', '-show_entries', 'stream=width,height',
                                '-of', 'csv=p=0', '-'], input=out, capture_output=True, check=True).stdout
        # 4 across, 2 rows, 4 px padding between tiles
        self.assertEqual(probe.decode().strip(), '1292,364')
        self.assertLess(len(out), digest.MAX_IMAGE_BYTES)


class TestSending(DigestCase):
    def test_the_push_carries_text_picture_soft_sound_and_reel_link(self):
        self.write_events(graze('10:00', D0))
        self.save_clip(f'{D0}T10:00:01')
        os.environ['PETFEEDR_BASE_URL'] = 'http://feeder.example:5000/'
        with patch('digest.notify.send', return_value=True) as send, \
                patch('digest.grid', return_value=b'\xff\xd8 grid') as grid, self.assertLogs('petfeedr', 'INFO'):
            self.assertTrue(digest.send_digest(NOW))
        grid.assert_called_once_with([f'{D0}T100001', f'{D0}T103001'])
        args, kwargs = send.call_args
        self.assertEqual(args[0].splitlines()[-1], '1 meal · ¼ cup')
        self.assertEqual(kwargs['title'], 'PetFeedr · last 24 h')
        self.assertEqual(kwargs['sound'], 'gamelan')
        self.assertEqual(kwargs['url'], 'http://feeder.example:5000/#reel=2026-12-14T073000')
        self.assertEqual(kwargs['attachment'], b'\xff\xd8 grid')

    def test_no_base_url_or_a_bad_one_means_no_link(self):
        self.write_events(graze('10:00', D0))
        for value in (None, 'javascript:alert(1)', 'feeder:5000'):
            with self.subTest(value=value):
                if value is None:
                    os.environ.pop('PETFEEDR_BASE_URL', None)
                else:
                    os.environ['PETFEEDR_BASE_URL'] = value
                with patch('digest.notify.send', return_value=True) as send, \
                        patch('digest.grid', return_value=None), self.assertLogs('petfeedr', 'INFO'):
                    digest.send_digest(NOW)
                self.assertIsNone(send.call_args.kwargs['url'])


class TestWhenItSends(DigestCase):
    def test_due_inside_ten_minutes_of_the_time_once_a_day(self):
        at = (7, 30)
        self.assertFalse(digest.due(NOW.replace(minute=29), None, at))
        self.assertTrue(digest.due(NOW, None, at))
        self.assertTrue(digest.due(NOW.replace(minute=39, second=59), None, at))
        self.assertFalse(digest.due(NOW.replace(minute=40), None, at))
        self.assertFalse(digest.due(NOW, D1, at))
        self.assertTrue(digest.due(NOW, D0, at))

    def test_the_time_comes_from_the_env_and_a_bad_one_falls_back(self):
        self.assertEqual(digest.send_at(), (7, 30))
        os.environ['PETFEEDR_DIGEST_AT'] = '21:05'
        self.assertEqual(digest.send_at(), (21, 5))
        for bad in ('25:00', '7:30', 'noon', ''):
            os.environ['PETFEEDR_DIGEST_AT'] = bad
            self.assertEqual(digest.send_at(), (7, 30), bad)

    def test_tick_sends_once_and_a_failed_send_is_not_retried(self):
        with patch('digest.send_digest', return_value=False) as send:
            self.assertTrue(digest.tick(NOW))
            self.assertFalse(digest.tick(NOW + timedelta(seconds=30)))
            self.assertFalse(digest.tick(NOW + timedelta(minutes=5)))   # a restart reads the file
        send.assert_called_once_with(NOW)
        with open(digest.STATE_FILE) as f:
            self.assertEqual(json.load(f), {'last_sent': D1})
        with patch('digest.send_digest') as send:
            self.assertTrue(digest.tick(NOW + timedelta(days=1)))
        send.assert_called_once()

    def test_off_means_off(self):
        os.environ['PETFEEDR_DIGEST'] = ' Off '
        with patch('digest.send_digest') as send:
            self.assertFalse(digest.tick(NOW))
        send.assert_not_called()

    def test_a_bug_in_the_digest_is_logged_and_never_raised(self):
        with patch('digest.send_digest', side_effect=RuntimeError('boom')), \
                self.assertLogs('petfeedr', 'ERROR'):
            self.assertFalse(digest.tick(NOW))


class TestReel(DigestCase):
    def test_the_end_must_be_a_real_time_in_the_last_fourteen_days(self):
        self.assertEqual(digest.parse_end('2026-12-14T073000', now=NOW), datetime(2026, 12, 14, 7, 30))
        for bad in ('2026-12-14T07:30:00', '2026-12-14T073000/../x', '2026-13-01T000000',
                    '2026-11-01T073000', '2026-12-15T073000', '', None, 20261214):
            with self.subTest(bad=bad):
                self.assertIsNone(digest.parse_end(bad, now=NOW))

    def test_the_reel_lists_saved_clips_in_order_with_titles(self):
        self.write_events(self.a_day())
        for ts in (f'{D0}T10:00:01', f'{D0}T10:30:01', f'{D0}T15:16:47'):
            self.save_clip(ts)
        data = digest.reel(NOW.replace(second=0))
        self.assertEqual([(c['id'], c['title'], c['short']) for c in data['clips']], [
            (f'{D0}T100001', '10:00 AM small graze · pulse 1 of 2', '10:00 AM (1/2)'),
            (f'{D0}T103001', '10:00 AM small graze · pulse 2 of 2', '10:00 AM (2/2)'),
            (f'{D0}T151647', '3:16 PM tiny (manual)', '3:16 PM')])
        self.assertEqual(data['clips'][0]['frames'], 67)
        self.assertEqual((data['start'], data['end']), ('2026-12-13T073000', '2026-12-14T073000'))

    def test_the_route_refuses_a_bad_end_and_takes_no_writes(self):
        import web_interface
        client = web_interface.app.test_client()
        self.assertEqual(client.get('/api/camera/reel?end=../../etc').status_code, 400)
        self.assertEqual(client.get('/api/camera/reel?end=2020-01-01T000000').status_code, 400)
        self.assertEqual(client.post('/api/camera/reel').status_code, 405)
        resp = client.get('/api/camera/reel')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json()['data']['clips'], [])


class TestNotifyPicture(unittest.TestCase):
    def _send(self, **kwargs):
        resp = MagicMock()
        resp.__enter__.return_value.status = 200
        with patch.dict(os.environ, {'PUSHOVER_TOKEN': 'x', 'PUSHOVER_USER': 'y',
                                     'PETFEEDR_NOTIFY_IN_SIM': 'true'}), \
                patch('notify.SIMULATION_MODE', True), \
                patch('notify.urllib.request.urlopen', return_value=resp) as opened:
            self.assertTrue(notify.send('4 meals', **kwargs))
        return opened.call_args

    def test_a_picture_goes_as_multipart_with_every_field(self):
        call = self._send(sound='gamelan', url='http://feeder.example/#reel=x', url_title='Watch',
                          attachment=b'\xff\xd8 grid')
        request = call.args[0]
        self.assertTrue(request.get_header('Content-type').startswith('multipart/form-data; boundary='))
        body = call.kwargs['data']
        for part in (b'name="message"\r\n\r\n4 meals', b'name="sound"\r\n\r\ngamelan',
                     b'name="url"\r\n\r\nhttp://feeder.example/#reel=x', b'name="url_title"\r\n\r\nWatch',
                     b'filename="feeds.jpg"\r\nContent-Type: image/jpeg\r\n\r\n\xff\xd8 grid'):
            self.assertIn(part, body)
        self.assertEqual(call.kwargs['timeout'], 20)

    def test_without_a_picture_it_stays_a_plain_form(self):
        call = self._send(url='http://feeder.example/')
        self.assertEqual(call.args[0], notify.PUSHOVER_URL)
        fields = urllib.parse.parse_qs(call.kwargs['data'].decode())
        self.assertEqual(fields['url_title'], ['http://feeder.example/'])
        self.assertNotIn('attachment', fields)


if __name__ == '__main__':
    unittest.main()
