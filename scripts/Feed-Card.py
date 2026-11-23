#!/usr/bin/env python3
import threading
import pigpio
import time
import sys
import os
import json
import subprocess
import logging
from logging.handlers import RotatingFileHandler

# -----------------------------
# Pin Definitions (BCM)
# -----------------------------
MOTOR_1_PINS = [4, 17, 27, 22]
MOTOR_2_PINS = [10, 9, 11, 5]
MOTOR_3_PINS = [6, 13, 19, 26]

sensor1_pin = 8
sensor2_pin = 14

# -----------------------------
# Tuning / Behavior
# -----------------------------
SENSOR_BLOCKED_LEVEL = 1  # blocked = 1, clear = 0

# After sensor1 triggers, keep feeding briefly before stopping Motor 2
EXTRA_PULL_DELAY_SEC = 0.20  # adjust 0.10–0.40
MOTOR2_STOP_SETTLE_SEC = 0.05  # small pause after stopping motor 2 (optional)

SENSOR1_BLOCK_TIMEOUT_SEC = 8.0  # Phase 1 (initial feed-in) timeout; overridden below from config
SENSOR1_CLEAR_TIMEOUT_SEC = 5.0  # Phase 2 (anti-double-feed reverse) timeout; overridden below from config
SENSOR2_BLOCK_TIMEOUT_SEC = 6.0  # Phase 3 (exit routing) timeout; overridden below from config
FEED_CYCLE_MAX_ATTEMPTS = 3  # overridden below from config

STABLE_TIME_MS = 40

# Before feeding, Sensor 2 must be clear; this long a look for a card that's
# still there. Exit code when one is (Basic-Website.py's FEED_CARD_WAITING).
SENSOR2_PRECHECK_SEC = 0.2
CARD_WAITING_EXIT_CODE = 3

MOTOR1_FWD_DELAY = 0.001
MOTOR2_FWD_DELAY = 0.001
MOTOR3_FWD_DELAY = 0.001

MOTOR1_REV_DELAY = 0.001
MOTOR2_REV_DELAY = 0.001

STEPPER_SEQ_FULLSPEED = [
    [1, 0, 0, 0],
    [1, 1, 0, 0],
    [0, 1, 0, 0],
    [0, 1, 1, 0],
    [0, 0, 1, 0],
    [0, 0, 1, 1],
    [0, 0, 0, 1],
    [1, 0, 0, 1],
]

STEPPER_SEQ_HALFSPEED = [
    [1, 0, 0, 0],
    [1, 0, 0, 0],
    [1, 1, 0, 0],
    [1, 1, 0, 0],
    [0, 1, 0, 0],
    [0, 1, 0, 0],
    [0, 1, 1, 0],
    [0, 1, 1, 0],
    [0, 0, 1, 0],
    [0, 0, 1, 0],
    [0, 0, 1, 1],
    [0, 0, 1, 1],
    [0, 0, 0, 1],
    [0, 0, 0, 1],
    [1, 0, 0, 1],
    [1, 0, 0, 1],
]

# -----------------------------
# pigpio init
# -----------------------------
pi = pigpio.pi()
if not pi.connected:
    print("pigpio not connected. Exiting.")
    print("1")
    sys.exit(1)

all_motor_pins = MOTOR_1_PINS + MOTOR_2_PINS + MOTOR_3_PINS
for pin in all_motor_pins:
    pi.set_mode(pin, pigpio.OUTPUT)
    pi.write(pin, 0)

pi.set_mode(sensor1_pin, pigpio.INPUT)
pi.set_mode(sensor2_pin, pigpio.INPUT)

pi.set_pull_up_down(sensor1_pin, pigpio.PUD_DOWN)
pi.set_pull_up_down(sensor2_pin, pigpio.PUD_DOWN)


BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_FILE = os.path.normpath(os.path.join(BASE_DIR, "..", "storage", "config.json"))
JAM_CAPTURE_SCRIPT = os.path.join(BASE_DIR, "Test-Camera.py")
SERVO_CONTROLLER = os.path.join(BASE_DIR, "servo_controller.py")

def read_feed_config():
    try:
        with open(CONFIG_FILE, "r") as f:
            cfg = json.load(f)
        return cfg.get("feed", {})
    except Exception:
        return {}

_feed_cfg = read_feed_config()

def feed_config_float(key, default):
    try:
        return float(_feed_cfg.get(key, default))
    except (TypeError, ValueError):
        return default

def feed_config_int(key, default):
    try:
        return int(_feed_cfg.get(key, default))
    except (TypeError, ValueError):
        return default

MOTOR2_EXTRA_FEED_SEC = feed_config_float("motor2_extra_feed_sec", 1.2)
MOTOR3_EXTRA_FEED_SEC = feed_config_float("motor3_extra_feed_sec", 0.0)
SENSOR1_BLOCK_TIMEOUT_SEC = feed_config_float("sensor1_block_timeout_sec", SENSOR1_BLOCK_TIMEOUT_SEC)
SENSOR1_CLEAR_TIMEOUT_SEC = feed_config_float("sensor1_clear_timeout_sec", SENSOR1_CLEAR_TIMEOUT_SEC)
SENSOR2_BLOCK_TIMEOUT_SEC = feed_config_float("sensor2_block_timeout_sec", SENSOR2_BLOCK_TIMEOUT_SEC)
FEED_CYCLE_MAX_ATTEMPTS = feed_config_int("max_attempts", FEED_CYCLE_MAX_ATTEMPTS)
DEBUG_LOGGING = bool(_feed_cfg.get("debug_logging", False))

# -----------------------------
# Phase-by-phase debug logging (enabled via Settings -> Feed Cycle Tuning)
# -----------------------------
FEED_LOG_FILE = os.path.normpath(os.path.join(BASE_DIR, "..", "storage", "feed_debug.log"))

feed_logger = logging.getLogger("feed_cycle")
feed_logger.setLevel(logging.INFO)
feed_logger.propagate = False
if DEBUG_LOGGING:
    _handler = RotatingFileHandler(FEED_LOG_FILE, maxBytes=1_000_000, backupCount=2)
    _handler.setFormatter(logging.Formatter("%(asctime)s %(message)s"))
    feed_logger.addHandler(_handler)

def log_event(event, **fields):
    if not DEBUG_LOGGING:
        return
    try:
        s1 = pi.read(sensor1_pin)
        s2 = pi.read(sensor2_pin)
    except Exception:
        s1 = s2 = "?"
    parts = [f"sensor1={s1}", f"sensor2={s2}"] + [f"{k}={v}" for k, v in fields.items()]
    feed_logger.info(f"{event} | " + " ".join(parts))

def capture_jam_snapshot(context):
    """
    Capture a camera image on feed failures so the UI can show the jam state.
    """
    try:
        result = subprocess.run(
            ["python3", JAM_CAPTURE_SCRIPT],
            capture_output=True,
            text=True,
            timeout=20
        )
        if result.returncode == 0:
            print(f"Jam snapshot captured ({context}).")
        else:
            print(
                f"Jam snapshot capture failed ({context}). "
                f"code={result.returncode} stderr={(result.stderr or '').strip()}",
                file=sys.stderr
            )
    except Exception as e:
        print(f"Jam snapshot capture exception ({context}): {e}", file=sys.stderr)


def run_script(script_path, label, timeout=60):
    try:
        cmd = ["python3"] + script_path if isinstance(script_path, list) else ["python3", script_path]
        print(f"Running {label}: {cmd}")
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout
        )
        if result.returncode != 0:
            print(
                f"{label} failed. code={result.returncode} stderr={(result.stderr or '').strip()}",
                file=sys.stderr
            )
            return False
        print(f"{label} completed successfully.")
        return True
    except Exception as e:
        print(f"{label} exception: {e}", file=sys.stderr)
        return False


def run_recovery_sequence():
    print("Feed attempts exhausted. Running recovery sequence (card_servo open, close).")
    release_ok = run_script([SERVO_CONTROLLER, "card_servo", "open"], "card_servo open")
    capture_ok = run_script([SERVO_CONTROLLER, "card_servo", "close"], "card_servo close")
    return release_ok and capture_ok


# -----------------------------
# Stepper helpers
# -----------------------------
def motor_step(motor_pins, step):
    for pin, val in zip(motor_pins, step):
        pi.write(pin, val)

def motor_step_sequence(motor_pins, sequence, stop_event, speed_delay=0.001, reverse=False):
    seq = list(sequence)
    if reverse:
        seq = list(reversed(seq))

    while not stop_event.is_set():
        for step in seq:
            if stop_event.is_set():
                break
            motor_step(motor_pins, step)
            time.sleep(speed_delay)

def stop_motor(motor_pins, stop_event, thread_obj):
    stop_event.set()
    if thread_obj is not None and thread_obj.is_alive():
        thread_obj.join(timeout=2.0)
    for pin in motor_pins:
        pi.write(pin, 0)

# -----------------------------
# Sensor stability helper
# -----------------------------
def wait_for_level_stable(pin, target_level, timeout_sec, stable_ms=40, poll_ms=5):
    deadline = time.time() + timeout_sec
    stable_start = None
    stable_required = stable_ms / 1000.0
    poll = poll_ms / 1000.0

    while time.time() < deadline:
        val = pi.read(pin)
        if val == target_level:
            if stable_start is None:
                stable_start = time.time()
            elif (time.time() - stable_start) >= stable_required:
                return True
        else:
            stable_start = None
        time.sleep(poll)
    return False

# -----------------------------
# Main flow
# -----------------------------
def run_feed_cycle(attempt_num):
    motor1_thread = motor2_thread = motor3_thread = None
    motor1_stop = threading.Event()
    motor2_stop = threading.Event()
    motor3_stop = threading.Event()
    cycle_start = time.time()
    log_event("cycle_start", attempt=attempt_num, max_attempts=FEED_CYCLE_MAX_ATTEMPTS)
    try:
        print(f"Starting motors 1, 2, 3 (Phase 1 feed) [attempt {attempt_num}/{FEED_CYCLE_MAX_ATTEMPTS}]")
        motor1_thread = threading.Thread(
            target=motor_step_sequence,
            args=(MOTOR_1_PINS, STEPPER_SEQ_FULLSPEED, motor1_stop, MOTOR1_FWD_DELAY, False),
            daemon=True
        )
        # Phase 1: Motor 2 inverted (mounted opposite)
        motor2_thread = threading.Thread(
            target=motor_step_sequence,
            args=(MOTOR_2_PINS, STEPPER_SEQ_HALFSPEED, motor2_stop, MOTOR2_FWD_DELAY, True),
            daemon=True
        )
        motor3_thread = threading.Thread(
            target=motor_step_sequence,
            args=(MOTOR_3_PINS, STEPPER_SEQ_FULLSPEED, motor3_stop, MOTOR3_FWD_DELAY, False),
            daemon=True
        )

        motor1_thread.start()
        motor2_thread.start()
        motor3_thread.start()

        phase1_start = time.time()
        log_event("phase1_wait_block_start", timeout_sec=SENSOR1_BLOCK_TIMEOUT_SEC)
        print("Waiting for Sensor 1 BLOCKED (high)...")
        ok = wait_for_level_stable(sensor1_pin, SENSOR_BLOCKED_LEVEL, SENSOR1_BLOCK_TIMEOUT_SEC, stable_ms=STABLE_TIME_MS)
        phase1_duration = time.time() - phase1_start
        if not ok:
            print("Timeout: Sensor 1 did not go BLOCKED in time")
            log_event("phase1_timeout", duration_sec=round(phase1_duration, 2))
            capture_jam_snapshot(f"sensor1_block_timeout_attempt_{attempt_num}")
            return False

        print("Sensor 1 BLOCKED (front edge detected)")
        log_event("phase1_complete", duration_sec=round(phase1_duration, 2))

        # Stop Motor 1 promptly so it doesn't continue pulling a second card
        print("Stopping Motor 1 (immediately after sensor1 triggers)")
        stop_motor(MOTOR_1_PINS, motor1_stop, motor1_thread)

        # Keep Motor 2 running in its CURRENT (Phase 1) direction for 1.2 seconds
        # to push more of the card through before we stop & reverse for anti-double-feed
        print(f"Keeping Motor 2 running for {MOTOR2_EXTRA_FEED_SEC:.1f}s after sensor1 triggers")
        time.sleep(MOTOR2_EXTRA_FEED_SEC)
        log_event("motor2_extra_feed_complete", duration_sec=MOTOR2_EXTRA_FEED_SEC)

        print("Stopping Motor 2 (after extra feed time)")
        stop_motor(MOTOR_2_PINS, motor2_stop, motor2_thread)

        # Phase 2: reverse to prevent double-feed until sensor1 clears
        print("Starting Phase 2 anti-double-feed (motors 1 & 2 reverse until sensor1 clears)")
        motor1_stop.clear()
        motor2_stop.clear()

        motor1_thread = threading.Thread(
            target=motor_step_sequence,
            args=(MOTOR_1_PINS, STEPPER_SEQ_HALFSPEED, motor1_stop, MOTOR1_REV_DELAY, True),
            daemon=True
        )
        # Phase 2: motor2 must FLIP direction vs Phase 1 (so reverse=False here)
        motor2_thread = threading.Thread(
            target=motor_step_sequence,
            args=(MOTOR_2_PINS, STEPPER_SEQ_HALFSPEED, motor2_stop, MOTOR2_REV_DELAY, False),
            daemon=True
        )

        motor1_thread.start()
        motor2_thread.start()

        phase2_start = time.time()
        log_event("phase2_wait_clear_start", timeout_sec=SENSOR1_CLEAR_TIMEOUT_SEC)
        print("Waiting for Sensor 1 CLEAR (low)...")
        ok = wait_for_level_stable(
            sensor1_pin,
            0 if SENSOR_BLOCKED_LEVEL == 1 else 1,
            SENSOR1_CLEAR_TIMEOUT_SEC,
            stable_ms=STABLE_TIME_MS
        )
        phase2_duration = time.time() - phase2_start
        if not ok:
            print("Timeout: Sensor 1 did not CLEAR in time")
            log_event("phase2_timeout", duration_sec=round(phase2_duration, 2))
            capture_jam_snapshot(f"sensor1_clear_timeout_attempt_{attempt_num}")
            return False

        print("Sensor 1 CLEAR - stopping Motor 1")
        log_event("phase2_complete", duration_sec=round(phase2_duration, 2))
        stop_motor(MOTOR_1_PINS, motor1_stop, motor1_thread)
        stop_motor(MOTOR_2_PINS, motor2_stop, motor2_thread)

        # Phase 3: drive the card the rest of the way to Sensor 2. Motor 2 restarts
        # in its normal (Phase 1) forward direction alongside Motor 3, which has
        # been running the whole time, instead of relying on Motor 3 alone.
        print("Starting Phase 3 feed (Motor 2 + Motor 3 forward) toward Sensor 2")
        motor2_stop.clear()
        motor2_thread = threading.Thread(
            target=motor_step_sequence,
            args=(MOTOR_2_PINS, STEPPER_SEQ_HALFSPEED, motor2_stop, MOTOR2_FWD_DELAY, True),
            daemon=True
        )
        motor2_thread.start()

        phase3_start = time.time()
        log_event("phase3_wait_block_start", timeout_sec=SENSOR2_BLOCK_TIMEOUT_SEC)
        print("Waiting for Sensor 2 BLOCKED (high)...")
        ok = wait_for_level_stable(sensor2_pin, SENSOR_BLOCKED_LEVEL, SENSOR2_BLOCK_TIMEOUT_SEC, stable_ms=STABLE_TIME_MS)
        phase3_duration = time.time() - phase3_start
        if not ok:
            print("Timeout: Sensor 2 did not go BLOCKED in time")
            log_event("phase3_timeout", duration_sec=round(phase3_duration, 2))
            capture_jam_snapshot(f"sensor2_block_timeout_attempt_{attempt_num}")
            return False

        print("Sensor 2 BLOCKED")
        log_event("phase3_complete", duration_sec=round(phase3_duration, 2))

        # Keep Motors 2 & 3 running briefly after sensor2 triggers to push the card
        # fully clear before stopping (tune if the physical path changes).
        if MOTOR3_EXTRA_FEED_SEC > 0:
            print(f"Keeping Motors 2 & 3 running for {MOTOR3_EXTRA_FEED_SEC:.2f}s after sensor2 triggers")
            time.sleep(MOTOR3_EXTRA_FEED_SEC)
            log_event("motor3_extra_feed_complete", duration_sec=MOTOR3_EXTRA_FEED_SEC)

        print("Stopping Motors 2 & 3")
        stop_motor(MOTOR_2_PINS, motor2_stop, motor2_thread)
        stop_motor(MOTOR_3_PINS, motor3_stop, motor3_thread)
        log_event("cycle_success", total_duration_sec=round(time.time() - cycle_start, 2))
        return True
    finally:
        stop_motor(MOTOR_1_PINS, motor1_stop, motor1_thread)
        stop_motor(MOTOR_2_PINS, motor2_stop, motor2_thread)
        stop_motor(MOTOR_3_PINS, motor3_stop, motor3_thread)


try:
    def run_feed_attempt_block():
        for attempt in range(1, FEED_CYCLE_MAX_ATTEMPTS + 1):
            if run_feed_cycle(attempt):
                return True
            if attempt < FEED_CYCLE_MAX_ATTEMPTS:
                print(f"Feed cycle failed on attempt {attempt}. Retrying...")
        return False

    # A card still blocking Sensor 2 (one the card servo didn't release) would
    # make Phase 3 pass at once and stack the next card behind it, so refuse.
    if wait_for_level_stable(sensor2_pin, SENSOR_BLOCKED_LEVEL, SENSOR2_PRECHECK_SEC, stable_ms=STABLE_TIME_MS):
        print("Sensor 2 is already BLOCKED: a card is still at the card servo. Not feeding another.")
        log_event("sensor2_blocked_before_feed")
        pi.stop()
        print(CARD_WAITING_EXIT_CODE)
        sys.exit(CARD_WAITING_EXIT_CODE)

    success = run_feed_attempt_block()

    if not success:
        log_event("recovery_sequence_start")
        run_recovery_sequence()
        print("Retrying feed cycle attempts after recovery sequence...")
        success = run_feed_attempt_block()

    log_event("run_complete", success=success)
    pi.stop()
    print("0" if success else "1")
    sys.exit(0 if success else 1)

except KeyboardInterrupt:
    print("Stopping motors due to KeyboardInterrupt...")
    pi.stop()
    print("1")
    sys.exit(1)
