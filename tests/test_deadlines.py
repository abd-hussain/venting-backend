"""Scheduled booking scans, signed attendance and API-visible outcomes."""

from datetime import timedelta, timezone
from io import StringIO
from threading import Event
from uuid import uuid4

import pytest
from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory
from fastapi.testclient import TestClient
from sqlalchemy import event
from sqlalchemy.dialects import postgresql

from app.api.v1.sessions import deadlines, service
from app.main import create_app
from app.models.enums import PaymentStatus, SessionRequestStatus, SessionStatus
from app.models.profiles import ListenerProfile, VentorProfile
from app.models.sessions import Session, SessionCallEvent, SessionPayment, SessionRequest
from app.services.livekit import CallEvent, attendance
from tests.test_booking import BOOK, CALL, VENTOR, _request, _webhook, users
from tests.test_room_cleanup import CUTOFF, START, _auth, booking, client, db, settings


def test_expiry_at_start_is_atomic_and_repeatable(client, users, db):
    ventor, listener, _ = users
    sid, request = _request(client, users)
    deadlines.scan_bookings(CALL - timedelta(microseconds=1))
    assert db.query(Session).one().status == SessionStatus.requested
    assert db.query(SessionRequest).one().status == SessionRequestStatus.requested

    def fail_write(conn, cursor, statement, params, context, many):
        if statement.startswith("UPDATE sessions SET"):
            raise RuntimeError("failed session write")

    event.listen(db.get_bind(), "before_cursor_execute", fail_write)
    with pytest.raises(RuntimeError, match="failed session write"):
        deadlines.scan_bookings(CALL)
    event.remove(db.get_bind(), "before_cursor_execute", fail_write)
    db.expire_all()
    assert db.query(SessionRequest).one().status == SessionRequestStatus.requested

    for now in (CALL, CALL + timedelta(days=1)):
        deadlines.scan_bookings(now)
        db.expire_all()
        assert db.query(SessionRequest).one().status == SessionRequestStatus.expired
        assert db.query(Session).one().status == SessionStatus.expired
        assert client.get(f"{VENTOR}/{sid}", headers=ventor).json()["data"]["status"] == "expired"
        assert client.post(request + "/accept", headers=listener).status_code == 409
        assert client.post(request + "/decline", headers=listener).status_code == 409
        assert client.post(f"{BOOK}/{sid}/join", headers=ventor).status_code == 409
        assert not db.query(SessionPayment).count()


@pytest.mark.parametrize("visitor,absent", [
    (None, (True, True)), ("token_only", (True, True)),
    ("ventor", (False, True)), ("listener", (True, False)), ("separate", (False, False)),
])
def test_no_show_at_join_cutoff(client, db, users, monkeypatch, visitor, absent):
    ventor, listener, _ = users
    sid, request = _request(client, users)
    assert client.post(request + "/accept", headers=listener).status_code == 200
    row = db.query(Session).one()
    assert row.missed_by_listener is False and row.missed_by_ventor is None
    monkeypatch.setattr(service, "_utc_now", lambda: CALL)
    path = f"{BOOK}/{sid}"
    if visitor:
        for auth in (listener, ventor):
            assert client.post(path + "/join", headers=auth).status_code == 200
        _webhook(client, row, "participant_joined", CALL, uuid4())
        _webhook(client, row, "participant_connection_aborted", CALL, row.listener_id)
    if visitor in ("ventor", "separate"):
        _webhook(client, row, "participant_joined", CALL, row.ventor_id)
        _webhook(client, row, "room_finished", CALL + timedelta(seconds=30))
    if visitor in ("listener", "separate"):
        _webhook(client, row, "participant_joined", CALL + timedelta(minutes=2), row.listener_id)

    cutoff = CALL + timedelta(minutes=30, seconds=30)
    deadlines.scan_bookings(cutoff - timedelta(microseconds=1))
    db.refresh(row)
    assert row.status == (SessionStatus.live if visitor else SessionStatus.accepted)
    for now in (cutoff, cutoff + timedelta(days=2)):
        deadlines.scan_bookings(now)
        db.refresh(row)
        assert row.status == SessionStatus.no_show
        assert (row.missed_by_ventor, row.missed_by_listener) == absent
        assert row.ended_at.replace(tzinfo=timezone.utc) == cutoff
        assert row.started_at is None and row.actual_duration_seconds == 0
        assert db.query(SessionRequest).one().status == SessionRequestStatus.accepted
        payment = db.query(SessionPayment).one()
        assert payment.status == PaymentStatus.paid and payment.refunded_amount == 0
        assert db.get(VentorProfile, row.ventor_id).points_balance == 0
        assert db.get(ListenerProfile, row.listener_id).session_count == 0
        assert client.get(f"{VENTOR}/{sid}", headers=ventor).json()["data"]["status"] == "no_show"
        listener_absent = absent[1]
        sessions = "/v1/listeners/me/sessions"
        history = client.get(sessions + "?filter=history", headers=listener).json()["data"]
        item, = history["items"]
        assert item["id"] == sid and item["status_label"] == "no_show"
        assert item["is_missed"] is listener_absent and not item["can_join_now"]
        missed = client.get(sessions + "?filter=missed", headers=listener).json()["data"]
        assert missed["items"] == ([item] if listener_absent else [])
        stats = client.get("/v1/listeners/me/session-stats", headers=listener).json()["data"]
        assert stats["missed_count"] == missed["total"] == int(listener_absent)
        assert client.post(path + "/join", headers=ventor).status_code == 409
        assert client.post(path + "/end", headers=listener).status_code == 409
        assert client.post(path + "/rating", headers=ventor, json={"stars": 5}).status_code == 409


@pytest.mark.parametrize("status,expected", [
    (SessionStatus.no_show, True), (SessionStatus.expired, False),
])
def test_unassessed_listener_history(client, users, db, status, expected):
    _, _, listener = users
    _request(client, users)
    row = db.query(Session).one()
    row.status = status
    row.missed_by_listener = False
    row.missed_by_ventor = None
    db.commit()

    history = service.list_listener_sessions(db, listener, filter_name="history")
    assert history.items[0].is_missed is expected
    missed = service.list_listener_sessions(db, listener, filter_name="missed")
    assert missed.total == service.session_stats(db, listener).missed_count == int(expected)


def test_late_signed_events_correct_absence_once(client, db, booking, settings, monkeypatch):
    path = f"{BOOK}/{booking.id}/join"
    headers = _auth(settings, booking.ventor_id)
    assert client.post(path, headers=headers).status_code == 200
    monkeypatch.setattr(service, "_utc_now", lambda: CUTOFF + timedelta(seconds=60))
    deadlines.scan_bookings(CUTOFF)
    db.refresh(booking)
    assert booking.missed_by_ventor and booking.missed_by_listener
    _webhook(client, booking, "participant_joined", CUTOFF, booking.listener_id)
    assert booking.missed_by_listener
    _webhook(client, booking, "room_finished", CUTOFF)
    _webhook(client, booking, "participant_joined", START, booking.listener_id)
    assert booking.missed_by_ventor and not booking.missed_by_listener
    _webhook(client, booking, "participant_joined", START + timedelta(seconds=60), booking.ventor_id)
    _webhook(client, booking, "room_finished", CUTOFF)
    deadlines.scan_bookings(CUTOFF + timedelta(hours=2))
    db.refresh(booking)
    assert booking.status == SessionStatus.completed
    assert booking.missed_by_ventor is None and not booking.missed_by_listener
    assert booking.actual_duration_seconds == 870
    assert db.get(ListenerProfile, booking.listener_id).session_count == 1
    assert db.get(VentorProfile, booking.ventor_id).completed_sessions_count == 1
    assert client.post(path, headers=headers).status_code == 409


def test_overlap_without_finish_is_not_a_no_show(db, booking):
    booking.status = SessionStatus.live
    for identity in (booking.listener_id, booking.ventor_id):
        db.add(SessionCallEvent(
            session_id=booking.id, provider_event_id=str(uuid4()), identity=str(identity),
            event="participant_joined", occurred_at=START,
        ))
    db.commit()
    deadlines.scan_bookings(CUTOFF)
    deadlines.scan_bookings(CUTOFF)
    db.refresh(booking)
    assert booking.status == SessionStatus.live
    assert booking.started_at.replace(tzinfo=timezone.utc) == START
    assert booking.missed_by_ventor is None


def test_recreated_room_cannot_extend_a_completed_call(client, db, booking, settings):
    path = f"{BOOK}/{booking.id}/join"
    assert client.post(path, headers=_auth(settings, booking.ventor_id)).status_code == 200
    _webhook(client, booking, "participant_joined", START, booking.ventor_id)
    _webhook(client, booking, "room_finished", START + timedelta(seconds=20))
    for offset in (30, 60):
        at = START + timedelta(seconds=offset)
        for identity in (booking.ventor_id, booking.listener_id):
            _webhook(client, booking, "participant_joined", at, identity)
        _webhook(client, booking, "room_finished", at + timedelta(seconds=10))
    deadlines.scan_bookings(CUTOFF)
    db.refresh(booking)
    assert booking.status == SessionStatus.completed
    assert booking.actual_duration_seconds == 10
    assert booking.ended_at.replace(tzinfo=timezone.utc) == START + timedelta(seconds=40)
    assert db.get(ListenerProfile, booking.listener_id).session_count == 1


@pytest.mark.parametrize("status", [
    SessionStatus.completed, SessionStatus.cancelled, SessionStatus.declined,
    SessionStatus.expired, SessionStatus.no_show,
])
def test_preserves_terminal_history(db, booking, status):
    booking.status = status
    db.commit()
    deadlines.scan_bookings(CUTOFF)
    db.refresh(booking)
    assert booking.status == status and booking.missed_by_ventor is None


def test_only_presence_inside_booking_counts():
    events = [
        CallEvent("participant_joined", "v", START - timedelta(minutes=3)),
        CallEvent("participant_left", "v", START),
        CallEvent("participant_joined", "l", START - timedelta(minutes=1)),
        CallEvent("participant_joined", "v", CUTOFF),
    ]
    result = attendance(reversed(events), ventor_identity="v", listener_identity="l",
                        start=START, end=CUTOFF)
    assert result.listener_present and not result.ventor_present
    assert result.seconds == 0 and result.first_overlap is None


def test_scan_retries_without_livekit(settings, monkeypatch):
    settings.livekit_api_key = ""
    recovered = Event()
    attempts = []

    def scan(now):
        attempts.append(now)
        if len(attempts) == 1:
            raise RuntimeError("database unavailable")
        recovered.set()

    monkeypatch.setattr(deadlines, "scan_bookings", scan)
    monkeypatch.setattr(deadlines, "POLL_SECONDS", 0.01)
    with TestClient(create_app()):
        assert recovered.wait(timeout=3)


def test_postgres_lock_and_migration(db):
    queries = []

    @event.listens_for(deadlines.SessionLocal, "do_orm_execute")
    def capture(execute):
        queries.append(str(execute.statement.compile(dialect=postgresql.dialect())))

    deadlines.scan_bookings(CUTOFF)
    assert "FOR UPDATE SKIP LOCKED" in queries[0]
    rev = ScriptDirectory.from_config(Config("alembic.ini")).get_revision("036_session_attendance")
    assert rev.down_revision == "035_scheduled_bookings"
    sql = StringIO()
    context = MigrationContext.configure(
        dialect_name="postgresql", opts={"as_sql": True, "output_buffer": sql}
    )
    with Operations.context(context):
        rev.module.upgrade()
        rev.module.downgrade()
    assert "ADD COLUMN missed_by_ventor BOOLEAN" in sql.getvalue()
    assert "ON sessions (status, scheduled_at)" in sql.getvalue()
    assert "DROP COLUMN missed_by_ventor" in sql.getvalue()
