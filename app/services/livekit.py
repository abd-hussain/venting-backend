"""LiveKit helpers: join tokens, room deletion, webhooks and talk time.

Implemented with PyJWT against LiveKit's documented token format (HS256, ``iss`` =
API key, ``sub`` = identity, ``video`` grant) so no extra SDK is needed.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable

import httpx
import jwt


class WebhookVerificationError(Exception):
    """Webhook signature or body hash did not verify."""


async def delete_room(
    client: httpx.AsyncClient, *, url: str, api_key: str, api_secret: str, room: str
) -> None:
    """DeleteRoom disconnects everyone. Only a provider not_found counts as absent."""
    endpoint = httpx.URL(url)
    if endpoint.scheme not in {"wss", "https"} or not endpoint.host:
        raise ValueError("LiveKit Cloud requires a secure URL")
    endpoint = endpoint.copy_with(scheme="https").join("/twirp/livekit.RoomService/DeleteRoom")
    now = int(datetime.now(timezone.utc).timestamp())
    # LiveKit requires roomCreate for DeleteRoom. Never return this JWT to clients.
    token = jwt.encode(
        {"iss": api_key, "nbf": now, "exp": now + 60, "video": {"roomCreate": True}},
        api_secret,
        algorithm="HS256",
    )
    response = await client.post(
        endpoint,
        headers={"Authorization": f"Bearer {token}"},
        json={"room": room},
        timeout=3.0,
    )
    if response.status_code == 404 and response.json().get("code") == "not_found":
        return
    response.raise_for_status()
    if response.status_code != 200 or not isinstance(response.json(), dict):
        raise ValueError("Unexpected LiveKit DeleteRoom response")


def create_join_token(
    *,
    api_key: str,
    api_secret: str,
    room: str,
    identity: str,
    name: str | None,
    ttl: timedelta,
    now: datetime | None = None,
) -> tuple[str, datetime]:
    """Token that lets one participant join one room with microphone audio only."""
    issued = now or datetime.now(timezone.utc)
    expires = issued + ttl
    claims: dict[str, Any] = {
        "iss": api_key,
        "sub": identity,
        "nbf": int(issued.timestamp()),
        "exp": int(expires.timestamp()),
        "video": {
            "room": room,
            "roomJoin": True,
            "canPublish": True,
            "canSubscribe": True,
            "canPublishData": False,
            "canPublishSources": ["microphone"],
        },
    }
    if name:
        claims["name"] = name
    return jwt.encode(claims, api_secret, algorithm="HS256"), expires


def verify_webhook(
    *, body: bytes, auth_header: str | None, api_key: str, api_secret: str
) -> dict[str, Any]:
    """Verify a LiveKit webhook and return the parsed event JSON."""
    if not auth_header:
        raise WebhookVerificationError("missing Authorization header")
    token = auth_header.removeprefix("Bearer ").strip()
    try:
        claims = jwt.decode(
            token,
            api_secret,
            algorithms=["HS256"],
            issuer=api_key,
            options={"require": ["iss", "exp"]},
        )
    except jwt.PyJWTError as exc:
        raise WebhookVerificationError(f"invalid token: {exc}") from exc
    claimed = claims.get("sha256")
    if not claimed:
        raise WebhookVerificationError("missing sha256 claim")
    try:
        claimed_digest = base64.b64decode(claimed, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise WebhookVerificationError("bad sha256 claim") from exc
    if not hmac.compare_digest(claimed_digest, hashlib.sha256(body).digest()):
        raise WebhookVerificationError("body hash mismatch")
    try:
        return json.loads(body)
    except ValueError as exc:
        raise WebhookVerificationError("body is not JSON") from exc


@dataclass(frozen=True)
class CallEvent:
    event: str
    identity: str | None
    at: datetime


def event_time(raw: Any, fallback: datetime) -> datetime:
    """LiveKit ``createdAt`` is unix seconds (int, or string in proto JSON)."""
    try:
        return datetime.fromtimestamp(int(raw), tz=timezone.utc)
    except (TypeError, ValueError, OverflowError, OSError):
        return fallback


_LEAVE_EVENTS = {"participant_left", "participant_connection_aborted"}


def _presence(
    events: list[CallEvent], identity: str, close: datetime
) -> list[tuple[datetime, datetime]]:
    intervals: list[tuple[datetime, datetime]] = []
    open_at: datetime | None = None
    for ev in events:
        if ev.at >= close:
            break
        # A lone visitor can empty the room and another can recreate it later.
        if ev.event == "room_finished":
            if open_at is not None:
                intervals.append((open_at, ev.at))
                open_at = None
            continue
        if ev.identity != identity:
            continue
        if ev.event == "participant_joined" and open_at is None:
            open_at = ev.at
        elif ev.event in _LEAVE_EVENTS and open_at is not None:
            intervals.append((open_at, ev.at))
            open_at = None
    if open_at is not None:
        intervals.append((open_at, close))
    return intervals


@dataclass(frozen=True)
class Attendance:
    ventor_present: bool
    listener_present: bool
    first_overlap: datetime | None
    seconds: int


def attendance(
    events: Iterable[CallEvent],
    *,
    ventor_identity: str,
    listener_identity: str,
    end: datetime,
    start: datetime | None = None,
) -> Attendance:
    """Count individual visits separately from shared time in [start, end)."""
    ordered = sorted(events, key=lambda e: e.at)

    def visits(identity: str) -> list[tuple[datetime, datetime]]:
        intervals = _presence(ordered, identity, end)
        if start is None:
            return intervals
        # A same-second join and leave is a visit but cannot prove shared time.
        return [(max(begin, start), stop) for begin, stop in intervals
                if begin >= start or stop > start]

    a, b = visits(ventor_identity), visits(listener_identity)
    total = 0.0
    first: datetime | None = None
    for a_start, a_end in a:
        for b_start, b_end in b:
            begin, stop = max(a_start, b_start), min(a_end, b_end)
            if stop > begin:
                total += (stop - begin).total_seconds()
                first = begin if first is None else min(first, begin)
    return Attendance(bool(a), bool(b), first, int(total))


def talk_seconds(
    events: Iterable[CallEvent],
    *,
    ventor_identity: str,
    listener_identity: str,
    end: datetime,
    cap_seconds: int,
    start: datetime | None = None,
) -> tuple[int, datetime | None]:
    result = attendance(events, ventor_identity=ventor_identity,
                        listener_identity=listener_identity, start=start, end=end)
    return min(result.seconds, cap_seconds), result.first_overlap


def both_present_since(
    events: Iterable[CallEvent], *, ventor_identity: str, listener_identity: str
) -> datetime | None:
    """Earliest moment both participants were in the room (open presence counts)."""
    return attendance(
        events, ventor_identity=ventor_identity, listener_identity=listener_identity,
        end=datetime.max.replace(tzinfo=timezone.utc),
    ).first_overlap
