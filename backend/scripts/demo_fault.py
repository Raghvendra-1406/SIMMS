"""
Trigger a fault on cue in the standby feed (services/standby_feed.py),
e.g. during a presentation, or show / clear what it is simulating.

The fault goes into the room's readings like a real one: it is confirmed
after 4 of 5 observations and becomes a ticket within about a minute.

With the deployed default (the feed stands in only for the energy meter,
nothing plugged in) only a supply surge can be shown:

    cd backend
    python -m scripts.demo_fault surge                 # supply surge, ~2 min

The other kinds need the rehearsal modes (STANDBY_STREAMS including
camera, STANDBY_LOAD=follow):

    python -m scripts.demo_fault fan --unit 3          # Fan 3 seizes
    python -m scripts.demo_fault tube --unit 4         # Tube 4 fails
    python -m scripts.demo_fault overload              # fans circuit overcurrent
    python -m scripts.demo_fault energy                # room empties, lights left on
    python -m scripts.demo_fault board                 # dirty board in an empty room
    python -m scripts.demo_fault fan --relapse         # first repair will not hold
    python -m scripts.demo_fault status
    python -m scripts.demo_fault clear

Log in as an admin or supervisor. Credentials come from SIMMS_EMAIL /
SIMMS_PASSWORD, or are asked for. SIMMS_API_URL defaults to the hosted
backend.
"""

import argparse
import getpass
import json
import os
import sys
import urllib.error
import urllib.request

DEFAULT_API = "https://simms-backend.onrender.com"


def call(method, url, body=None, token=None):
    data = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(url, data=data, method=method)
    request.add_header("Content-Type", "application/json")
    if token:
        request.add_header("Authorization", f"Bearer {token}")

    try:
        with urllib.request.urlopen(request, timeout=90) as response:
            return response.status, json.loads(response.read() or b"null")
    except urllib.error.HTTPError as exc:
        try:
            detail = json.loads(exc.read()).get("detail")
        except Exception:
            detail = exc.reason
        return exc.code, {"detail": detail}


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("action", choices=["fan", "tube", "surge", "overload", "energy", "board", "status", "clear"])
    parser.add_argument("--unit", type=int, choices=range(1, 7), help="fan or tube number (1-6)")
    parser.add_argument("--relapse", action="store_true", help="the first repair does not hold")
    parser.add_argument("--room", default="R101")
    parser.add_argument("--api", default=os.getenv("SIMMS_API_URL", DEFAULT_API))
    args = parser.parse_args()

    email = os.getenv("SIMMS_EMAIL") or input("Admin/supervisor email: ")
    password = os.getenv("SIMMS_PASSWORD") or getpass.getpass("Password: ")

    print(f"Logging in to {args.api} (a sleeping Render instance can take a minute) ...")
    code, body = call("POST", f"{args.api}/auth/login", {"email": email, "password": password})
    if code != 200:
        sys.exit(f"Login failed ({code}): {body.get('detail')}")
    token = body["access_token"]

    if args.action == "status":
        code, body = call("GET", f"{args.api}/demo/status", token=token)
    elif args.action == "clear":
        code, body = call("DELETE", f"{args.api}/demo/faults?room={args.room}", token=token)
    else:
        code, body = call("POST", f"{args.api}/demo/faults", {
            "room": args.room, "fault": args.action, "unit": args.unit, "relapse": args.relapse,
        }, token=token)

    print(json.dumps(body, indent=2))
    if code >= 400:
        sys.exit(1)


if __name__ == "__main__":
    main()
