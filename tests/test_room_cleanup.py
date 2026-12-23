"""Exercise the join API, deadline scan and signed webhooks without external services."""

import asyncio
import json
from datetime import datetime, timedelta, timezone
from io import StringIO
from secrets import token_hex
from threading import Event
from uuid import uuid4

import httpx
import jwt
import pytest
from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.api.v1.sessions import deadlines, room_cleanup, service
from app.core.config import Settings, get_settings
from app.core.rate_limit import SlidingWindowRateLimiter
from app.core.security import create_access_token
from app.db.base import Base
from app.db.session import get_db
from app.main import create_app
from app.models.auth import User
from app.models.enums import CallMode, Gender, ProfileStatus, SessionStatus, SessionTimeMode, UserRole
from app.models.profiles import ListenerProfile, VentorProfile
from app.models.sessions import Session, SessionCallEvent, SessionListenerFeedback, SessionPayment
from tests.test_livekit import KEY, SECRET, _signed

START = datetime(2026, 12, 23, 10, tzinfo=timezone.utc)
CUTOFF = START + timedelta(minutes=15, seconds=30)


@compiles(ARRAY, "sqlite")
@compiles(JSONB, "sqlite")
def _sqlite_json(element, compiler, **kwargs):
    return "JSON"


@pytest.fixture
def settings(tmp_path, monkeypatch):
    config = Settings(
        static_dir=str(tmp_path / "static"), secret_key=token_hex(32),
        livekit_url="wss://example.invalid", livekit_api_key=KEY, livekit_api_secret=SECRET,
    )
    monkeypatch.setattr("app.main.get_settings", lambda: config)
    return config


@pytest.fixture
def db(monkeypatch):
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    models = (Session, SessionCallEvent, User, ListenerProfile, VentorProfile,
              SessionListenerFeedback, SessionPayment)
    Base.metadata.create_all(engine, tables=[model.__table__ for model in models])
    factory = sessionmaker(engine, autoflush=False)
    monkeypatch.setattr(room_cleanup, "SessionLocal", factory)
    monkeypatch.setattr(deadlines, "SessionLocal", factory)
    with factory() as db:
        yield db
    engine.dispose()


@pytest.fixture
def booking(db):
    row = Session(
        ventor_id=uuid4(), listener_id=uuid4(), status=SessionStatus.accepted,
        scheduled_at=START, time_mode=SessionTimeMode.scheduled, duration_minutes=15,
        call_mode=CallMode.voice, speech_language="en", call_channel_id="venting-test",
    )
    db.add_all([
        row,
        User(id=row.ventor_id, role=UserRole.ventor, email="v@example.org", is_active=True,
             ventor_profile=VentorProfile(nickname="V", gender=Gender.prefer_not_to_say)),
        User(id=row.listener_id, role=UserRole.listener, email="l@example.org", is_active=True,
             listener_profile=ListenerProfile(full_name="L", time_zone_id="Asia/Dubai",
                                              profile_status=ProfileStatus.approved)),
    ])
    db.commit()
    return row


@pytest.fixture
def client(db, settings, monkeypatch):
    monkeypatch.setattr(service, "_utc_now", lambda: START)
    app = create_app()
    app.dependency_overrides[get_settings] = lambda: settings
    app.dependency_overrides[get_db] = lambda: db
    # Drive scans explicitly with a frozen clock. Lifespan is tested separately.
    return TestClient(app)


def _auth(settings, user_id, role="ventor"):
    token = create_access_token(user_id=user_id, role=role, settings=settings)
    return {"Authorization": f"Bearer {token}"}


def _scan(settings, handler, now=CUTOFF):
    async def scan():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            await room_cleanup.close_due_rooms(settings, client, now)

    asyncio.run(scan())


@pytest.mark.parametrize("minutes", [15, 30, 45])
def test_join_window_and_reconnect(db, booking, settings, client, monkeypatch, minutes):
    booking.duration_minutes = minutes
    db.commit()
    path = f"/v1/sessions/{booking.id}/join"
    ventor = _auth(settings, booking.ventor_id)
    listener = _auth(settings, booking.listener_id, "listener")
    cutoff = START + timedelta(minutes=minutes, seconds=30)

    def can_join():
        response = client.get("/v1/listeners/me/sessions", headers=listener)
        return response.json()["data"]["items"][0]["can_join_now"]

    assert client.post(path).status_code == 401
    monkeypatch.setattr(service, "_utc_now", lambda: START - timedelta(seconds=1))
    assert not can_join()
    assert client.post(path, headers=ventor).status_code == 409
    assert booking.room_close_at is None
    for now, headers in [(START, listener), (cutoff - timedelta(seconds=1), ventor)]:
        monkeypatch.setattr(service, "_utc_now", lambda: now)
        assert can_join()
        result = client.post(path, headers=headers)
        assert result.status_code == 200, result.text
        data = result.json()["data"]
        claims = jwt.decode(data["call_token"], SECRET, algorithms=["HS256"],
                            options={"verify_exp": False, "verify_nbf": False})
        assert claims["exp"] == cutoff.timestamp()
        assert datetime.fromisoformat(data["expires_at"]) == cutoff
        assert data["max_duration_seconds"] == minutes * 60
        assert booking.room_close_at.replace(tzinfo=timezone.utc) == cutoff
    monkeypatch.setattr(service, "_utc_now", lambda: cutoff)
    assert not can_join()
    denied = client.post(path, headers=ventor)
    assert denied.status_code == 409
    assert denied.json()["error"]["code"] == 409


def test_join_throttled(client, booking, settings, monkeypatch):
    monkeypatch.setattr(service, "_join_limiter", SlidingWindowRateLimiter(max_requests=1))
    path = f"/v1/sessions/{booking.id}/join"
    headers = _auth(settings, booking.ventor_id)
    assert client.post(path, headers=headers).status_code == 200
    assert client.post(path, headers=headers).status_code == 429


@pytest.mark.parametrize("client_ends", [False, True])
def test_force_close_once_and_finish_from_webhook(db, booking, settings, client, client_ends):
    path = f"/v1/sessions/{booking.id}"
    auth = _auth(settings, booking.ventor_id)
    assert client.post(path + "/join", headers=auth).status_code == 200

    def webhook(event, identity, at):
        body = json.dumps({
            "id": f"{event}-{identity}", "event": event, "createdAt": int(at.timestamp()),
            "room": {"name": booking.call_channel_id}, "participant": {"identity": str(identity)},
        }).encode()
        response = client.post("/v1/webhooks/livekit", content=body, headers={"Authorization": _signed(body)})
        assert response.status_code == 200

    webhook("participant_joined", booking.ventor_id, START)
    webhook("participant_joined", booking.listener_id, START + timedelta(seconds=10))
    if client_ends:
        assert client.post(path + "/end", headers=auth).status_code == 200

    requests = []

    def delete(request):
        requests.append(request)
        return httpx.Response(200, json={})

    _scan(settings, delete, CUTOFF - timedelta(microseconds=1))
    assert not requests
    _scan(settings, delete)
    _scan(settings, delete)
    assert len(requests) == 1
    request = requests[0]
    assert request.method == "POST"
    assert str(request.url) == "https://example.invalid/twirp/livekit.RoomService/DeleteRoom"
    assert json.loads(request.content) == {"room": booking.call_channel_id}
    token = request.headers["authorization"].removeprefix("Bearer ")
    claims = jwt.decode(token, SECRET, algorithms=["HS256"], issuer=KEY)
    assert claims["video"] == {"roomCreate": True}
    assert claims["exp"] - claims["nbf"] == 60
    db.refresh(booking)
    assert booking.room_close_at is None
    assert booking.status == (SessionStatus.completed if client_ends else SessionStatus.live)
    webhook("room_finished", None, CUTOFF)
    webhook("room_finished", None, CUTOFF)
    assert booking.status == SessionStatus.completed
    assert booking.actual_duration_seconds == 900
    assert db.get(ListenerProfile, booking.listener_id).session_count == 1
    assert db.get(VentorProfile, booking.ventor_id).completed_sessions_count == 1


@pytest.mark.parametrize("failure", ["timeout", 401, 404, 429, 503])
def test_failure_retries_and_absent_room_succeeds(db, booking, settings, caplog, failure):
    booking.status = SessionStatus.live
    booking.room_close_at = CUTOFF
    db.commit()
    attempts = []

    def delete(request):
        attempts.append(request)
        if len(attempts) == 1:
            if failure == "timeout":
                raise httpx.ReadTimeout(SECRET)
            return httpx.Response(failure, text=SECRET)
        return httpx.Response(404, json={"code": "not_found"})

    _scan(settings, delete)
    db.refresh(booking)
    assert booking.room_close_at is not None
    assert SECRET not in caplog.text
    _scan(settings, delete)
    _scan(settings, delete)
    db.refresh(booking)
    assert len(attempts) == 2
    assert booking.room_close_at is None
    assert booking.actual_duration_seconds is None


def test_recreated_room_survives_stale_delete_ack(db, booking, settings, client, monkeypatch):
    path = f"/v1/sessions/{booking.id}/join"
    auth = _auth(settings, booking.ventor_id)
    assert client.post(path, headers=auth).status_code == 200
    old_job, = room_cleanup._due_rooms(CUTOFF)
    now = CUTOFF + timedelta(seconds=1)
    monkeypatch.setattr(service, "_utc_now", lambda: now)
    service.record_livekit_event(db, {
        "id": "late-join", "event": "participant_joined",
        "room": {"name": booking.call_channel_id},
        "participant": {"identity": str(booking.ventor_id)},
    })
    room_cleanup._clear_deadline(*old_job)
    assert len(room_cleanup._due_rooms(now)) == 1
    assert client.post(path, headers=auth).status_code == 409
    _scan(settings, lambda request: httpx.Response(200, json={}), now)
    assert not room_cleanup._due_rooms(now)


def test_postgres_migration_offline():
    scripts = ScriptDirectory.from_config(Config("alembic.ini"))
    revision = scripts.get_revision("034_room_close_at")
    assert revision.down_revision == "033_session_call_events"
    sql = StringIO()
    context = MigrationContext.configure(
        dialect_name="postgresql", opts={"as_sql": True, "output_buffer": sql}
    )
    with Operations.context(context):
        revision.module.upgrade()
        revision.module.downgrade()
    assert "ADD COLUMN room_close_at TIMESTAMP WITH TIME ZONE" in sql.getvalue()
    assert "WHERE status = 'live' AND call_channel_id IS NOT NULL" in sql.getvalue()
    assert "WHERE room_close_at IS NOT NULL" in sql.getvalue()
    assert "DROP COLUMN room_close_at" in sql.getvalue()


def test_lifespan_scans_on_startup_and_retries_after_db_error(settings, monkeypatch):
    recovered = Event()
    attempts = []

    async def scan(config, client, now):
        attempts.append(config)
        if len(attempts) == 1:
            raise RuntimeError("database unavailable")
        recovered.set()

    monkeypatch.setattr(deadlines, "scan_bookings", lambda now: None)
    monkeypatch.setattr(room_cleanup, "close_due_rooms", scan)
    monkeypatch.setattr(room_cleanup, "POLL_SECONDS", 0.01)
    with TestClient(create_app()):
        assert recovered.wait(timeout=3)
    assert attempts[0] is settings
    settings.livekit_api_key = ""
    attempts.clear()
    with TestClient(create_app()):
        pass
    assert not attempts
