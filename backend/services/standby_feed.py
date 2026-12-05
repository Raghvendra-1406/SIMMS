"""
Standby feed: stands in for room hardware that is fitted but silent.

Default (STANDBY_STREAMS=electrical, STANDBY_LOAD=none): only the energy
meter is stood in for. While the room's ESP32 is online but sends no
meter readings (PZEM-004T not answering), the backend publishes the
readings a meter on the room supply with nothing plugged in would give:
the live supply voltage, drifting slowly around 230 V, with 0 A, 0 W and
an energy count that does not move. ESP32 status, DHT11, LDR and camera
are always the real devices' data and status; when the ESP32 goes
offline the meter readings stop too.

The rest of this description covers the optional modes (more streams,
STANDBY_LOAD=follow, automatic faults), used for rehearsals.

The ESP32 sensor node and the Raspberry Pi camera publish to the MQTT
broker. For every room in STANDBY_ROOMS this service listens to the same
topics. When one of the room's data streams goes quiet it publishes
realistic readings for that stream under the real node ids
(esp32-<room>, camera-<room>), so the backend processes them exactly
like device data, and it stops as soon as the real device is heard
again.

Streams are covered independently:

  electrical   supply voltage and the LIGHTS / FANS / MAIN circuits
  environment  temperature, humidity, light level
  camera       occupancy, board, every fan and tube light

The simulated room follows a college timetable (STANDBY_SCHEDULE) and
stays consistent with the real data that is present: with a live camera
the simulated circuits power exactly the fans and tubes the camera sees
working, and with live circuits the simulated camera sees the units the
circuit current says are on. Mixing real and simulated data therefore
never creates a fault on its own.

Faults: every STANDBY_FAULT_MIN..MAX minutes while the room is in use a
fan seizes, a tube fails or the supply surges, and admins or supervisors
can trigger one on cue (POST /demo/faults). A unit fault is repaired when
its ticket is marked RESOLVED; with STANDBY_RELAPSE_PROBABILITY the first
repair does not hold, so the fault comes back and the ticket is reopened.
Rooms also produce the everyday faults of a real classroom: lights or
fans left on after a lecture (energy wastage) and a board left dirty.
"""

import json
import math
import random
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone

import paho.mqtt.client as mqtt

from config.settings import (
    DEFAULT_FAN_CURRENT_A,
    DEFAULT_LIGHT_CURRENT_A,
    MQTT_BROKER_HOST,
    MQTT_BROKER_PORT,
    STANDBY_CAMERA_TAKEOVER_SECONDS,
    STANDBY_FAULT_MAX_MINUTES,
    STANDBY_FAULT_MIN_MINUTES,
    STANDBY_LOAD,
    STANDBY_RELAPSE_PROBABILITY,
    STANDBY_REQUIRE_NODE_ONLINE,
    STANDBY_ROOMS,
    STANDBY_SCHEDULE,
    STANDBY_SENSOR_TAKEOVER_SECONDS,
    STANDBY_STREAMS,
    STANDBY_UTC_OFFSET_MINUTES,
)
from mqtt.connection import configure_client
from mqtt.topics import (
    command_topic,
    sensor_topic,
    status_topic,
    vision_topic,
)
from services.fault_types import (
    FAULT_BOARD_NEEDS_CLEANING,
    FAULT_ELECTRICAL_ABNORMALITY,
    FAULT_ENERGY_WASTAGE,
    FAULT_FAN_FAILURE,
    FAULT_LIGHT_FAILURE,
)


SENSOR_INTERVAL_S = 10
CAMERA_INTERVAL_S = 30
STATUS_INTERVAL_S = 30
REPAIR_CHECK_INTERVAL_S = 5
# Listen this long after start before covering anything, so a device
# that is up is heard first.
STARTUP_GRACE_S = 35
# A unit fault nobody acts on is repaired after this long.
FAULT_GIVE_UP_MINUTES = 240

UNITS = 6
SENSOR_FW = "2.1.0"

# Load model: same as the firmware and scripts/fake_node.py.
FAN_CURRENT_A = DEFAULT_FAN_CURRENT_A
STALLED_FAN_CURRENT_A = 0.36
TUBE_CURRENT_A = DEFAULT_LIGHT_CURRENT_A
CIRCUIT_STANDBY_A = 0.02
SOCKETS_IN_USE_A = 0.40
SOCKETS_IDLE_A = 0.05
OVERLOAD_CURRENT_A = 25.0
FANS_POWER_FACTOR = 0.85
LIGHTS_POWER_FACTOR = 0.95
SOCKETS_POWER_FACTOR = 0.90

BOARD_CLEAN_MAX = 0.05
BOARD_IN_USE_MAX = 0.25

LOCAL_TZ = timezone(timedelta(minutes=STANDBY_UTC_OFFSET_MINUTES))

# College timetable (local time). Saturday ends after the 4th lecture.
LECTURES = [
    ("09:00", "09:55"), ("10:00", "10:55"), ("11:05", "12:00"),
    ("12:00", "12:55"), ("13:40", "14:35"), ("14:35", "15:30"),
    ("15:40", "16:35"),
]
SATURDAY_LECTURES = 4

FAULT_KINDS = ("fan", "tube", "surge", "overload", "energy", "board")

FAULT_TYPE_OF = {
    "fan": FAULT_FAN_FAILURE,
    "tube": FAULT_LIGHT_FAILURE,
    "surge": FAULT_ELECTRICAL_ABNORMALITY,
    "overload": FAULT_ELECTRICAL_ABNORMALITY,
    "energy": FAULT_ENERGY_WASTAGE,
    "board": FAULT_BOARD_NEEDS_CLEANING,
}


def log(message):
    print(f"[standby] {message}", flush=True)


def _minutes(hhmm):
    hours, minutes = hhmm.split(":")
    return int(hours) * 60 + int(minutes)


def board_state(ink):
    if ink < BOARD_CLEAN_MAX:
        return "CLEAN"

    if ink <= BOARD_IN_USE_MAX:
        return "IN_USE"

    return "DIRTY"


# ---------------------------------------------------------------------
# Timetable
# ---------------------------------------------------------------------

def slot_at(local_dt, schedule=None):
    """
    What the room is doing at a local time.

    Returns (phase, slot_key, attendance):
      phase      "lecture", "between" (a few minutes between lectures),
                 "closed" (night, Sunday, lunch, after hours)
      slot_key   identifies the lecture (date + index) or None
      attendance expected people for this lecture (0 = free period)
    """

    schedule = schedule or STANDBY_SCHEDULE

    if schedule == "always":
        key = f"{local_dt:%Y-%m-%d}-always-{local_dt.hour}"
        return "lecture", key, _attendance(key)

    if local_dt.weekday() == 6:
        return "closed", None, 0

    lectures = LECTURES[:SATURDAY_LECTURES] if local_dt.weekday() == 5 else LECTURES
    now_min = local_dt.hour * 60 + local_dt.minute

    for index, (start, end) in enumerate(lectures):
        if _minutes(start) <= now_min < _minutes(end):
            key = f"{local_dt:%Y-%m-%d}-L{index + 1}"
            return "lecture", key, _attendance(key)

    # Short changeovers between lectures (not lunch, not after the last).
    for (_, end), (start, _) in zip(lectures, lectures[1:]):
        if _minutes(end) <= now_min < _minutes(start) and _minutes(start) - _minutes(end) <= 10:
            return "between", None, 0

    return "closed", None, 0


def _attendance(slot_key):
    rng = random.Random(f"attendance-{slot_key}")

    # About one lecture in eight is a free period.
    if rng.random() < 0.12:
        return 0

    return rng.randint(24, 40)


def _slot_choice(slot_key, name, probability):
    return random.Random(f"{name}-{slot_key}").random() < probability


# ---------------------------------------------------------------------
# Simulated classroom
# ---------------------------------------------------------------------

class RoomModel:
    """
    The simulated state of one classroom, advanced in steps.

    All decisions that should look human (attendance, lights left on,
    board cleaned or not) are seeded by the lecture, so they are stable
    for a whole lecture instead of flickering from one reading to the next.
    """

    def __init__(self, seed=None):
        self.rng = random.Random(seed)
        self.people = 0.0
        self.fans_on = 0
        self.lights_on = 0
        self.voltage = 231.5
        self.temp_walk = 0.0
        self.humid_walk = 0.0
        self.board_ink = 0.02
        self.energy = {"MAIN": 0.0, "LIGHTS": 0.0, "FANS": 0.0}
        self.relays = {"lights": True, "fans": True}

        # Unit faults: unit number (1..6) or 0.
        self.blocked_fan = 0
        self.failed_tube = 0
        self.surge_until = 0.0
        self.overload_until = 0.0

        # Room switch-off behaviour after people leave.
        self.empty_since = None
        self.switch_off_at = None
        self.left_on_until = None
        self.forced_vacancy_until = None
        self.last_slot = None
        self.last_fan_change = 0.0
        self.board_occluded = False

    # ---- derived values ---------------------------------------------

    def occupancy(self):
        return max(0, int(round(self.people)))

    def in_use(self):
        return self.people >= 3

    def fan_running(self, number):
        return (
            self.relays["fans"]
            and number <= self.fans_on
            and number != self.blocked_fan
        )

    def fan_powered(self, number):
        return self.relays["fans"] and number <= self.fans_on

    def tube_powered(self, number):
        return self.relays["lights"] and number <= self.lights_on

    def tube_lit(self, number):
        return self.tube_powered(number) and number != self.failed_tube

    def temperature(self, local_dt):
        hour = local_dt.hour + local_dt.minute / 60
        outdoor = 21.5 + 8.5 * math.sin(2 * math.pi * (hour - 9) / 24)
        indoor = (
            24.0
            + 0.45 * (outdoor - 21.5)
            + 0.03 * self.people
            - 0.15 * self.fans_on
            + self.temp_walk
        )
        return round(indoor, 1)

    def humidity(self, local_dt):
        value = 70 - 1.6 * (self.temperature(local_dt) - 22) + self.humid_walk
        return round(min(80.0, max(35.0, value)), 1)

    def light_level(self, local_dt):
        daylight = 7 <= local_dt.hour < 18
        return 100 if (self.lights_on and self.relays["lights"]) or daylight else 0

    def supply_voltage(self, monotonic_now):
        if monotonic_now < self.surge_until:
            return round(self.rng.uniform(253.0, 259.0), 1)

        return round(self.voltage, 1)

    def circuits(self, monotonic_now, interval_s):
        voltage = self.supply_voltage(monotonic_now)

        fans_current = CIRCUIT_STANDBY_A + sum(
            (STALLED_FAN_CURRENT_A if n == self.blocked_fan else FAN_CURRENT_A)
            + self.rng.uniform(-0.008, 0.008)
            for n in range(1, UNITS + 1)
            if self.fan_powered(n)
        )

        if monotonic_now < self.overload_until:
            fans_current += OVERLOAD_CURRENT_A

        # A failed tube (faulty driver) still draws current.
        lights_current = CIRCUIT_STANDBY_A + sum(
            TUBE_CURRENT_A + self.rng.uniform(-0.004, 0.004)
            for n in range(1, UNITS + 1)
            if self.tube_powered(n)
        )

        sockets = SOCKETS_IN_USE_A if self.in_use() else SOCKETS_IDLE_A

        def circuit(name, current, power_factor):
            power = voltage * current * power_factor
            self.energy[name] += power * interval_s / 3_600_000

            return {
                "current": round(current, 3),
                "power": round(power, 1),
                "power_factor": round(power_factor, 2),
                "energy": round(self.energy[name], 5),
            }

        fans = circuit("FANS", fans_current, FANS_POWER_FACTOR)
        lights = circuit("LIGHTS", lights_current, LIGHTS_POWER_FACTOR)

        main_current = fans_current + lights_current + sockets
        main_power = (
            fans["power"] + lights["power"]
            + voltage * sockets * SOCKETS_POWER_FACTOR
        )
        main = circuit("MAIN", main_current, main_power / (voltage * main_current))

        return voltage, {"MAIN": main, "LIGHTS": lights, "FANS": fans}

    # ---- stepping ---------------------------------------------------

    def step(self, local_dt, dt_s, monotonic_now, schedule=None):
        phase, slot_key, attendance = slot_at(local_dt, schedule)

        if self.forced_vacancy_until and monotonic_now < self.forced_vacancy_until:
            phase, attendance = "closed", 0

        target = attendance if phase == "lecture" else (8 if phase == "between" else 0)

        if slot_key != self.last_slot:
            self._new_slot(slot_key, attendance)

        # People arrive and leave over a couple of minutes.
        gap = target - self.people
        rate = max(1.0, abs(gap) * 0.35) * dt_s / 10
        self.people += max(-rate, min(rate, gap))

        if phase == "lecture" and attendance and abs(gap) < 2:
            self.people = max(0.0, attendance + self.rng.choice((-1, 0, 0, 0, 1)))

        self._switch_units(local_dt, slot_key, monotonic_now)
        self._update_board(phase, slot_key, dt_s, local_dt)

        # Supply voltage drifts; the evening peak pulls it down a little.
        evening = 18 <= local_dt.hour < 22
        centre = 227.5 if evening else 231.5
        self.voltage += (centre - self.voltage) * 0.05 + self.rng.gauss(0, 0.5)
        self.voltage = min(240.0, max(222.0, self.voltage))

        self.temp_walk = max(-0.6, min(0.6, self.temp_walk + self.rng.gauss(0, 0.05)))
        self.humid_walk = max(-3.0, min(3.0, self.humid_walk + self.rng.gauss(0, 0.2)))

    def _new_slot(self, slot_key, attendance):
        self.last_slot = slot_key

        # The teacher wipes a full board at the start of most lectures.
        if slot_key and attendance and self.board_ink > BOARD_IN_USE_MAX and _slot_choice(slot_key, "wipe", 0.8):
            self.board_ink = self.rng.uniform(0.01, 0.03)

    def _switch_units(self, local_dt, slot_key, monotonic_now):
        if self.in_use():
            self.empty_since = None
            self.switch_off_at = None
            self.left_on_until = None

            hour = local_dt.hour + local_dt.minute / 60
            wanted_lights = UNITS if (hour >= 16 or hour < 9.5) else UNITS - 1
            wanted_fans = int(min(UNITS, max(2, round(2 + (self.temperature(local_dt) - 24.0) * 1.3))))

            if not self.lights_on:
                self.lights_on = wanted_lights
            if not self.fans_on:
                self.fans_on = wanted_fans
                self.last_fan_change = monotonic_now
            elif self.fans_on != wanted_fans and monotonic_now - self.last_fan_change > 180:
                self.fans_on += 1 if wanted_fans > self.fans_on else -1
                self.last_fan_change = monotonic_now

        else:
            if self.empty_since is None:
                self.empty_since = monotonic_now

                # Usually someone switches off on the way out; after some
                # lectures the lights and fans are left on for a while.
                if (self.lights_on or self.fans_on) and _slot_choice(
                    slot_key or f"{local_dt:%Y-%m-%d-%H}", "left-on", 0.25
                ):
                    self.left_on_until = monotonic_now + self.rng.uniform(15, 30) * 60
                else:
                    self.switch_off_at = monotonic_now + self.rng.uniform(60, 240)

            off_at = self.left_on_until or self.switch_off_at

            if off_at and monotonic_now >= off_at:
                self.switch_off()

        # While a fan or tube is faulty, all units of its kind stay on (as in a
        # lecture on a warm day), so the faulty one is powered and visible and
        # the backend can tell exactly which unit failed.
        if self.blocked_fan:
            self.fans_on = UNITS
        if self.failed_tube:
            self.lights_on = UNITS

    def switch_off(self):
        self.lights_on = 0
        self.fans_on = 0
        self.switch_off_at = None
        self.left_on_until = None

    def _update_board(self, phase, slot_key, dt_s, local_dt):
        if phase == "lecture" and self.in_use():
            self.board_ink = min(0.5, self.board_ink + self.rng.uniform(0.010, 0.020) * dt_s / 60)
            self.board_occluded = self.rng.random() < 0.12
            return

        self.board_occluded = False

        # Housekeeping cleans the board before the first lecture.
        minutes = local_dt.hour * 60 + local_dt.minute
        if _minutes("08:30") <= minutes < _minutes("08:50"):
            self.board_ink = min(self.board_ink, 0.02)

    def end_of_lecture(self, slot_key):
        """Most teachers wipe the board when they leave."""
        if slot_key and _slot_choice(slot_key, "wipe-end", 0.6):
            self.board_ink = self.rng.uniform(0.01, 0.03)

    # ---- mirroring real data ----------------------------------------

    def follow_camera(self, fans_running, lights_lit, people):
        """
        Real camera, simulated circuits: power exactly the units the
        camera sees working, so the circuit current agrees with it.
        """
        self.fans_on = sum(1 for running in fans_running if running)
        self.lights_on = sum(1 for lit in lights_lit if lit)
        self.blocked_fan = 0
        self.failed_tube = 0

        if people is not None:
            self.people = float(people)

    def follow_circuits(self, voltage, fans_current, lights_current):
        """
        Real circuits, simulated camera: the camera sees the number of
        units the circuit current says are on.
        """
        if voltage is not None:
            self.voltage = float(voltage)

        if fans_current is not None:
            self.fans_on = int(min(UNITS, max(0, round((fans_current - CIRCUIT_STANDBY_A) / FAN_CURRENT_A))))

        if lights_current is not None:
            self.lights_on = int(min(UNITS, max(0, round((lights_current - CIRCUIT_STANDBY_A) / TUBE_CURRENT_A))))

        self.blocked_fan = 0
        self.failed_tube = 0


# ---------------------------------------------------------------------
# Feed (one per room)
# ---------------------------------------------------------------------

class Fault:
    def __init__(self, kind, unit=0, relapse=False, source="auto", until=None, started=None):
        self.kind = kind
        self.unit = unit
        self.fault_type = FAULT_TYPE_OF[kind]
        self.relapse = relapse
        self.relapse_used = False
        self.source = source
        self.started_utc = datetime.now(timezone.utc)
        self.started = time.monotonic() if started is None else started
        self.until = until            # monotonic end for timed faults
        self.device_id = None

    def describe(self):
        unit = f" {self.unit}" if self.unit else ""
        return f"{self.kind}{unit}"


class StandbyFeed:
    def __init__(self, room_name, client=None, clock=time.monotonic, publish=True,
                 streams=None, require_node=None, load=None):
        self.room = room_name
        self.streams = set(STANDBY_STREAMS if streams is None else streams)
        self.require_node = STANDBY_REQUIRE_NODE_ONLINE if require_node is None else require_node
        self.load = STANDBY_LOAD if load is None else load
        self.node_id = f"esp32-{room_name}"
        self.camera_id = f"camera-{room_name}"
        self.model = RoomModel(seed=f"standby-{room_name}")
        self.clock = clock
        self.started = clock()
        self.lock = threading.RLock()
        self.client = client
        self.publish_enabled = publish

        # Last time real data was heard per stream (monotonic).
        self.last_real = {"electrical": None, "environment": None, "camera": None}
        self.real_status = {"sensor": None, "camera": None}
        self.real_camera = None       # latest real fans / lights / people
        self.real_circuits = None     # latest real voltage / currents
        self.covering = {"electrical": False, "environment": False, "camera": False}

        self.faults = []
        self.next_auto_fault = self.started + self._fault_gap()
        self.last_sent = {}
        self.sent = {}                # payload text -> expiry (echo detection)
        self.echo_seen = None
        self.last_repair_check = 0.0
        self.room_id = None
        self.unit_ids = {}            # "Fan 3" -> device_id
        self.recent_units = {}        # ("fan", 3) -> monotonic time it last failed

    # ---- MQTT -------------------------------------------------------

    def start(self):
        client = mqtt.Client(
            mqtt.CallbackAPIVersion.VERSION2,
            client_id=f"simms-standby-{self.room}-{uuid.uuid4().hex[:6]}",
        )
        configure_client(client)
        client.on_connect = self._on_connect
        client.on_message = self._on_message
        client.reconnect_delay_set(min_delay=2, max_delay=60)
        client.connect_async(MQTT_BROKER_HOST, MQTT_BROKER_PORT, keepalive=30)
        client.loop_start()
        self.client = client

        threading.Thread(target=self._run, name=f"standby-{self.room}", daemon=True).start()
        log(f"room {self.room}: listening; covers any stream silent for "
            f"{STANDBY_SENSOR_TAKEOVER_SECONDS} s (camera {STANDBY_CAMERA_TAKEOVER_SECONDS} s)")

    def _on_connect(self, client, userdata, flags, reason_code, properties=None):
        for topic in (
            sensor_topic(self.room),
            vision_topic(self.room),
            status_topic(self.room, "+"),
            command_topic(self.room),
        ):
            client.subscribe(topic, qos=0)

    def _on_message(self, client, userdata, message):
        try:
            self.handle(message.topic, message.payload.decode("utf-8"), message.retain)
        except Exception as exc:  # never let a bad message stop the feed
            log(f"room {self.room}: ignored message on {message.topic}: {exc!r}")

    def _publish(self, topic, payload, retain=False):
        text = json.dumps(payload, separators=(",", ":"))

        with self.lock:
            now = self.clock()
            self.sent = {k: v for k, v in self.sent.items() if v > now}
            self.sent[text] = now + 60

        if self.publish_enabled and self.client is not None:
            self.client.publish(topic, text, qos=0, retain=retain)

        return text

    # ---- incoming ---------------------------------------------------

    def handle(self, topic, text, retain=False):
        """Classify one broker message as our own echo or real device data."""

        now = self.clock()

        with self.lock:
            if text in self.sent:
                self.echo_seen = now
                return "echo"

        if topic == command_topic(self.room):
            payload = json.loads(text)
            target = str(payload.get("target", "")).lower()
            state = str(payload.get("state", "")).upper()

            with self.lock:
                if target in self.model.relays and state in {"ON", "OFF"}:
                    self.model.relays[target] = state == "ON"

            return "command"

        # Retained messages were stored earlier and prove nothing now.
        if retain:
            return "retained"

        payload = json.loads(text)

        with self.lock:
            if topic == sensor_topic(self.room):
                if payload.get("circuits") or payload.get("voltage") is not None:
                    self.last_real["electrical"] = now
                    circuits = payload.get("circuits") or {}
                    self.real_circuits = (
                        payload.get("voltage"),
                        (circuits.get("FANS") or {}).get("current"),
                        (circuits.get("LIGHTS") or {}).get("current"),
                    )
                if payload.get("temperature") is not None or payload.get("humidity") is not None:
                    self.last_real["environment"] = now
                return "sensor"

            if topic == vision_topic(self.room):
                self.last_real["camera"] = now
                self._remember_camera(payload)
                return "vision"

            if topic.startswith(status_topic(self.room, "")):
                node = topic.rsplit("/", 1)[-1]
                online = payload.get("state") == "ONLINE"
                kind = "camera" if payload.get("kind") == "CAMERA" or node == self.camera_id else "sensor"

                if online:
                    self.real_status[kind] = now
                    if kind == "camera":
                        self.last_real["camera"] = now
                return "status"

        return "other"

    def _remember_camera(self, payload):
        fans, lights, people = self.real_camera or ([], [], None)

        if "fans" in payload:
            fans = [bool(f.get("running")) for f in payload["fans"]]
        if "lights" in payload:
            lights = [bool(l.get("lit")) for l in payload["lights"]]
        if payload.get("occupancy_count") is not None:
            people = payload["occupancy_count"]

        self.real_camera = (fans, lights, people)

    def node_alive(self, now=None):
        """The real ESP32 is online: its own status or its DHT/LDR data is recent."""
        now = self.clock() if now is None else now
        heard = [t for t in (self.real_status["sensor"], self.last_real["environment"], self.last_real["electrical"]) if t is not None]
        return bool(heard) and now - max(heard) <= STANDBY_SENSOR_TAKEOVER_SECONDS

    def real_alive(self, stream, now=None):
        now = self.clock() if now is None else now
        last = self.last_real[stream]
        window = STANDBY_CAMERA_TAKEOVER_SECONDS if stream == "camera" else STANDBY_SENSOR_TAKEOVER_SECONDS
        return last is not None and now - last <= window

    # ---- main loop --------------------------------------------------

    def _run(self):
        while True:
            try:
                self.tick()
            except Exception as exc:
                log(f"room {self.room}: tick failed: {exc!r}")
            time.sleep(1)

    def tick(self, local_dt=None):
        now = self.clock()
        local_dt = local_dt or datetime.now(LOCAL_TZ)

        if now - self.started < STARTUP_GRACE_S:
            return

        with self.lock:
            previous = dict(self.covering)
            node_online = self.node_alive(now)

            for stream in self.covering:
                allowed = stream in self.streams
                if stream == "electrical" and self.require_node and not node_online:
                    allowed = False  # no meter readings through a node that is off
                self.covering[stream] = allowed and not self.real_alive(stream, now)

            for stream, covered in self.covering.items():
                if covered != previous[stream]:
                    if covered:
                        reason = "silent, standby data on"
                    elif self.real_alive(stream, now):
                        reason = "real device data, standby off"
                    else:
                        reason = "standby off (sensor node offline)"
                    log(f"room {self.room}: {stream} {reason}")

            if not any(self.covering.values()):
                return

            step_due = now - self.last_sent.get("step", 0) >= SENSOR_INTERVAL_S
            if step_due:
                dt = min(60.0, now - self.last_sent.get("step", now - SENSOR_INTERVAL_S))
                previous_slot = self.model.last_slot
                self.model.step(local_dt, dt, now)
                if previous_slot and self.model.last_slot != previous_slot:
                    self.model.end_of_lecture(previous_slot)
                self._apply_real_data()
                self._track_room_events(local_dt, now)
                self._expire_timed_faults(now)
                self._maybe_auto_fault(now)
                self.last_sent["step"] = now

        camera_due = self.covering["camera"] and now - self.last_sent.get("camera", 0) >= CAMERA_INTERVAL_S

        # A repair must show in the very next reading after the ticket is
        # marked resolved; otherwise a stale faulty reading would count as
        # the fault coming back and reopen the ticket. So the ticket check
        # runs right before anything is published (and every few seconds).
        if (step_due or camera_due) or now - self.last_repair_check >= REPAIR_CHECK_INTERVAL_S:
            self.last_repair_check = now
            self.check_repairs()

        with self.lock:
            if step_due:
                if self.covering["electrical"]:
                    self._send_electrical(now)
                if self.covering["environment"]:
                    self._send_environment(local_dt)

            if camera_due:
                self._send_camera()
                self.last_sent["camera"] = now

            if now - self.last_sent.get("status", 0) >= STATUS_INTERVAL_S:
                self._send_status(now)
                self.last_sent["status"] = now

    def _apply_real_data(self):
        if self.load == "none":
            return

        if not self.covering["camera"] and self.real_camera and self.covering["electrical"]:
            fans, lights, people = self.real_camera
            self.model.follow_camera(fans, lights, people)
            self.faults = [f for f in self.faults if f.kind not in {"fan", "tube"}]

        elif not self.covering["electrical"] and self.real_circuits and self.covering["camera"]:
            voltage, fans_current, lights_current = self.real_circuits
            self.model.follow_circuits(voltage, fans_current, lights_current)
            self.faults = [f for f in self.faults if f.kind not in {"fan", "tube", "surge", "overload"}]

    # ---- publishing -------------------------------------------------

    def _send_electrical(self, now):
        if self.load == "none":
            # Nothing plugged in: the supply voltage is live, the meter reads
            # no current or power and its energy count stays where it is.
            voltage = self.model.supply_voltage(now)
            idle = {"current": 0.0, "power": 0.0, "power_factor": 0.0}
            circuits = {
                name: {**idle, "energy": round(self.model.energy[name], 3)}
                for name in ("MAIN", "LIGHTS", "FANS")
            }
            self._publish(sensor_topic(self.room), {
                "node_id": self.node_id,
                "device_name": "ESP32 Node",
                "voltage": voltage,
                "circuits": circuits,
            })
            return

        voltage, circuits = self.model.circuits(now, SENSOR_INTERVAL_S)
        self._publish(sensor_topic(self.room), {
            "node_id": self.node_id,
            "device_name": "ESP32 Node",
            "voltage": voltage,
            "circuits": circuits,
        })

    def _send_environment(self, local_dt):
        self._publish(sensor_topic(self.room), {
            "node_id": self.node_id,
            "device_name": "ESP32 Node",
            "temperature": self.model.temperature(local_dt),
            "humidity": self.model.humidity(local_dt),
            "light_level": self.model.light_level(local_dt),
        })

    def _send_camera(self):
        model = self.model
        common = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "node_id": self.camera_id,
        }

        people = model.occupancy()
        if people and model.rng.random() < 0.2:
            people = max(0, people - 1)  # someone hidden behind a desk

        self._publish(vision_topic(self.room), {**common, "device_name": "Camera", "occupancy_count": people})

        ink = round(max(0.0, model.board_ink + model.rng.uniform(-0.005, 0.005)), 3)
        state = "OCCLUDED" if model.board_occluded else board_state(ink)
        self._publish(vision_topic(self.room), {
            **common,
            "device_name": "Camera",
            "board": {"state": state, "ink_ratio": ink, "confidence": round(model.rng.uniform(0.86, 0.97), 2)},
        })

        fans = []
        for n in range(1, UNITS + 1):
            running = model.fan_running(n)
            fans.append({
                **self._unit_ref(f"Fan {n}"),
                "running": running,
                "motion_score": round(model.rng.uniform(0.18, 0.42) if running else model.rng.uniform(0.0, 0.004), 4),
                "confidence": round(model.rng.uniform(0.82, 0.97) if running else model.rng.uniform(0.70, 0.95), 4),
            })
        self._publish(vision_topic(self.room), {**common, "fans": fans})

        lights = []
        for n in range(1, UNITS + 1):
            lit = model.tube_lit(n)
            lights.append({
                **self._unit_ref(f"Tube {n}"),
                "lit": lit,
                "brightness": round(model.rng.uniform(0.82, 0.95) if lit else model.rng.uniform(0.04, 0.15), 3),
                "confidence": round(model.rng.uniform(0.9, 1.0), 3),
            })
        self._publish(vision_topic(self.room), {**common, "lights": lights})

    def _unit_ref(self, name):
        device_id = self.unit_ids.get(name)
        return {"device_id": device_id} if device_id else {"device_name": name}

    def _send_status(self, now):
        # A status message is only sent for a node that is simulated as a
        # whole; a real node always reports its own status.
        sensor_covered = self.covering["environment"]
        sensor_real = self.real_status["sensor"] is not None and now - self.real_status["sensor"] <= STANDBY_SENSOR_TAKEOVER_SECONDS

        if sensor_covered and not sensor_real:
            self._publish(status_topic(self.room, self.node_id), {
                "state": "ONLINE",
                "kind": "SENSOR_NODE",
                "rssi": self.model.rng.randint(-68, -54),
                "uptime_s": int(now - self.started),
                "fw_version": SENSOR_FW,
                "relays": dict(self.model.relays),
                "feed": "standby",
            }, retain=True)

        if self.covering["camera"]:
            self._publish(status_topic(self.room, self.camera_id), {
                "state": "ONLINE",
                "kind": "CAMERA",
                "source": "webcam",
                "inference_ms": self.model.rng.randint(268, 330),
                "feed": "standby",
            }, retain=True)

    # ---- faults -----------------------------------------------------

    def _fault_gap(self):
        if STANDBY_FAULT_MAX_MINUTES <= 0:
            return float("inf")
        return random.uniform(STANDBY_FAULT_MIN_MINUTES, STANDBY_FAULT_MAX_MINUTES) * 60

    def _maybe_auto_fault(self, now):
        if now < self.next_auto_fault:
            return

        self.next_auto_fault = now + self._fault_gap()
        options = self.available_kinds(automatic=True)

        if not options:
            # Room not in use or the faulty part is covered by a real device:
            # try again in a few minutes.
            self.next_auto_fault = now + 5 * 60
            return

        kind = random.choices(options, weights=[{"fan": 35, "tube": 35, "surge": 20, "overload": 10}[k] for k in options])[0]
        self.inject(kind, relapse=random.random() < STANDBY_RELAPSE_PROBABILITY, source="auto")

    def available_kinds(self, automatic=False):
        """Fault kinds that can be shown with the streams being simulated."""

        model = self.model
        active = {f.kind for f in self.faults}
        kinds = []
        camera_and_circuits = self.covering["camera"] and self.covering["electrical"]

        if camera_and_circuits and "fan" not in active and (model.fans_on or not automatic):
            kinds.append("fan")
        if camera_and_circuits and "tube" not in active and (model.lights_on or not automatic):
            kinds.append("tube")
        if self.covering["electrical"] and not active & {"surge", "overload"}:
            kinds.append("surge")
            if self.load != "none" and (model.fans_on or not automatic):
                kinds.append("overload")
        if not automatic and camera_and_circuits:
            if "energy" not in active:
                kinds.append("energy")
            if "board" not in active:
                kinds.append("board")

        if automatic and not model.in_use():
            kinds = [k for k in kinds if k == "surge"]

        return kinds

    def inject(self, kind, unit=0, relapse=False, source="manual"):
        """Start a fault. Returns a short description, or raises ValueError."""

        if kind not in FAULT_KINDS:
            raise ValueError(f"Unknown fault {kind!r}; use one of {', '.join(FAULT_KINDS)}.")

        with self.lock:
            if kind not in self.available_kinds():
                live = [s for s, covered in self.covering.items() if not covered]
                raise ValueError(
                    f"Cannot simulate a {kind} fault now: it is already active, or the data it needs "
                    f"comes from live hardware ({', '.join(live) or 'none'})."
                )

            model = self.model
            now = self.clock()
            fault = Fault(kind, relapse=relapse, source=source, started=now)

            if kind in {"fan", "tube"} and not unit:
                # A real room rarely fails the same unit twice in an hour.
                fresh = [n for n in range(1, UNITS + 1)
                         if now - self.recent_units.get((kind, n), -1e9) > 3600]
                unit = model.rng.choice(fresh or list(range(1, UNITS + 1)))
            if kind in {"fan", "tube"}:
                self.recent_units[(kind, unit)] = now

            if kind == "fan":
                model.fans_on = UNITS
                model.blocked_fan = unit
            elif kind == "tube":
                unit = unit or model.rng.randint(1, UNITS)
                model.lights_on = UNITS
                model.failed_tube = unit
            elif kind == "surge":
                fault.until = now + model.rng.uniform(100, 160)
                model.surge_until = fault.until
            elif kind == "overload":
                model.fans_on = max(model.fans_on, 2)
                fault.until = now + model.rng.uniform(100, 160)
                model.overload_until = fault.until
            elif kind == "energy":
                # Everyone leaves; lights and fans stay on until someone acts.
                model.lights_on = max(model.lights_on, 5)
                model.fans_on = max(model.fans_on, 3)
                model.forced_vacancy_until = now + FAULT_GIVE_UP_MINUTES * 60
                model.people = 0.0
                model.empty_since = now
                model.switch_off_at = None
                model.left_on_until = now + FAULT_GIVE_UP_MINUTES * 60
            elif kind == "board":
                model.board_ink = max(model.board_ink, 0.38)
                model.forced_vacancy_until = now + FAULT_GIVE_UP_MINUTES * 60
                model.people = 0.0

            fault.unit = unit
            fault.device_id = self.unit_ids.get(f"{'Fan' if kind == 'fan' else 'Tube'} {unit}") if unit else None
            self.faults.append(fault)

        log(f"room {self.room}: {source} fault started: {fault.describe()}"
            f"{' (first repair will not hold)' if relapse else ''}")
        return fault.describe()

    def repair(self, fault, reason):
        model = self.model

        if fault.kind == "fan":
            model.blocked_fan = 0
        elif fault.kind == "tube":
            model.failed_tube = 0
        elif fault.kind == "surge":
            model.surge_until = 0.0
        elif fault.kind == "overload":
            model.overload_until = 0.0
        elif fault.kind == "energy":
            model.switch_off()
            model.forced_vacancy_until = None
        elif fault.kind == "board":
            model.board_ink = model.rng.uniform(0.01, 0.03)
            model.forced_vacancy_until = None

        if fault in self.faults:
            self.faults.remove(fault)

        log(f"room {self.room}: fault repaired: {fault.describe()} ({reason})")

    def repair_all(self):
        with self.lock:
            for fault in list(self.faults):
                self.repair(fault, "cleared on request")

    def _track_room_events(self, local_dt, now):
        """
        Everyday faults the simulated room makes by itself become tracked
        faults too, so a resolved ticket really switches the lights off or
        cleans the board (and verification then passes).
        """

        if not (self.covering["camera"] and self.covering["electrical"]):
            return

        model = self.model
        kinds = {f.kind for f in self.faults}

        if model.left_on_until and "energy" not in kinds:
            fault = Fault("energy", source="room", until=model.left_on_until, started=now)
            self.faults.append(fault)
            log(f"room {self.room}: lights and fans left on in the empty room")

        phase, _, _ = slot_at(local_dt)
        if (
            "board" not in kinds
            and not model.in_use()
            and phase == "closed"
            and model.board_ink > BOARD_IN_USE_MAX
        ):
            self.faults.append(Fault("board", source="room", started=now))
            log(f"room {self.room}: board left dirty after the last lecture")

    def _expire_timed_faults(self, now):
        for fault in list(self.faults):
            if fault.kind == "board" and self.model.board_ink < BOARD_CLEAN_MAX:
                self.faults.remove(fault)  # cleaned by the morning routine
            elif fault.until and now >= fault.until:
                reason = "switched off" if fault.kind == "energy" else "surge over"
                self.repair(fault, reason)
            elif now - fault.started > FAULT_GIVE_UP_MINUTES * 60:
                self.repair(fault, "nobody acted")

    # A fault that raises no ticket in this time (e.g. the same unit is in
    # its post-closure cool-down) is quietly repaired.
    NO_TICKET_MINUTES = {"fan": 8, "tube": 8, "energy": 25, "board": 25}
    # Timed faults end by themselves, but if maintenance resolves the
    # ticket first the supply is treated as fixed at that moment.
    TIMED_KINDS = {"surge", "overload"}

    def check_repairs(self):
        """Repair a fault once maintenance marks its ticket resolved."""

        with self.lock:
            tracked = [f for f in self.faults if f.kind in self.NO_TICKET_MINUTES or f.kind in self.TIMED_KINDS]

        if not tracked:
            return

        self._load_ids()
        if self.room_id is None:
            return

        now = self.clock()

        for fault in tracked:
            status = ticket_status_for(self.room_id, fault.fault_type, fault.device_id, fault.started_utc)

            with self.lock:
                if fault not in self.faults:
                    continue

                if status is None:
                    if fault.kind in self.NO_TICKET_MINUTES and now - fault.started > self.NO_TICKET_MINUTES[fault.kind] * 60:
                        self.repair(fault, "no ticket was raised")
                elif status == "REOPENED" and fault.relapse:
                    fault.relapse_used = True
                elif status == "RESOLVED":
                    if fault.relapse and not fault.relapse_used:
                        continue  # the repair did not hold: verification will fail
                    self.repair(fault, "ticket resolved")
                elif status in {"CLOSED", "AUTO_RESOLVED"}:
                    self.repair(fault, f"ticket {status.lower()}")

    def _load_ids(self):
        if self.room_id is not None and self.unit_ids:
            return

        from database.repositories.device_repository import get_devices_by_room
        from database.repositories.room_repository import get_room_by_name

        room = get_room_by_name(self.room)
        if room is None:
            return

        self.room_id = room[0]
        self.unit_ids = {d[3]: d[0] for d in get_devices_by_room(self.room_id)}

        for fault in self.faults:
            if fault.unit and fault.device_id is None:
                fault.device_id = self.unit_ids.get(f"{'Fan' if fault.kind == 'fan' else 'Tube'} {fault.unit}")

    # ---- reporting --------------------------------------------------

    def status(self):
        now = self.clock()
        with self.lock:
            return {
                "room": self.room,
                "streams": {
                    stream: "standby" if covered else "live hardware"
                    for stream, covered in self.covering.items()
                },
                "occupancy": self.model.occupancy(),
                "fans_on": self.model.fans_on,
                "lights_on": self.model.lights_on,
                "active_faults": [
                    {"fault": f.describe(), "fault_type": f.fault_type, "source": f.source,
                     "minutes": round((now - f.started) / 60, 1), "relapse": f.relapse}
                    for f in self.faults
                ],
                "next_auto_fault_minutes": (
                    None if self.next_auto_fault == float("inf")
                    else max(0, round((self.next_auto_fault - now) / 60, 1))
                ),
                "available_faults": self.available_kinds(),
                "broker_echo_ok": self.echo_seen is not None and now - self.echo_seen < 120,
            }


def ticket_status_for(room_id, fault_type, device_id, since_utc):
    """
    Status of the ticket for this fault identity that changed most recently
    since the fault began. A fault that comes back within 24 h of a repair
    reopens the old ticket, so ticket activity counts, not creation time.
    """

    from database.connection import get_connection

    conn = get_connection()
    try:
        cursor = conn.cursor()
        cursor.execute(
            """
            SELECT t.status
            FROM tickets t
            JOIN fault_events f ON f.fault_id = t.fault_id
            JOIN LATERAL (
                SELECT max(h.changed_at) AS last_change
                FROM ticket_history h
                WHERE h.ticket_id = t.ticket_id
            ) h ON TRUE
            WHERE f.room_id = %s
              AND f.fault_type = %s
              -- a unit fault is named after the unit only when the backend
              -- can tell which one failed; otherwise it is room-level
              AND (f.device_id IS NOT DISTINCT FROM %s OR f.device_id IS NULL)
              AND h.last_change >= %s - interval '2 minutes'
            ORDER BY h.last_change DESC, t.ticket_id DESC
            LIMIT 1
            """,
            (room_id, fault_type, device_id, since_utc),
        )
        row = cursor.fetchone()
        cursor.close()
        return row[0] if row else None
    finally:
        conn.close()


# ---------------------------------------------------------------------
# Startup
# ---------------------------------------------------------------------

FEEDS = {}


def start_standby_feeds():
    for room in STANDBY_ROOMS:
        if room in FEEDS:
            continue
        feed = StandbyFeed(room)
        FEEDS[room] = feed
        feed.start()
    return FEEDS
