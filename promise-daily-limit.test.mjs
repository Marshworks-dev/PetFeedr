// PROMISES.md names this file. The check itself is Python: test_promise_daily_limit.py.
import { spawnSync } from 'node:child_process';
import assert from 'node:assert/strict';
import test from 'node:test';

test('daily-limit', () => {
    const run = spawnSync('python3', ['-m', 'unittest', 'test_promise_daily_limit'], { cwd: import.meta.dirname, encoding: 'utf8' });
    assert.equal(run.status, 0, run.stderr);
});
