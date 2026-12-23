"""Close scheduled bookings even when neither client returns."""

import asyncio
import logging
from datetime import datetime, timezone

from sqlalchemy import and_, extract, or_, select, update

from app.api.v1.sessions.service import ROOM_GRACE, check_no_shows
from app.db.session import SessionLocal
from app.models.enums import SessionRequestStatus, SessionStatus, SessionTimeMode
from app.models.sessions import Session, SessionRequest

logger = logging.getLogger(__name__)
POLL_SECONDS = 5


def scan_bookings(now: datetime) -> None:
    # room_close_at is a deletion job that may already have been cleared.
    # Derive the cutoff from the booking even when no token was ever issued.
    due = (
        select(Session)
        .where(
            Session.time_mode == SessionTimeMode.scheduled,
            Session.scheduled_at <= now,
            or_(
                Session.status == SessionStatus.requested,
                and_(
                    Session.status.in_((SessionStatus.accepted, SessionStatus.live)),
                    Session.started_at.is_(None),
                    extract("epoch", Session.scheduled_at) + Session.duration_minutes * 60
                    <= (now - ROOM_GRACE).timestamp(),
                ),
            ),
        )
        .order_by(Session.scheduled_at, Session.id)
        .limit(100)
        .with_for_update(skip_locked=True)
    )
    with SessionLocal.begin() as db:
        expired = []
        calls = []
        for session in db.scalars(due):
            if session.status == SessionStatus.requested:
                session.status = SessionStatus.expired
                if session.request_id is not None:
                    expired.append(session.request_id)
            else:
                calls.append(session)
        check_no_shows(db, calls, now)
        if expired:
            db.execute(
                update(SessionRequest)
                .where(
                    SessionRequest.id.in_(expired),
                    SessionRequest.status == SessionRequestStatus.requested,
                )
                .values(status=SessionRequestStatus.expired)
            )


async def monitor_bookings() -> None:
    while True:
        try:
            await asyncio.to_thread(scan_bookings, datetime.now(timezone.utc))
        except Exception as exc:
            logger.error("Booking deadline scan failed (%s)", type(exc).__name__)
        await asyncio.sleep(POLL_SECONDS)
