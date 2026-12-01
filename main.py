import platform
import threading
import time
from flask import Flask, jsonify, render_template, request

IS_PI = platform.system() == "Linux"

if IS_PI:
    import board
    import RPi.GPIO as GPIO
    from cedargrove_nau7802 import NAU7802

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

# Station 2: Sugar DC Motor + NAU7802 Load Cell (I2C: GPIO 2 SDA, GPIO 3 SCL)
SUGAR_MOTOR_PIN = 12

# Station 3: Boba Servo
BOBA_SERVO_PIN = 13

# Station 4 (Start/Finish): Mixer Servo + Mixer DC Motor
MIXER_SERVO_PIN = 19
MIXER_MOTOR_PIN = 26

# Status LED (Common Cathode RGB or separate Red/Green LEDs)
LED_RED_PIN = 4
LED_GREEN_PIN = 25

# Relay / Driver Logic (Set to GPIO.LOW / GPIO.HIGH for active-low relay boards)
ACTIVE_ON = GPIO.LOW if IS_PI else 0
ACTIVE_OFF = GPIO.HIGH if IS_PI else 1

# ==============================================================================
# 2. CALIBRATION & RECIPE THRESHOLDS
# ==============================================================================
# Distance Sensor
ULTRASONIC_TIMEOUT = 0.040
MAX_ECHO = 0.0117
HAND_THRESHOLD_M = 0.50  # 0.5 meters

# NAU7802 Load Cell (ADC counts per gram - calibrate with a known weight)
CALIBRATION_FACTOR = 420.0

# Drink Mapping -> Which pump & how many grams to dispense
DRINK_CONFIG = {
    "silly_seal": {"name": "Silly Seal Special", "pump": PUMP_1_PIN, "grams": 200},
    "polar_prince": {"name": "Polar Prince", "pump": PUMP_2_PIN, "grams": 220},
    "december_delight": {"name": "December Delight", "pump": PUMP_3_PIN, "grams": 250},
}

# Sugar Level -> Target grams measured by the strain sensor
SUGAR_GRAMS = {
    "0": 0,
    "50": 15,
    "100": 30,
}

# Boba Servo Settings
BOBA_OPEN_ANGLE = 30
BOBA_REST_ANGLE = 0
BOBA_HOLD_SECONDS = 2.0  # Time boba gate stays open at 30 degrees

# Mixer Settings
MIXER_DOWN_ANGLE = 90    # Angle to lower mixer motor into cup
MIXER_UP_ANGLE = 0       # Resting raised angle
MIX_DURATION_SECONDS = 4.0

# ==============================================================================
# 3. GLOBAL STATE & HARDWARE INITIALIZATION
# ==============================================================================
USER_PRESENT = False
IS_DISPENSING = False
ORDER_LOCK = threading.Lock()

nau7802 = None
boba_pwm = None
mixer_pwm = None
stepper_state = 0
stepper_absolute = 0


def set_led(red_on: bool, green_on: bool):
    if not IS_PI:
        return
    GPIO.output(LED_RED_PIN, GPIO.HIGH if red_on else GPIO.LOW)
    GPIO.output(LED_GREEN_PIN, GPIO.HIGH if green_on else GPIO.LOW)


def init_hardware():
    global nau7802, boba_pwm, mixer_pwm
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
    for pin in [PUMP_1_PIN, PUMP_2_PIN, PUMP_3_PIN, SUGAR_MOTOR_PIN, MIXER_MOTOR_PIN]:
        GPIO.setup(pin, GPIO.OUT, initial=ACTIVE_OFF)

    # LEDs (Start Green = Ready)
    GPIO.setup(LED_RED_PIN, GPIO.OUT, initial=GPIO.LOW)
    GPIO.setup(LED_GREEN_PIN, GPIO.OUT, initial=GPIO.HIGH)

    # Servos (50 Hz PWM)
    GPIO.setup(BOBA_SERVO_PIN, GPIO.OUT)
    boba_pwm = GPIO.PWM(BOBA_SERVO_PIN, 50)
    boba_pwm.start(0)

    GPIO.setup(MIXER_SERVO_PIN, GPIO.OUT)
    mixer_pwm = GPIO.PWM(MIXER_SERVO_PIN, 50)
    mixer_pwm.start(0)

    # NAU7802 Load Cell over I2C
    try:
        i2c = board.I2C()
        nau7802 = NAU7802(i2c, address=0x2A, active_channels=1)
        nau7802.enable(True)
        nau7802.channel = 1
        nau7802.calibrate("INTERNAL")
        nau7802.calibrate("OFFSET")
        for _ in range(5):
            while not nau7802.available():
                time.sleep(0.005)
            _ = nau7802.read()
        print("NAU7802 load cell initialized.")
    except Exception as e:
        print(f"NAU7802 initialization warning: {e}")


# ==============================================================================
# 4. ULTRASONIC HAND-DETECTION BACKGROUND THREAD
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
    global USER_PRESENT
    if not IS_PI:
        USER_PRESENT = True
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
    delay = 60.0 / 200.0 / 60.0  # 60 RPM

    GPIO.output(STEPPER_SLEEP_PIN, GPIO.HIGH)
    time.sleep(0.05)
    try:
        for _ in range(50):
            stepper_state = (stepper_state + direction) % 4
            stepper_absolute += direction
            coils = step_sequence[stepper_state]
            for pin, val in zip(STEPPER_COILS, coils):
                GPIO.output(pin, val)
            time.sleep(delay)
    finally:
        for pin in STEPPER_COILS:
            GPIO.output(pin, GPIO.LOW)
        GPIO.output(STEPPER_SLEEP_PIN, GPIO.LOW)


def read_scale_grams(samples=3):
    if not IS_PI or nau7802 is None:
        return 0.0
    total = 0.0
    for _ in range(samples):
        while not nau7802.available():
            time.sleep(0.005)
        total += nau7802.read()
    return (total / samples) / CALIBRATION_FACTOR


def dispense_by_weight(motor_pin, target_grams, max_timeout=15.0):
    """Turns on a pump or DC motor until the NAU7802 gains target_grams."""
    if target_grams <= 0:
        return
    if not IS_PI:
        time.sleep(1.0)
        return

    baseline_g = read_scale_grams(samples=5)
    target_total_g = baseline_g + target_grams
    start_time = time.time()

    GPIO.output(motor_pin, ACTIVE_ON)
    try:
        while True:
            current_g = read_scale_grams(samples=3)
            if current_g >= target_total_g:
                print(f"Target reached: +{current_g - baseline_g:.1f}g")
                break
            if time.time() - start_time > max_timeout:
                print("Timeout reached while dispensing.")
                break
            time.sleep(0.02)
    finally:
        GPIO.output(motor_pin, ACTIVE_OFF)


def angle_to_duty(angle):
    # Standard 50Hz hobby servo duty cycle (~2.5% at 0 deg to ~12.5% at 180 deg)
    # Adjust if your specific servo uses the 1.125/30 scaling from servo_motor.py
    return 2.5 + (angle / 180.0) * 10.0


def move_servo(pwm_obj, angle):
    if not IS_PI or pwm_obj is None:
        return
    pwm_obj.ChangeDutyCycle(angle_to_duty(angle))
    time.sleep(0.45)
    pwm_obj.ChangeDutyCycle(0)


def dispense_boba():
    """Moves boba servo 30 degrees, waits BOBA_HOLD_SECONDS, returns to 0."""
    if not IS_PI:
        time.sleep(1.0)
        return
    move_servo(boba_pwm, BOBA_OPEN_ANGLE)
    time.sleep(BOBA_HOLD_SECONDS)
    move_servo(boba_pwm, BOBA_REST_ANGLE)


def mix_drink():
    """Starts mixer DC motor, lowers it via servo, mixes, raises back up, stops motor."""
    if not IS_PI:
        time.sleep(1.5)
        return
    GPIO.output(MIXER_MOTOR_PIN, ACTIVE_ON)
    try:
        move_servo(mixer_pwm, MIXER_DOWN_ANGLE)
        time.sleep(MIX_DURATION_SECONDS)
    finally:
        move_servo(mixer_pwm, MIXER_UP_ANGLE)
        GPIO.output(MIXER_MOTOR_PIN, ACTIVE_OFF)


# ==============================================================================
# 6. FULL DRINK MAKING SEQUENCE
# ==============================================================================
def make_drink_sequence(drink_key: str, sugar_level: str):
    global IS_DISPENSING, USER_PRESENT

    drink_info = DRINK_CONFIG[drink_key]
    pump_pin = drink_info["pump"]
    drink_target_g = drink_info["grams"]
    sugar_target_g = SUGAR_GRAMS[sugar_level]

    IS_DISPENSING = True
    set_led(red_on=True, green_on=False)  # Red LED while drink is being made

    try:
        # Step 1: Rotate 90 degrees to Station 1 (Drink Pump 1, 2, or 3)
        print("Rotating 90° to Station 1 (Drink)...")
        rotate_90_degrees()
        print(f"Dispensing {drink_info['name']} ({drink_target_g}g)...")
        dispense_by_weight(pump_pin, drink_target_g, max_timeout=20.0)

        # Step 2: Rotate 90 degrees to Station 2 (Sugar DC Motor + Strain Sensor)
        print("Rotating 90° to Station 2 (Sugar)...")
        rotate_90_degrees()
        if sugar_target_g > 0:
            print(f"Dispensing {sugar_level}% sugar ({sugar_target_g}g)...")
            dispense_by_weight(SUGAR_MOTOR_PIN, sugar_target_g, max_timeout=15.0)
        else:
            print("0% sugar selected; skipping sugar dispense.")

        # Step 3: Rotate 90 degrees to Station 3 (Boba Servo)
        print("Rotating 90° to Station 3 (Boba)...")
        rotate_90_degrees()
        print("Dispensing boba...")
        dispense_boba()

        # Step 4: Rotate 90 degrees back to Start (Station 4 / Pickup) & Mix
        print("Rotating 90° back to Start (Mixer)...")
        rotate_90_degrees()
        print("Mixing drink...")
        mix_drink()

        print("Drink complete!")
    finally:
        # Ensure all actuators are safely off and switch LED to Green
        if IS_PI:
            for pin in [PUMP_1_PIN, PUMP_2_PIN, PUMP_3_PIN, SUGAR_MOTOR_PIN, MIXER_MOTOR_PIN]:
                GPIO.output(pin, ACTIVE_OFF)
        set_led(red_on=False, green_on=True)
        IS_DISPENSING = False
        if IS_PI:
            USER_PRESENT = False  # Re-lock UI until next hand wave


# ==============================================================================
# 7. FLASK WEB SERVER ROUTES
# ==============================================================================
@app.route("/")
def index():
    return render_template("index.html")


@app.route("/api/presence", methods=["GET"])
def api_presence():
    """Polled by index.html to unlock the UI when a hand approaches the sensor."""
    return jsonify({
        "active": USER_PRESENT,
        "busy": IS_DISPENSING,
    })


@app.route("/api/execute", methods=["POST"])
def api_execute():
    data = request.get_json() or {}
    drink = data.get("drink")
    sugar = str(data.get("sugar"))

    if drink not in DRINK_CONFIG or sugar not in SUGAR_GRAMS:
        return jsonify({"status": "error", "output": "Invalid drink or sugar selection."}), 400

    if not USER_PRESENT and IS_PI:
        return jsonify({"status": "error", "output": "Wave hand near sensor to start."}), 403

    if not ORDER_LOCK.acquire(blocking=False):
        return jsonify({"status": "error", "output": "Machine is already making a drink."}), 409

    try:
        make_drink_sequence(drink, sugar)
        return jsonify({
            "status": "success",
            "is_mock": not IS_PI,
            "output": f"{DRINK_CONFIG[drink]['name']} ({sugar}% Sugar) is ready!",
        })
    except Exception as e:
        return jsonify({"status": "error", "output": str(e)}), 500
    finally:
        ORDER_LOCK.release()


if __name__ == "__main__":
    init_hardware()
    threading.Thread(target=distance_monitor_loop, daemon=True).start()
    try:
        app.run(host="0.0.0.0", port=5000, debug=False, threaded=True)
    finally:
        if IS_PI:
            if boba_pwm:
                boba_pwm.stop()
            if mixer_pwm:
                mixer_pwm.stop()
            GPIO.cleanup()