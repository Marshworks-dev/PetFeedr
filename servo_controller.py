import time
import logging
from DRV8825 import DRV8825, SIMULATION_MODE

# Shared app logger by name — importing it from feeder_core would be circular
log = logging.getLogger('petfeedr')

# One swing of the paddle wheel: back, then forward. Every feed is whole
# swings. Weighed on 12-16 (36 runs): food follows the wheel's total travel,
# not its net rotation, because the wheel drops kibble on the back swing too,
# and a 100-step back swing is what makes a drop repeatable. Back 100 /
# forward 125 gave 37.6 g (about 1/3 cup) within 5%; the older 40-step jiggle
# with a 140-step push gave 28.8 g within 11%.
SWING_BACK_STEPS = 100
SWING_FORWARD_STEPS = 125
# Between the swings of a Medium or Large: release the motor and wait, so
# kibble settles back into the wheel and each swing starts the way the
# weighed ones did (every bench swing was a run of its own). Run straight
# on, a second swing would meet a half-filled wheel.
SWING_REST_S = 3
# The old jiggle, still used by a graze pulse (graze is switched off)
AGITATION_STEPS = 40

# Seconds per half step pulse, for every move. A stepper has more torque at a
# low step rate: on 12-14 a kernel wedged in the paddle wheel stalled the
# motor at 0.0005 s (food stopped, the motor "slipped"), and a rock at 0.002 s
# freed it. Step counts set the portion, so slowing down doesn't change it.
STEP_DELAY = 0.002

# Unjam: rock backward then forward by this much, net zero. That is about ±6°
# on the Waveshare HAT as shipped (its DIP switches all on = 1/32 step; see
# _motor). The rock travels almost as far as one swing, so it drops about as
# much: an unjam is logged as a small and counted like one.
UNJAM_STEPS = 100
UNJAM_PORTION = 'small'
UNJAM_SOURCE = 'unjam'

# Portion sizes as a number of swings, about 1/3 cup each
PORTION_SIZES = {
    'small':  (1, '~1/3 cup'),
    'medium': (2, '~2/3 cup'),
    'large':  (3, '~1 cup'),
}

# Default portion if none specified
DEFAULT_PORTION = 'small'

# Graze is switched off: no schedule entry starts one (schedule_store and
# feeder_core.load_todays_schedule drop the flag). What follows is kept so a
# graze cut short by the restart that turned it off is still reconciled, and
# so grazes in the history draw with the pulse counts they really had.
#
# Graze: the same portion as small pulses spread over GRAZE_SPAN_S.
# Bench test 2026-11-14 (kitchen scale, ½-cup portions): 4 × 50-step pulses
# with a jiggle every 2nd weighed 51.8 g against 51.7–56.8 g for a regular
# feed; with no jiggle, 40.3 g. The backward jiggle moves food, not just
# jams. Live (12-11): with pulses 30 min apart, the unjiggled 2nd pulse of a
# small graze often dropped nothing, so every pulse jiggles. Net forward
# steps per pulse are unchanged (40 back, 90 forward = 50).
GRAZE_PULSE_STEPS = 50
GRAZE_JIGGLE_EVERY = 1
GRAZE_SPAN_S = 1800


def get_portion_cycles(portion_name):
    """Get the number of dispense cycles for a given portion size."""
    if portion_name in PORTION_SIZES:
        return PORTION_SIZES[portion_name][0]
    return PORTION_SIZES[DEFAULT_PORTION][0]


def get_portion_description(portion_name):
    """Get the human-readable description for a portion size."""
    if portion_name in PORTION_SIZES:
        return PORTION_SIZES[portion_name][1]
    return PORTION_SIZES[DEFAULT_PORTION][1]


# Pulses a graze of each size was cut into while graze was on
GRAZE_PULSES = {'tiny': 1, 'small': 2, 'medium': 4, 'large': 6}


def graze_pulse_count(portion_name):
    """Pulses in a graze of this size, as grazes were dispensed (small 2, medium 4, large 6)."""
    return GRAZE_PULSES.get(portion_name, GRAZE_PULSES[DEFAULT_PORTION])


def _motor():
    motor = DRV8825(dir_pin=13, step_pin=19, enable_pin=12, mode_pins=(16, 17, 20))
    # Asks for 1/16 microstepping, but on the Waveshare Stepper Motor HAT this
    # only takes effect if the software-control resistors are soldered on the
    # back of the board. As shipped, the DIP switches set the step mode (all
    # on = 1/32), and every step count in this file was calibrated by weight
    # on that. Changing the switches changes every portion.
    motor.SetMicroStep('softward', '1/16step')
    return motor


def log_completed(elapsed, portion, source, thirds=True):
    """The "Feeding completed" line — the single dispense record feeding_stats parses.

    "thirds" marks a line written since sizes became 1/3-cup swings; a line
    without it is an older feed and keeps its older amount
    (feeding_stats.line_cups). A graze passes thirds=False: its pulses are
    the older motion."""
    prefix = "[SIM] ✅ " if SIMULATION_MODE else ""
    mark = ", thirds" if thirds else ""
    log.info(f"{prefix}Feeding completed in {elapsed:.2f}s ({portion} portion, {source}{mark})")


def trigger_pulse(jiggle):
    """One graze pulse: GRAZE_PULSE_STEPS net forward, optionally after the
    backward jiggle. The motor is de-energized afterwards — a graze waits
    minutes between pulses, and a held coil hums and runs warm for nothing.
    Returns the elapsed seconds."""
    start_time = time.time()
    Motor1 = None
    try:
        Motor1 = _motor()
        extra = AGITATION_STEPS if jiggle else 0
        if jiggle:
            Motor1.TurnStep(Dir='backward', steps=AGITATION_STEPS, stepdelay=STEP_DELAY)
            time.sleep(0.1)
        Motor1.TurnStep(Dir='forward', steps=GRAZE_PULSE_STEPS + extra, stepdelay=STEP_DELAY)
        return time.time() - start_time
    finally:
        if Motor1:
            Motor1.Stop()


def trigger_unjam():
    """Rock the paddle wheel backward then forward by UNJAM_STEPS, slowly,
    so a wedged kernel can fall out. Logs its completed line as a tiny
    tagged unjam (the rock drops food). Errors propagate to feed_pet; the
    motor is de-energized either way. Returns the elapsed seconds."""
    start_time = time.time()
    Motor1 = None
    try:
        Motor1 = _motor()
        log.info(f"Unjam: rocking the wheel ±{UNJAM_STEPS} steps")
        Motor1.TurnStep(Dir='backward', steps=UNJAM_STEPS, stepdelay=STEP_DELAY)
        time.sleep(0.3)
        Motor1.TurnStep(Dir='forward', steps=UNJAM_STEPS, stepdelay=STEP_DELAY)
        elapsed = time.time() - start_time
        log_completed(elapsed, UNJAM_PORTION, UNJAM_SOURCE)
        return elapsed
    finally:
        if Motor1:
            Motor1.Stop()


def trigger_servo(portion='small', source='scheduled'):
    """Dispense a portion as whole swings of the wheel.

    Args:
        portion: 'small', 'medium' or 'large' (one, two or three swings)
        source: 'scheduled', 'manual' or 'porch' — recorded in the completed log
            line, which is the single source of truth for feeding stats

    Returns the elapsed seconds.
    """
    start_time = time.time()
    Motor1 = None
    swings = get_portion_cycles(portion)
    portion_desc = get_portion_description(portion)

    try:
        Motor1 = _motor()

        log.info(f"Dispensing {portion} portion ({portion_desc}) - {swings} swing(s)")

        for swing in range(swings):
            if swings > 1:
                log.info(f"  Swing {swing + 1}/{swings}")

            Motor1.TurnStep(Dir='backward', steps=SWING_BACK_STEPS, stepdelay=STEP_DELAY)
            time.sleep(0.1)
            Motor1.TurnStep(Dir='forward', steps=SWING_FORWARD_STEPS, stepdelay=STEP_DELAY)

            if swing < swings - 1:
                Motor1.Stop()  # TurnStep energizes it again
                time.sleep(SWING_REST_S)

        elapsed = time.time() - start_time
        log_completed(elapsed, portion, source)
        return elapsed

    finally:
        # Errors propagate to feed_pet (which logs and alerts) — but the
        # motor is always de-energized, exception or not
        if Motor1:
            Motor1.Stop()
            log.debug("Motor stopped and cleaned up")
