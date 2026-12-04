"""scripts/seed_history.py: realistic history that follows the backend's rules."""

import json
from datetime import timedelta

import pytest

from scripts import seed_history


VALID_TRANSITIONS = {
    (None, "OPEN"),
    ("OPEN", "RESOLVED"),
    ("OPEN", "AUTO_RESOLVED"),
    ("RESOLVED", "CLOSED"),
    ("RESOLVED", "REOPENED"),
    ("REOPENED", "RESOLVED"),
}


@pytest.fixture
def seeded(room, users, tmp_path, monkeypatch):
    monkeypatch.setenv("SEED_STAFF_PASSWORD", "seed-test-password")

    result = seed_history.run(
        room_name=room["name"],
        days=5,
        seed=42,
        obs_days=5,
        backup_dir=tmp_path,
        out=lambda *args: None,
    )

    return {**result, "room": room}


def test_nothing_is_left_active(sql, seeded):
    assert sql("select count(*) from tickets")[0][0] >= 10
    assert sql("""select count(*) from tickets
                  where status in ('OPEN', 'REOPENED', 'RESOLVED')""")[0][0] == 0
    assert sql("select count(*) from fault_events where status in ('OPEN', 'REOPENED')")[0][0] == 0
    assert sql("""select count(*) from tickets t join fault_events f using (fault_id)
                  where t.status <> f.status""")[0][0] == 0


def test_every_ticket_has_a_valid_history_trail(sql, seeded):
    tickets = dict(sql("select ticket_id, status from tickets"))

    trails = {}
    for ticket_id, previous, new, changed_at, changed_by, note in sql("""
        select ticket_id, previous_status, new_status, changed_at, changed_by, note
        from ticket_history order by ticket_id, changed_at, history_id
    """):
        trails.setdefault(ticket_id, []).append((previous, new, changed_at, changed_by, note))

    assert set(trails) == set(tickets)

    for ticket_id, trail in trails.items():
        first = trail[0]
        assert first[0] is None and first[1] == "OPEN" and first[3] is None
        assert first[4] == "Ticket created for confirmed fault."

        for before, after in zip(trail, trail[1:]):
            assert after[0] == before[1], ticket_id
            assert after[2] >= before[2], ticket_id

        for previous, new, *_ in trail:
            assert (previous, new) in VALID_TRANSITIONS, (ticket_id, previous, new)

        assert trail[-1][1] == tickets[ticket_id]


def test_rules_are_followed(sql, seeded):
    hours = {"HIGH": 2, "MEDIUM": 8, "LOW": 24}

    # SLA due = start of the SLA clock + response time for the priority.
    for priority, started, due in sql("select priority, sla_started_at, sla_due_at from tickets"):
        assert abs((due - started) - timedelta(hours=hours[priority])) < timedelta(seconds=2)

    # 4 of 5 readings 10 s apart (DEVICE_OFFLINE: 5 minutes of silence).
    for fault_type, detected, confirmed in sql(
        "select fault_type, detected_at, confirmed_at from fault_events"
    ):
        delay = (confirmed - detected).total_seconds()
        assert (295 <= delay <= 330) if fault_type == "DEVICE_OFFLINE" else (29 <= delay <= 45)

    # Verification: 5 observations; at least 3 normal closes the ticket.
    for ticket_id, data in sql("""
        select ticket_id, evidence_data from ticket_evidence
        where evidence_stage = 'VERIFICATION'
    """):
        window = data["temporal"]["window"]
        assert data["temporal"]["window_size"] == len(window) <= 5
        assert window[-1] == data["fault_present"]

    # The assignee works for the team of the ticket's category.
    teams = {"ELECTRICAL": "ELECTRICAL", "ENERGY": "ELECTRICAL",
             "CLEANING": "HOUSEKEEPING", "INFRASTRUCTURE": None}
    for category, team in sql("""
        select t.category, u.team from tickets t join users u on u.user_id = t.assigned_to
    """):
        if teams[category]:
            assert team == teams[category]

    assert sql("select count(*) from notifications where message not ilike %s",
               ("%Ticket #%",))[0][0] == 0


def test_staff_and_backup(sql, seeded, tmp_path):
    staff = dict(sql("select email, team from users where email like %s", ("%@simms.in",)))
    assert staff == {
        "ramesh.patil@simms.in": "ELECTRICAL",
        "vikas.shinde@simms.in": "ELECTRICAL",
        "sunita.kamble@simms.in": "HOUSEKEEPING",
    }

    backup = json.loads(seeded["backup"].read_text(encoding="utf-8"))
    assert list(backup["tables"]) == seed_history.RUNTIME_TABLES

    assert seeded["data"]["problems"] == []


def test_seeding_again_backs_up_and_replaces(sql, seeded, tmp_path):
    before = sql("select count(*) from tickets")[0][0]

    again = seed_history.run(room_name=seeded["room"]["name"], days=3, seed=7,
                             obs_days=3, backup_dir=tmp_path, out=lambda *a: None)

    assert again["backed_up"]["tickets"] == before
    assert sql("select count(*) from tickets")[0][0] == again["rows"]["tickets"]
    assert sql("select min(ticket_id) from tickets")[0][0] == 1


def test_dashboard_endpoints_work(client, auth, users, seeded):
    headers = auth(users["supervisor"])
    room_id = seeded["room"]["room_id"]

    overview = client.get(f"/stats/overview?days=5&room_id={room_id}&tz_offset_minutes=-330",
                          headers=headers)
    assert overview.status_code == 200
    body = overview.json()
    assert body["summary"]["tickets"] == seeded["rows"]["tickets"]
    assert body["coverage"][0]["sensor"]["coverage"] > 0.9

    assert client.get(f"/stats/energy?days=5&room_id={room_id}", headers=headers).status_code == 200

    tickets = client.get("/tickets", headers=headers)
    assert tickets.status_code == 200
    ticket_id = tickets.json()[0]["ticket_id"]

    history = client.get(f"/ticket-history/ticket/{ticket_id}", headers=headers)
    assert history.status_code == 200 and history.json()


def test_dry_run_writes_nothing(sql, room, users, tmp_path):
    result = seed_history.run(room_name=room["name"], days=2, dry_run=True,
                              backup_dir=tmp_path, out=lambda *a: None)

    assert result["dry_run"] and result["rows"]["tickets"] > 0
    assert sql("select count(*) from tickets")[0][0] == 0
    assert sql("select count(*) from users where email like %s", ("%@simms.in",))[0][0] == 0
    assert not list(tmp_path.iterdir())
