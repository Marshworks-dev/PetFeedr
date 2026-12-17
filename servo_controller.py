import time
import logging
from DRV8825 import DRV8825, SIMULATION_MODE

# Shared app logger by name — importing it from feeder_core would be circular
log = logging.getLogger('petfeedr')

# Base unit calibration (2026-01-11)
# One dispense cycle = 100 steps ≈ 1/4 cup
BASE_STEPS = 100
AGITATION_STEPS = 40

# Seconds per half step pulse, for every move. A stepper has more torque at a
# low step rate: on 12-14 a kernel wedged in the paddle wheel stalled the
# motor at 0.0005 s (food stopped, the motor "slipped"), and a rock at 0.002 s
# freed it. Step counts set the portion, so slowing down doesn't change it.
STEP_DELAY = 0.002

# Unjam: rock backward then forward by this much, net zero. That is about ±6°
# on the Waveshare HAT as shipped (its DIP switches all on = 1/32 step; see
# _motor). The 12-14 test at this size dropped ~60 kernels at once, so an
# unjam is logged as a tiny and counts like one.
UNJAM_STEPS = 100
UNJAM_PORTION = 'tiny'
UNJAM_SOURCE = 'unjam'

# Portion sizes defined as number of dispense cycles
# Each cycle dispenses ~1/4 cup for consistency
PORTION_SIZES = {
    'tiny':   (0.5, '~1/8 cup'), # half a cycle: one jiggled graze pulse
    'small':  (1, '~1/4 cup'),   # 1 cycle
    'medium': (2, '~1/2 cup'),   # 2 cycles  
    'large':  (3, '~3/4 cup'),   # 3 cycles
}

# Default portion if none specified
DEFAULT_PORTION = 'small'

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


def graze_pulse_count(portion_name):
    """Pulses that add up to the portion's regular net steps (tiny 1, small 2, medium 4, large 6)."""
    return int(get_portion_cycles(portion_name) * BASE_STEPS) // GRAZE_PULSE_STEPS


def _motor():
    motor = DRV8825(dir_pin=13, step_pin=19, enable_pin=12, mode_pins=(16, 17, 20))
    # Asks for 1/16 microstepping, but on the Waveshare Stepper Motor HAT this
    # only takes effect if the software-control resistors are soldered on the
    # back of the board. As shipped, the DIP switches set the step mode (all
    # on = 1/32), and every step count in this file was calibrated by weight
    # on that. Changing the switches changes every portion.
    motor.SetMicroStep('softward', '1/16step')
    return motor


def log_completed(elapsed, portion, source):
    """The "Feeding completed" line — the single dispense record feeding_stats parses."""
    prefix = "[SIM] ✅ " if SIMULATION_MODE else ""
    log.info(f"{prefix}Feeding completed in {elapsed:.2f}s ({portion} portion, {source})")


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
    """Trigger the motor to dispense food.

    Args:
        portion: Size of portion to dispense ('tiny', 'small', 'medium', 'large')
        source: 'scheduled', 'manual' or 'porch' — recorded in the completed log
            line, which is the single source of truth for feeding stats

    Larger portions are dispensed as multiple cycles of the base unit
    for more consistent results. Returns the elapsed seconds.
    """
    start_time = time.time()
    Motor1 = None
    
    # Get number of cycles for the requested portion
    num_cycles = get_portion_cycles(portion)
    portion_desc = get_portion_description(portion)

    if num_cycles < 1:
        # A tiny is one graze pulse, jiggle included: the 11-14 bench test
        # weighed pulses without the jiggle ~20% light. trigger_pulse
        # de-energizes the motor itself; errors propagate to feed_pet.
        log.info(f"Dispensing {portion} portion ({portion_desc}) - one pulse")
        trigger_pulse(jiggle=True)
        elapsed = time.time() - start_time
        log_completed(elapsed, portion, source)
        return elapsed

    try:
        Motor1 = _motor()

        log.info(f"Dispensing {portion} portion ({portion_desc}) - {num_cycles} cycle(s)")

        for cycle in range(num_cycles):
            if num_cycles > 1:
                log.info(f"  Cycle {cycle + 1}/{num_cycles}")
            
            # 1. Agitation: Rotate backward slightly to dislodge any jams
            Motor1.TurnStep(Dir='backward', steps=AGITATION_STEPS, stepdelay=STEP_DELAY)
            time.sleep(0.1)

            # 2. Dispense: Rotate forward (base steps + recover agitation)
            total_steps = BASE_STEPS + AGITATION_STEPS
            Motor1.TurnStep(Dir='forward', steps=total_steps, stepdelay=STEP_DELAY)
            
            # Brief pause between cycles
            if cycle < num_cycles - 1:
                time.sleep(0.3)

        elapsed = time.time() - start_time
        log_completed(elapsed, portion, source)
        return elapsed

    finally:
        # Errors propagate to feed_pet (which logs and alerts) — but the
        # motor is always de-energized, exception or not
        if Motor1:
            Motor1.Stop()
            log.debug("Motor stopped and cleaned up")
