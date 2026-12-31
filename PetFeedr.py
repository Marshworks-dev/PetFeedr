#!/usr/bin/env python3

import os
import signal
import sys
import schedule
import time
from datetime import date
from threading import Thread

from feeder_core import (STATE_LOCK, ensure_today, start_new_day, tell_missed_days,
                         catch_up_missed, reconcile_grazes, wait_for_clock_sync,
                         log, setup_logging)
from DRV8825 import SIMULATION_MODE
import camera
import digest
import meal_alerts
import web_interface


DAY_FAILED = "The feeder couldn't set up today's meals, so some may not be given. Check it."
CHECK_FAILED = "The feeder restarted but couldn't check for missed meals. Look at the bowl."


def run():
    """Main run loop - loads schedules and runs them."""
    # Before anything reads the clock: "today" and every slot time depend on it
    wait_for_clock_sync()

    # After the clock is right (frames are named by time), and on its own
    # thread: the camera never touches the schedule or the motor
    try:
        camera.start()
    except Exception:
        log.exception("Camera thread failed to start")
    # The morning digest: reads the journal and clips, never the motor
    try:
        digest.start()
    except Exception:
        log.exception("Digest thread failed to start")

    # Keeps trying alerts the network wasn't up for
    try:
        meal_alerts.start()
    except Exception:
        log.exception("Meal alert thread failed to start")

    # Before today's schedule replaces the last one
    try:
        tell_missed_days()
    except Exception:
        log.exception("Checking the last day for missed meals failed")
        meal_alerts.tell(CHECK_FAILED, priority=1)

    log.info("Loading today's feeding schedule.")

    try:
        ensure_today()
        log.info("Finished loading feeding times.")
    except Exception as e:
        log.error(f"Error loading feeding schedule: {str(e)}")
        meal_alerts.tell(DAY_FAILED, priority=1)

    # Separate try: a catch-up problem must never stop the scheduler starting
    try:
        reconcile_grazes()
    except Exception:
        log.exception("Startup graze reconcile failed")
    try:
        catch_up_missed()
    except Exception:
        log.exception("Startup catch-up failed")
        meal_alerts.tell(CHECK_FAILED, priority=1)

    log.info("Starting schedule execution.")
    last_date = date.today()
    told_failed = None   # it's tried again every second; one alert a day is enough

    while True:
        # Check if it's a new day - regenerate randomized schedule
        if date.today() != last_date:
            log.info("New day detected - regenerating schedule with fresh randomization")
            try:
                start_new_day()
                last_date = date.today()
            except Exception as e:
                log.error(f"Error regenerating schedule: {e}")
                if told_failed != date.today():
                    told_failed = date.today()
                    meal_alerts.tell(DAY_FAILED, priority=1)

        with STATE_LOCK:
            schedule.run_pending()
        time.sleep(1)


def run_web():
    """Web UI in a daemon thread of this process.

    If Flask dies (port in use, bad config), exit the whole process so
    systemd restarts it — otherwise the scheduler would keep running
    behind a silently dead UI.
    """
    try:
        web_interface.app.run(host='0.0.0.0', port=web_interface.WEB_PORT,
                              debug=False, use_reloader=False)
    except Exception:
        log.exception("Web interface crashed")
        os._exit(1)


def main():
    setup_logging()
    # SystemExit unwinds the main thread, so a SIGTERM mid-dispense (deploy,
    # service restart) still runs trigger_servo's finally: Motor.Stop()
    signal.signal(signal.SIGTERM, lambda *args: sys.exit(0))

    if SIMULATION_MODE:
        log.info("=" * 50)
        log.info("🔧 PETFEEDR RUNNING IN SIMULATION MODE")
        log.info("   No hardware will be touched!")
        log.info("=" * 50)

    Thread(target=run_web, daemon=True).start()
    log.info("PetFeedr started successfully!")
    try:
        run()
    finally:
        # Daemon threads (a graze, a manual feed) die at exit without their
        # finally — wait out any pulse in flight so the motor is left off
        with STATE_LOCK:
            pass


if __name__ == "__main__":
    main()
