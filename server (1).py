#!/usr/bin/env python3
"""Raspberry Pi backend for the University of Toledo pill-dispenser website.

This server is intentionally matched to the API already used by index.html.
Prototype hardware behavior:
  - 4 independent dispenser servos
  - 4 independent IR sensors (one sensor per dispenser)
  - Slot 1 confirmed pair: Servo GPIO18 + IR GPIO17
  - Selected slot servo runs at its configured SERVO_SPEEDS pulse width
  - That slot's IR sensor stops the servo when a pill is detected
  - The same IR sensor watches briefly for a second pill (double feed)

Run on the Raspberry Pi, then open http://raspberrypi.local:8080
Connection key default: toledo123
Override with: PILL_API_TOKEN='your-key' python3 server.py
"""

from __future__ import annotations

import json
import os
import signal
import sys
import threading
import time
import uuid
from copy import deepcopy
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from flask import Flask, jsonify, request, send_from_directory

# ---------------------------------------------------------------------------
# Hardware configuration
# ---------------------------------------------------------------------------
# One servo and one IR sensor for EACH medication slot.
#
# Slot 1 uses your already-tested GPIO18 / GPIO17 pair.
# Slots 2-4 use suggested GPIOs below. Change them here if you wire them
# differently. Use BCM GPIO numbers, not physical header pin numbers.
SERVO_GPIOS = {
    1: 18,
    2: 23,
    3: 24,
    4: 25,
}

IR_GPIOS = {
    1: 17,
    2: 27,
    3: 22,
    4: 16,
}

# Individual continuous-rotation servo pulse widths (microseconds).
# 1500 us is nominal neutral; 0 disables PWM (detach).
SERVO_SPEEDS = {
    1: 1550,  # GPIO18
    2: 1550,  # GPIO23
    3: 1550,  # GPIO24
    4: 1550,  # GPIO25
}

# Recovery when no pill has been detected yet.
DISPENSE_TIMEOUT_SECONDS = 20.0
JITTER_INTERVAL_SECONDS = 5.0
JAM_REVERSE_SPEED = 1400  # us; calibrate reverse with empty hoppers.
JAM_REVERSE_SECONDS = 0.20
JAM_PAUSE_SECONDS = 0.10

# Poll quickly because your IR sensors are directly below each pill hole.
SENSOR_POLL_SECONDS = 0.001

# After the first pill clears its IR sensor, watch briefly for another beam break.
DOUBLE_FEED_WINDOW = 0.15

# Verification gate (limited-angle servo)
# 90 = flat / waiting for pill
# 0   = accepted pill -> route to user/front opening
# 180 = rejected pill(s) -> route to rejection bin
GATE_GPIO = 13
GATE_FLAT_ANGLE = 90
GATE_ACCEPT_ANGLE = 0
GATE_REJECT_ANGLE = 180

# Keep the tray tilted long enough for the pill(s) to slide off, then return flat.
GATE_HOLD_SECONDS = 0.8

# Re-establish the flat position and allow motion to finish before dispensing.
# IMPORTANT: the ramp must remain mechanically stable and flat without PWM.
GATE_SETTLE_SECONDS = 1.0

API_TOKEN = os.environ.get("PILL_API_TOKEN", "toledo123")
PORT = int(os.environ.get("PILL_PORT", "8080"))
MOCK_GPIO = os.environ.get("PILL_MOCK", "0") == "1"

BASE_DIR = Path(__file__).resolve().parent
DATA_FILE = BASE_DIR / "pill_data.json"

# ---------------------------------------------------------------------------
# GPIO objects
# ---------------------------------------------------------------------------
servo_pi = None
servo_pwm_lock = threading.Lock()
ir_sensors = {}
gate = None
gate_factory = None
gate_lock = threading.RLock()
gate_pwm_on = False
gate_flat_settled = False
gate_shutting_down = False
GPIO_AVAILABLE = False
gate_position = f"{GATE_FLAT_ANGLE}° Flat"

if not MOCK_GPIO:
    try:
        import pigpio
        from gpiozero import Button, AngularServo
        from gpiozero.pins.pigpio import PiGPIOFactory

        # Use the same direct pigpio method as the standalone speed test.
        servo_pi = pigpio.pi()
        if not servo_pi.connected:
            raise RuntimeError("pigpio is not running")
        if set(SERVO_SPEEDS) != set(SERVO_GPIOS):
            raise ValueError("Configure one speed per dispenser slot")
        for pulse in list(SERVO_SPEEDS.values()) + [JAM_REVERSE_SPEED]:
            if not isinstance(pulse, int) or not 1000 <= pulse <= 2000:
                raise ValueError("Dispenser pulse widths must be 1000-2000 us")
        for gpio in SERVO_GPIOS.values():
            servo_pi.set_servo_pulsewidth(gpio, 0)

        # One dedicated IR sensor for each dispenser.
        ir_sensors = {
            slot: Button(gpio, pull_up=True)
            for slot, gpio in IR_GPIOS.items()
        }

        # The limited verification-gate servo uses pigpio for smoother PWM.
        # Run `sudo pigpiod` before server.py, or enable pigpiod at boot.
        gate_factory = PiGPIOFactory()
        gate = AngularServo(
            GATE_GPIO,
            min_angle=0,
            max_angle=180,
            min_pulse_width=0.0005,
            max_pulse_width=0.0025,
            initial_angle=None,
            pin_factory=gate_factory,
        )

        # Home the ramp at startup, then release PWM while the dispenser is idle.
        gate.angle = GATE_FLAT_ANGLE
        time.sleep(GATE_SETTLE_SECONDS)
        gate.detach()

        for slot in range(1, 5):
            print(
                f"[GPIO] Slot {slot}: Servo GPIO{SERVO_GPIOS[slot]} + "
                f"IR GPIO{IR_GPIOS[slot]} ready (servo detached)"
            )

        print(
            f"[GPIO] Verification gate GPIO{GATE_GPIO} ready at "
            f"{GATE_FLAT_ANGLE} degrees (FLAT, PWM detached while idle)"
        )

        GPIO_AVAILABLE = True
        print("[GPIO] REAL hardware enabled: 4 servos + 4 IR sensors + verification gate")

    except Exception as exc:
        GPIO_AVAILABLE = False

        for device in ir_sensors.values():
            try:
                device.close()
            except Exception:
                pass

        if gate is not None:
            try:
                gate.close()
            except Exception:
                pass

        if servo_pi is not None:
            if servo_pi.connected:
                for gpio in SERVO_GPIOS.values():
                    try:
                        servo_pi.set_servo_pulsewidth(gpio, 0)
                    except Exception:
                        pass
            servo_pi.stop()
        servo_pi = None
        ir_sensors = {}
        gate = None

        print(f"[GPIO ERROR] Could not initialize GPIO hardware: {exc}")
        print("[GPIO ERROR] Make sure pigpiod is running: sudo pigpiod")
        print("[GPIO ERROR] Also stop any Thonny/manual GPIO programs, then restart server.py")
else:
    print("[GPIO] Explicit mock mode enabled with PILL_MOCK=1")

# ---------------------------------------------------------------------------
# Persistent application data
# ---------------------------------------------------------------------------
DEFAULT_DATA = {
    "revision": 1,
    "timeZone": "America/New_York",
    "medications": [
        {"slot": 1, "name": "", "strength": "", "remaining": 0, "lowAt": 5},
        {"slot": 2, "name": "", "strength": "", "remaining": 0, "lowAt": 5},
        {"slot": 3, "name": "", "strength": "", "remaining": 0, "lowAt": 5},
        {"slot": 4, "name": "", "strength": "", "remaining": 0, "lowAt": 5},
    ],
    "schedules": [],
    "events": [],
    "recentRequests": [],
    "lastScheduleRuns": {},
    "jamFault": "",  # Keep jam lockout across a restart until manually cleared.
}

state_lock = threading.RLock()
hardware_lock = threading.Lock()
stop_event = threading.Event()
current_job = None
paused = False
fault = ""
hardware_error = "" if GPIO_AVAILABLE else ("Explicit mock mode" if MOCK_GPIO else "GPIO unavailable - stop other GPIO programs and restart server")


def _load() -> dict:
    with state_lock:
        if not DATA_FILE.exists():
            _save(DEFAULT_DATA)
        try:
            data = json.loads(DATA_FILE.read_text(encoding="utf-8"))
        except Exception:
            data = deepcopy(DEFAULT_DATA)
            _save(data)
        # forward-compatible defaults
        for key, value in DEFAULT_DATA.items():
            data.setdefault(key, deepcopy(value))
        return data


def _save(data: dict) -> None:
    with state_lock:
        tmp = DATA_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
        tmp.replace(DATA_FILE)


def _now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _request_record(request_id: str, status: str, message: str = "") -> None:
    with state_lock:
        d = _load()
        records = [r for r in d["recentRequests"] if r.get("requestId") != request_id]
        records.insert(0, {
            "requestId": request_id,
            "status": status,
            "message": message,
            "timestamp": _now_iso(),
        })
        d["recentRequests"] = records[:100]
        _save(d)


def _event(event_type: str, message: str, severity: str = "info", **extra) -> None:
    with state_lock:
        d = _load()
        event = {
            "id": str(uuid.uuid4()),
            "timestamp": _now_iso(),
            "type": event_type,
            "message": message,
            "severity": severity,
            "acknowledged": False,
        }
        event.update(extra)
        d["events"].insert(0, event)
        d["events"] = d["events"][:500]
        _save(d)


def _medication(slot: int) -> dict:
    d = _load()
    return d["medications"][slot - 1]


def _set_remaining(slot: int, new_count: int) -> None:
    with state_lock:
        d = _load()
        d["medications"][slot - 1]["remaining"] = max(0, new_count)
        d["revision"] += 1
        _save(d)

# ---------------------------------------------------------------------------
# Four-servo + four-IR-sensor dispense behavior
# ---------------------------------------------------------------------------
def _sensor_pressed(slot: int) -> bool:
    """Return True when the IR sensor for this slot is blocked."""
    if MOCK_GPIO:
        return False
    sensor = ir_sensors.get(slot)
    return bool(sensor and sensor.is_pressed)


def _drive_servo(slot: int, pulse: int) -> None:
    """Send a direct pigpio pulse width, unless a stop has been requested."""
    with servo_pwm_lock:
        if stop_event.is_set():
            return
        if servo_pi is None or not servo_pi.connected:
            raise RuntimeError("Dispenser pigpio connection unavailable")
        result = servo_pi.set_servo_pulsewidth(SERVO_GPIOS[slot], pulse)
        if result != 0:
            raise RuntimeError(f"Slot {slot}: pigpio command failed ({result})")


def _stop_servo(slot: int) -> None:
    """Disable servo PWM using the same stop command as the standalone test."""
    with servo_pwm_lock:
        if servo_pi is not None:
            try:
                result = servo_pi.set_servo_pulsewidth(SERVO_GPIOS[slot], 0)
                if result != 0:
                    raise RuntimeError(f"pigpio stop failed ({result})")
            except Exception as exc:
                print(f"[GPIO ERROR] Slot {slot}: unable to stop PWM: {exc}", flush=True)


def _stop_all_servos() -> None:
    for slot in SERVO_GPIOS:
        _stop_servo(slot)


def _set_gate(angle: int, label: str) -> None:
    """Command the verification ramp. Assigning an angle reactivates PWM."""
    global gate_position, gate_pwm_on, gate_flat_settled

    with gate_lock:
        if gate_shutting_down:
            raise RuntimeError("Verification gate is shutting down.")
        gate_flat_settled = False

        if not MOCK_GPIO:
            if gate is None:
                raise RuntimeError("Verification gate servo is unavailable.")
            # Track a possibly energized output even if commanding it fails.
            gate_pwm_on = True
            gate.angle = angle
        else:
            gate_pwm_on = True

        gate_position = label
        print(f"[GATE] GPIO{GATE_GPIO} -> {angle} degrees ({label})", flush=True)


def _gate_flat() -> None:
    """Hold the flat position before a hopper can run or another pill can fall."""
    global gate_flat_settled
    with gate_lock:
        if gate_shutting_down:
            raise RuntimeError("Verification gate is shutting down.")
        if gate_pwm_on and gate_flat_settled:
            return
        _set_gate(GATE_FLAT_ANGLE, f"{GATE_FLAT_ANGLE}° Flat")
        # The servo has no position feedback; this is a settling time, not a
        # measurement of its actual angle.
        time.sleep(GATE_SETTLE_SECONDS)
        gate_flat_settled = True


def _gate_idle() -> None:
    """Return to flat, settle, and detach PWM without changing the physical ramp."""
    global gate_pwm_on, gate_flat_settled
    with gate_lock:
        if not gate_pwm_on:
            return
        _gate_flat()
        if not MOCK_GPIO:
            if gate is None:
                raise RuntimeError("Verification gate servo is unavailable.")
            gate.detach()
        gate_pwm_on = False
        gate_flat_settled = False
        print(f"[GATE] GPIO{GATE_GPIO} PWM detached (idle)", flush=True)


def _route_verified_pill(double_feed: bool) -> None:
    """
    Route the pill(s), then automatically reset the ramp for the next dispense.

      GOOD single pill : 90° flat -> 0° accept -> 90° flat
      DOUBLE FEED      : 90° flat -> 180° reject -> 90° flat
    """
    if double_feed:
        _set_gate(GATE_REJECT_ANGLE, f"{GATE_REJECT_ANGLE}° Reject")
        time.sleep(1)
    else:
        _set_gate(GATE_ACCEPT_ANGLE, f"{GATE_ACCEPT_ANGLE}° Accept")
        time.sleep(1)

    # Give gravity time to move the pill(s) completely off the tray.
    end = time.monotonic() + GATE_HOLD_SECONDS
    while time.monotonic() < end:
        if stop_event.is_set():
            break
        time.sleep(0.01)

    _gate_flat()


def _latch_jam(message: str) -> None:
    """Block further dispensing until the user inspects the path and stock."""
    global fault
    fault = message
    with state_lock:
        d = _load()
        d["jamFault"] = message
        _save(d)


def _wait_for_beam_clear(slot: int, deadline: float) -> bool:
    """Wait for the beam to clear without moving the stopped dispenser.

    A blocked beam at the overall deadline leaves the dose unconfirmed.
    Require inspection rather than attempting another dispense.
    """
    sensor = ir_sensors[slot]
    while sensor.is_pressed:
        if stop_event.is_set():
            message = f"Slot {slot}: stopped with IR beam blocked. Inspect path and stock."
            _latch_jam(message)
            return False
        if time.monotonic() >= deadline:
            message = f"Slot {slot}: IR beam still blocked at timeout. Inspect path and stock."
            _latch_jam(message)
            raise RuntimeError(message)
        time.sleep(SENSOR_POLL_SECONDS)
    return not stop_event.is_set()


def _check_double_feed(slot: int, deadline: float) -> bool:
    """Wait for the first pill to clear, then watch for a second beam break."""
    sensor = ir_sensors[slot]
    if not _wait_for_beam_clear(slot, deadline):
        return False
    start = time.monotonic()
    while time.monotonic() - start < DOUBLE_FEED_WINDOW:
        if stop_event.is_set():
            return False
        if sensor.is_pressed:
            print(
                f"!!! DOUBLE FEED DETECTED ON SLOT {slot} "
                f"(IR GPIO{IR_GPIOS[slot]}) !!!",
                flush=True,
            )
            if not _wait_for_beam_clear(slot, deadline):
                return False
            return True
        time.sleep(SENSOR_POLL_SECONDS)
    print(f"[IR] Slot {slot}: single pill detected", flush=True)
    return False


def dispense_one_pill(slot: int) -> str:
    """
    Run ONLY the selected slot's servo and monitor ONLY that slot's IR sensor.
    """
    if slot not in SERVO_GPIOS or slot not in IR_GPIOS:
        raise ValueError(f"Slot {slot} is not configured.")

    if stop_event.is_set():
        return "stopped"

    if MOCK_GPIO:
        started = time.monotonic()
        while not stop_event.is_set():
            if time.monotonic() - started >= 1.2:
                return "detected"
            time.sleep(SENSOR_POLL_SECONDS)
        return "stopped"

    sensor = ir_sensors[slot]
    servo_gpio = SERVO_GPIOS[slot]
    sensor_gpio = IR_GPIOS[slot]

    # Don't start if a pill/object is already blocking this slot's beam.
    if sensor.is_pressed:
        _stop_servo(slot)
        raise RuntimeError(
            f"Slot {slot} IR sensor (GPIO{sensor_gpio}) is already blocked. "
            "Clear it before dispensing."
        )

    try:
        print(
            f"[SERVO] Slot {slot}: GPIO{servo_gpio} running at "
            f"pulse {SERVO_SPEEDS[slot]} us; watching IR GPIO{sensor_gpio}",
            flush=True,
        )

        # Only this medication dispenser moves.
        _drive_servo(slot, SERVO_SPEEDS[slot])

        started = time.monotonic()
        deadline = started + DISPENSE_TIMEOUT_SECONDS
        next_jitter = started + JITTER_INTERVAL_SECONDS
        jitter_phase = None
        phase_until = None

        while True:
            if stop_event.is_set():
                _stop_servo(slot)
                return "stopped"

            now = time.monotonic()
            if now >= deadline:
                if sensor.is_pressed:
                    message = f"Slot {slot}: IR beam blocked at dispense timeout. Inspect path and stock."
                    _latch_jam(message)
                    raise RuntimeError(message)
                raise RuntimeError(
                    f"Slot {slot}: no pill detected within {DISPENSE_TIMEOUT_SECONDS:g} seconds."
                )

            # Monitor the IR sensor during forward, reverse AND pause phases.
            if sensor.is_pressed:
                print(
                    f"[IR] Slot {slot}: pill detected on GPIO{sensor_gpio}; "
                    f"stopping servo GPIO{servo_gpio}",
                    flush=True,
                )

                # Stop immediately on the first pill.
                _stop_servo(slot)

                # Then use the SAME slot's sensor to check for a double feed.
                if _check_double_feed(slot, deadline):
                    return "double_feed"

                return "stopped" if stop_event.is_set() else "detected"

            # Every five seconds without a pill: reverse, pause, reverse.
            # Sensor monitoring and the original 20-second deadline stay active
            # throughout every phase, so a detection stops the sequence immediately.
            if jitter_phase is not None:
                if now >= phase_until:
                    if jitter_phase == "reverse_first":
                        _stop_servo(slot)
                        jitter_phase = "pause"
                        phase_until = time.monotonic() + JAM_PAUSE_SECONDS
                    elif jitter_phase == "pause":
                        print(f"[JITTER] Slot {slot}: second reverse for {JAM_REVERSE_SECONDS:g}s", flush=True)
                        _drive_servo(slot, JAM_REVERSE_SPEED)
                        jitter_phase = "reverse_second"
                        phase_until = time.monotonic() + JAM_REVERSE_SECONDS
                    else:
                        _drive_servo(slot, SERVO_SPEEDS[slot])
                        jitter_phase = None
                        phase_until = None
            elif now >= next_jitter:
                print(f"[JITTER] Slot {slot}: first reverse for {JAM_REVERSE_SECONDS:g}s", flush=True)
                _drive_servo(slot, JAM_REVERSE_SPEED)
                jitter_phase = "reverse_first"
                phase_until = time.monotonic() + JAM_REVERSE_SECONDS
                next_jitter += JITTER_INTERVAL_SECONDS

            time.sleep(SENSOR_POLL_SECONDS)

    finally:
        _stop_servo(slot)


def _dispense_worker(request_id: str, body: dict) -> None:
    global current_job, fault

    with hardware_lock:
        try:
            # Always begin a dispense cycle with the verification tray flat.
            _gate_flat()

            items = body.get("items", [])
            source = body.get("source", "manual")
            mode = body.get("mode", "cup")

            for item in items:
                slot = int(item["slot"])
                qty = int(item.get("quantity", 1))
                med = _medication(slot)

                if not med.get("name"):
                    raise RuntimeError(f"Slot {slot} has no medication assigned.")

                if med.get("remaining", 0) < qty:
                    raise RuntimeError(f"Not enough pills remaining in {med['name']}.")

                for pill_index in range(qty):
                    if stop_event.is_set():
                        _request_record(request_id, "cancelled", "Stopped by user")
                        return
                    current_job = {
                        "requestId": request_id,
                        "message": f"Dispensing {med['name']} ({pill_index + 1}/{qty})…",
                        "slot": slot,
                    }

                    # 1. Spin selected hopper.
                    # 2. Its dedicated IR sensor detects the first pill.
                    # 3. Servo stops.
                    # 4. Same IR sensor watches 0.15 s for a second pill.
                    result = dispense_one_pill(slot)

                    if result == "stopped":
                        _gate_flat()
                        _event(
                            "alarm",
                            f"Dispense stopped before pill detection: {med['name']}",
                            "warning",
                            slot=slot,
                            quantity=0,
                        )
                        _request_record(request_id, "cancelled", "Stopped by user")
                        return

                    if result == "double_feed":
                        # Two pills left the hopper. Reject them instead of sending
                        # them to the user's collection opening.
                        _route_verified_pill(double_feed=True)

                        med = _medication(slot)
                        _set_remaining(slot, med["remaining"] - 2)

                        message = (
                            f"Double feed detected in Slot {slot}; "
                            "verification gate routed pills to rejection bin"
                        )
                        _event(
                            "alarm",
                            message,
                            "warning",
                            slot=slot,
                            quantity=2,
                            source=source,
                            mode=mode,
                            scheduleId=item.get("scheduleId"),
                        )

                        # The requested dose was NOT delivered to the user.
                        raise RuntimeError(message)

                    # Correct single pill: route it through the front/user opening.
                    _route_verified_pill(double_feed=False)

                    med = _medication(slot)
                    _set_remaining(slot, med["remaining"] - 1)

                    _event(
                        "dispense",
                        f"{med['name']} pill verified and delivered",
                        "success",
                        slot=slot,
                        quantity=1,
                        source=source,
                        mode=mode,
                        scheduleId=item.get("scheduleId"),
                    )

            fault = ""
            _request_record(request_id, "completed", "Dispense complete")

        except Exception as exc:
            fault = str(exc)

            # Avoid creating a duplicate alarm if the double-feed branch already
            # recorded the same problem above.
            if "Double feed detected in Slot" not in str(exc):
                _event("alarm", str(exc), "error")

            _request_record(request_id, "failed", str(exc))

        finally:
            _stop_all_servos()

            # Keep holding between pills in a multi-pill job. Only release
            # the ramp once all hopper motion has stopped and it is flat again.
            try:
                _gate_idle()
            except Exception as exc:
                message = f"Verification gate could not be safely released: {exc}"
                _latch_jam(message)
                _event("alarm", message, "error")
                _request_record(request_id, "failed", message)
            finally:
                current_job = None


# ---------------------------------------------------------------------------
# Scheduler
# ---------------------------------------------------------------------------
def _schedule_worker() -> None:
    global current_job
    while True:
        try:
            if not paused and not fault and (GPIO_AVAILABLE or MOCK_GPIO) and current_job is None:
                d = _load()
                tz_name = d.get("timeZone", "America/New_York")
                try:
                    tz = ZoneInfo(tz_name)
                except Exception:
                    tz = ZoneInfo("America/New_York")
                now = datetime.now(tz)
                hhmm = now.strftime("%H:%M")
                # JS day numbering: Sun=0 ... Sat=6. Python weekday: Mon=0 ... Sun=6.
                js_day = (now.weekday() + 1) % 7

                for s in d["schedules"]:
                    if not s.get("enabled") or s.get("time") != hhmm or js_day not in s.get("days", []):
                        continue
                    key = f"{s['id']}:{now.date().isoformat()}:{hhmm}"
                    if d.get("lastScheduleRuns", {}).get(s["id"]) == key:
                        continue

                    request_id = "schedule-" + str(uuid.uuid4())
                    with state_lock:
                        if current_job is not None or paused or fault:
                            break
                        d2 = _load()
                        if d2["revision"] != d["revision"]:
                            break
                        d2.setdefault("lastScheduleRuns", {})[s["id"]] = key
                        _save(d2)
                        stop_event.clear()
                        current_job = {"requestId": request_id, "message": "Starting scheduled dispense", "slot": s["slot"]}
                    _request_record(request_id, "accepted", "Scheduled dispense")
                    body = {
                        "source": "schedule",
                        "mode": "cup",
                        "items": [{
                            "slot": s["slot"],
                            "quantity": s["quantity"],
                            "scheduleId": s["id"],
                        }],
                    }
                    threading.Thread(target=_dispense_worker, args=(request_id, body), daemon=True).start()
                    break
        except Exception as exc:
            print("Scheduler error:", exc)
        time.sleep(5)

# ---------------------------------------------------------------------------
# Flask API expected by the existing HTML
# ---------------------------------------------------------------------------
app = Flask(__name__, static_folder=None)


@app.after_request
def cors(response):
    response.headers["Cache-Control"] = "no-store"
    return response


@app.before_request
def auth_and_options():
    if request.host not in (f"127.0.0.1:{PORT}", f"localhost:{PORT}"):
        return jsonify({"error": "Local touchscreen only."}), 403
    if request.method == "OPTIONS":
        return ("", 204)
    if request.path.startswith("/api/v1/"):
        supplied = request.headers.get("Authorization", "")
        if supplied != f"Bearer {API_TOKEN}":
            return jsonify({"error": "Invalid connection key."}), 401


@app.get("/")
def index():
    return send_from_directory(BASE_DIR, "index.html")


def _device_snapshot() -> dict:
    sensor_states = []
    for slot in range(1, 5):
        if GPIO_AVAILABLE and slot in ir_sensors:
            state = "Triggered" if ir_sensors[slot].is_pressed else "Clear"
        else:
            state = "Unavailable"
        sensor_states.append(f"S{slot}: {state}")

    sensor_summary = " | ".join(sensor_states)

    gates = [
        "active" if current_job and current_job.get("slot") == i else "idle"
        for i in range(1, 5)
    ] + [gate_position]

    return {
        "id": "utoledo-pill-pi",
        "ready": GPIO_AVAILABLE or MOCK_GPIO,
        "paused": paused,
        "serverTime": _now_iso(),
        "timeZone": _load().get("timeZone", "America/New_York"),
        "capabilities": {"weeklyCarrier": False},
        "gates": gates,
        "sensor1": sensor_summary,
        "sensor2": "4 dedicated IR sensors installed",
        "cupPresent": True,
        "lidClosed": True,
        "fault": fault,
        "hardwareError": hardware_error,
    }


@app.get("/api/v1/snapshot")
def snapshot():
    d = _load()
    return jsonify({
        "apiVersion": 1,
        "revision": int(d["revision"]),
        "medications": d["medications"],
        "schedules": d["schedules"],
        "events": d["events"],
        "recentRequests": d["recentRequests"],
        "device": _device_snapshot(),
        "currentJob": current_job,
    })


@app.get("/api/v1/requests/<request_id>")
def request_status(request_id: str):
    d = _load()
    found = next((r for r in d["recentRequests"] if r.get("requestId") == request_id), None)
    if not found:
        return jsonify({"error": "Request not found."}), 404
    return jsonify(found)


@app.post("/api/v1/configuration")
def configuration():
    body = request.get_json(force=True) or {}
    request_id = str(body.get("requestId", ""))
    if not request_id:
        return jsonify({"error": "requestId is required."}), 400
    with state_lock:
        d = _load()
        expected = int(body.get("expectedRevision", -1))
        if expected != d["revision"]:
            _request_record(request_id, "rejected", "Configuration changed; refresh and try again.")
            return jsonify({"error": "Configuration changed; refresh and try again."}), 409
        meds = body.get("medications")
        schedules = body.get("schedules")
        if not isinstance(meds, list) or len(meds) != 4 or not isinstance(schedules, list):
            return jsonify({"error": "Invalid configuration."}), 400
        d["medications"] = meds
        d["schedules"] = schedules
        d["timeZone"] = body.get("timeZone") or d.get("timeZone", "America/New_York")
        d["revision"] += 1
        _save(d)
    _request_record(request_id, "completed", "Configuration saved")
    return jsonify({"requestId": request_id, "status": "completed"})


@app.post("/api/v1/dispense")
def dispense():
    global current_job
    print("[WEB] DISPENSE POST received from browser", flush=True)
    if paused:
        return jsonify({"error": "Dispensing is paused."}), 409
    if current_job is not None:
        return jsonify({"error": "A dispense is already in progress."}), 409
    body = request.get_json(force=True) or {}
    request_id = str(body.get("requestId", ""))
    items = body.get("items", [])
    if not request_id or not isinstance(items, list) or not items:
        return jsonify({"error": "Missing dispense request."}), 400

    # Revision check protects against using stale medication configuration.
    d = _load()
    if int(body.get("expectedRevision", -1)) != d["revision"]:
        return jsonify({"error": "Medication configuration changed; refresh and try again."}), 409

    for item in items:
        try:
            slot = int(item["slot"])
            qty = int(item.get("quantity", 1))
        except Exception:
            return jsonify({"error": "Invalid medication slot or quantity."}), 400
        if slot not in (1, 2, 3, 4) or qty < 1 or qty > 20:
            return jsonify({"error": "Invalid medication slot or quantity."}), 400

    with state_lock:
        existing = next((r for r in _load()["recentRequests"] if r.get("requestId") == request_id), None)
        if existing:
            return jsonify(existing), 202
        if current_job is not None or paused or fault or not (GPIO_AVAILABLE or MOCK_GPIO):
            return jsonify({"error": "Dispenser busy, paused, or needs attention."}), 409
        if int(body.get("expectedRevision", -1)) != _load()["revision"]:
            return jsonify({"error": "Medication configuration changed."}), 409
        stop_event.clear()
        current_job = {"requestId": request_id, "message": "Starting dispense", "slot": int(items[0]["slot"])}
        _request_record(request_id, "accepted", "Dispense started")
    print(f"[WEB] Starting dispense request {request_id}: {items}", flush=True)
    threading.Thread(target=_dispense_worker, args=(request_id, body), daemon=True).start()
    return jsonify({"requestId": request_id, "status": "accepted"}), 202


@app.post("/api/v1/stop")
def stop():
    body = request.get_json(silent=True) or {}
    request_id = str(body.get("requestId") or uuid.uuid4())
    stop_event.set()
    _stop_all_servos()
    # The active worker owns the gate and returns it flat/detached in finally.
    # An idle Stop request must not re-enable gate PWM.
    _request_record(request_id, "completed", "Stop requested")
    return jsonify({"requestId": request_id, "status": "completed"})


@app.post("/api/v1/pause")
def set_pause():
    global paused
    body = request.get_json(force=True) or {}
    request_id = str(body.get("requestId", ""))
    paused = bool(body.get("paused"))
    if paused:
        stop_event.set()
        _stop_all_servos()
        # The worker handles gate cleanup; do not energize a gate already idle.
    _request_record(request_id, "completed", "Paused" if paused else "Resumed")
    return jsonify({"requestId": request_id, "status": "completed"})


@app.post("/api/v1/recover")
def recover():
    global fault
    body = request.get_json(force=True) or {}
    request_id = str(body.get("requestId", ""))
    with state_lock:
        if current_job is not None:
            return jsonify({"error": "Wait for dispensing to stop before clearing the fault."}), 409
        d = _load()
        if d.get("jamFault"):
            if body.get("pathChecked") is not True:
                return jsonify({"error": "Inspect the dispensing path, ramp, cup, reject bin and stock first."}), 409
            if not (GPIO_AVAILABLE or MOCK_GPIO) or any(_sensor_pressed(slot) for slot in IR_GPIOS):
                return jsonify({"error": "IR sensor still blocked or unavailable. Clear the jam first."}), 409
            d["jamFault"] = ""
            _save(d)
        fault = ""
        stop_event.clear()
    _request_record(request_id, "completed", "Fault cleared")
    return jsonify({"requestId": request_id, "status": "completed"})


@app.post("/api/v1/alarms/acknowledge")
def acknowledge():
    body = request.get_json(force=True) or {}
    request_id = str(body.get("requestId", ""))
    ids = set(body.get("eventIds", []))
    with state_lock:
        d = _load()
        for event in d["events"]:
            if event.get("id") in ids:
                event["acknowledged"] = True
        _save(d)
    _request_record(request_id, "completed", "Alarm acknowledged")
    return jsonify({"requestId": request_id, "status": "completed"})


from wifi import install as install_wifi
install_wifi(sys.modules[__name__])

from firebase_bridge import install as install_cloud
start_cloud = install_cloud(sys.modules[__name__])

def shutdown(*_args):
    global gate_shutting_down
    stop_event.set()
    _stop_all_servos()

    # Serialize against any active worker and prevent late gate PWM commands.
    with gate_lock:
        try:
            _gate_idle()
        except Exception:
            pass
        finally:
            gate_shutting_down = True
        if gate is not None:
            try:
                gate.detach()
                gate.close()
            except Exception:
                pass

    for sensor in ir_sensors.values():
        try:
            sensor.close()
        except Exception:
            pass

    if servo_pi is not None:
        try:
            servo_pi.stop()
        except Exception:
            pass



if __name__ == "__main__":
    if not DATA_FILE.exists():
        _save(deepcopy(DEFAULT_DATA))
    def terminate(*_args):
        raise SystemExit(0)
    signal.signal(signal.SIGTERM, terminate)
    signal.signal(signal.SIGINT, terminate)
    fault = _load().get("jamFault", "")
    start_cloud()
    threading.Thread(target=_schedule_worker, daemon=True).start()
    print("\nUT Pill Dispenser Controller")
    print(f"Website: http://127.0.0.1:{PORT}")
    print(f"Connection key: {API_TOKEN}")
    print(f"GPIO mode: {'REAL' if GPIO_AVAILABLE else 'MOCK'}")
    print(f"Servo GPIOs: {SERVO_GPIOS}")
    print(f"IR GPIOs: {IR_GPIOS}")
    print(f"Servo speeds (us): {SERVO_SPEEDS}")
    print(f"No-pill recovery: reverse {JAM_REVERSE_SECONDS:g}s, pause {JAM_PAUSE_SECONDS:g}s, reverse {JAM_REVERSE_SECONDS:g}s every {JITTER_INTERVAL_SECONDS:g}s; timeout {DISPENSE_TIMEOUT_SECONDS:g}s")
    print(f"Double-feed window: {DOUBLE_FEED_WINDOW} seconds")
    print(
        f"Verification gate: GPIO{GATE_GPIO} | "
        f"flat={GATE_FLAT_ANGLE}° accept={GATE_ACCEPT_ANGLE}° reject={GATE_REJECT_ANGLE}°"
    )
    print(f"Gate hold time: {GATE_HOLD_SECONDS} seconds")
    print(f"Gate idle PWM: detached after flat settling ({GATE_SETTLE_SECONDS:g}s)\n")
    try:
        app.run(host="127.0.0.1", port=PORT, debug=False, threaded=True)
    finally:
        shutdown()
