"""Enforce pending room deadlines independently of clients and webhook delivery."""

import asyncio
import logging
from datetime import datetime, timezone
from uuid import UUID

import httpx
from sqlalchemy import select, update

from app.core.config import Settings
from app.db.session import SessionLocal
from app.models.sessions import Session
from app.services import livekit

logger = logging.getLogger(__name__)
POLL_SECONDS = 5


def _due_rooms(now: datetime):
    # Release the database connection before contacting LiveKit.
    with SessionLocal() as db:
        return db.execute(
            select(Session.id, Session.call_channel_id, Session.room_close_at)
            .where(Session.room_close_at <= now, Session.call_channel_id.is_not(None))
            .order_by(Session.room_close_at)
        ).all()


def _clear_deadline(session_id: UUID, room: str, deadline: datetime) -> None:
    with SessionLocal.begin() as db:
        db.execute(
            update(Session)
            .where(
                Session.id == session_id,
                Session.call_channel_id == room,
                Session.room_close_at == deadline,
            )
            .values(room_close_at=None)
        )


async def close_due_rooms(settings: Settings, client: httpx.AsyncClient, now: datetime) -> None:
    """Overlapping workers or a crash after DeleteRoom can safely repeat a delete."""
    rooms = await asyncio.to_thread(_due_rooms, now)
    limit = asyncio.Semaphore(5)

    async def close(session_id: UUID, room: str, deadline: datetime) -> None:
        async with limit:
            try:
                await livekit.delete_room(
                    client,
                    url=settings.livekit_url,
                    api_key=settings.livekit_api_key,
                    api_secret=settings.livekit_api_secret,
                    room=room,
                )
                await asyncio.to_thread(_clear_deadline, session_id, room, deadline)
            except Exception as exc:
                # Keep the deadline for retry. Never log URLs, headers or response bodies.
                logger.warning(
                    "Room deletion failed for session %s (%s)", session_id, type(exc).__name__
                )

    await asyncio.gather(*(close(*row) for row in rooms))


async def monitor_rooms(settings: Settings) -> None:
    async with httpx.AsyncClient() as client:
        while True:
            try:
                await close_due_rooms(settings, client, datetime.now(timezone.utc))
            except Exception as exc:
                logger.error("Room deadline scan failed (%s)", type(exc).__name__)
            await asyncio.sleep(POLL_SECONDS)
