"""Standby feed: covers silent hardware, stays consistent with live data, repairs on resolve."""

import json
from datetime import datetime, timedelta, timezone

import pytest

from mqtt.topics import sensor_topic, vision_topic
from services import standby_feed
from services.standby_feed import LOCAL_TZ, StandbyFeed, slot_at


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


FULL = {"streams": {"electrical", "environment", "camera"}, "require_node": False, "load": "follow"}


def make_feed(room="R1", **mode):
    """Full rehearsal mode by default; pass mode={} for the deployed default."""
    clock = Clock()
    feed = StandbyFeed(room, clock=clock, publish=False, **(FULL if not mode else mode))
    clock.now += standby_feed.STARTUP_GRACE_S + 1
    return feed, clock


def make_default_feed(room="R1"):
    clock = Clock()
    feed = StandbyFeed(room, clock=clock, publish=False)
    clock.now += standby_feed.STARTUP_GRACE_S + 1
    return feed, clock


def published(feed):
    """Messages the feed sent, as (topic, payload) in order."""
    sent = []
    original = feed._publish

    def capture(topic, payload, retain=False):
        sent.append((topic, payload))
        return original(topic, payload, retain)

    feed._publish = capture
    return sent


def local(day, hhmm):
    # 2026-12-07 is a Monday, 2026-12-13 a Sunday.
    hours, minutes = map(int, hhmm.split(":"))
    return datetime(2026, 12, day, hours, minutes, tzinfo=LOCAL_TZ)


# ---------------------------------------------------------------------
# Timetable
# ---------------------------------------------------------------------

def test_timetable_follows_college_hours():
    assert slot_at(local(7, "10:30"), "college")[0] == "lecture"
    assert slot_at(local(7, "09:57"), "college")[0] == "between"
    assert slot_at(local(7, "13:10"), "college")[0] == "closed"    # lunch
    assert slot_at(local(7, "21:00"), "college")[0] == "closed"
    assert slot_at(local(13, "10:30"), "college")[0] == "closed"   # Sunday
    assert slot_at(local(12, "14:00"), "college")[0] == "closed"   # Saturday afternoon
    assert slot_at(local(13, "02:00"), "always")[0] == "lecture"


def test_attendance_is_stable_within_a_lecture():
    first = slot_at(local(7, "10:05"), "college")
    later = slot_at(local(7, "10:50"), "college")
    assert first == later


# ---------------------------------------------------------------------
# Takeover and step back
# ---------------------------------------------------------------------

def test_silent_streams_are_covered_and_real_data_takes_over(monkeypatch):
    feed, clock = make_feed()
    monkeypatch.setattr(standby_feed, "ticket_status_for", lambda *a: None)

    feed.tick(local(7, "10:30"))
    assert feed.covering == {"electrical": True, "environment": True, "camera": True}

    # The real ESP32 reports temperature: environment goes back to it.
    feed.handle(sensor_topic("R1"), json.dumps({"node_id": "esp32-R1", "temperature": 26.0, "humidity": 60}))
    clock.now += 10
    feed.tick(local(7, "10:30"))
    assert feed.covering["environment"] is False
    assert feed.covering["electrical"] is True

    # Silent again for longer than the takeover time: covered again.
    clock.now += standby_feed.STANDBY_SENSOR_TAKEOVER_SECONDS + 5
    feed.tick(local(7, "10:31"))
    assert feed.covering["environment"] is True


def test_own_messages_are_not_mistaken_for_hardware():
    feed, clock = make_feed()
    text = feed._publish(sensor_topic("R1"), {"node_id": "esp32-R1", "temperature": 25.0})

    assert feed.handle(sensor_topic("R1"), text) == "echo"
    assert feed.last_real["environment"] is None


def test_retained_messages_do_not_count_as_a_live_device():
    feed, clock = make_feed()
    payload = json.dumps({"state": "ONLINE", "kind": "CAMERA"})

    assert feed.handle("classroom/R1/status/camera-R1", payload, retain=True) == "retained"
    assert feed.real_alive("camera") is False


# ---------------------------------------------------------------------
# Consistency with live hardware
# ---------------------------------------------------------------------

def test_simulated_circuits_power_what_the_real_camera_sees(monkeypatch):
    feed, clock = make_feed()
    monkeypatch.setattr(standby_feed, "ticket_status_for", lambda *a: None)

    feed.handle(vision_topic("R1"), json.dumps({"node_id": "camera-R1", "fans": [
        {"device_id": 1, "running": True}, {"device_id": 2, "running": True}, {"device_id": 3, "running": False},
    ]}))
    feed.handle(vision_topic("R1"), json.dumps({"node_id": "camera-R1", "lights": [{"device_id": 9, "lit": True}]}))

    feed.tick(local(7, "10:30"))

    assert feed.covering["camera"] is False
    assert (feed.model.fans_on, feed.model.lights_on) == (2, 1)

    _, circuits = feed.model.circuits(clock.now, 10)
    assert circuits["FANS"]["current"] == pytest.approx(0.02 + 2 * 0.30, abs=0.02)
    assert circuits["LIGHTS"]["current"] == pytest.approx(0.02 + 0.10, abs=0.01)

    # A camera fault cannot be faked while the real camera is watching.
    with pytest.raises(ValueError):
        feed.inject("fan")


def test_simulated_camera_sees_what_the_real_circuits_power(monkeypatch):
    feed, clock = make_feed()
    monkeypatch.setattr(standby_feed, "ticket_status_for", lambda *a: None)

    feed.handle(sensor_topic("R1"), json.dumps({"node_id": "esp32-R1", "voltage": 229.0, "circuits": {
        "FANS": {"current": 1.22}, "LIGHTS": {"current": 0.52}}}))
    feed.tick(local(7, "10:30"))

    assert feed.covering["electrical"] is False
    assert (feed.model.fans_on, feed.model.lights_on) == (4, 5)
    assert [feed.model.fan_running(n) for n in range(1, 7)] == [True] * 4 + [False] * 2


# ---------------------------------------------------------------------
# Faults and repairs
# ---------------------------------------------------------------------

def _ticket(sql, room, fault_type, device_id, status_trail):
    fault_id = sql("""insert into fault_events (room_id, device_id, fault_type, detected_at, status)
                      values (%s, %s, %s, now(), 'OPEN') returning fault_id""",
                   (room["room_id"], device_id, fault_type))[0][0]
    ticket_id = sql("""insert into tickets (fault_id, priority, status) values (%s, 'HIGH', %s)
                       returning ticket_id""", (fault_id, status_trail[-1]))[0][0]
    for previous, new in zip([None] + status_trail[:-1], status_trail):
        sql("insert into ticket_history (ticket_id, previous_status, new_status) values (%s, %s, %s)",
            (ticket_id, previous, new))
    return ticket_id


def _set_status(sql, ticket_id, status):
    sql("update tickets set status = %s where ticket_id = %s", (status, ticket_id))
    sql("insert into ticket_history (ticket_id, new_status) values (%s, %s)", (ticket_id, status))


def test_fan_fault_is_repaired_when_its_ticket_is_resolved(room, sql):
    feed, clock = make_feed("R1")
    feed.tick(local(7, "10:30"))

    feed.inject("fan", unit=3)
    assert feed.model.blocked_fan == 3
    assert feed.model.fan_powered(3) and not feed.model.fan_running(3)

    ticket = _ticket(sql, room, "FAN_FAILURE", room["devices"]["Fan 3"], ["OPEN"])
    feed.check_repairs()
    assert feed.model.blocked_fan == 3          # still broken while the ticket is open

    _set_status(sql, ticket, "RESOLVED")
    feed.check_repairs()
    assert feed.model.blocked_fan == 0
    assert feed.faults == []


def test_room_level_fault_ticket_also_repairs_the_unit(room, sql):
    # The backend names the unit only when it can tell which one failed.
    feed, clock = make_feed("R1")
    feed.tick(local(7, "10:30"))
    feed.inject("fan", unit=5)
    assert feed.model.fans_on == 6              # every fan on, so the stopped one stands out

    _ticket(sql, room, "FAN_FAILURE", None, ["OPEN", "RESOLVED"])
    feed.check_repairs()
    assert feed.model.blocked_fan == 0


def test_resolving_a_surge_ticket_ends_the_surge(room, sql):
    feed, clock = make_feed("R1")
    feed.tick(local(7, "10:30"))
    feed.inject("surge")

    _ticket(sql, room, "ELECTRICAL_ABNORMALITY", None, ["OPEN", "RESOLVED"])
    feed.check_repairs()
    assert feed.model.supply_voltage(clock.now) < 245


def test_a_repair_that_does_not_hold_reopens_then_closes(room, sql):
    feed, clock = make_feed("R1")
    feed.tick(local(7, "10:30"))

    feed.inject("tube", unit=4, relapse=True)
    ticket = _ticket(sql, room, "LIGHT_FAILURE", room["devices"]["Tube 4"], ["OPEN", "RESOLVED"])

    feed.check_repairs()
    assert feed.model.failed_tube == 4          # first repair did not hold

    _set_status(sql, ticket, "REOPENED")
    feed.check_repairs()
    _set_status(sql, ticket, "RESOLVED")
    feed.check_repairs()
    assert feed.model.failed_tube == 0


def test_unit_fault_without_ticket_is_dropped_after_a_while(room, sql):
    feed, clock = make_feed("R1")
    feed.tick(local(7, "10:30"))
    feed.inject("fan", unit=2)

    clock.now += 9 * 60
    feed.check_repairs()
    assert feed.model.blocked_fan == 0


def test_surge_ends_by_itself(monkeypatch):
    feed, clock = make_feed()
    monkeypatch.setattr(standby_feed, "ticket_status_for", lambda *a: None)
    feed.tick(local(7, "10:30"))

    feed.inject("surge")
    assert feed.model.supply_voltage(clock.now) > 250

    clock.now += 200
    feed.tick(local(7, "10:34"))
    assert feed.model.supply_voltage(clock.now) < 245
    assert feed.faults == []


# ---------------------------------------------------------------------
# API
# ---------------------------------------------------------------------

def test_demo_api_requires_admin_or_supervisor(client, users, auth, monkeypatch):
    feed, clock = make_feed("R1")
    feed.tick(local(7, "10:30"))
    monkeypatch.setitem(standby_feed.FEEDS, "R1", feed)

    staff = client.post("/demo/faults", json={"room": "R1", "fault": "surge"}, headers=auth(users["electrician"]))
    assert staff.status_code == 403

    ok = client.post("/demo/faults", json={"room": "R1", "fault": "surge"}, headers=auth(users["supervisor"]))
    assert ok.status_code == 201, ok.text

    again = client.post("/demo/faults", json={"room": "R1", "fault": "surge"}, headers=auth(users["admin"]))
    assert again.status_code == 409             # one surge at a time

    status_ = client.get("/demo/status", headers=auth(users["admin"])).json()
    assert status_["rooms"][0]["active_faults"][0]["fault"] == "surge"

    cleared = client.delete("/demo/faults?room=R1", headers=auth(users["admin"]))
    assert cleared.status_code == 200 and feed.faults == []

    missing = client.post("/demo/faults", json={"room": "NOPE", "fault": "fan"}, headers=auth(users["admin"]))
    assert missing.status_code == 404


# ---------------------------------------------------------------------
# Deployed default: meter only, real node required, nothing plugged in
# ---------------------------------------------------------------------

ESP_ENV = json.dumps({"node_id": "esp32-R1", "temperature": 26.1, "humidity": 63.0, "light_level": 100})


def test_default_stands_in_only_for_the_meter_while_the_esp32_is_online(monkeypatch):
    monkeypatch.setattr(standby_feed, "STANDBY_STREAMS", {"electrical"})
    feed, clock = make_default_feed()
    sent = published(feed)

    # ESP32 silent: nothing at all is published (its real status shows offline).
    feed.tick(local(7, "10:30"))
    assert feed.covering == {"electrical": False, "environment": False, "camera": False}
    assert sent == []

    # ESP32 online with DHT/LDR data but no meter readings: meter only.
    feed.handle(sensor_topic("R1"), ESP_ENV)
    clock.now += 10
    feed.tick(local(7, "10:30"))
    assert feed.covering == {"electrical": True, "environment": False, "camera": False}
    topics = {topic for topic, _ in sent}
    assert topics == {sensor_topic("R1")}            # no status, no camera, no environment

    # ESP32 goes quiet again: the meter readings stop with it.
    sent.clear()
    clock.now += standby_feed.STANDBY_SENSOR_TAKEOVER_SECONDS + 5
    feed.tick(local(7, "10:32"))
    assert feed.covering["electrical"] is False
    assert sent == []


def test_meter_with_nothing_plugged_in_reads_live_voltage_and_no_load():
    feed, clock = make_default_feed()
    feed.streams = {"electrical"}
    sent = published(feed)

    readings = []
    for minute in range(30):
        feed.handle(sensor_topic("R1"), ESP_ENV)
        clock.now += 10
        feed.tick(local(7, "10:30"))
        readings += [p for _, p in sent if "voltage" in p]
        sent.clear()

    voltages = [r["voltage"] for r in readings]
    assert len(voltages) >= 25
    assert all(222.0 <= v <= 240.0 for v in voltages)
    assert len(set(voltages)) > 5                     # a live supply drifts
    for r in readings:
        for circuit in r["circuits"].values():
            assert (circuit["current"], circuit["power"], circuit["power_factor"]) == (0.0, 0.0, 0.0)
            assert circuit["energy"] == readings[0]["circuits"]["MAIN"]["energy"]


def test_real_meter_data_always_wins():
    feed, clock = make_default_feed()
    feed.streams = {"electrical"}
    feed.handle(sensor_topic("R1"), json.dumps({"node_id": "esp32-R1", "voltage": 231.0, "circuits": {"LIGHTS": {"current": 0.0}}}))
    feed.handle(sensor_topic("R1"), ESP_ENV)
    feed.tick(local(7, "10:30"))
    assert feed.covering["electrical"] is False


def test_only_a_supply_surge_can_be_shown_without_a_load():
    feed, clock = make_default_feed()
    feed.streams = {"electrical"}
    feed.handle(sensor_topic("R1"), ESP_ENV)
    feed.tick(local(7, "10:30"))

    assert feed.available_kinds() == ["surge"]
    for kind in ("fan", "tube", "overload", "energy", "board"):
        with pytest.raises(ValueError):
            feed.inject(kind)
    feed.inject("surge")
    assert feed.model.supply_voltage(clock.now) > 250
