"""Offline booking contract and calendar tests using the call API test harness."""

from datetime import date, datetime, time, timedelta, timezone
from io import StringIO
from uuid import uuid4
from zoneinfo import ZoneInfo

import pytest
from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory
from sqlalchemy import event
from sqlalchemy.dialects import postgresql

from app.api.v1.admin.deps import AdminPrincipal, get_current_admin
from app.api.v1.sessions import service
from app.api.v1.sessions.booking import _starts
from app.core.rate_limit import SlidingWindowRateLimiter
from app.db.base import Base
from app.models.admin import AdminUser
from app.models.auth import User
from app.models.availability import ListenerAvailabilitySettings, ListenerAvailabilitySlot
from app.models.enums import DayOfWeek, Gender, ProfileStatus, SessionStatus, UserRole
from app.models.lookups import Language
from app.models.profiles import ListenerProfile, VentorProfile
from app.models.sessions import Session, SessionPayment, SessionRating, SessionRequest
from tests.test_room_cleanup import START, _auth, client, db, settings

BOOK = "/v1/sessions"
REQUESTS = "/v1/listeners/me/session-requests"
VENTOR = "/v1/ventors/me/sessions"
SCHEDULE = "/v1/listeners/me/availability"
CALL = datetime(2026, 12, 24, 5, tzinfo=timezone.utc)
FEEDBACK = {"stars": 4, "felt_heard": True, "talk_again": True}


def _listener(db):
    listener = User(
        id=uuid4(), email=f"{uuid4()}@example.org", role=UserRole.listener, is_active=True,
        listener_profile=ListenerProfile(full_name="L", time_zone_id="Asia/Dubai",
                                         profile_status=ProfileStatus.approved),
    )
    db.add_all([
        listener,
        ListenerAvailabilitySettings(listener_id=listener.id, session_minutes=[],
                                     break_length_minutes=0, time_zone_id="Asia/Dubai"),
        ListenerAvailabilitySlot(listener_id=listener.id, day=DayOfWeek.thu,
                                 start_time=time(9), end_time=time(10)),
    ])
    db.commit()
    return listener


def _ventor(db):
    user = User(
        email=f"{uuid4()}@example.org", role=UserRole.ventor, is_active=True,
        ventor_profile=VentorProfile(nickname="V", gender=Gender.prefer_not_to_say),
    )
    db.add(user)
    db.commit()
    return user


@pytest.fixture
def users(db, settings):
    tables = (Language, ListenerAvailabilitySettings, ListenerAvailabilitySlot,
              SessionRequest, SessionRating)
    Base.metadata.create_all(db.get_bind(), tables=[t.__table__ for t in tables])
    db.add(Language(id="en", name_en="English", name_native="English",
                    name_ar="الإنجليزية", is_active=True))
    ventor, listener = _ventor(db), _listener(db)
    return _auth(settings, ventor.id), _auth(settings, listener.id, "listener"), listener


def _payload(listener, **overrides):
    return dict({
        "listener_id": str(listener.id), "duration_minutes": 30, "time_mode": "scheduled",
        "scheduled_at": "2026-12-24T09:00:00+04:00", "speech_language": "en",
    }, **overrides)


def _slots(listener, minutes=30):
    return f"/v1/listeners/{listener.id}/slots?date=2026-12-24&duration_minutes={minutes}"


def _request(client, users):
    ventor, listener, user = users
    response = client.post(BOOK, headers=ventor, json=_payload(user))
    assert response.status_code == 201, response.text
    data = response.json()["data"]
    assert data["status"] == "requested" and data["scheduled_at"] == "2026-12-24T05:00:00Z"
    assert data["payment"] is None and data["amount_paid"] == 0
    items = client.get(REQUESTS, headers=listener).json()["data"]["items"]
    assert len(items) == 1
    return data["id"], f"{REQUESTS}/{items[0]['id']}"


@pytest.mark.parametrize("bad", [
    {"time_mode": "nearest"}, {"time_mode": "instant"}, {"duration_minutes": 60},
    {"duration_minutes": 10}, {"call_mode": "video"}, {"voice_change_enabled": True},
    {"scheduled_at": None}, {"scheduled_at": "2026-12-24T05:00:00"},
    {"scheduled_at": START.isoformat()}, {"scheduled_at": "2025-12-24T05:00:00Z"},
    {"speech_language": "unknown"},
])
def test_invalid_bookings(client, users, db, bad):
    ventor, _, user = users
    response = client.post(BOOK, headers=ventor, json=_payload(user, **bad))
    assert response.status_code == 422 and response.json()["status"] == "failed"
    assert not db.query(SessionRequest).count()


@pytest.mark.parametrize("field,value", [
    ("profile_status", ProfileStatus.under_review), ("profile_status", ProfileStatus.rejected),
    ("deleted_at", START), ("is_active", False),
    ("suspended_until", datetime(2099, 1, 1, tzinfo=timezone.utc)),
])
def test_unavailable_listener(client, users, db, field, value):
    ventor, _, user = users
    setattr(user.listener_profile if field == "profile_status" else user, field, value)
    db.commit()
    assert client.get(_slots(user), headers=ventor).status_code == 404
    assert client.post(BOOK, headers=ventor, json=_payload(user)).status_code == 404


def test_slots_and_availability(client, users, db):
    ventor, listener, user = users
    assert client.get(_slots(user)).status_code == 401
    assert client.get(_slots(user), headers=listener).status_code == 403
    assert client.get(_slots(user, 60), headers=ventor).status_code == 422
    for minutes, count in [(15, 4), (30, 3), (45, 2)]:
        slots = client.get(_slots(user, minutes), headers=ventor).json()["data"]["slots"]
        assert slots == [{"scheduled_at": f"2026-12-24T05:{15*i:02d}:00Z",
                          "duration_minutes": minutes} for i in range(count)]
    for start in ("04:45", "05:01", "05:45", "06:00"):
        body = _payload(user, scheduled_at=f"2026-12-24T{start}:00Z")
        assert client.post(BOOK, headers=ventor, json=body).status_code == 409
    schedule = {
        "session_minutes": [15], "time_zone_id": "Asia/Dubai",
        "days": [{"day": "thu", "slots": [{"start": "09:00", "end": "10:00"}]}],
    }
    for bad in ({"session_minutes": [60]}, {"time_zone_id": "Bad/Zone"}):
        assert client.put(SCHEDULE, headers=listener, json=schedule | bad).status_code == 422
    assert client.put(SCHEDULE, headers=listener, json=schedule).status_code == 200
    assert not client.get(_slots(user), headers=ventor).json()["data"]["slots"]
    assert client.post(BOOK, headers=ventor, json=_payload(user)).status_code == 409
    assert client.post(BOOK, headers=ventor, json=_payload(user, duration_minutes=15)).status_code == 201
    slots = client.get(_slots(user, 15), headers=ventor).json()["data"]["slots"]
    assert [s["scheduled_at"][11:16] for s in slots] == ["05:30", "05:45"]


def test_legacy_lengths_and_recheck_after_calendar_change(client, users, db):
    ventor, listener, user = users
    settings_row = db.get(ListenerAvailabilitySettings, user.id)
    settings_row.session_minutes = [60]
    db.commit()
    assert client.get(SCHEDULE, headers=listener).json()["data"]["session_minutes"] == [60]
    assert not client.get(_slots(user), headers=ventor).json()["data"]["slots"]
    settings_row.session_minutes = [30, 45]
    db.commit()
    sid, req = _request(client, users)
    body = _payload(user, scheduled_at="2026-12-24T05:30:00Z")
    assert client.post(BOOK, headers=ventor, json=body).status_code == 201
    settings_row.break_length_minutes = 15
    db.commit()
    assert client.post(req + "/accept", headers=listener).status_code == 409
    assert client.post(f"{VENTOR}/{sid}/cancel", headers=ventor).status_code == 200
    slots = client.get(_slots(user, 30), headers=ventor).json()["data"]["slots"]
    assert not slots


def test_reservation_serializes_both_calendars(client, users, db, settings):
    ventor, _, user = users
    stranger = _auth(settings, _ventor(db).id)
    other = _listener(db)
    # SQLite ignores FOR UPDATE. Verify the actual ORM statements compiled for PostgreSQL.
    queries = []

    @event.listens_for(db, "do_orm_execute")
    def capture(execute):
        queries.append(str(execute.statement.compile(dialect=postgresql.dialect())))

    _request(client, users)
    locked = [q for q in queries if "FOR UPDATE" in q]
    assert "FROM ventor_profiles" in locked[0]
    assert "FROM listener_profiles JOIN users" in locked[1]
    busy = next(q for q in queries if "FROM sessions" in q and "sessions.status IN" in q)
    assert queries.index(locked[1]) < queries.index(busy)
    for auth, target in [(ventor, user), (stranger, user), (ventor, other)]:
        body = _payload(target, scheduled_at="2026-12-24T05:15:00Z")
        assert client.post(BOOK, headers=auth, json=body).status_code == 409
    assert db.query(Session).count() == db.query(SessionRequest).count() == 1
    body = _payload(user, scheduled_at="2026-12-24T05:30:00Z")
    assert client.post(BOOK, headers=stranger, json=body).status_code == 201


def test_accept_join_end_rating(client, users, db, monkeypatch):
    ventor, listener, user = users
    sid, req = _request(client, users)
    call = f"{BOOK}/{sid}"
    cancel = f"{VENTOR}/{sid}/cancel"
    assert client.post(call + "/join", headers=ventor).status_code == 409
    assert client.post(req + "/accept", headers=ventor).status_code == 403
    assert not db.query(SessionPayment).count()
    for status in ("requested", "upcoming"):
        result = client.get(VENTOR, params={"status": status}, headers=ventor)
        assert result.json()["data"]["items"][0]["id"] == sid
    for _ in range(2):
        result = client.post(req + "/accept", headers=listener)
        assert result.json()["data"] == {"session_id": sid, "status": "accepted"}
    assert db.query(SessionPayment).count() == db.query(Session).count() == 1
    detail = client.get(f"{VENTOR}/{sid}", headers=ventor).json()["data"]
    assert detail["status"] == "accepted" and detail["payment"]["amount_paid"] == 7.5
    assert client.post(BOOK, headers=ventor, json=_payload(user)).status_code == 409
    assert not client.get(REQUESTS, headers=listener).json()["data"]["items"]
    assert client.post(req + "/decline", headers=listener).status_code == 409
    assert client.post(call + "/end", headers=ventor).status_code == 409
    assert client.post(call + "/rating", headers=ventor, json={"stars": 5}).status_code == 409
    assert client.post(call + "/feedback", headers=listener, json=FEEDBACK).status_code == 409
    monkeypatch.setattr(service, "_utc_now", lambda: CALL)
    assert client.post(cancel, headers=ventor).status_code == 409
    assert client.post(call + "/join", headers=listener).status_code == 200
    assert client.post(cancel, headers=ventor).status_code == 409
    assert client.post(call + "/rating", headers=ventor, json={"stars": 5}).status_code == 409
    for _ in range(2):
        response = client.post(call + "/end", headers=ventor,
                               json={"ended_by": "listener", "duration_seconds": 700})
        assert response.status_code == 200
    row = db.query(Session).one()
    assert row.ended_by == "ventor" and row.actual_duration_seconds is None
    assert user.listener_profile.session_count == 1
    for code in (200, 409):
        assert client.post(call + "/rating", headers=ventor, json={"stars": 5}).status_code == code
        assert client.post(call + "/feedback", headers=listener, json=FEEDBACK).status_code == code


@pytest.mark.parametrize("action", ["decline", "cancel", "accept_cancel"])
def test_release_and_terminal_states(client, users, db, action):
    ventor, listener, user = users
    sid, req = _request(client, users)
    if action == "accept_cancel":
        assert client.post(req + "/accept", headers=listener).status_code == 200
    for _ in range(2):
        if action == "decline":
            assert client.post(req + "/decline", headers=listener).status_code == 200
        else:
            result = client.post(f"{VENTOR}/{sid}/cancel", headers=ventor)
            assert result.status_code == 200
            assert result.json()["data"]["refunded_to_balance"] == (7.5 if action == "accept_cancel" else 0)
    assert client.post(req + "/accept", headers=listener).status_code == 409
    assert client.post(f"{BOOK}/{sid}/end", headers=ventor).status_code == 409
    assert client.post(f"{BOOK}/{sid}/join", headers=ventor).status_code == 409
    assert db.query(Session).one().status == (SessionStatus.declined if action == "decline"
                                              else SessionStatus.cancelled)
    _request(client, users)


def test_recheck_decision(client, users, db, settings, monkeypatch):
    ventor, listener, user = users
    other = _auth(settings, _listener(db).id, "listener")
    sid, req = _request(client, users)
    for action in ("/accept", "/decline"):
        assert client.post(req + action, headers=other).status_code == 404
    user.listener_profile.profile_status = ProfileStatus.rejected
    db.commit()
    assert client.post(req + "/accept", headers=listener).status_code == 404
    user.listener_profile.profile_status = ProfileStatus.approved
    db.commit()
    assert client.put(SCHEDULE + "/days/thu", headers=listener, json={"slots": []}).status_code == 200
    assert client.post(req + "/accept", headers=listener).status_code == 409
    monkeypatch.setattr(service, "_utc_now", lambda: CALL)
    assert client.post(req + "/decline", headers=listener).status_code == 409
    assert not client.get(REQUESTS, headers=listener).json()["data"]["items"]
    assert not db.query(SessionPayment).count()


@pytest.mark.parametrize("status", [
    SessionStatus.live, SessionStatus.completed, SessionStatus.declined,
    SessionStatus.expired, SessionStatus.no_show,
])
def test_admin_and_ventor_cannot_cancel_other_states(client, users, db, status):
    ventor, _, _ = users
    sid, _ = _request(client, users)
    row = db.query(Session).one()
    row.status = status
    row.scheduled_at = datetime(2099, 1, 1, tzinfo=timezone.utc)
    db.commit()
    assert client.post(f"{VENTOR}/{sid}/cancel", headers=ventor).status_code == 409
    admin_path = f"/v1/admin/sessions/{sid}/cancel"
    assert client.post(admin_path, headers=ventor).status_code == 401
    client.app.dependency_overrides[get_current_admin] = lambda: AdminPrincipal(
        user=AdminUser(id=uuid4()), permissions={"sessions:write"}
    )
    assert client.post(admin_path).status_code == 409
    db.refresh(row)
    assert row.status == status


def test_booking_limits(client, users, monkeypatch):
    ventor, _, user = users
    for key in ("_slots_limiter", "_book_limiter"):
        monkeypatch.setattr(service, key, SlidingWindowRateLimiter(max_requests=1))
    assert client.get(_slots(user), headers=ventor).status_code == 200
    assert client.get(_slots(user), headers=ventor).status_code == 429
    _request(client, users)
    assert client.post(BOOK, headers=ventor, json=_payload(user)).status_code == 429


def test_local_calendar_handles_date_rollover_and_dst():
    window = ListenerAvailabilitySlot(day=DayOfWeek.sun, start_time=time(0), end_time=time(1))
    starts = _starts(date(2026, 3, 7), ZoneInfo("Asia/Dubai"), [window], timedelta(hours=1))
    assert starts == {datetime(2026, 3, 7, 20, tzinfo=timezone.utc)}
    window.start_time, window.end_time = time(2), time(3)
    assert not _starts(date(2026, 3, 8), ZoneInfo("America/New_York"), [window], timedelta(minutes=15))


def test_booking_migration_postgresql():
    scripts = ScriptDirectory.from_config(Config("alembic.ini"))
    rev = scripts.get_revision("035_scheduled_bookings")
    assert rev.down_revision == "034_room_close_at"
    sql = StringIO()
    context = MigrationContext.configure(
        dialect_name="postgresql", opts={"as_sql": True, "output_buffer": sql}
    )
    with Operations.context(context):
        rev.module.upgrade()
        rev.module.downgrade()
    assert "WHEN 'upcoming' THEN 'accepted'" in sql.getvalue()
    assert "WHEN 'missed' THEN 'no_show'" in sql.getvalue()
    assert "INSERT INTO sessions" in sql.getvalue()
    assert "WHEN 'accepted' THEN 'upcoming'" in sql.getvalue()
