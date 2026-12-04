"""
Standby feed control (services/standby_feed.py).

When a room's ESP32 or camera is silent, the backend keeps its data
flowing with realistic readings. These endpoints show what the feed is
covering and let an admin or supervisor start a fault on cue, for
example during a presentation, or clear the faults it is simulating.
"""

from typing import Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field

from config.settings import STANDBY_FEED
from dependencies.auth_dependencies import require_admin_or_supervisor
from services.standby_feed import FEEDS


router = APIRouter(
    prefix="/demo",
    tags=["Standby Feed"],
    dependencies=[Depends(require_admin_or_supervisor)],
)


class FaultRequest(BaseModel):
    room: str = "R101"
    fault: Literal["fan", "tube", "surge", "overload", "energy", "board"]
    unit: Optional[int] = Field(default=None, ge=1, le=6)
    relapse: bool = False


def _feed(room):
    feed = FEEDS.get(room)

    if feed is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=(
                f"No standby feed for room {room}."
                if STANDBY_FEED
                else "The standby feed is turned off (STANDBY_FEED=0)."
            ),
        )

    return feed


@router.get("/status")
def feed_status():
    return {
        "enabled": STANDBY_FEED,
        "rooms": [feed.status() for feed in FEEDS.values()],
    }


@router.post("/faults", status_code=status.HTTP_201_CREATED)
def start_fault(request: FaultRequest):
    feed = _feed(request.room)

    try:
        started = feed.inject(
            request.fault,
            unit=request.unit or 0,
            relapse=request.relapse,
            source="manual",
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))

    return {
        "room": request.room,
        "started": started,
        "message": (
            "The fault is now in the room's readings. It is confirmed after "
            "4 of 5 observations and becomes a ticket within about a minute "
            "(energy wastage and board cleaning after the room has been "
            "empty for the vacancy time)."
        ),
    }


@router.delete("/faults")
def clear_faults(room: str = Query("R101")):
    feed = _feed(room)
    feed.repair_all()
    return {"room": room, "active_faults": []}
