import platform
import threading
import time
import traceback
from flask import Flask, jsonify, render_template, request

IS_PI = platform.system() == "Linux"

if IS_PI:
    import RPi.GPIO as GPIO
    from nau7802 import NAU7802

app = Flask(__name__)

# ==============================================================================
# 1. GPIO PIN CONFIGURATION (BCM NUMBERING - UPDATE TO MATCH YOUR WIRING)
# ==============================================================================
# Ultrasonic Distance Sensor
TRIG_PIN = 5
ECHO_PIN = 6

# Stepper Motor (Turntable)
STEPPER_COILS = [17, 27, 22, 23]  # AIN1, AIN2, BIN1, BIN2
STEPPER_SLEEP_PIN = 24

# Station 1: Drink Pumps (1, 2, 3)
PUMP_1_PIN = 16  # Silly Seal Special
PUMP_2_PIN = 20  # Polar Prince
PUMP_3_PIN = 21  # December Delight

# Station 2: Sugar DC Motor (PWM) + NAU7802 Load Cell (I2C: GPIO 2 SDA, GPIO 3 SCL)
SUGAR_MOTOR_PIN = 14

# Station 3: Boba DC Motor (PWM)
BOBA_MOTOR_PIN = 15

# Station 4 (Start/Finish): Mixer Servo + Mixer DC Motor
MIXER_SERVO_PIN = 18
MIXER_MOTOR_PIN = 26

# Status LED (Common Cathode RGB or separate Red/Green LEDs)
LED_RED_PIN = 4
LED_GREEN_PIN = 25

# Relay / Driver Logic (Set to GPIO.LOW / GPIO.HIGH for active-low relay boards)
ACTIVE_ON = GPIO.HIGH if IS_PI else 0
ACTIVE_OFF = GPIO.LOW if IS_PI else 1

# ==============================================================================
# 2. CALIBRATION, TARGET WEIGHTS & FALLBACK TIMERS
# ==============================================================================
# Distance Sensor & Inactivity Timeout
ULTRASONIC_TIMEOUT = 0.040
MAX_ECHO = 0.0117
HAND_THRESHOLD_M = 0.10
IDLE_TIMEOUT_SECONDS = 120.0  # 2 minutes before UI re-locks and LED returns to blinking green

# NAU7802 Load Cell Settings
CALIBRATION_FACTOR = 420.0    # ADC counts per gram - calibrate with a known weight
REQUIRED_WEIGHT_HITS = 5      # Consecutive readings over target before advancing station
SCALE_STALL_TIMEOUT = 5     # Switch to timer fallback if scale sees no weight gain for 2.5s

# Drink Mapping -> Pump pin, target grams (when scale works), and fallback seconds (when scale fails)
DRINK_CONFIG = {
    "silly_seal": {
        "name": "Silly Seal Special",
        "pump": PUMP_1_PIN,
        "grams": 200,
        "fallback_sec": 12.0,
    },
    "polar_prince": {
        "name": "Polar Prince",
        "pump": PUMP_2_PIN,
        "grams": 200,
        "fallback_sec": 12.0,
    },
    "december_delight": {
        "name": "December Delight",
        "pump": PUMP_3_PIN,
        "grams": 200,
        "fallback_sec": 12.0,
    },
}

# Sugar Level -> Target grams (when scale works) and fallback seconds (when scale fails)
SUGAR_CONFIG = {
    "0": {"grams": 0, "fallback_sec": 0.0},
    "50": {"grams": 15, "fallback_sec": 3.0},
    "100": {"grams": 30, "fallback_sec": 6.0},
}

# Sugar DC Motor Settings (PWM)
SUGAR_MOTOR_FREQ = 100
SUGAR_MOTOR_SPEED = 70.0      # 40% duty cycle

# Boba DC Motor Settings (PWM)
BOBA_MOTOR_FREQ = 100
BOBA_MOTOR_SPEED = 70        # 4.5% duty cycle
BOBA_DISPENSE_SECONDS = 2.0   # Duration boba DC motor runs

# Mixer Settings
MIXER_DOWN_ANGLE = 150         # Angle to lower mixer motor into cup
MIXER_UP_ANGLE = 0            # Resting raised angle
MIX_DURATION_SECONDS = 4.0

# ==============================================================================
# 3. GLOBAL STATE & HARDWARE INITIALIZATION
# ==============================================================================
USER_PRESENT = False
IS_DISPENSING = False
LAST_ACTIVITY_TIME = 0.0
# LED states: "BLINK_GREEN", "BLINK_RED", "SOLID_RED", "SOLID_GREEN"
LED_STATE = "BLINK_GREEN"
ORDER_LOCK = threading.Lock()

nau7802 = None
sugar_pwm = None
boba_pwm = None
mixer_pwm = None
mixer_DC = None
stepper_state = 0
stepper_absolute = 0


def set_led(red_on: bool, green_on: bool):
    if not IS_PI:
        return
    GPIO.output(LED_RED_PIN, GPIO.HIGH if red_on else GPIO.LOW)
    GPIO.output(LED_GREEN_PIN, GPIO.HIGH if green_on else GPIO.LOW)


def led_blink_loop():
    """Background thread driving the 4 LED states."""
    blink_on = True
    while True:
        state = LED_STATE
        if state == "BLINK_GREEN":
            set_led(red_on=False, green_on=blink_on)
        elif state == "BLINK_RED":
            set_led(red_on=blink_on, green_on=False)
        elif state == "SOLID_RED":
            set_led(red_on=True, green_on=False)
        elif state == "SOLID_GREEN":
            set_led(red_on=False, green_on=True)

        blink_on = not blink_on
        time.sleep(0.4)


def try_init_scale():
    """Attempts to initialize and tare the NAU7802 load cell; returns instance or None."""
    if not IS_PI:
        return None
    try:
        sensor = NAU7802(bus_num=1, address=0x2A, gain=128, sample_rate=10, ldo_voltage=3.0)
        sensor.set_calibration_factor(CALIBRATION_FACTOR)
        sensor.tare(samples=10)
        print("NAU7802 load cell initialized and tared.")
        return sensor
    except Exception as e:
        print(f"NAU7802 unavailable ({e}); will use fallback timers.")
        return None


def init_hardware():
    global nau7802, sugar_pwm, boba_pwm, mixer_pwm, mixer_DC
    if not IS_PI:
        return

    GPIO.setwarnings(False)
    GPIO.setmode(GPIO.BCM)

    # Ultrasonic pins
    GPIO.setup(TRIG_PIN, GPIO.OUT, initial=GPIO.LOW)
    GPIO.setup(ECHO_PIN, GPIO.IN)

    # Stepper pins (keep asleep until needed)
    GPIO.setup(STEPPER_SLEEP_PIN, GPIO.OUT, initial=GPIO.LOW)
    for pin in STEPPER_COILS:
        GPIO.setup(pin, GPIO.OUT, initial=GPIO.LOW)

    # Pumps & DC Motors (all OFF initially)
    for pin in [PUMP_1_PIN, PUMP_2_PIN, PUMP_3_PIN, MIXER_MOTOR_PIN]:
        GPIO.setup(pin, GPIO.OUT, initial=ACTIVE_OFF)

    # LEDs (driven by led_blink_loop)
    GPIO.setup(LED_RED_PIN, GPIO.OUT, initial=GPIO.LOW)
    GPIO.setup(LED_GREEN_PIN, GPIO.OUT, initial=GPIO.LOW)

    # Sugar DC Motor (100 Hz PWM at 40% duty cycle)
    GPIO.setup(SUGAR_MOTOR_PIN, GPIO.OUT, initial=ACTIVE_OFF)
    sugar_pwm = GPIO.PWM(SUGAR_MOTOR_PIN, SUGAR_MOTOR_FREQ)
    sugar_pwm.start(0)

    # Boba DC Motor (100 Hz PWM)
    GPIO.setup(BOBA_MOTOR_PIN, GPIO.OUT, initial=ACTIVE_OFF)
    boba_pwm = GPIO.PWM(BOBA_MOTOR_PIN, BOBA_MOTOR_FREQ)
    boba_pwm.start(0)

    # Mixer Servo (50 Hz PWM)
    GPIO.setup(MIXER_SERVO_PIN, GPIO.OUT)
    mixer_pwm = GPIO.PWM(MIXER_SERVO_PIN, 50)
    mixer_pwm.start(0)

    #Mixer DC (50 Hz PWM)
    GPIO.setup(MIXER_MOTOR_PIN, GPIO.OUT)
    mixer_DC = GPIO.PWM(MIXER_MOTOR_PIN, 50)
    mixer_DC.start(0)
    

    # NAU7802 Load Cell over I2C (non-fatal if disconnected)
    nau7802 = try_init_scale()


# ==============================================================================
# 4. ULTRASONIC HAND-DETECTION & 2-MINUTE TIMEOUT THREAD
# ==============================================================================
def measure_distance_m():
    if GPIO.input(ECHO_PIN):
        return None
    GPIO.output(TRIG_PIN, GPIO.HIGH)
    time.sleep(10e-6)
    GPIO.output(TRIG_PIN, GPIO.LOW)

    t_trig = time.perf_counter()
    while GPIO.input(ECHO_PIN) == 0:
        if time.perf_counter() - t_trig > ULTRASONIC_TIMEOUT:
            return None

    start = time.perf_counter()
    while GPIO.input(ECHO_PIN) == 1:
        if time.perf_counter() - start > ULTRASONIC_TIMEOUT:
            return None

    width = time.perf_counter() - start
    if not (0 < width <= MAX_ECHO):
        return None
    return (343.0 * width) / 2.0


def distance_monitor_loop():
    global USER_PRESENT, LED_STATE, LAST_ACTIVITY_TIME
    if not IS_PI:
        USER_PRESENT = True
        LED_STATE = "BLINK_RED"
        return

    consecutive_count = 0
    while True:
        dist = measure_distance_m()
        if dist is not None and dist < HAND_THRESHOLD_M:
            consecutive_count += 1
        elif dist is not None:
            consecutive_count = 0

        if consecutive_count >= 3:
            USER_PRESENT = True
            LAST_ACTIVITY_TIME = time.monotonic()
            if not IS_DISPENSING:
                LED_STATE = "BLINK_RED"

        # Reset UI and LED if 2 minutes pass with no order placed
        if USER_PRESENT and not IS_DISPENSING:
            if (time.monotonic() - LAST_ACTIVITY_TIME) >= IDLE_TIMEOUT_SECONDS:
                USER_PRESENT = False
                LED_STATE = "BLINK_GREEN"
                consecutive_count = 0
                print("2-minute inactivity timeout reached; UI locked and LED set to blinking green.")

        time.sleep(0.05)


# ==============================================================================
# 5. HARDWARE ACTUATOR HELPERS
# ==============================================================================
def rotate_90_degrees(direction=1):
    """Rotates the stepper turntable 90 degrees (50 steps of a 200-step motor)."""
    global stepper_state, stepper_absolute
    if not IS_PI:
        time.sleep(0.5)
        return

    step_sequence = [
        (1, 0, 1, 0),
        (0, 1, 1, 0),
        (0, 1, 0, 1),
        (1, 0, 0, 1),
    ]
    RPM = 10.0 
    delay = 60.0 / 200.0 / RPM  

    GPIO.output(STEPPER_SLEEP_PIN, GPIO.HIGH)
    time.sleep(0.1)
    try:
        for _ in range(50):
            stepper_state = (stepper_state + direction) % 4
            stepper_absolute += direction
            coils = step_sequence[stepper_state]
            for pin, val in zip(STEPPER_COILS, coils):
                GPIO.output(pin, val)
            time.sleep(delay)
    finally:
        time.sleep(0.5)
        for pin in STEPPER_COILS:
            GPIO.output(pin, GPIO.LOW)
        GPIO.output(STEPPER_SLEEP_PIN, GPIO.LOW)


def read_scale_grams(samples=1):
    """Safely reads calibrated grams; returns None on any I2C/timeout error."""
    global nau7802
    if not IS_PI or nau7802 is None:
        return None
    try:
        return nau7802.get_weight(samples=samples)
    except Exception as e:
        print(f"NAU7802 read error ({e}); switching to timer fallback.")
        try:
            nau7802.close()
        except Exception:
            pass
        nau7802 = None
        return None


def _motor_on(motor_pin):
    if motor_pin == SUGAR_MOTOR_PIN:
        if sugar_pwm is not None:
            sugar_pwm.ChangeDutyCycle(SUGAR_MOTOR_SPEED)
    else:
        GPIO.output(motor_pin, ACTIVE_ON)


def _motor_off(motor_pin):
    if motor_pin == SUGAR_MOTOR_PIN:
        if sugar_pwm is not None:
            sugar_pwm.ChangeDutyCycle(0)
    else:
        GPIO.output(motor_pin, ACTIVE_OFF)


def run_timed_fallback(motor_pin, duration_sec, reason="Scale unavailable"):
    """Runs the pump/motor for a fixed number of seconds when the scale isn't working."""
    if duration_sec <= 0:
        return
    print(f"{reason}; dispensing on timer for {duration_sec:.2f}s.")
    _motor_on(motor_pin)
    try:
        time.sleep(duration_sec)
    finally:
        _motor_off(motor_pin)


def dispense_by_weight(motor_pin, target_grams, fallback_sec=3.0, max_timeout=15.0):
    """
    Dispenses until the NAU7802 reads >= target_grams for 5 consecutive readings.
    Automatically falls back to `fallback_sec` timer if the scale is missing,
    throws an I2C/timeout error mid-run, or stalls with no weight increase.
    """
    global nau7802

    if target_grams <= 0 and fallback_sec <= 0:
        return
    if not IS_PI:
        time.sleep(1.0)
        return

    # If scale failed at startup, try one quick reconnect; otherwise use timer immediately
    if nau7802 is None:
        nau7802 = try_init_scale()
    if nau7802 is None:
        run_timed_fallback(motor_pin, fallback_sec, reason="Scale offline")
        return

    time.sleep(0.25)  # Let turntable vibrations settle
    baseline_g = read_scale_grams(samples=3)
    if baseline_g is None:
        run_timed_fallback(motor_pin, fallback_sec, reason="Baseline scale read failed")
        return

    target_total_g = baseline_g + target_grams
    start_time = time.monotonic()
    last_progress_time = start_time
    peak_gain_g = 0.0
    consecutive_hits = 0

    _motor_on(motor_pin)
    try:
        while True:
            now = time.monotonic()
            elapsed = now - start_time
            current_g = read_scale_grams(samples=1)

            # Case 1: Scale threw an I2C/timeout error mid-dispense -> finish remaining fallback time
            if current_g is None:
                remaining_sec = max(0.0, fallback_sec - elapsed)
                print(f"Scale dropped mid-dispense; finishing remaining {remaining_sec:.2f}s on timer.")
                if remaining_sec > 0:
                    time.sleep(remaining_sec)
                break

            gained_g = current_g - baseline_g

            # Track weight progress to detect a dead/unresponsive scale
            if gained_g > peak_gain_g + 0.5:
                peak_gain_g = gained_g
                last_progress_time = now

            # Case 2: Target reached for 5 consecutive measurements
            if current_g >= target_total_g:
                consecutive_hits += 1
                if consecutive_hits >= REQUIRED_WEIGHT_HITS:
                    print(f"Target reached ({REQUIRED_WEIGHT_HITS} consecutive hits): +{gained_g:.1f}g")
                    break
            else:
                consecutive_hits = 0

            # Case 3: Scale is returning flat numbers (not sensing weight) -> finish remaining timer
            if (now - last_progress_time) >= SCALE_STALL_TIMEOUT:
                remaining_sec = max(0.0, fallback_sec - elapsed)
                print(f"No weight change detected for {SCALE_STALL_TIMEOUT}s; finishing {remaining_sec:.2f}s on timer.")
                if remaining_sec > 0:
                    time.sleep(remaining_sec)
                break

            # Case 4: Hard safety timeout
            if elapsed > max_timeout:
                print(f"Max safety timeout reached (+{gained_g:.1f}g).")
                break

            time.sleep(0.1)
    finally:
        _motor_off(motor_pin)


def angle_to_duty(angle):
    return 2.5 + (angle / 180.0) * 10.0


def move_servo(pwm_obj, angle):
    if not IS_PI or pwm_obj is None:
        return
    pwm_obj.ChangeDutyCycle(angle_to_duty(angle))
    time.sleep(2)
    pwm_obj.ChangeDutyCycle(0)

def run_motor(pwm_obj, speed):
    if not IS_PI or pwm_obj is None:
        return
    pwm_obj.ChangeDutyCycle(speed)


def dispense_boba():
    """Runs the boba DC motor at 4.5% duty cycle for BOBA_DISPENSE_SECONDS."""
    if not IS_PI or boba_pwm is None:
        time.sleep(1.0)
        return
    boba_pwm.ChangeDutyCycle(BOBA_MOTOR_SPEED)
    try:
        time.sleep(BOBA_DISPENSE_SECONDS)
    finally:
        boba_pwm.ChangeDutyCycle(0)


def mix_drink():
    if not IS_PI:
        time.sleep(1.5)
        return
    move_servo(mixer_pwm, MIXER_DOWN_ANGLE)

    run_motor(mixer_DC, 40)
    time.sleep(MIX_DURATION_SECONDS)
    run_motor(mixer_DC, 0)
    
    move_servo(mixer_pwm, MIXER_UP_ANGLE)


# ==============================================================================
# 6. FULL DRINK MAKING SEQUENCE
# ==============================================================================
def make_drink_sequence(drink_key: str, sugar_level: str):
    global IS_DISPENSING, LED_STATE, LAST_ACTIVITY_TIME

    drink_info = DRINK_CONFIG[drink_key]
    pump_pin = drink_info["pump"]
    drink_target_g = drink_info["grams"]
    drink_fallback_sec = drink_info["fallback_sec"]

    sugar_info = SUGAR_CONFIG[sugar_level]
    sugar_target_g = sugar_info["grams"]
    sugar_fallback_sec = sugar_info["fallback_sec"]

    IS_DISPENSING = True
    LED_STATE = "SOLID_RED"  # Solid Red while drink is being made

    try:
        # Step 1: Rotate 90 degrees to Station 1 (Drink Pump 1, 2, or 3)
        print("Rotating 90° to Station 1 (Drink)...")
        rotate_90_degrees()
        print(f"Dispensing {drink_info['name']} ({drink_target_g}g / fallback {drink_fallback_sec}s)...")
        dispense_by_weight(
            pump_pin,
            drink_target_g,
            fallback_sec=drink_fallback_sec,
            max_timeout=20.0,
        )
        time.sleep(0.5)

        # Step 2: Rotate 90 degrees to Station 2 (Sugar DC Motor + Strain Sensor)
        print("Rotating 90° to Station 2 (Sugar)...")
        rotate_90_degrees()
        if sugar_target_g > 0 or sugar_fallback_sec > 0:
            print(f"Dispensing {sugar_level}% sugar ({sugar_target_g}g / fallback {sugar_fallback_sec}s)...")
            dispense_by_weight(
                SUGAR_MOTOR_PIN,
                sugar_target_g,
                fallback_sec=sugar_fallback_sec,
                max_timeout=15.0,
            )
        else:
            print("0% sugar selected; skipping sugar dispense.")
        time.sleep(0.50)

        # Step 3: Rotate 90 degrees to Station 3 (Boba DC Motor)
        print("Rotating 90° to Station 3 (Boba)...")
        rotate_90_degrees()
        print("Dispensing boba...")
        dispense_boba()
        time.sleep(0.5)

        # Step 4: Rotate 90 degrees back to Start (Station 4 / Pickup) & Mix
        print("Rotating 90° back to Start (Mixer)...")
        rotate_90_degrees()
        print("Mixing drink...")
        mix_drink()
        

        print("Drink complete!")
    finally:
        if IS_PI:
            for pin in [PUMP_1_PIN, PUMP_2_PIN, PUMP_3_PIN, MIXER_MOTOR_PIN]:
                GPIO.output(pin, ACTIVE_OFF)
            if sugar_pwm:
                sugar_pwm.ChangeDutyCycle(0)
            if boba_pwm:
                boba_pwm.ChangeDutyCycle(0)
        IS_DISPENSING = False
        LAST_ACTIVITY_TIME = time.monotonic()  # Start 2-minute idle window after completion
        LED_STATE = "SOLID_GREEN"  # Green when drink is done


# ==============================================================================
# 7. FLASK WEB SERVER ROUTES
# ==============================================================================
@app.route("/")
def index():
    return render_template("index.html")


@app.route("/api/presence", methods=["GET"])
def api_presence():
    """Polled by index.html to unlock/lock the UI based on hand presence and 2-min timeout."""
    return jsonify({
        "active": USER_PRESENT,
        "busy": IS_DISPENSING,
    })


@app.route("/api/execute", methods=["POST"])
def api_execute():
    global LAST_ACTIVITY_TIME
    data = request.get_json() or {}
    drink = data.get("drink")
    sugar = str(data.get("sugar"))

    if drink not in DRINK_CONFIG or sugar not in SUGAR_CONFIG:
        return jsonify({"status": "error", "output": "Invalid drink or sugar selection."}), 400

    if not USER_PRESENT and IS_PI:
        return jsonify({"status": "error", "output": "Wave hand near sensor to start."}), 403

    if not ORDER_LOCK.acquire(blocking=False):
        return jsonify({"status": "error", "output": "Machine is already making a drink."}), 409

    LAST_ACTIVITY_TIME = time.monotonic()

    try:
        make_drink_sequence(drink, sugar)
        return jsonify({
            "status": "success",
            "is_mock": not IS_PI,
            "output": f"{DRINK_CONFIG[drink]['name']} ({sugar}% Sugar) is ready!",
        })
    except Exception as e:
        traceback.print_exc()
        return jsonify({"status": "error", "output": str(e)}), 500
    finally:
        ORDER_LOCK.release()


if __name__ == "__main__":
    init_hardware()
    threading.Thread(target=led_blink_loop, daemon=True).start()
    threading.Thread(target=distance_monitor_loop, daemon=True).start()
    try:
        app.run(host="0.0.0.0", port=5000, debug=False, threaded=True)
    finally:
        if IS_PI:
            set_led(red_on=False, green_on=False)
            if sugar_pwm:
                sugar_pwm.stop()
            if boba_pwm:
                boba_pwm.stop()
            if mixer_pwm:
                mixer_pwm.stop()
            if nau7802:
                nau7802.close()
            GPIO.cleanup()