"""
Seed realistic classroom history (default: three weeks of room R101).

Replaces the runtime data of the database with about --days days of
history for one classroom, produced by the same rules the backend
applies live: 4-of-5 confirmation on 10 s readings, routing by team to
the least-loaded staff member, response SLA per priority (2 / 8 / 24 h)
with escalation, automatic closing of untouched tickets when the fault
clears, post-repair verification by a supervisor (5 fresh observations,
>= 3 normal closes the ticket, otherwise it is reopened), reopening when
the same fault recurs within 24 h of a repair, priority escalation after
3 recurrences in 7 days and the 30-minute cooldown. History notes,
notification texts and fault details are the strings the services write.

    cd backend
    python -m scripts.seed_history --room R101 --days 21 --dry-run
    python -m scripts.seed_history --room R101 --days 21 --yes

Deletes, for ALL rooms (same tables and order as reset_demo_data.py):
    ticket_reviews, ticket_evidence, ticket_history, notifications,
    tickets, fault_events, sensor_observations, vision_observations,
    health_scores, node_status
Keeps users, rooms, devices, vision calibrations, calibration images,
circuit baselines and push subscriptions.

Backup: before anything is deleted, every one of those tables is written
to backend/backups/runtime_backup_<UTC time>.json (each row as
PostgreSQL's row_to_json gives it). Backup, delete, id-sequence reset and
inserts run in ONE transaction: on any error nothing is changed.

What is seeded:
  - faults and tickets (every one finished: CLOSED or AUTO_RESOLVED, so
    the live system starts clean), full ticket history, verification
    evidence, notifications and a few supervisor reviews
  - hourly health scores for the whole period
  - sensor and camera observations for the last --obs-days days
    (1 per minute in college hours, every 4-10 min outside)
  - node_status is left empty: the live nodes recreate it.
Missing maintenance staff are added (two electricians, one housekeeper);
their password is SEED_STAFF_PASSWORD, or a random one printed once. A
maintenance staff member without a team is put in the GENERAL team.

The database is the one the backend uses (DATABASE_URL / DB_* in .env).
Stop the backend while seeding, or restart it afterwards: its in-memory
confirmation windows still remember the old readings.
"""

import argparse
import heapq
import json
import math
import os
import random
import secrets
import sys
import time as clock
from bisect import bisect_right
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from statistics import median
from urllib.parse import urlparse

from psycopg2.extras import Json, execute_values

from config import settings

from database.connection import get_connection, transaction

from database.repositories.device_repository import get_devices_by_room
from database.repositories.room_repository import get_room_by_name
from database.repositories.ticket_routing_repository import set_user_team

from scripts.reset_demo_data import TABLES as RUNTIME_TABLES

from services.auth_service import register_user
from services.circuit_service import FANS, LIGHTS, get_baseline, summarise_circuit
from services.fault_types import (
    FAULT_BOARD_NEEDS_CLEANING,
    FAULT_DEVICE_OFFLINE,
    FAULT_ELECTRICAL_ABNORMALITY,
    FAULT_ENERGY_WASTAGE,
    FAULT_FAN_FAILURE,
    FAULT_LIGHT_FAILURE,
    FAULT_NAMES,
    FAULT_PRIORITIES,
)
from services.health_service import calculate_cihs
from services.routing_service import FALLBACK_TEAM, category_for, format_hours, team_for
from services.ticket_service import (
    ESCALATE_AFTER_RECURRENCES,
    ESCALATION_WINDOW_DAYS,
    PRIORITY_ESCALATION,
)
from services.unit_service import classify_units, describe as describe_units


BACKEND = Path(__file__).resolve().parents[1]

IST = timezone(timedelta(hours=5, minutes=30))
UTC = timezone.utc

# The standard rule values (code defaults in config/settings.py). A .env
# may shorten them for a live demo; three weeks of history use these.
SLA_HOURS = {"HIGH": 2.0, "MEDIUM": 8.0, "LOW": 24.0}
VACANCY_MINUTES = 10.0
COOLDOWN_MINUTES = 30.0
RECURRENCE_HOURS = 24.0
DEVICE_OFFLINE_MINUTES = 5.0
VOLTAGE_MIN_V = 200.0
VOLTAGE_MAX_V = 250.0

# Exact texts written by services/ticket_service.py and
# services/verification_service.py.
NOTE_CREATED = "Ticket created for confirmed fault."
NOTE_AUTO = (
    "Fault cleared before anyone acted: at least 3 of "
    "the last 5 observations were normal."
)
NOTE_RECURRED = (
    "Ticket reopened because the same fault "
    "recurred during the post-repair verification period."
)
NOTE_VERIFIED = (
    "Post-repair verification passed. "
    "At least 3 of the last 5 observations "
    "were normal."
)
NOTE_VERIFY_FAILED = (
    "Post-repair verification failed. "
    "Fault persists in the verification window."
)

NEW_STAFF = [
    ("Ramesh Patil", "ramesh.patil@simms.in", "ELECTRICAL"),
    ("Vikas Shinde", "vikas.shinde@simms.in", "ELECTRICAL"),
    ("Sunita Kamble", "sunita.kamble@simms.in", "HOUSEKEEPING"),
]

CLASSES = ["SE Comp A", "SE Comp B", "TE Comp A", "TE IT", "FE Div C", "BE Comp B"]

# College timetable (IST). P2 -> P3 is the short break, P4 -> P5 lunch.
PERIODS = [
    ((9, 0), (10, 0)), ((10, 0), (11, 0)), ((11, 15), (12, 15)),
    ((12, 15), (13, 15)), ((14, 0), (15, 0)), ((15, 0), (16, 0)),
    ((16, 0), (17, 0)),
]

STAFF_SHIFT = {"weekday": ((8, 30), (17, 30)), "saturday": ((8, 30), (13, 30))}
SUPERVISOR_SHIFT = {"weekday": ((9, 0), (17, 45)), "saturday": ((9, 0), (13, 45))}

# Electrical load model (same as scripts/fake_node.py and the firmware).
STALLED_FAN_FACTOR = 1.2
SLOW_FAN_FACTOR = 0.7
CIRCUIT_STANDBY_A = 0.02
FANS_POWER_FACTOR = 0.85
LIGHTS_POWER_FACTOR = 0.95
SOCKETS_POWER_FACTOR = 0.90

# Columns with a SERIAL id, restarted after the delete.
SERIAL_COLUMNS = {
    "ticket_evidence": "evidence_id",
    "ticket_history": "history_id",
    "notifications": "notification_id",
    "tickets": "ticket_id",
    "fault_events": "fault_id",
    "sensor_observations": "observation_id",
    "vision_observations": "vision_observation_id",
    "health_scores": "health_id",
    "node_status": "node_status_id",
}

ACTIVE_TICKET = {"OPEN", "REOPENED", "RESOLVED"}
ACTIVE_FAULT = {"OPEN", "REOPENED"}


class PlanError(RuntimeError):
    """The generated history broke one of the backend's rules."""


# ---------------------------------------------------------
# Small helpers
# ---------------------------------------------------------

class Rng(random.Random):
    def chance(self, p):
        return self.random() < p

    def mins(self, a, b):
        return timedelta(minutes=self.uniform(a, b))

    def secs(self, a, b):
        return timedelta(seconds=self.uniform(a, b))

    def lognormal_minutes(self, median_min, sigma, lo, hi):
        value = median_min * math.exp(self.gauss(0, sigma))
        return timedelta(minutes=min(hi, max(lo, value)))


def minutes(value):
    return timedelta(minutes=value)


def seconds(value):
    return timedelta(seconds=value)


def at_ist(day, hour, minute=0):
    return datetime.combine(day, time(hour, minute), IST).astimezone(UTC)


def ist_day(t):
    return t.astimezone(IST).date()


def ist_hours(t):
    local = t.astimezone(IST)
    return local.hour + local.minute / 60 + local.second / 3600


def shift_bounds(day, shift):
    weekday = day.weekday()

    if weekday == 6:
        return None

    (h0, m0), (h1, m1) = shift["saturday" if weekday == 5 else "weekday"]

    return at_ist(day, h0, m0), at_ist(day, h1, m1)


def on_duty(t, shift, rng, late=(5, 35)):
    """
    t when someone on this shift is at work, else the next shift start
    plus a few minutes.
    """

    day = ist_day(t)

    for offset in range(9):
        bounds = shift_bounds(day + timedelta(days=offset), shift)

        if bounds is None:
            continue

        if t < bounds[0]:
            return bounds[0] + rng.mins(*late)

        if t <= bounds[1]:
            return t

    raise PlanError("No working day found.")


def ordinal(n):
    return {1: "1st", 2: "2nd", 3: "3rd"}.get(n, f"{n}th")


def plural(count, word):
    return f"{count} {word}{'' if count == 1 else 's'}"


def unit_number(name):
    try:
        return int(str(name).split()[-1])
    except ValueError:
        return 0


def mask_target():
    if settings.DATABASE_URL:
        parsed = urlparse(settings.DATABASE_URL)
        return f"{parsed.hostname}/{parsed.path.lstrip('/')}"

    return f"{settings.DB_HOST}/{settings.DB_NAME}"


# ---------------------------------------------------------
# Database context: room, devices, people
# ---------------------------------------------------------

@dataclass
class Person:
    user_id: int
    name: str
    team: str = None


@dataclass
class Context:
    room_id: int
    room_name: str
    unit_ids: dict           # "Fan 3" -> device_id
    fans: list               # ACTIVE fans, by number
    tubes: list              # ACTIVE tube lights, by number
    node_devices: dict       # SENSOR_NODE / CAMERA -> (device_id, name)
    baselines: dict          # FANS / LIGHTS -> (unit A, standby A, learned)
    fans_total_all: int
    lights_total_all: int
    supervisors: list        # [Person]
    staff: list              # [Person] active maintenance staff
    start: datetime = None
    end: datetime = None

    @property
    def node_ids(self):
        return {
            "SENSOR_NODE": f"esp32-{self.room_name}",
            "CAMERA": f"camera-{self.room_name}",
        }

    def units(self, kind):
        return self.fans if kind == "FAN" else self.tubes

    def staff_name(self, user_id):
        for person in self.staff + self.supervisors:
            if person.user_id == user_id:
                return person.name
        return None


def fetch(sql, params=()):
    conn = get_connection()
    cursor = conn.cursor()

    try:
        cursor.execute(sql, params)
        return cursor.fetchall() if cursor.description else cursor.rowcount

    finally:
        cursor.close()
        conn.close()


def load_context(room_name):
    room = get_room_by_name(room_name)

    if room is None:
        raise SystemExit(
            f"Room {room_name} not found. Create it first, e.g. "
            f"python -m scripts.seed_demo --room {room_name}"
        )

    devices = get_devices_by_room(room[0])

    def units(device_type, active_only=True):
        found = [
            d for d in devices
            if str(d[2]).upper() == device_type
            and (d[4] == "ACTIVE" or not active_only)
        ]
        return sorted(found, key=lambda d: unit_number(d[3]))

    fans = units("FAN")
    tubes = units("LIGHT")

    node_devices = {}

    for kind in ("SENSOR_NODE", "CAMERA"):
        match = [d for d in devices if d[2] == kind]
        if match:
            node_devices[kind] = (match[0][0], match[0][3])

    if not fans or not tubes or len(node_devices) < 2:
        raise SystemExit(
            f"Room {room_name} needs fans, tube lights, an ESP32 node and a "
            f"camera. Run python -m scripts.seed_demo --room {room_name}."
        )

    baselines = {
        circuit: get_baseline(room[0], circuit)
        for circuit in (FANS, LIGHTS)
    }

    return Context(
        room_id=room[0],
        room_name=room[1],
        unit_ids={d[3]: d[0] for d in fans + tubes},
        fans=[d[3] for d in fans],
        tubes=[d[3] for d in tubes],
        node_devices=node_devices,
        baselines=baselines,
        fans_total_all=len(units("FAN", active_only=False)),
        lights_total_all=len(units("LIGHT", active_only=False)),
        supervisors=[],
        staff=[],
    )


def load_people(ctx):
    rows = fetch("""
        SELECT user_id, name, role, is_active, team
        FROM users
        ORDER BY user_id
    """)

    ctx.supervisors = [
        Person(r[0], r[1]) for r in rows if r[2] == "SUPERVISOR" and r[3]
    ]

    # Same order as get_maintenance_staff (by name).
    ctx.staff = sorted(
        (Person(r[0], r[1], r[4]) for r in rows
         if r[2] == "MAINTENANCE_STAFF" and r[3]),
        key=lambda p: p.name,
    )


def ensure_staff(ctx, start, dry_run, out):
    """
    Add the missing maintenance staff; give team-less staff GENERAL.
    """

    rows = fetch("SELECT user_id, name, email, role, team FROM users")
    emails = {str(r[2]).lower() for r in rows}

    password = os.environ.get("SEED_STAFF_PASSWORD")
    generated = False
    fake_id = -1

    for name, email, team in NEW_STAFF:
        if email in emails:
            continue

        if dry_run:
            out(f"  would add {name} <{email}> ({team})")
            ctx.staff.append(Person(fake_id, name, team))
            fake_id -= 1
            continue

        if not password:
            password = secrets.token_urlsafe(9)
            generated = True

        user = register_user(
            name=name,
            email=email,
            password=password,
            role="MAINTENANCE_STAFF",
        )
        set_user_team(user[0], team)

        # Accounts made by the admin a few days before the history starts.
        local = random.Random(email)
        day = ist_day(start) - timedelta(days=local.randint(4, 6))
        if day.weekday() == 6:
            day -= timedelta(days=1)
        joined = at_ist(day, 10) + timedelta(minutes=local.uniform(0, 330))
        fetch("UPDATE users SET created_at = %s WHERE user_id = %s", (joined, user[0]))

        out(f"  added {name} <{email}> ({team})")

    for r in rows:
        if r[3] == "MAINTENANCE_STAFF" and r[4] is None:
            if dry_run:
                out(f"  would put {r[1]} in the {FALLBACK_TEAM} team")
            else:
                set_user_team(r[0], FALLBACK_TEAM)
                out(f"  {r[1]} put in the {FALLBACK_TEAM} team")

    if generated:
        out(f"  Password of the new staff accounts (shown once): {password}")

    if not dry_run:
        load_people(ctx)

    else:
        for person in ctx.staff:
            if person.team is None:
                person.team = FALLBACK_TEAM

        ctx.staff.sort(key=lambda p: p.name)


# ---------------------------------------------------------
# Timetable
# ---------------------------------------------------------

@dataclass
class Lecture:
    period: int
    start: datetime
    end: datetime
    people: int
    cls: str
    lights: tuple = ()
    fans: tuple = ()
    board_end: str = "IN_USE"
    ink_end: float = 0.15


@dataclass
class Block:
    lectures: list
    arrive: datetime
    depart: datetime
    on: datetime
    off: datetime
    between: list = field(default_factory=list)

    @property
    def last_end(self):
        return self.lectures[-1].end


@dataclass
class Gap:
    prev: Block
    next: Block
    kind: str            # free / lunch / evening
    vacant_from: datetime
    reserved: bool = False

    @property
    def end(self):
        return self.next.arrive


def build_blocks(first_day, last_day, rng):
    blocks = []
    day = first_day

    while day <= last_day:
        weekday = day.weekday()

        if weekday != 6:
            count = 4 if weekday == 5 else len(PERIODS)
            held = [
                i for i in range(count)
                if rng.chance(0.5 if i == 6 else 0.68)
            ]

            if len(held) < 2:
                held = sorted(set(held) | set(rng.sample(range(count), 2)))

            lectures = []

            for i in held:
                (h0, m0), (h1, m1) = PERIODS[i]
                ink_roll = rng.random()

                lectures.append(Lecture(
                    period=i + 1,
                    start=at_ist(day, h0, m0) + rng.mins(0, 4),
                    end=at_ist(day, h1, m1) - rng.mins(0.5, 5),
                    people=rng.randint(22, 40),
                    cls=rng.choice(CLASSES),
                    board_end=(
                        "DIRTY" if ink_roll < 0.55
                        else "IN_USE" if ink_roll < 0.85 else "CLEAN"
                    ),
                    ink_end=(
                        rng.uniform(0.27, 0.52) if ink_roll < 0.55
                        else rng.uniform(0.08, 0.23) if ink_roll < 0.85
                        else rng.uniform(0.01, 0.04)
                    ),
                ))

            groups = [[lectures[0]]]

            for lecture in lectures[1:]:
                previous = groups[-1][-1]

                if lecture.period == previous.period + 1 and previous.period != 4:
                    groups[-1].append(lecture)
                else:
                    groups.append([lecture])

            for group in groups:
                arrive = group[0].start - rng.mins(2, 7)
                depart = group[-1].end + rng.mins(1.5, 4)

                blocks.append(Block(
                    lectures=group,
                    arrive=arrive,
                    depart=depart,
                    on=arrive + rng.mins(0.3, 2),
                    off=depart - rng.mins(0.1, 1.2),
                    between=[
                        rng.randint(3, 9) if (b.start - a.end) > minutes(8)
                        else max(4, int(min(a.people, b.people) * 0.4))
                        for a, b in zip(group, group[1:])
                    ],
                ))

        day += timedelta(days=1)

    return blocks


def build_gaps(blocks, rng):
    gaps = []

    for a, b in zip(blocks, blocks[1:]):
        if ist_day(a.depart) != ist_day(b.arrive):
            kind = "evening"
        elif a.lectures[-1].period == 4 and b.lectures[0].period == 5:
            kind = "lunch"
        else:
            kind = "free"

        gaps.append(Gap(
            prev=a,
            next=b,
            kind=kind,
            # first zero-occupancy reading (camera every 10 s)
            vacant_from=a.depart + rng.secs(0, 10),
        ))

    return gaps


# ---------------------------------------------------------
# Classroom state over time
# ---------------------------------------------------------

class Room:
    """
    What the room looked like at any moment: people, which tubes and
    fans were on, board, supply voltage, broken units, node outages.
    Planned incidents change it; observations and fault details are
    read from it, so both always agree.
    """

    def __init__(self, ctx, blocks, seed):
        self.ctx = ctx
        self.blocks = blocks
        self.seed = seed
        self.block_arrivals = [b.arrive for b in blocks]

        self.visits = []                         # staff in the room (t0, t1)
        self.extra_loads = []                    # (t0, t1, lights, fans) outside lectures
        self.unit_windows = defaultdict(list)    # name -> [(t0, t1, mode)]
        self.voltage_events = []                 # (t0, t1, volts)
        self.outages = defaultdict(list)         # node kind -> [(t0, t1)]
        self.force_all = defaultdict(list)       # FAN / LIGHT -> [(t0, t1)]
        self.board_events = []                   # (t, state, ink)

    # ---- planning helpers ------------------------------------------

    def block_index(self, t):
        return max(0, bisect_right(self.block_arrivals, t) - 1)

    def block_at(self, t):
        for b in self.blocks[self.block_index(t):]:
            if b.arrive <= t < b.depart:
                return b
            if b.arrive > t:
                break
        return None

    def next_lit(self, t, min_left=0.0, rng=None):
        """
        First moment >= t during a lecture block with at least min_left
        minutes of lectures left: (time, block) or (None, None).
        """

        for b in self.blocks[self.block_index(t):]:
            lo = max(t, b.lectures[0].start + minutes(3))
            hi = b.last_end - minutes(min_left)

            if lo <= hi:
                if rng is not None and lo > t:
                    lo = min(hi, lo + rng.mins(0, 12))
                return lo, b

        return None, None

    def board_dirty_until(self, t0, t1, cleaned=()):
        """
        End of a stretch around [t0, t1] where the board may read DIRTY
        (a lecture ended with a written board, until the next lecture
        erases it or it was cleaned), or None.
        """

        cleanings = sorted(
            [t for t, state, _ in self.board_events if state == "CLEAN"] + list(cleaned)
        )
        start = max(0, self.block_index(t0) - 1)

        for i, b in enumerate(self.blocks[start:start + 4], start):
            following = self.blocks[i + 1] if i + 1 < len(self.blocks) else None

            for j, lecture in enumerate(b.lectures):
                if lecture.board_end != "DIRTY":
                    continue

                if j + 1 < len(b.lectures):
                    erased = b.lectures[j + 1].start
                elif following is not None:
                    erased = following.lectures[0].start
                else:
                    erased = lecture.end + timedelta(days=2)

                w0, w1 = lecture.end - minutes(3), erased + minutes(5)

                if any(w0 <= c <= t0 for c in cleanings):
                    continue

                if w0 <= t1 and t0 <= w1:
                    return w1

        return None

    def forced(self, kind, lecture):
        return any(
            t0 <= lecture.end and lecture.start <= t1
            for t0, t1 in self.force_all[kind]
        )

    def assign_loads(self, rng):
        for b in self.blocks:
            for lecture in b.lectures:
                hour = ist_hours(lecture.start)
                tubes, fans = self.ctx.tubes, self.ctx.fans

                n_lights = (
                    len(tubes) if self.forced("LIGHT", lecture)
                    else min(len(tubes), rng.choice([4, 5, 5, 6, 6, 6]))
                )
                n_fans = (
                    len(fans) if self.forced("FAN", lecture)
                    else min(len(fans), rng.choice(
                        [2, 3, 3, 4, 4, 5] if hour < 12 else [3, 4, 5, 5, 6, 6]
                    ))
                )

                lecture.lights = tuple(sorted(rng.sample(tubes, n_lights), key=unit_number))
                lecture.fans = tuple(sorted(rng.sample(fans, n_fans), key=unit_number))

    # ---- build lookup tables ------------------------------------------

    def finalize(self, rng):
        points = []

        for i, b in enumerate(self.blocks):
            points.append((b.on, 1, b.lectures[0].lights, b.lectures[0].fans))

            for lecture in b.lectures[1:]:
                points.append((lecture.start - rng.mins(0, 2), 1, lecture.lights, lecture.fans))

            # Loads left on until the next class arrives hand over to it.
            if i + 1 < len(self.blocks):
                b.off = min(b.off, self.blocks[i + 1].on)

            points.append((b.off, 0, (), ()))

        for t0, t1, lights, fans in self.extra_loads:
            points.append((t0, 1, lights, fans))
            points.append((t1, 0, (), ()))

        points.sort(key=lambda p: (p[0], p[1]))
        self.load_times = [p[0] for p in points]
        self.load_values = [(frozenset(p[2]), frozenset(p[3])) for p in points]

        board = []

        for b in self.blocks:
            for lecture in b.lectures:
                board.append((lecture.start + rng.mins(1, 4), "CLEAN", rng.uniform(0.01, 0.04)))
                board.append((lecture.start + rng.mins(9, 15), "IN_USE", rng.uniform(0.06, 0.12)))
                board.append((lecture.start + rng.mins(25, 35), "IN_USE", rng.uniform(0.13, 0.23)))
                board.append((lecture.end - rng.mins(0, 2), lecture.board_end, lecture.ink_end))

        board.extend(self.board_events)
        board.sort(key=lambda p: p[0])
        self.board_times = [p[0] for p in board]
        self.board_values = [(p[1], p[2]) for p in board]

        vacated = [b.depart for b in self.blocks]

        for t0, t1 in self.visits:
            if self.block_at(t0) is None:
                vacated.append(t1)

        self.vacated = sorted(vacated)

    # ---- state at a moment -------------------------------------------

    def loads(self, t):
        index = bisect_right(self.load_times, t) - 1
        return self.load_values[index] if index >= 0 else (frozenset(), frozenset())

    def people(self, t):
        count = 0.0
        b = self.block_at(t)

        if b is not None:
            lectures = b.lectures

            if t < lectures[0].start:
                share = (t - b.arrive) / (lectures[0].start - b.arrive)
                count = max(1.0, lectures[0].people * share)

            elif t > lectures[-1].end:
                share = (b.depart - t) / (b.depart - lectures[-1].end)
                count = max(1.0, lectures[-1].people * share)

            else:
                for i, lecture in enumerate(lectures):
                    if lecture.start <= t <= lecture.end:
                        count = lecture.people
                        break

                    if i + 1 < len(lectures) and lecture.end < t < lectures[i + 1].start:
                        count = b.between[i]
                        break

        for t0, t1 in self.visits:
            if t0 <= t < t1:
                count += 1

        return count

    def vacancy(self, t):
        """
        (occupied, vacant_minutes) as services/occupancy_service gives
        them from the camera's occupancy readings.
        """

        if self.people(t) > 0:
            return True, None

        index = bisect_right(self.vacated, t) - 1
        since = self.vacated[index] + seconds(5) if index >= 0 else t - minutes(120)
        vacant = min(max((t - since).total_seconds() / 60, 0.0), 119.9)

        return False, round(vacant, 1)

    def board(self, t):
        index = bisect_right(self.board_times, t) - 1
        return self.board_values[index] if index >= 0 else ("CLEAN", 0.02)

    def online(self, kind, t):
        return not any(t0 <= t < t1 for t0, t1 in self.outages[kind])

    def unit_mode(self, name, t):
        for t0, t1, mode in self.unit_windows.get(name, ()):
            if t0 <= t < t1:
                return mode
        return None

    def noise(self, t, salt=0):
        return random.Random(
            (self.seed * 1_000_003) ^ int(t.timestamp() * 1000) ^ (salt * 7919)
        )

    def voltage(self, t):
        rng = self.noise(t, 1)

        for t0, t1, volts in self.voltage_events:
            if t0 <= t < t1:
                return round(volts + rng.uniform(-1.2, 1.2), 1)

        hour = ist_hours(t)
        base = 232.6 + 2.6 * math.cos(2 * math.pi * (hour - 3) / 24)
        return round(min(238.5, max(227.5, base + rng.gauss(0, 0.9))), 1)

    def unit_working(self, name, t, on):
        """Camera view of one unit: True = rotating / lit."""

        if not on:
            return False

        mode = self.unit_mode(name, t)

        if mode in ("dead", "slow"):
            return False

        if mode == "flicker":
            return self.noise(t, unit_number(name) + 50).random() > 0.35

        return True

    def electrical(self, t):
        """ELECTRICAL observation_data at t (energy counters left out)."""

        rng = self.noise(t, 2)
        lights_on, fans_on = self.loads(t)
        volts = self.voltage(t)

        fan_unit, fan_standby, _ = self.ctx.baselines[FANS]
        tube_unit, tube_standby, _ = self.ctx.baselines[LIGHTS]

        fan_current = (fan_standby or CIRCUIT_STANDBY_A) + sum(
            fan_unit * (
                STALLED_FAN_FACTOR if self.unit_mode(f, t) == "dead"
                else SLOW_FAN_FACTOR if self.unit_mode(f, t) == "slow"
                else 1.0
            ) * rng.uniform(0.985, 1.015)
            for f in fans_on
        )
        # A dark tube's driver still draws current.
        tube_current = (tube_standby or CIRCUIT_STANDBY_A) + sum(
            tube_unit * rng.uniform(0.98, 1.02) for _ in lights_on
        )

        occupied = self.people(t) > 0
        sockets = rng.uniform(0.35, 1.15) if occupied else rng.uniform(0.04, 0.08)

        fans_pf = round(FANS_POWER_FACTOR + rng.uniform(-0.01, 0.01), 2) if fans_on else FANS_POWER_FACTOR
        lights_pf = round(LIGHTS_POWER_FACTOR + rng.uniform(-0.01, 0.01), 2) if lights_on else LIGHTS_POWER_FACTOR

        def circuit(current, pf):
            return {
                "current": round(current, 3),
                "power": round(volts * current * pf, 1),
                "power_factor": pf,
            }

        fans = circuit(fan_current, fans_pf)
        lights = circuit(tube_current, lights_pf)

        main_current = fan_current + tube_current + sockets
        main_power = fans["power"] + lights["power"] + volts * sockets * SOCKETS_POWER_FACTOR

        main = circuit(main_current, round(main_power / (volts * main_current), 2))
        main["power"] = round(main_power, 1)

        return {
            "voltage": volts,
            "circuits": {"MAIN": main, "LIGHTS": lights, "FANS": fans},
        }

    def environment(self, t):
        rng = self.noise(t, 3)
        hour = ist_hours(t)
        day_shift = random.Random(self.seed + ist_day(t).toordinal()).uniform(-1.0, 1.0)
        warm = 0.9 if self.people(t) > 10 else 0.0

        temperature = 24.1 + 3.3 * math.sin(2 * math.pi * (hour - 10) / 24) + day_shift + warm
        humidity = 57.5 - 1.7 * (temperature - 24) - day_shift * 2

        lights_on, _ = self.loads(t)
        daylight = 7.1 <= hour <= 17.8

        return {
            "temperature": round(temperature + rng.gauss(0, 0.15), 1),
            "humidity": round(humidity + rng.gauss(0, 0.6), 1),
            "light_level": 100 if (lights_on or daylight) else 0,
        }

    # ---- what the detectors would conclude ----------------------------

    def circuit_summary(self, t, circuit):
        reading = self.electrical(t)["circuits"][circuit]
        units = self.ctx.fans if circuit == FANS else self.ctx.tubes
        return summarise_circuit(reading, len(units), self.ctx.baselines[circuit])

    def energy_check(self, t):
        """services/energy_service.evaluate_energy_wastage at t."""

        lights = self.circuit_summary(t, LIGHTS)
        fans = self.circuit_summary(t, FANS)

        details = {
            "lights_on": lights["powered_units"],
            "lights_total": lights["units_total"],
            "fans_on": fans["powered_units"],
            "fans_total": fans["units_total"],
            "power_w": sum(float(c["power"] or 0) for c in (lights, fans)),
        }

        if not (details["lights_on"] or details["fans_on"]):
            return {"status": "NORMAL", **details}

        occupied, vacant = self.vacancy(t)
        details.update({"occupied": occupied, "vacant_minutes": vacant})

        if occupied:
            return {"status": "NORMAL", **details}

        if vacant is not None and vacant >= VACANCY_MINUTES:
            details["summary"] = (
                f"Room empty for {vacant:g} min with "
                f"{details['lights_on'] or 0}/{lights['units_total']} lights and "
                f"{details['fans_on'] or 0}/{fans['units_total']} fans on "
                f"({details['power_w']:.0f} W)"
            )
            return {"status": "WASTAGE_CANDIDATE", **details}

        return {"status": "NORMAL", **details}

    def board_check(self, t):
        state, _ = self.board(t)

        if state != "DIRTY":
            return False

        occupied, vacant = self.vacancy(t)
        return not occupied and vacant is not None and vacant >= VACANCY_MINUTES

    def unit_check(self, t, kind, overrides=None):
        """services/unit_service.evaluate_units at t."""

        circuit = FANS if kind == "FAN" else LIGHTS
        summary = self.circuit_summary(t, circuit)
        lights_on, fans_on = self.loads(t)
        on = fans_on if kind == "FAN" else lights_on

        names = {self.ctx.unit_ids[n]: n for n in self.ctx.units(kind)}
        states = {
            device_id: (overrides or {}).get(name, self.unit_working(name, t, name in on))
            for device_id, name in names.items()
        }

        result = classify_units(
            None if summary["overloaded"] else summary["powered_units"],
            states,
        )
        result.update({
            "circuit": summary,
            "names": names,
            "summary": describe_units(kind, result, names),
        })
        return result

    def electrical_check(self, t):
        volts = self.voltage(t)

        if not VOLTAGE_MIN_V <= volts <= VOLTAGE_MAX_V:
            return [f"supply voltage {volts:.0f} V"]

        return []


# ---------------------------------------------------------
# Incident plans
# ---------------------------------------------------------

@dataclass
class Step:
    t: datetime
    kind: str                  # start / resolve / verify / recur / auto / reassign
    note: str = None           # resolve: maintenance note line
    times: list = None         # verify: observation times
    results: list = None       # verify: fault present per observation
    evidence: list = None      # verify: what the readings showed


@dataclass
class Plan:
    fault_type: str
    device: str                # unit / node device name, or None
    onset: datetime            # fault_events.detected_at
    confirm: datetime          # fault_events.confirmed_at
    steps: list
    label: str
    abnormal_count: int = 4
    details: dict = None
    review: tuple = None       # (verdict, note)
    created: datetime = None   # transaction time of the ticket
    assignments: list = field(default_factory=list)
    gap: Gap = None

    @property
    def close(self):
        return max(s.times[-1] if s.kind == "verify" else s.t for s in self.steps)

    @property
    def identity(self):
        return (self.fault_type, self.device)

    @property
    def priority(self):
        return FAULT_PRIORITIES.get(self.fault_type, "MEDIUM")


def confirm_after(onset, rng):
    """4 of 5 abnormal readings 10 s apart, plus processing time."""

    return onset + seconds(30 if rng.chance(0.8) else 40) + rng.secs(0.3, 1.6)


def verify_step(t, rng, results=None):
    times = [t]

    for _ in range(4):
        times.append(times[-1] + rng.secs(6, 35))

    return Step(t=times[0], kind="verify", times=times, results=results or [False] * 5)


class Planner:
    def __init__(self, ctx, room, gaps, rng, out):
        self.ctx = ctx
        self.room = room
        self.gaps = gaps
        self.rng = rng
        self.out = out
        self.plans = []
        self.busy = defaultdict(list)   # key -> [(t0, t1)]
        self.overnight = 0
        self.latest_close = ctx.end - minutes(4)
        self.skipped = []

    # ---- bookkeeping ---------------------------------------------------

    def free(self, key, t0, t1, margin=COOLDOWN_MINUTES):
        gap = minutes(margin)
        return all(t1 + gap <= a or t0 >= b + gap for a, b in self.busy[key])

    def outage_free(self, t0, t1):
        return self.free("outage", t0, t1, margin=2)

    def accept(self, plan, extra_keys=()):
        span = (plan.onset - minutes(1), plan.close)
        self.busy[plan.identity].append(span)

        for key in extra_keys:
            self.busy[key].append(span)

        self.plans.append(plan)
        return plan

    def fits(self, plan, extra_keys=()):
        if plan.close > self.latest_close or plan.onset < self.ctx.start + minutes(5):
            return False

        span = (plan.onset - minutes(1), plan.close)

        return (
            self.free(plan.identity, *span)
            and self.outage_free(*span)
            and all(self.free(key, *span, margin=5) for key in extra_keys)
        )

    def target(self, fraction, day_shift=0):
        span = self.ctx.end - self.ctx.start
        return self.ctx.start + span * fraction + timedelta(days=day_shift)

    def attempt(self, label, fraction, build):
        """
        Try a scenario around a point of the period, moving a day earlier
        or later until it fits.
        """

        for shift in (0, -1, 1, -2, 2, -3, 3, -4, 4, -5, -6, -7, -8, -9, -10):
            t = self.target(fraction, shift)

            if not self.ctx.start <= t <= self.ctx.end:
                continue

            if build(t):
                return True

        self.skipped.append(label)
        return False

    # ---- people's timing -------------------------------------------------

    def staff_start(self, after, median_min, sigma=0.55, lo=6, hi=600):
        delay = self.rng.lognormal_minutes(median_min, sigma, lo, hi)
        return on_duty(after + delay, STAFF_SHIFT, self.rng, (2, 25))

    def supervisor_time(self, after, delay=(10, 80)):
        return on_duty(after + self.rng.mins(*delay), SUPERVISOR_SHIFT, self.rng, (5, 40))

    def board_verify_time(self, after, delay, cleaned):
        """Supervisor time when the board does not read DIRTY."""

        t = self.supervisor_time(after, delay)

        for _ in range(40):
            dirty_until = self.room.board_dirty_until(t, t + minutes(4), cleaned)

            if dirty_until is None:
                return t

            t = on_duty(dirty_until + self.rng.mins(1, 8), SUPERVISOR_SHIFT, self.rng, (5, 40))

        raise PlanError("No moment found to verify the board.")

    def supervisor_lit(self, after, delay=(15, 60)):
        """Supervisor on duty while the room's units are switched on."""

        t = after + self.rng.mins(*delay)

        for _ in range(30):
            t = on_duty(t, SUPERVISOR_SHIFT, self.rng, (5, 40))
            lit, _ = self.room.next_lit(t, 6, self.rng)

            if lit is None:
                return None

            bounds = shift_bounds(ist_day(lit), SUPERVISOR_SHIFT)

            if bounds and bounds[0] <= lit <= bounds[1] - minutes(5):
                return lit

            t = lit + minutes(30)

        return None

    # ---- unit faults (fans, tube lights) ----------------------------------

    def unit_fault(self, label, kind, number, fraction, phases, review=None,
                   min_left=110, auto_after=None):
        """
        A fan / tube light that fails during a lecture.

        phases: list of dicts, one per occurrence of the fault:
            resp   (lo, hi) minutes from confirmation to "start work"
            work   (lo, hi) minutes from start to resolve
            note   maintenance note line
            mode   dead / slow (camera sees it not working)
            then   verify / verify_fail / recur (gap minutes lo, hi)
            late   True: start after the SLA (HIGH: 2 h)
        auto_after: (lo, hi) minutes after which the unit works again by
            itself (loose contact) and the ticket auto-resolves.
        """

        units = self.ctx.units(kind)

        if number > len(units):
            self.skipped.append(label)
            return

        name = units[number - 1]
        fault_type = FAULT_FAN_FAILURE if kind == "FAN" else FAULT_LIGHT_FAILURE

        def build(t):
            onset_at, block = self.room.next_lit(t, min_left, self.rng)

            if onset_at is None:
                return False

            onset = onset_at + self.rng.secs(0, 10)
            confirm = confirm_after(onset, self.rng)
            steps = []
            windows = []

            if auto_after:
                back = confirm + self.rng.mins(*auto_after)
                windows.append((onset - self.rng.secs(1, 9), back, "dead"))
                steps.append(Step(back + self.rng.secs(18, 32), "auto"))

            # occurrence: when the unit (again) stopped working, or when a
            # failed verification found it still flickering
            fail_onset, fail_confirm, fail_block = onset, confirm, block
            flicker_from = None

            for phase in ([] if auto_after else phases):
                if phase.get("late"):
                    start = fail_confirm + timedelta(hours=SLA_HOURS["HIGH"]) + self.rng.mins(6, 25)
                else:
                    start = on_duty(fail_confirm + self.rng.mins(*phase["resp"]), STAFF_SHIFT, self.rng, (2, 20))

                if phase.get("reassign"):
                    reassign = fail_confirm + self.rng.mins(6, 15)
                    steps.append(Step(reassign, "reassign"))
                    start = max(start, reassign + self.rng.mins(8, 20))

                # Not started before the units are switched off: the
                # ticket would close by itself instead.
                if start > fail_block.last_end - minutes(4):
                    return False

                resolve = start + self.rng.mins(*phase["work"])
                repair = resolve - self.rng.mins(2, 6)
                mode = phase.get("mode", "dead")

                if mode == "slow":
                    repair = start + self.rng.mins(6, 10)

                if flicker_from is not None:
                    windows.append((flicker_from, repair, "flicker"))
                    flicker_from = None
                else:
                    windows.append((fail_onset - self.rng.secs(1, 9), repair, mode))

                steps.append(Step(start, "start"))
                steps.append(Step(resolve, "resolve", note=phase["note"]))

                then = phase["then"]

                if then == "verify":
                    v_at = self.supervisor_lit(resolve, phase.get("verify_delay", (15, 70)))

                    if v_at is None:
                        return False

                    steps.append(verify_step(v_at, self.rng))
                    break

                if then == "verify_fail":
                    # The new part only half fixed it: the unit flickers,
                    # dark in 3 of the 5 verification readings.
                    v_at, v_block = self.room.next_lit(resolve + self.rng.mins(10, 25), 25, self.rng)
                    bounds = shift_bounds(ist_day(v_at), SUPERVISOR_SHIFT) if v_at else None

                    if v_at is None or not bounds or not bounds[0] <= v_at <= bounds[1] - minutes(10):
                        return False

                    step = verify_step(v_at, self.rng, [True, False, True, True, False])
                    steps.append(step)
                    flicker_from = repair
                    fail_confirm, fail_block = step.times[-1], v_block
                    continue

                # ("recur", (lo, hi)): fails again within 24 h of the repair.
                lo, hi = then[1]
                again, again_block = self.room.next_lit(resolve + self.rng.mins(lo, hi), 30, self.rng)

                if again is None or again - resolve > timedelta(hours=RECURRENCE_HOURS) - minutes(5):
                    return False

                fail_onset = again + self.rng.secs(0, 10)
                fail_confirm = confirm_after(fail_onset, self.rng)
                fail_block = again_block
                steps.append(Step(fail_confirm, "recur"))

            plan = Plan(
                fault_type=fault_type,
                device=name,
                onset=onset,
                confirm=confirm,
                steps=steps,
                label=label,
                review=review,
            )

            kind_key = f"units:{kind}"

            if not self.fits(plan, (kind_key,)):
                return False

            self.room.unit_windows[name].extend(windows)
            self.room.force_all[kind].append((block.arrive - minutes(5), plan.close + minutes(3)))
            self.accept(plan, (kind_key,))
            return True

        self.attempt(label, fraction, build)

    # ---- electrical supply ------------------------------------------------

    def surge(self, label, fraction, night, low):
        def build(t):
            day = ist_day(t)
            hour = self.rng.uniform(0.5, 5.5) if night else self.rng.uniform(10.5, 16.0)
            t0 = at_ist(day, int(hour), int((hour % 1) * 60)) + self.rng.secs(0, 59)
            t1 = t0 + self.rng.mins(1.2, 3.5)
            volts = self.rng.uniform(186, 196) if low else self.rng.uniform(252.5, 259.0)

            onset = t0 + self.rng.secs(0, 10)
            confirm = confirm_after(onset, self.rng)

            plan = Plan(
                fault_type=FAULT_ELECTRICAL_ABNORMALITY,
                device=None,
                onset=onset,
                confirm=confirm,
                steps=[Step(t1 + self.rng.secs(18, 32), "auto")],
                label=label,
            )

            if not self.fits(plan):
                return False

            self.room.voltage_events.append((t0, t1, volts))
            self.accept(plan)
            return True

        self.attempt(label, fraction, build)

    def brownout(self, label, fraction):
        def build(t):
            day = ist_day(t)

            if day.weekday() >= 5:
                return False

            t0 = at_ist(day, 10, 25) + self.rng.mins(0, 40)
            t1 = t0 + self.rng.mins(85, 125)
            onset = t0 + self.rng.secs(0, 10)
            confirm = confirm_after(onset, self.rng)
            start = confirm + self.rng.mins(12, 26)
            resolve = t1 + self.rng.mins(8, 16)
            restored = t1.astimezone(IST).strftime("%H:%M")

            plan = Plan(
                fault_type=FAULT_ELECTRICAL_ABNORMALITY,
                device=None,
                onset=onset,
                confirm=confirm,
                steps=[
                    Step(start, "start"),
                    Step(resolve, "resolve", note=(
                        f"Supply voltage low (about 195 V) on all three phases. "
                        f"MSEDCL feeder fault, reported to the substation; supply "
                        f"back to normal at {restored}. Checked MCBs and the "
                        f"distribution board, all OK."
                    )),
                    verify_step(self.supervisor_time(resolve, (15, 45)), self.rng),
                ],
                label=label,
                review=("GENUINE", "Feeder fault confirmed by MSEDCL."),
            )

            if not self.fits(plan):
                return False

            self.room.voltage_events.append((t0, t1, self.rng.uniform(191, 197)))
            self.accept(plan)
            return True

        self.attempt(label, fraction, build)

    # ---- node outages ---------------------------------------------------

    def node_outage(self, label, fraction, kind, sunday=False):
        device_id, device_name = self.ctx.node_devices[kind]
        node_id = self.ctx.node_ids[kind]

        def build(t):
            day = ist_day(t)

            if sunday and day.weekday() != 6:
                return False

            if not sunday and day.weekday() >= 5:
                return False

            hour = self.rng.uniform(6.5, 8.5) if sunday else self.rng.uniform(10.2, 14.8)
            t0 = at_ist(day, int(hour), int((hour % 1) * 60)) + self.rng.secs(0, 59)
            t1 = t0 + (self.rng.mins(40, 75) if sunday else self.rng.mins(28, 48))

            # Scheduler: every 15 s, fault after DEVICE_OFFLINE_MINUTES.
            confirm = t0 + minutes(DEVICE_OFFLINE_MINUTES) + self.rng.secs(1, 15) + self.rng.secs(0.2, 0.9)
            minutes_off = (confirm - t0).total_seconds() / 60

            plan = Plan(
                fault_type=FAULT_DEVICE_OFFLINE,
                device=device_name,
                onset=t0,
                confirm=confirm,
                steps=[Step(t1 + self.rng.secs(2, 15), "auto")],
                label=label,
                abnormal_count=None,
                details={
                    "summary": f"{device_name} ({node_id}) not heard from for {minutes_off:.0f} min",
                    "node_id": node_id,
                    "kind": kind,
                    "last_seen": t0.astimezone(UTC).isoformat(),
                },
            )

            # Nothing else can be detected while a node is silent.
            span = (t0 - minutes(15), t1 + minutes(15))

            if not self.fits(plan) or any(
                not self.free(key, *span, margin=0) for key in list(self.busy)
                if key != "outage"
            ):
                return False

            self.room.outages[kind].append((t0, t1))
            self.busy["outage"].append(span)
            self.accept(plan)
            return True

        self.attempt(label, fraction, build)

    # ---- empty room: energy wastage and the board ---------------------------

    def gap_from(self, t, kinds, weekdays=range(0, 6)):
        for gap in self.gaps:
            if (
                gap.vacant_from >= t and gap.kind in kinds and not gap.reserved
                and ist_day(gap.vacant_from).weekday() in weekdays
            ):
                return gap
        return None

    def wastage(self, gap, fate=None, label="energy wastage"):
        """
        Lights / fans left on in the empty room after a lecture.
        fate: None (decided by timing) or "overnight".
        """

        lecture = gap.prev.lectures[-1]
        rng = self.rng

        if not (lecture.lights or lecture.fans):
            return None

        onset = gap.vacant_from + minutes(VACANCY_MINUTES) + rng.secs(0, 10)
        confirm = confirm_after(onset, rng)

        if confirm > gap.end - minutes(1):
            return None

        day = ist_day(gap.vacant_from)
        lights = plural(len(lecture.lights), "tube")
        fans = plural(len(lecture.fans), "fan")

        if fate == "overnight":
            shift = shift_bounds(ist_day(gap.end), STAFF_SHIFT)

            if shift is None:
                return None

            # Seen by the electrician first thing in the morning.
            start = shift[0] + rng.mins(3, 15)

            if start > gap.end - minutes(15):
                return None

            off = start + rng.mins(4, 8)
            resolve = off + rng.mins(1, 4)
            note = (
                f"All {lights} and {fans} were on overnight after the last "
                f"lecture ({lecture.cls}). Switched off at "
                f"{off.astimezone(IST).strftime('%H:%M')}. Asked security to "
                f"check classrooms on the evening round."
            )
            return self._wastage_staff(gap, onset, confirm, start, off, resolve, note, label)

        if gap.kind == "evening":
            saturday = day.weekday() == 5

            if saturday or rng.chance(0.85) or self.overnight >= 1:
                guard = at_ist(day, 14, 20) if saturday else at_ist(day, 18, 10)
                natural_off = max(confirm + rng.mins(15, 40), guard + rng.mins(0, 140))
                natural = natural_off + rng.secs(20, 32)
                overnight = False
            else:
                natural_off = gap.next.on
                natural = gap.end + rng.secs(15, 35)
                overnight = True

        elif rng.chance(0.3):
            room_left = (gap.end - confirm).total_seconds() / 60
            if room_left < 12:
                natural_off = gap.end
                natural = gap.end + rng.secs(15, 35)
            else:
                natural_off = confirm + rng.mins(5, min(40, room_left - 4))
                natural = natural_off + rng.secs(20, 32)
            overnight = False

        else:
            natural_off = gap.next.on
            natural = gap.end + rng.secs(15, 35)
            overnight = False

        start = self.staff_start(confirm, 38, 0.6)

        if start < natural - minutes(10):
            off = start + rng.mins(3, 9)
            resolve = off + rng.mins(1, 4)

            if ist_day(resolve) != ist_day(confirm):
                note = rng.choice([
                    f"{lights.capitalize()} and {fans} were on overnight after the last "
                    f"lecture ({lecture.cls}). Switched off.",
                    f"Found {lights} and {fans} on in the morning, room empty since the "
                    f"last lecture. Switched off and informed the CR of {lecture.cls}.",
                ])
            elif gap.kind == "evening":
                note = rng.choice([
                    f"Switched off {lights} and {fans} left on after the last lecture. Informed the CR of {lecture.cls}.",
                    f"Room empty after the {ordinal(lecture.period)} lecture, {lights} and {fans} were on. Switched off.",
                    f"Switched off all lights and fans after the last lecture ({lecture.cls}).",
                ])
            elif gap.kind == "lunch":
                note = rng.choice([
                    f"Room empty during lunch break, {lights} and {fans} were on. Switched off.",
                    f"Lights and fans left on over lunch; switched off {lights} and {fans}.",
                ])
            else:
                note = rng.choice([
                    f"Switched off {lights} and {fans}. Room was empty after the {ordinal(lecture.period)} lecture.",
                    f"Free period, nobody in the room. Switched off {lights} and {fans}.",
                    "Lights and fans left on during the free period; switched off.",
                ])

            plan = self._wastage_staff(gap, onset, confirm, start, off, resolve, note, label)

            if plan is not None and overnight:
                self.overnight += 1

            return plan

        if natural > self.latest_close:
            return None

        plan = Plan(
            fault_type=FAULT_ENERGY_WASTAGE,
            device=None,
            onset=onset,
            confirm=confirm,
            steps=[Step(natural, "auto")],
            label=label + (" (overnight)" if overnight else ""),
            gap=gap,
        )

        if not self.fits(plan):
            return None

        if overnight:
            self.overnight += 1

        gap.prev.off = min(natural_off, gap.next.on)
        return self.accept(plan)

    def morning(self, gap):
        """
        Housekeeping switches some tubes on while cleaning before the
        first lecture and leaves them on in the empty room.
        """

        rng = self.rng
        block = gap.next
        switched_on = block.arrive - rng.mins(55, 80)

        if switched_on <= gap.vacant_from + minutes(30):
            return None

        visit = (switched_on - rng.mins(6, 12), switched_on + rng.mins(0.2, 0.6))

        # The cleaner's presence would close an open board ticket.
        if not self.free((FAULT_BOARD_NEEDS_CLEANING, None), visit[0], visit[1], margin=1):
            return None

        tubes = tuple(sorted(
            rng.sample(self.ctx.tubes, min(len(self.ctx.tubes), rng.randint(2, 4))),
            key=unit_number,
        ))

        onset = visit[1] + rng.secs(0, 10) + minutes(VACANCY_MINUTES) + rng.secs(0, 10)
        confirm = confirm_after(onset, rng)

        if confirm > block.arrive - minutes(1):
            return None

        natural = block.arrive + rng.secs(15, 35)
        start = self.staff_start(confirm, 30, 0.6)
        visits = [visit]

        if start < natural - minutes(10):
            off = start + rng.mins(3, 9)
            resolve = off + rng.mins(1, 4)
            note = rng.choice([
                f"{plural(len(tubes), 'tube')} switched on by housekeeping while cleaning "
                f"and left on. Switched off before the 1st lecture.",
                f"Room empty, {plural(len(tubes), 'tube')} on since morning cleaning. "
                f"Switched off and told the housekeeping staff.",
            ])
            steps = [
                Step(start, "start"),
                Step(resolve, "resolve", note=note),
                verify_step(self.supervisor_time(resolve, (5, 40)), rng),
            ]
            visits.append((off - rng.mins(0.5, 1.5), off + rng.mins(0.3, 1.0)))
        else:
            off = block.on
            steps = [Step(natural, "auto")]

        plan = Plan(
            fault_type=FAULT_ENERGY_WASTAGE,
            device=None,
            onset=onset,
            confirm=confirm,
            steps=steps,
            label="energy wastage (morning)",
        )

        if not self.fits(plan):
            return None

        self.room.visits.extend(visits)
        self.room.extra_loads.append((switched_on, min(off, block.on), tubes, ()))
        return self.accept(plan)

    def _wastage_staff(self, gap, onset, confirm, start, off, resolve, note, label):
        verify_at = self.supervisor_time(resolve, (5, 45))

        plan = Plan(
            fault_type=FAULT_ENERGY_WASTAGE,
            device=None,
            onset=onset,
            confirm=confirm,
            steps=[
                Step(start, "start"),
                Step(resolve, "resolve", note=note),
                verify_step(verify_at, self.rng),
            ],
            label=label,
            gap=gap,
        )

        if not self.fits(plan):
            return None

        gap.prev.off = off
        self.room.visits.append((off - self.rng.mins(0.5, 1.5), off + self.rng.mins(0.3, 1.0)))
        plan.visit = self.room.visits[-1]
        return self.accept(plan)

    def board(self, gap, wastage=None, false_alarm=False, label="board"):
        rng = self.rng
        lecture = gap.prev.lectures[-1]

        onset = gap.vacant_from + minutes(VACANCY_MINUTES) + rng.secs(0, 10)
        confirm = confirm_after(onset, rng)

        if confirm > gap.end - minutes(1):
            return None

        natural = gap.end + rng.secs(15, 35)
        visit = getattr(wastage, "visit", None)
        electrician_first = bool(visit and visit[0] > confirm and visit[0] < natural)

        if electrician_first:
            natural = visit[0] + rng.secs(15, 30)

        start = self.staff_start(confirm, 30, 0.6)
        if false_alarm:
            start = confirm + rng.mins(10, 25)

        cleaning = start + rng.mins(2, 7)

        if start >= natural - minutes(6) or cleaning >= natural - minutes(2):
            # The electrician's visit would close the ticket while the
            # board stays dirty, and the next empty 10 minutes would
            # raise it again: leave this board clean instead.
            if electrician_first:
                return None

        if start < natural - minutes(6) and cleaning < natural - minutes(2):
            done = cleaning + rng.mins(5, 12)
            resolve = done + rng.mins(0.5, 3)
            wiped = done - rng.mins(0.5, 2)

            if false_alarm:
                note = (
                    "No writing on the board. A timetable chart was stuck on "
                    "the board and the camera read it as ink; removed the chart."
                )
                review = ("FALSE_ALARM", "Chart paper on the board detected as writing.")
            elif ist_day(resolve) != ist_day(confirm):
                note = rng.choice([
                    "Board left written after the last lecture; cleaned before the 1st lecture.",
                    "Cleaned the board in the morning before lectures.",
                ])
                review = None
            else:
                note = rng.choice([
                    f"Board cleaned after the {ordinal(lecture.period)} lecture.",
                    "Whiteboard wiped and cleaned with duster.",
                    "Board cleaned. Marker ink was heavy, used cleaner spray.",
                    f"Board cleaned after {lecture.cls} lecture.",
                    "Board cleaned before the next lecture.",
                ])
                review = None

            plan = Plan(
                fault_type=FAULT_BOARD_NEEDS_CLEANING,
                device=None,
                onset=onset,
                confirm=confirm,
                steps=[
                    Step(start, "start"),
                    Step(resolve, "resolve", note=note),
                    verify_step(self.board_verify_time(resolve, (5, 60), [wiped]), rng),
                ],
                label=label,
                review=review,
                gap=gap,
            )

            if not self.fits(plan):
                return None

            self.room.visits.append((cleaning, done))
            self.room.board_events.append((wiped, "CLEAN", rng.uniform(0.01, 0.03)))
            self.accept(plan)

            if wastage is not None:
                self._cleaner_switches_off(wastage, gap, cleaning, done)

            return plan

        if false_alarm or natural > self.latest_close:
            return None

        plan = Plan(
            fault_type=FAULT_BOARD_NEEDS_CLEANING,
            device=None,
            onset=onset,
            confirm=confirm,
            steps=[Step(natural, "auto")],
            label=label,
            gap=gap,
        )

        if not self.fits(plan):
            return None

        return self.accept(plan)

    def _cleaner_switches_off(self, wastage, gap, cleaning, done):
        """
        The housekeeper in the room counts as "occupied": a wastage
        ticket nobody started closes by itself, and she switches the
        lights off on her way out.
        """

        first = wastage.steps[0]
        clear = cleaning + self.rng.secs(15, 30)

        if first.kind == "start" and first.t <= cleaning:
            return

        if first.kind == "auto" and first.t <= clear:
            return

        if first.kind == "start":
            self.room.visits.remove(wastage.visit)
            wastage.visit = None

        wastage.steps = [Step(clear, "auto")]
        wastage.label = "energy wastage"
        gap.prev.off = min(done + self.rng.mins(0.1, 0.5), gap.next.on)

        span = self.busy[wastage.identity]
        span[:] = [
            (a, wastage.close) if a == wastage.onset - minutes(1) else (a, b)
            for a, b in span
        ]

    # ---- the whole period --------------------------------------------------

    def plan_all(self):
        rng = self.rng

        # Supply events and node outages first: nothing else is detected
        # while a node is silent.
        self.node_outage("ESP32 node offline (Sunday, auto-resolved)", 0.22, "SENSOR_NODE", sunday=True)
        self.node_outage("camera Wi-Fi outage (auto-resolved)", 0.87, "CAMERA")

        self.unit_fault("Fan 3 capacitor", "FAN", 3, 0.12, [
            dict(resp=(12, 35), work=(70, 135), then="verify",
                 note="Replaced capacitor of Fan 3 (3.15 uF). Fan running at full speed."),
        ], review=("GENUINE", None), min_left=100)

        self.unit_fault("Fan 2 false alarm", "FAN", 2, 0.27, [
            dict(resp=(12, 30), work=(10, 20), mode="slow", then="verify",
                 note="Fan 2 was running at regulator step 1, too slow for the camera "
                      "to see. No fault found; regulator set to 3."),
        ], review=("FALSE_ALARM", "Fan was only running slowly; no fault."), min_left=70)

        self.unit_fault("Tube 4 recurring, priority escalated", "LIGHT", 4, 0.38, [
            dict(resp=(25, 50), work=(15, 30), then=("recur", (90, 200)),
                 note="Tube 4: replaced starter."),
            dict(resp=(15, 35), work=(20, 40), then=("recur", (120, 300)),
                 note="Tube 4 dark again. Holder terminal was loose, tightened."),
            dict(resp=(15, 35), work=(30, 55), then=("recur", (60, 240)),
                 note="Recurred again. Replaced the tube (ends blackened)."),
            dict(resp=(10, 25), work=(60, 100), then="verify", reassign=True,
                 note="Tube 4 driver replaced and holder rewired. Watched it for "
                      "30 min, steady."),
        ], review=("GENUINE", "Repeated failure; the driver was faulty."), min_left=120)

        self.unit_fault("Tube 1 loose contact (auto-resolved)", "LIGHT", 1, 0.47, [],
                        auto_after=(12, 25), min_left=60)

        self.unit_fault("Fan 5 bearing, SLA missed", "FAN", 5, 0.55, [
            dict(resp=(0, 0), work=(55, 85), late=True, then="verify",
                 verify_delay=(30, 120),
                 note="Fan 5 bearing jammed, motor humming. Replaced bearing and "
                      "greased; fan running smoothly."),
        ], review=("GENUINE", None), min_left=165)

        self.brownout("low supply voltage (brownout)", 0.62)

        self.unit_fault("Tube 6 driver", "LIGHT", 6, 0.69, [
            dict(resp=(20, 60), work=(40, 85), then="verify",
                 note="Tube 6 driver replaced."),
        ], min_left=110)

        self.unit_fault("Tube 2 flicker, verification failed", "LIGHT", 2, 0.81, [
            dict(resp=(20, 40), work=(15, 25), then="verify_fail",
                 note="Tube 2 starter replaced."),
            dict(resp=(15, 35), work=(40, 75), then="verify",
                 note="Tube 2 still flickering after the starter change; replaced "
                      "the LED driver. Tube steady now."),
        ], review=("GENUINE", None), min_left=100)

        self.unit_fault("Fan 6 regulator, recurred", "FAN", 6, 0.92, [
            dict(resp=(10, 30), work=(15, 30), then=("recur", (50, 160)),
                 note="Fan 6 regulator connections loose; tightened."),
            dict(resp=(10, 30), work=(30, 60), then="verify",
                 note="Fan 6 stopped again. Replaced the regulator."),
        ], review=("GENUINE", None), min_left=90)

        for i, (fraction, night, low) in enumerate([
            (0.06, True, False), (0.31, False, True), (0.44, True, False),
            (0.66, True, False), (0.97, False, True),
        ]):
            kind = "dip" if low else "surge"
            self.surge(f"voltage {kind} (auto-resolved)", fraction, night, low)

        # Which tubes / fans each lecture used (all of them while one of
        # them is broken, so the camera can pinpoint it).
        self.room.assign_loads(rng)

        # Lights and fans left on overnight: the SLA breach of the period.
        def overnight(t):
            gap = self.gap_from(t, ("evening",), weekdays=range(0, 4))

            if gap is None or gap.prev.last_end.astimezone(IST).hour < 16:
                return False

            plan = self.wastage(gap, fate="overnight", label="energy wastage overnight, SLA missed")

            if plan is None:
                return False

            plan.review = ("GENUINE", "Lights and fans were on all night.")
            gap.reserved = True
            gap.prev.lectures[-1].board_end = "IN_USE"
            gap.prev.lectures[-1].ink_end = rng.uniform(0.1, 0.2)
            return True

        self.attempt("overnight wastage", 0.74, overnight)

        def chart(t):
            gap = self.gap_from(t, ("free", "lunch"), weekdays=range(0, 5))

            if gap is None:
                return False

            lecture = gap.prev.lectures[-1]
            saved = (lecture.board_end, lecture.ink_end)
            lecture.board_end, lecture.ink_end = "DIRTY", rng.uniform(0.29, 0.33)

            if self.board(gap, false_alarm=True, label="board false alarm") is None:
                lecture.board_end, lecture.ink_end = saved
                return False

            gap.reserved = True
            return True

        self.attempt("board false alarm", 0.33, chart)

        # Every other empty stretch of the timetable.
        for gap in self.gaps:
            lecture = gap.prev.lectures[-1]

            if gap.reserved:
                continue

            usable = (
                gap.end - gap.vacant_from >= minutes(VACANCY_MINUTES + 1.5)
                and gap.vacant_from > self.ctx.start
                and self.outage_free(gap.vacant_from, gap.vacant_from + minutes(15))
            )

            wastage = None

            if usable and rng.chance({"free": 0.75, "lunch": 0.7, "evening": 0.7}[gap.kind]):
                wastage = self.wastage(gap)

            if lecture.board_end == "DIRTY":
                if not usable or self.board(gap, wastage=wastage) is None:
                    lecture.board_end = "IN_USE"
                    lecture.ink_end = rng.uniform(0.12, 0.23)

            if gap.kind == "evening" and gap.vacant_from > self.ctx.start and rng.chance(0.6):
                self.morning(gap)

        self.plans.sort(key=lambda p: p.confirm)
        return self.plans


# ---------------------------------------------------------
# Details, evidence and a consistency audit
# ---------------------------------------------------------

def fill_details(plans, room):
    """
    fault_events.details as the detector wrote it, and the readings each
    verification observation saw. Raises if the room's state disagrees
    with the plan.
    """

    for plan in plans:
        t = plan.confirm

        if plan.fault_type == FAULT_ENERGY_WASTAGE:
            check = room.energy_check(t)
            if check["status"] != "WASTAGE_CANDIDATE":
                raise PlanError(f"No wastage at {t} for {plan.label}: {check}")
            plan.details = check

        elif plan.fault_type == FAULT_BOARD_NEEDS_CLEANING:
            if not room.board_check(t):
                raise PlanError(f"Board not dirty in an empty room at {t} ({plan.label}).")
            plan.details = None

        elif plan.fault_type == FAULT_ELECTRICAL_ABNORMALITY:
            abnormal = room.electrical_check(t)
            if not abnormal:
                raise PlanError(f"Supply normal at {t} ({plan.label}).")
            plan.details = {"abnormal": abnormal}

        elif plan.fault_type in (FAULT_FAN_FAILURE, FAULT_LIGHT_FAILURE):
            kind = "FAN" if plan.fault_type == FAULT_FAN_FAILURE else "LIGHT"
            result = room.unit_check(t, kind)
            device_id = room.ctx.unit_ids[plan.device]

            if not result["pinpointed"] or result["suspects"] != [device_id]:
                raise PlanError(f"{plan.device} not pinpointed at {t}: {result['summary']}")

            plan.details = {
                "summary": result["summary"],
                "circuit": FANS if kind == "FAN" else LIGHTS,
                "circuit_current": result["circuit"]["current"],
                "powered_units": result["powered_units"],
                "working_units": len(result["working"]),
                "suspects": [result["names"][d] for d in result["suspects"]],
                "unit": plan.device,
            }

        for step in plan.steps:
            if step.kind == "verify":
                step.evidence = [
                    verification_evidence(plan, room, vt, present)
                    for vt, present in zip(step.times, step.results)
                ]


def verification_evidence(plan, room, t, planned):
    """
    current_condition(..., purpose="verify") at t, as stored in
    ticket_evidence (before fault_present / temporal are added).
    """

    if plan.fault_type in (FAULT_FAN_FAILURE, FAULT_LIGHT_FAILURE):
        kind = "FAN" if plan.fault_type == FAULT_FAN_FAILURE else "LIGHT"
        result = room.unit_check(t, kind, {plan.device: not planned})
        device_id = room.ctx.unit_ids[plan.device]
        lights_on, fans_on = room.loads(t)

        if plan.device not in (fans_on if kind == "FAN" else lights_on):
            raise PlanError(f"{plan.device} switched off during verification at {t}")

        if planned != (device_id in result["suspects"] and result["pinpointed"]) or (
            not planned and result["status"] == "FAULT"
        ):
            raise PlanError(f"Verification of {plan.device} at {t} saw {result['summary']}")

        return {
            "summary": result["summary"],
            "powered_units": result["powered_units"],
            "working": len(result["working"]),
            "suspects": [result["names"].get(d, d) for d in result["suspects"]],
        }

    if plan.fault_type == FAULT_ENERGY_WASTAGE:
        check = room.energy_check(t)
        if (check["status"] == "WASTAGE_CANDIDATE") != planned:
            raise PlanError(f"Energy verification mismatch at {t}: {check}")
        return check

    if plan.fault_type == FAULT_BOARD_NEEDS_CLEANING:
        state, _ = room.board(t)
        if (state == "DIRTY") != planned:
            raise PlanError(f"Board verification mismatch at {t}: {state}")
        return {"board_state": state}

    if plan.fault_type == FAULT_ELECTRICAL_ABNORMALITY:
        abnormal = room.electrical_check(t)
        if bool(abnormal) != planned:
            raise PlanError(f"Electrical verification mismatch at {t}")
        return {"abnormal": abnormal}

    raise PlanError(f"Cannot verify {plan.fault_type}")


def audit(plans, room, start, end, step_minutes=2):
    """
    Every abnormal condition visible in the room's state must belong to
    a planned ticket (otherwise the live detector would have raised one
    that the seeded history lacks). Returns a list of problems.
    """

    covered = defaultdict(list)

    for plan in plans:
        covered[plan.identity].append((plan.onset - minutes(1), plan.close + minutes(1)))

    problems = []
    t = start + minutes(VACANCY_MINUTES + 2)

    def check(identity, when):
        if not any(a <= when <= b for a, b in covered[identity]):
            problems.append(f"{identity[0]} {identity[1] or ''} at {when.astimezone(IST):%a %d %b %H:%M}")

    while t < end:
        sensor = room.online("SENSOR_NODE", t)
        camera = room.online("CAMERA", t)

        if sensor and camera and room.energy_check(t)["status"] == "WASTAGE_CANDIDATE":
            check((FAULT_ENERGY_WASTAGE, None), t)

        if camera and room.board_check(t):
            check((FAULT_BOARD_NEEDS_CLEANING, None), t)

        if sensor and room.electrical_check(t):
            check((FAULT_ELECTRICAL_ABNORMALITY, None), t)

        if sensor and camera:
            for kind in ("FAN", "LIGHT"):
                result = room.unit_check(t, kind)

                if result["status"] == "FAULT":
                    if not result["pinpointed"]:
                        check((f"{kind}_FAILURE ambiguous", None), t)
                    else:
                        for device_id in result["suspects"]:
                            check((
                                FAULT_FAN_FAILURE if kind == "FAN" else FAULT_LIGHT_FAILURE,
                                result["names"][device_id],
                            ), t)

        t += minutes(step_minutes)

    return problems


# ---------------------------------------------------------
# Ticket lifecycles -> rows
# ---------------------------------------------------------

class History:
    """All rows of the seeded history, plus timelines for health scores."""

    def __init__(self):
        self.faults = []
        self.tickets = []
        self.history = []
        self.notifications = []
        self.evidence = []
        self.reviews = []
        self.timelines = {}     # ticket_id -> [(t, snapshot)]


def leave_days(ctx):
    """
    A few working days the first electrician is on leave: the supervisor
    hands his new tickets to a colleague (PUT /tickets/{id}/assignee).
    """

    days = set()

    for fraction, length in ((0.48, 2), (0.86, 1)):
        day = ist_day(ctx.start + (ctx.end - ctx.start) * fraction)
        taken = 0

        while taken < length and day <= ist_day(ctx.end):
            if day.weekday() < 6:
                days.add(day)
                taken += 1
            day += timedelta(days=1)

    return days


def assign_staff(ctx, plans, rng):
    """
    routing_service.choose_assignee at each ticket's creation time:
    least active tickets in the category's team, then GENERAL, then
    anyone; ties by user id. Reassignments by the supervisor follow.
    """

    for plan in plans:
        plan.created = plan.confirm - rng.secs(0.08, 0.3)
        plan.route_delay = rng.secs(0.15, 0.5)
        plan.assignments = []

    electricians = sorted(
        (s for s in ctx.staff if s.team == "ELECTRICAL"),
        key=lambda s: s.user_id,
    )
    on_leave = electricians[0].user_id if len(electricians) > 1 else None
    away = leave_days(ctx) if on_leave is not None else set()

    events = [(p.created, 0, i, None) for i, p in enumerate(plans)]
    events += [
        (s.t, 1, i, s) for i, p in enumerate(plans) for s in p.steps if s.kind == "reassign"
    ]
    heapq.heapify(events)

    def assignee(plan, t):
        current = None
        for since, user_id in plan.assignments:
            if since <= t:
                current = user_id
        return current

    def loads(t):
        counter = Counter()
        for p in plans:
            if p.assignments and p.created <= t < p.close:
                user_id = assignee(p, t)
                if user_id is not None:
                    counter[user_id] += 1
        return counter

    while events:
        t, _, index, step = heapq.heappop(events)
        plan = plans[index]
        load = loads(t)

        if step is None:
            team = team_for(category_for(plan.fault_type))
            chosen = None

            for pool in (
                [s for s in ctx.staff if s.team == team],
                [s for s in ctx.staff if s.team in (None, FALLBACK_TEAM)],
                ctx.staff,
            ):
                if pool:
                    chosen = min(pool, key=lambda s: (load[s.user_id], s.user_id))
                    break

            plan.assignments.append((t, chosen.user_id if chosen else None))

            if chosen and chosen.user_id == on_leave and ist_day(t) in away:
                when = on_duty(t + rng.mins(2, 12), SUPERVISOR_SHIFT, rng, (5, 30))
                acted = [s.t for s in plan.steps if s.kind != "auto"]
                deadline = min(acted) if acted else plan.close - minutes(1)

                if when < deadline and ist_day(when) in away:
                    reassign = Step(when, "reassign")
                    plan.steps.append(reassign)
                    heapq.heappush(events, (when, 1, index, reassign))

        else:
            current = assignee(plan, t)
            team = next((s.team for s in ctx.staff if s.user_id == current), None)
            pool = [s for s in ctx.staff if s.team == team and s.user_id != current]

            if pool:
                chosen = min(pool, key=lambda s: (load[s.user_id], s.user_id))
                plan.assignments.append((t, chosen.user_id))
                step.user = chosen.user_id
            else:
                plan.steps.remove(step)

    return assignee


def build_history(ctx, plans, assignee_at, fault_ids, ticket_ids, rng):
    out = History()
    supervisor = ctx.supervisors[0]
    room_name = ctx.room_name

    for plan, fault_id, ticket_id in zip(plans, fault_ids, ticket_ids):
        details = plan.details or {}
        summary = details.get("summary")

        if not summary and details.get("abnormal"):
            summary = ", ".join(details["abnormal"])

        described = f"{FAULT_NAMES.get(plan.fault_type, plan.fault_type)} in room {room_name}"

        if plan.device:
            described += f" ({plan.device})"

        if summary:
            described += f": {summary}"

        T0 = plan.created
        user0 = assignee_at(plan, T0)

        s = {
            "status": "OPEN",
            "priority": plan.priority,
            "sla_started": T0,
            "sla_due": T0 + plan.route_delay + timedelta(hours=SLA_HOURS[plan.priority]),
            "started": None,
            "escalated": None,
            "assigned_to": user0,
            "assigned_at": T0 if user0 else None,
            "resolved": None,
            "closed": None,
            "notes": None,
            "recurrences": 0,
            "fault_status": "OPEN",
            "recurrence_type": "NEW_FAULT",
        }

        timeline = []
        reopens = []
        tick = [0]

        def snapshot(t):
            timeline.append((t, dict(s)))

        def history(t, previous, new, by, note):
            tick[0] += 1
            out.history.append((t, tick[0], ticket_id, previous, new, by, note))

        def notify(user_id, kind, message, t):
            if user_id is None:
                return
            tick[0] += 1
            out.notifications.append((t, tick[0], user_id, ticket_id, kind, message.strip()))

        def notify_supervisors(kind, message, t):
            for person in ctx.supervisors:
                notify(person.user_id, kind, message, t)

        def restart_sla(t):
            s["sla_started"] = t
            s["sla_due"] = t + rng.secs(0.05, 0.3) + timedelta(hours=SLA_HOURS[s["priority"]])
            s["started"] = None
            s["escalated"] = None

        def check_breach(before):
            if (
                s["status"] in ("OPEN", "REOPENED")
                and s["started"] is None
                and s["escalated"] is None
            ):
                when = s["sla_due"] + rng.secs(3, 72)

                if when < before:
                    s["escalated"] = when

                    if s["priority"] in ("HIGH", "MEDIUM"):
                        name = ctx.staff_name(s["assigned_to"])
                        message = (
                            f"SLA missed: {described}. Ticket #{ticket_id} "
                            f"({s['priority']}) was not started within "
                            f"{format_hours(SLA_HOURS[s['priority']])}"
                            + (f"; assigned to {name}." if name else "; it is unassigned.")
                        )
                        notify_supervisors("SLA_BREACHED", message, when + rng.secs(0.05, 0.3))
                        notify(s["assigned_to"], "SLA_BREACHED", message, when + rng.secs(0.35, 0.6))

                    snapshot(when)

        # create_fault_ticket + route_new_ticket (one transaction)
        history(T0, None, "OPEN", None, NOTE_CREATED)
        notify_supervisors(
            "TICKET_CREATED",
            f"{described}. Ticket #{ticket_id} created with {s['priority']} priority.",
            T0,
        )
        notify(
            user0,
            "TICKET_ASSIGNED",
            (
                f"{described}. Ticket #{ticket_id} ({s['priority']} priority) "
                f"was assigned to you; respond within "
                f"{format_hours(SLA_HOURS.get(s['priority'], 8))}."
            ),
            T0,
        )
        snapshot(T0)

        for step in sorted(plan.steps, key=lambda st: st.t):
            t = step.t
            check_breach(t)
            actor = assignee_at(plan, t)

            if step.kind == "start":
                if s["status"] not in ("OPEN", "REOPENED") or s["started"]:
                    raise PlanError(f"Cannot start ticket #{ticket_id} ({s['status']}).")
                if s["assigned_to"] is None and actor is not None:
                    s["assigned_to"], s["assigned_at"] = actor, t
                s["started"] = t

            elif step.kind == "resolve":
                if s["status"] not in ("OPEN", "REOPENED"):
                    raise PlanError(f"Cannot resolve ticket #{ticket_id} ({s['status']}).")
                history(t, s["status"], "RESOLVED", actor, None)
                s["status"] = s["fault_status"] = "RESOLVED"
                s["resolved"], s["closed"] = t, None
                s["notes"] = step.note if not s["notes"] else f"{s['notes']}\n{step.note}"
                s["started"] = s["started"] or t

            elif step.kind == "verify":
                if s["status"] != "RESOLVED":
                    raise PlanError(f"Cannot verify ticket #{ticket_id} ({s['status']}).")

                for i, (vt, present, seen) in enumerate(zip(step.times, step.results, step.evidence)):
                    out.evidence.append((vt, ticket_id, plan.fault_type, {
                        **seen,
                        "fault_present": present,
                        "temporal": {
                            "window": list(step.results[: i + 1]),
                            "window_size": i + 1,
                        },
                    }))

                t = step.times[-1] + rng.secs(0.05, 0.2)
                normal = len(step.results) - sum(step.results)

                if normal >= 3:
                    history(t, "RESOLVED", "CLOSED", supervisor.user_id, NOTE_VERIFIED)
                    s["status"] = s["fault_status"] = "CLOSED"
                    s["closed"] = t
                else:
                    history(t, "RESOLVED", "REOPENED", supervisor.user_id, NOTE_VERIFY_FAILED)
                    s["status"] = s["fault_status"] = "REOPENED"
                    restart_sla(t)
                    notify(
                        s["assigned_to"],
                        "TICKET_REOPENED",
                        f"{described}. Ticket #{ticket_id} was reopened and needs another look.",
                        t,
                    )

            elif step.kind == "recur":
                if s["status"] != "RESOLVED" or t - s["resolved"] > timedelta(hours=RECURRENCE_HOURS):
                    raise PlanError(f"Ticket #{ticket_id} cannot reopen for recurrence at {t}.")

                history(t, "RESOLVED", "REOPENED", None, NOTE_RECURRED)
                s["status"] = s["fault_status"] = "REOPENED"
                notify_supervisors(
                    "TICKET_REOPENED",
                    (
                        f"{described}. The fault recurred during the "
                        f"post-repair verification period; ticket #{ticket_id} "
                        f"has been reopened."
                    ),
                    t,
                )
                restart_sla(t)
                notify(
                    s["assigned_to"],
                    "TICKET_REOPENED",
                    f"{described}. Ticket #{ticket_id} was reopened and needs another look.",
                    t,
                )
                s["recurrences"] += 1
                reopens.append(t)

                recent = sum(1 for r in reopens if r > t - timedelta(days=ESCALATION_WINDOW_DAYS))
                old = s["priority"]
                new = PRIORITY_ESCALATION.get(old, old)

                if recent >= ESCALATE_AFTER_RECURRENCES and new != old:
                    s["priority"] = new
                    s["sla_due"] = s["sla_started"] + timedelta(hours=SLA_HOURS[new])
                    notify_supervisors(
                        "TICKET_ESCALATED",
                        (
                            f"{described}. Recurred {recent} times "
                            f"in {ESCALATION_WINDOW_DAYS} days. Ticket #{ticket_id} "
                            f"escalated from {old} to {new} priority."
                        ),
                        t,
                    )

                s["recurrence_type"] = "POST_REPAIR_RECURRENCE"

            elif step.kind == "reassign":
                if s["status"] not in ACTIVE_TICKET:
                    raise PlanError("Only an active ticket can be assigned.")
                s["assigned_to"], s["assigned_at"] = step.user, t
                notify(
                    step.user,
                    "TICKET_ASSIGNED",
                    f"Ticket #{ticket_id} ({s['priority']} priority) was assigned to you.",
                    t,
                )

            elif step.kind == "auto":
                if s["status"] != "OPEN" or s["started"]:
                    raise PlanError(f"Ticket #{ticket_id} cannot auto-resolve ({s['status']}).")
                history(t, "OPEN", "AUTO_RESOLVED", None, NOTE_AUTO)
                s["status"] = s["fault_status"] = "AUTO_RESOLVED"
                s["closed"] = t
                notify_supervisors(
                    "TICKET_AUTO_RESOLVED",
                    (
                        f"{FAULT_NAMES.get(plan.fault_type, plan.fault_type)} in room "
                        f"{room_name} cleared by itself. "
                        f"Ticket #{ticket_id} was closed automatically."
                    ),
                    t,
                )

            snapshot(t)

        if s["status"] not in ("CLOSED", "AUTO_RESOLVED"):
            raise PlanError(f"Ticket #{ticket_id} left {s['status']}.")

        plan.final = s
        plan.ticket_id = ticket_id
        out.timelines[ticket_id] = (plan, timeline)

        out.faults.append((
            fault_id, ctx.room_id,
            ctx.unit_ids.get(plan.device) or (
                ctx.node_devices[plan.details["kind"]][0]
                if plan.fault_type == FAULT_DEVICE_OFFLINE else None
            ),
            plan.fault_type, plan.onset, plan.confirm, s["fault_status"],
            100.0, plan.abnormal_count, s["recurrence_type"],
            Json(plan.details) if plan.details is not None else None, T0,
        ))

        out.tickets.append((
            ticket_id, fault_id, s["priority"], s["status"], T0,
            s["resolved"], s["closed"], s["notes"], s["recurrences"],
            category_for(plan.fault_type), s["assigned_to"], s["assigned_at"],
            s["sla_started"], s["sla_due"], s["started"], s["escalated"],
        ))

    return out


def add_reviews(ctx, plans, history, rng):
    """
    Supervisor verdicts (genuine / false alarm) on some closed tickets.
    """

    supervisor = ctx.supervisors[0]
    closed = [p for p in plans if p.final["status"] == "CLOSED"]
    flagged = [p for p in closed if p.review]
    others = [p for p in closed if not p.review]
    rng.shuffle(others)

    chosen = [(p, p.review) for p in flagged]
    chosen += [
        (p, ("GENUINE", rng.choice([None, None, None, "Verified on site.", "Confirmed with the technician."])))
        for p in others[: max(4, len(closed) // 3)]
    ]

    for plan, (verdict, note) in chosen:
        when = on_duty(plan.final["closed"] + rng.mins(60, 1500), SUPERVISOR_SHIFT, rng, (10, 90))

        if when > ctx.end - minutes(2):
            continue

        history.reviews.append((plan.ticket_id, verdict, note, supervisor.user_id, when))


# ---------------------------------------------------------
# Observations and health scores
# ---------------------------------------------------------

def college_hours(t):
    local = t.astimezone(IST)
    hour = local.hour + local.minute / 60

    if local.weekday() == 6:
        return False

    return 8.5 <= hour < (14.0 if local.weekday() == 5 else 17.75)


def build_observations(ctx, room, start, end, seed):
    rng = Rng(seed + 7)
    sensor_rows = []
    vision_rows = []

    node_id, _ = ctx.node_devices["SENSOR_NODE"]
    camera_id, _ = ctx.node_devices["CAMERA"]

    energy = {"MAIN": rng.uniform(310, 380), "LIGHTS": rng.uniform(38, 52), "FANS": rng.uniform(95, 130)}
    previous = None

    first = start.replace(second=0, microsecond=0)
    first -= timedelta(minutes=first.minute % 10)
    total = int((end - first).total_seconds() // 60)

    for m in range(total + 1):
        tick = first + timedelta(minutes=m)
        busy = college_hours(tick)
        minute = tick.minute

        ts = tick + rng.secs(4.0, 4.9)

        if start <= ts < end and room.online("SENSOR_NODE", ts):
            data = room.electrical(ts)

            if previous is not None:
                hours = (ts - previous).total_seconds() / 3600
                for name, reading in data["circuits"].items():
                    energy[name] += reading["power"] * hours / 1000

            for name, reading in data["circuits"].items():
                reading["energy"] = round(energy[name], 5)

            previous = ts
            sensor_rows.append((ctx.room_id, node_id, ts, "ELECTRICAL", data))

            if busy or minute % 5 == 0:
                te = ts + rng.secs(0.01, 0.05)
                sensor_rows.append((ctx.room_id, node_id, te, "ENVIRONMENT", room.environment(te)))

        tv = tick + rng.secs(6.8, 7.7)

        if not (start <= tv < end) or not room.online("CAMERA", tv):
            continue

        if busy or minute % 4 == 0:
            people = room.people(tv)
            count = 0 if people <= 0 else max(1, int(round(people + rng.gauss(0, 1.1))))
            vision_rows.append((ctx.room_id, camera_id, tv, "OCCUPANCY", {"occupancy_count": count}))

        if (busy and minute % 2 == 0) or minute % 10 == 0:
            lights_on, fans_on = room.loads(tv)
            tf = tv + rng.secs(0.02, 0.08)

            for name in ctx.fans:
                running = room.unit_working(name, tf, name in fans_on)
                mode = room.unit_mode(name, tf)
                vision_rows.append((ctx.room_id, ctx.unit_ids[name], tf, "FAN_MOTION", {
                    "fan_motion": {
                        "running": running,
                        "motion_score": round(
                            rng.uniform(0.22, 0.41) if running
                            else rng.uniform(0.03, 0.06) if mode == "slow" and name in fans_on
                            else rng.uniform(0.0, 0.015), 4),
                        "confidence": round(
                            rng.uniform(0.6, 0.72) if mode == "slow" and name in fans_on
                            else rng.uniform(0.86, 0.99), 2),
                    },
                }))

            tl = tf + rng.secs(0.02, 0.08)

            for name in ctx.tubes:
                lit = room.unit_working(name, tl, name in lights_on)
                vision_rows.append((ctx.room_id, ctx.unit_ids[name], tl, "LIGHT", {
                    "light": {
                        "lit": lit,
                        "brightness": round(rng.uniform(0.8, 0.96) if lit else rng.uniform(0.07, 0.2), 3),
                        "confidence": round(rng.uniform(0.9, 1.0), 2),
                    },
                }))

        if (busy and minute % 2 == 1) or minute % 10 == 5:
            state, ink = room.board(tv)
            occupied = room.people(tv) > 5

            if occupied and rng.chance(0.1):
                board = {"state": "OCCLUDED", "ink_ratio": None, "confidence": 0.0}
            else:
                board = {
                    "state": state,
                    "ink_ratio": round(max(0.0, ink + rng.uniform(-0.008, 0.008)), 4),
                    "confidence": round(rng.uniform(0.86, 0.99), 2),
                }

            vision_rows.append((ctx.room_id, camera_id, tv + rng.secs(0.1, 0.2), "BOARD", {"board": board}))

    def with_created(rows):
        return [(*row, row[2] + rng.secs(0.08, 0.6)) for row in rows]

    return with_created(sensor_rows), with_created(vision_rows)


def build_health(ctx, room, history, start, end, seed):
    rng = Rng(seed + 11)
    rows = []

    t = start.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)
    timelines = list(history.timelines.values())

    while t < end:
        at = t + rng.secs(4, 40)

        faults = []
        tickets = []

        for plan, timeline in timelines:
            if plan.created > at:
                continue

            state = None
            for when, snap in timeline:
                if when <= at:
                    state = snap
                else:
                    break

            if state is None:
                continue

            if state["fault_status"] in ACTIVE_FAULT:
                faults.append({
                    "fault_type": plan.fault_type,
                    "device_id": ctx.unit_ids.get(plan.device),
                    "detected_at": plan.onset,
                })

            if state["status"] in ACTIVE_TICKET:
                tickets.append({
                    "ticket_id": plan.ticket_id,
                    "priority": state["priority"],
                    "status": state["status"],
                    "created_at": plan.created,
                    "sla_due_at": state["sla_due"],
                    "started_at": state["started"],
                })

        nodes = [
            {"node_id": ctx.node_ids[kind], "kind": kind,
             "state": "ONLINE" if room.online(kind, at - seconds(90)) else "OFFLINE"}
            for kind in ("SENSOR_NODE", "CAMERA")
        ]

        score, status, components = calculate_cihs(
            {
                "fans_total": ctx.fans_total_all,
                "lights_total": ctx.lights_total_all,
                "faults": faults,
                "tickets": tickets,
                "nodes": nodes,
            },
            now=at,
        )

        environment = room.environment(at)
        power = room.electrical(at)["circuits"]["MAIN"]["power"]

        rows.append((
            ctx.room_id, status, score, len(faults),
            int(round(room.people(at))), environment["temperature"],
            environment["humidity"], power, Json(components), at,
        ))

        t += timedelta(hours=1)

    return rows


# ---------------------------------------------------------
# Database writes
# ---------------------------------------------------------

def backup_tables(conn, backup_dir, out):
    backup_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    path = backup_dir / f"runtime_backup_{stamp}.json"
    counts = {}

    with open(path, "w", encoding="utf-8") as f:
        f.write("{\n")
        f.write(f'"created_at": {json.dumps(datetime.now(UTC).isoformat())},\n')
        f.write(f'"database": {json.dumps(mask_target())},\n')
        f.write('"tables": {\n')

        for i, table in enumerate(RUNTIME_TABLES):
            cursor = conn.cursor(name=f"backup_{table}")
            cursor.itersize = 5000
            cursor.execute(f"SELECT row_to_json(t)::text FROM {table} t")

            f.write(f'"{table}": [')
            count = 0

            for (row,) in cursor:
                f.write(("\n" if count == 0 else ",\n") + row)
                count += 1

            cursor.close()
            f.write("\n]" + ("," if i + 1 < len(RUNTIME_TABLES) else "") + "\n")
            counts[table] = count

        f.write("}\n}\n")
        f.flush()
        os.fsync(f.fileno())

    out(f"Backup written: {path} ({sum(counts.values())} rows)")
    return path, counts


def allocate_ids(cursor, table, count):
    cursor.execute("SELECT pg_get_serial_sequence(%s, %s)", (table, SERIAL_COLUMNS[table]))
    sequence = cursor.fetchone()[0]

    if count == 0:
        return []

    cursor.execute("SELECT nextval(%s) FROM generate_series(1, %s)", (sequence, count))
    return sorted(row[0] for row in cursor.fetchall())


def write_database(seed_data, backup_dir, out):
    """
    Lock, back up, delete, reset id sequences and insert, all in one
    transaction.
    """

    inserted = {}

    with transaction():
        conn = get_connection()
        cursor = conn.cursor()

        cursor.execute("SET LOCAL lock_timeout = '30s'")
        cursor.execute(
            f"LOCK TABLE {', '.join(RUNTIME_TABLES)} IN SHARE ROW EXCLUSIVE MODE"
        )

        backup_path, backed_up = backup_tables(conn, backup_dir, out)

        for table in RUNTIME_TABLES:
            cursor.execute(f"DELETE FROM {table}")
            out(f"  {table}: {cursor.rowcount} rows deleted")

        for table, column in SERIAL_COLUMNS.items():
            cursor.execute("SELECT pg_get_serial_sequence(%s, %s)", (table, column))
            cursor.execute(f"ALTER SEQUENCE {cursor.fetchone()[0]} RESTART WITH 1")

        plans = seed_data["plans"]
        fault_ids = allocate_ids(cursor, "fault_events", len(plans))
        ticket_ids = allocate_ids(cursor, "tickets", len(plans))

        history = seed_data["make_history"](fault_ids, ticket_ids)
        rows = seed_rows(seed_data, history)

        for table, (sql, values, template) in rows.items():
            execute_values(cursor, sql, values, template=template, page_size=1000)
            inserted[table] = len(values)

        cursor.close()

    return backup_path, backed_up, inserted, history


def seed_rows(seed_data, history):
    """INSERT statements and values, parents before children."""

    history_rows = sorted(history.history, key=lambda r: (r[0], r[1]))
    notification_rows = sorted(history.notifications, key=lambda r: (r[0], r[1]))
    evidence_rows = sorted(history.evidence, key=lambda r: r[0])
    read_before = seed_data["end"] - timedelta(hours=30)
    rng = Rng(seed_data["seed"] + 13)

    def is_read(created):
        return rng.chance(0.94 if created < read_before else 0.3)

    rows = {
        "fault_events": (
            """INSERT INTO fault_events (fault_id, room_id, device_id, fault_type,
                   detected_at, confirmed_at, status, confidence, abnormal_count,
                   recurrence_type, details, created_at) VALUES %s""",
            history.faults, None,
        ),
        "tickets": (
            """INSERT INTO tickets (ticket_id, fault_id, priority, status, created_at,
                   resolved_at, closed_at, maintenance_notes, recurrence_count, category,
                   assigned_to, assigned_at, sla_started_at, sla_due_at, started_at,
                   escalated_at) VALUES %s""",
            history.tickets, None,
        ),
        "ticket_history": (
            """INSERT INTO ticket_history (ticket_id, previous_status, new_status,
                   changed_at, changed_by, note) VALUES %s""",
            [(r[2], r[3], r[4], r[0], r[5], r[6]) for r in history_rows], None,
        ),
        "ticket_evidence": (
            """INSERT INTO ticket_evidence (ticket_id, evidence_type, evidence_data,
                   captured_at, evidence_stage) VALUES %s""",
            [(r[1], r[2], Json(r[3]), r[0], "VERIFICATION") for r in evidence_rows], None,
        ),
        "notifications": (
            """INSERT INTO notifications (user_id, ticket_id, notification_type, message,
                   is_read, created_at) VALUES %s""",
            [(r[2], r[3], r[4], r[5], is_read(r[0]), r[0]) for r in notification_rows], None,
        ),
        "ticket_reviews": (
            """INSERT INTO ticket_reviews (ticket_id, verdict, note, reviewed_by,
                   reviewed_at) VALUES %s""",
            history.reviews, None,
        ),
        "sensor_observations": (
            """INSERT INTO sensor_observations (room_id, device_id, observed_at,
                   observation_type, observation_data, created_at) VALUES %s""",
            [(r[0], r[1], r[2], r[3], Json(r[4]), r[5]) for r in seed_data["sensor"]], None,
        ),
        "vision_observations": (
            """INSERT INTO vision_observations (room_id, device_id, observed_at,
                   observation_type, observation_data, created_at) VALUES %s""",
            [(r[0], r[1], r[2], r[3], Json(r[4]), r[5]) for r in seed_data["vision"]], None,
        ),
        "health_scores": (
            """INSERT INTO health_scores (room_id, health_status, health_score,
                   active_fault_count, occupancy_count, temperature, humidity, power,
                   components, calculated_at) VALUES %s""",
            seed_data["health_rows"](history), None,
        ),
    }

    return rows


# ---------------------------------------------------------
# Summary and sanity check
# ---------------------------------------------------------

def plan_summary(plans, out):
    by_type = Counter(p.fault_type for p in plans)
    paths = Counter()

    for p in plans:
        kinds = [s.kind for s in p.steps]
        if "auto" in kinds:
            paths["auto-resolved"] += 1
        else:
            paths["resolved by staff, verified, closed"] += 1
        if "recur" in kinds:
            paths["reopened by recurrence"] += 1
        if any(s.kind == "verify" and sum(s.results) >= 3 for s in p.steps):
            paths["verification failed, reopened"] += 1

    out(f"Tickets: {len(plans)}")
    for fault_type, count in by_type.most_common():
        out(f"  {fault_type:<24} {count}")
    for path, count in paths.most_common():
        out(f"  {path:<38} {count}")


def sanity_check(ctx, days, obs_days, out):
    """Run the real list / detail / history / stats code on the result."""

    from database.repositories.fault_repository import get_all_active_faults
    from database.repositories.ticket_history_repository import get_ticket_history
    from database.repositories.ticket_repository import get_all_tickets, get_ticket_by_id
    from database.repositories.ticket_routing_repository import get_ticket_routing
    from services.energy_report_service import get_energy_report
    from services.health_service import calculate_room_health
    from services.routing_service import routing_fields
    from database.repositories.stats_repository import get_period_tickets
    from services.stats_service import get_overview, resolve_period

    report = {}

    tickets = get_all_tickets()
    routing = get_ticket_routing(t[0] for t in tickets)
    fields = [routing_fields(t, routing.get(t[0])) for t in tickets]

    report["tickets"] = len(tickets)
    report["by_status"] = dict(Counter(t[3] for t in tickets))
    report["by_type"] = dict(Counter(
        r[0] for r in fetch("SELECT f.fault_type FROM tickets t JOIN fault_events f USING (fault_id)")
    ))
    report["sla_states"] = dict(Counter(f["sla_state"] for f in fields))
    report["active_faults"] = len(get_all_active_faults())

    if tickets:
        oldest = get_ticket_by_id(tickets[-1][0])
        report["oldest_ticket_trail"] = [h[3] for h in get_ticket_history(oldest[0])]

    overview = get_overview(days=days, room_id=ctx.room_id, tz_offset_minutes=-330)
    recent = get_overview(days=min(obs_days, days), room_id=ctx.room_id, tz_offset_minutes=-330)
    energy = get_energy_report(days=min(obs_days, days), room_id=ctx.room_id, tz_offset_minutes=-330)
    health = calculate_room_health(ctx.room_id)

    summary = overview["summary"]
    latency = overview["latency"]

    def hours(value):
        return None if value is None else round(value / 3600, 2)

    def coverage(result):
        rows = result["coverage"][0] if result["coverage"] else {}
        return {
            source: round(rows[source]["coverage"], 3) if rows.get(source) else None
            for source in ("sensor", "vision")
        }

    responded = [float(r[0]) for r in fetch("""
        SELECT EXTRACT(EPOCH FROM (started_at - sla_started_at)) / 60
        FROM tickets WHERE started_at IS NOT NULL
    """)]

    repaired = [
        t["resolved_at"] - t["created_at"]
        for t in get_period_tickets(*resolve_period(days=days), room_id=ctx.room_id)
        if t["resolved_at"] is not None
    ]

    weeks = Counter()
    for day in overview["daily"]:
        monday = date.fromisoformat(day["date"]) - timedelta(days=date.fromisoformat(day["date"]).weekday())
        weeks[f"week of {monday:%d %b}"] += day["tickets"]

    repair_by_category = {
        row[0]: round(float(row[1]), 1)
        for row in fetch("""
            SELECT category,
                   percentile_cont(0.5) WITHIN GROUP (
                       ORDER BY EXTRACT(EPOCH FROM (resolved_at - created_at)) / 60)
            FROM tickets
            WHERE resolved_at IS NOT NULL
            GROUP BY category
        """)
    }

    report.update({
        "reviewed": summary["genuine"] + summary["false_alarms"],
        "false_alarm_share": summary["false_alarm_share"],
        "false_alarms_per_room_day": summary["false_alarms_per_room_day"],
        "auto_resolved": summary["auto_resolved"],
        "reopened": summary["reopened"],
        "confirmation_median_s": latency["confirmation"]["median"],
        "confirmation_max_s": latency["confirmation"]["max"],
        "notification_median_s": latency["notification"]["median"],
        "response_avg_min": round(sum(responded) / len(responded), 1) if responded else None,
        "response_median_min": round(median(responded), 1) if responded else None,
        "repair_avg_h": (
            hours(sum(r.total_seconds() for r in repaired) / len(repaired)) if repaired else None
        ),
        "repair_median_h": hours(latency["repair"]["median"]),
        "repair_p90_h": hours(latency["repair"]["p90"]),
        "repair_median_min_by_category": repair_by_category,
        "close_median_h": hours(latency["close"]["median"]),
        "coverage_whole_period": coverage(overview),
        f"coverage_last_{min(obs_days, days)}_days": coverage(recent),
        "energy_wasted_kwh": round(energy["totals"]["wasted_kwh"], 2),
        "energy_wasted_cost": round(energy["totals"]["wasted_cost"], 2),
        "energy_unknown_kwh": round(energy["totals"]["unknown_kwh"], 2),
        "energy_waste_events": len(energy["top_events"]),
        "tickets_per_week": dict(weeks),
        "tickets_per_day": [d["tickets"] for d in overview["daily"]],
        "health_now": (health["health_score"], health["health_status"]),
    })

    out("Sanity check (real repositories and statistics):")
    for key, value in report.items():
        out(f"  {key}: {value}")

    return report


# ---------------------------------------------------------
# Entry point
# ---------------------------------------------------------

def generate(ctx, days, seed, obs_days, out):
    rng = Rng(seed)

    ctx.end = datetime.now(UTC).replace(microsecond=0) - rng.mins(3, 6)
    ctx.start = ctx.end - timedelta(days=days)

    first_day = ist_day(ctx.start) - timedelta(days=1)
    last_day = ist_day(ctx.end) + timedelta(days=3)

    blocks = build_blocks(first_day, last_day, rng)
    gaps = build_gaps(blocks, rng)
    room = Room(ctx, blocks, seed)

    planner = Planner(ctx, room, gaps, rng, out)
    plans = planner.plan_all()
    room.finalize(rng)
    fill_details(plans, room)

    if planner.skipped:
        out(f"Scenarios that did not fit the period: {', '.join(planner.skipped)}")

    assignee_at = assign_staff(ctx, plans, rng)
    obs_start = max(ctx.start, ctx.end - timedelta(days=obs_days))

    return {
        "plans": plans,
        "room": room,
        "planner": planner,
        "seed": seed,
        "end": ctx.end,
        "obs_start": obs_start,
        "make_history": lambda fault_ids, ticket_ids: _history(ctx, plans, assignee_at, fault_ids, ticket_ids, seed),
    }


def _history(ctx, plans, assignee_at, fault_ids, ticket_ids, seed):
    rng = Rng(seed + 5)
    history = build_history(ctx, plans, assignee_at, fault_ids, ticket_ids, rng)
    add_reviews(ctx, plans, history, rng)
    return history


def run(room_name="R101", days=21, seed=42, obs_days=7, dry_run=False,
        backup_dir=None, out=print, check_consistency=True):
    started = clock.monotonic()
    backup_dir = Path(backup_dir) if backup_dir else BACKEND / "backups"

    out(f"Target database: {mask_target()}")

    differs = {
        "SLA_HOURS": (settings.SLA_HOURS, SLA_HOURS),
        "VACANCY_MINUTES": (settings.VACANCY_MINUTES, VACANCY_MINUTES),
        "COOLDOWN_MINUTES": (settings.COOLDOWN_MINUTES, COOLDOWN_MINUTES),
        "POST_REPAIR_VERIFICATION_HOURS": (settings.POST_REPAIR_VERIFICATION_HOURS, RECURRENCE_HOURS),
    }
    for name, (active, standard) in differs.items():
        if active != standard:
            out(f"Note: {name} is {active} in this environment; the history uses the standard {standard}.")

    ctx = load_context(room_name)
    load_people(ctx)

    if not ctx.supervisors:
        raise SystemExit("No active SUPERVISOR user: tickets need someone to verify them.")

    out("Maintenance staff:")
    ensure_staff(ctx, datetime.now(UTC) - timedelta(days=days), dry_run, out)

    data = generate(ctx, days, seed, obs_days, out)
    plans, room = data["plans"], data["room"]

    if check_consistency:
        problems = audit(plans, room, ctx.start, ctx.end)
        data["problems"] = problems
        if problems:
            out(f"WARNING: {len(problems)} untracked conditions, e.g. {problems[:5]}")

    sensor, vision = build_observations(ctx, room, data["obs_start"], ctx.end, seed)
    data["sensor"], data["vision"] = sensor, vision
    data["health_rows"] = lambda history: build_health(ctx, room, history, ctx.start, ctx.end, seed)

    out(
        f"Period: {ctx.start.astimezone(IST):%a %d %b %H:%M} -> "
        f"{ctx.end.astimezone(IST):%a %d %b %H:%M} IST ({days} days); "
        f"observations from {data['obs_start'].astimezone(IST):%a %d %b %H:%M}"
    )
    plan_summary(plans, out)

    if dry_run:
        history = data["make_history"](range(1, len(plans) + 1), range(1, len(plans) + 1))
        counts = {
            "fault_events": len(history.faults),
            "tickets": len(history.tickets),
            "ticket_history": len(history.history),
            "ticket_evidence": len(history.evidence),
            "notifications": len(history.notifications),
            "ticket_reviews": len(history.reviews),
            "sensor_observations": len(sensor),
            "vision_observations": len(vision),
            "health_scores": len(data["health_rows"](history)),
        }
        out("Dry run, nothing written. Rows that would be inserted:")
        for table, count in counts.items():
            out(f"  {table:<20} {count}")
        out(f"  {'total':<20} {sum(counts.values())}")
        return {"dry_run": True, "rows": counts, "plans": plans, "data": data}

    backup_path, backed_up, inserted, history = write_database(data, backup_dir, out)

    out("Inserted:")
    for table, count in inserted.items():
        out(f"  {table:<20} {count}")
    out(f"  {'total':<20} {sum(inserted.values())}")

    report = sanity_check(ctx, days, obs_days, out)
    elapsed = clock.monotonic() - started
    out(f"Done in {elapsed:.1f} s. Restart the backend (in-memory confirmation windows).")

    return {
        "dry_run": False,
        "backup": backup_path,
        "backed_up": backed_up,
        "rows": inserted,
        "report": report,
        "plans": plans,
        "data": data,
        "seconds": elapsed,
    }


def main(argv=None):
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--room", default="R101")
    parser.add_argument("--days", type=int, default=21)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--obs-days", type=int, default=7,
                        help="days of sensor / camera observations (default 7)")
    parser.add_argument("--backup-dir", default=None)
    parser.add_argument("--dry-run", action="store_true",
                        help="print what would be seeded; write nothing")
    parser.add_argument("--yes", action="store_true",
                        help="confirm deleting ALL runtime data of every room")

    args = parser.parse_args(argv)

    if args.days < 1 or args.obs_days < 1:
        parser.error("--days and --obs-days must be at least 1")

    if not args.dry_run and not args.yes:
        parser.error("add --yes to confirm (or --dry-run to preview)")

    run(
        room_name=args.room,
        days=args.days,
        seed=args.seed,
        obs_days=min(args.obs_days, args.days),
        dry_run=args.dry_run,
        backup_dir=args.backup_dir,
    )


if __name__ == "__main__":
    sys.exit(main())
