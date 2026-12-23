"""Shared calendar rules for slot discovery, booking and acceptance."""

from datetime import date, datetime, time, timedelta, timezone
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import func, or_
from sqlalchemy.orm import Session

from app.core.errors import conflict, forbidden, not_found, validation_error
from app.models.auth import User
from app.models.availability import ListenerAvailabilitySettings, ListenerAvailabilitySlot
from app.models.enums import DayOfWeek, ProfileStatus, SessionRequestStatus, SessionStatus, UserRole
from app.models.profiles import ListenerProfile, VentorProfile
from app.models.sessions import Session as Booking, SessionRequest

BLOCKS = (15, 30, 45)
STEP = timedelta(minutes=15)
RESERVED = (SessionStatus.requested, SessionStatus.accepted, SessionStatus.live)


def eligible_listener(db: Session, listener_id: UUID, *, lock: bool = False) -> ListenerProfile:
    query = db.query(ListenerProfile).join(User, User.id == ListenerProfile.user_id).filter(
        User.id == listener_id,
        User.role == UserRole.listener,
        User.is_active.is_(True),
        User.deleted_at.is_(None),
        or_(User.suspended_until.is_(None), User.suspended_until <= func.now()),
        ListenerProfile.profile_status == ProfileStatus.approved,
    )
    if lock:
        query = query.with_for_update().populate_existing()
    listener = query.one_or_none()
    if listener is None:
        raise not_found("Listener")
    return listener


def lock_calendars(db: Session, ventor_id: UUID, listener_id: UUID) -> ListenerProfile:
    # Always take the same locks in the same order, even for an empty calendar.
    # Under READ COMMITTED the subsequent conflict query sees the previous commit.
    if db.get(VentorProfile, ventor_id, with_for_update=True) is None:
        raise forbidden()
    return eligible_listener(db, listener_id, lock=True)


def _starts(day: date, zone: ZoneInfo, windows: list[ListenerAvailabilitySlot],
            duration: timedelta) -> set[datetime]:
    starts = set()
    # A UTC date may contain parts of the previous or next local date.
    for offset in (-1, 0, 1):
        local_day = day + timedelta(days=offset)
        weekday = tuple(DayOfWeek)[local_day.weekday()]
        for window in windows:
            if window.day != weekday:
                continue
            local = datetime.combine(local_day, window.start_time)
            end = datetime.combine(local_day, window.end_time)
            while local + duration <= end:
                for fold in (0, 1):
                    start = local.replace(tzinfo=zone, fold=fold).astimezone(timezone.utc)
                    if start.date() != day:
                        continue
                    # Exclude nonexistent local times and blocks crossing a clock change.
                    if (start.astimezone(zone).replace(tzinfo=None) == local
                            and (start + duration).astimezone(zone).replace(tzinfo=None)
                            == local + duration):
                        starts.add(start)
                local += STEP
    return starts


def available_starts(
    db: Session, listener: ListenerProfile, ventor_id: UUID, day: date,
    minutes: int, now: datetime, *, exclude: UUID | None = None,
) -> list[datetime]:
    if minutes not in BLOCKS or day.year in (1, 9999):
        raise validation_error("Invalid booking date or duration", ar="تاريخ أو مدة الحجز غير صالحين")
    settings = db.get(ListenerAvailabilitySettings, listener.user_id)
    schedule = settings or listener
    lengths = settings.session_minutes if settings else None
    if lengths is None:
        lengths = [schedule.session_length_minutes]
    if lengths and minutes not in lengths:
        return []
    try:
        zone = ZoneInfo(schedule.time_zone_id)
    except (ValueError, ZoneInfoNotFoundError):
        return []  # Fail closed on an invalid legacy zone.
    duration = timedelta(minutes=minutes)
    gap = timedelta(minutes=schedule.break_length_minutes)
    windows = db.query(ListenerAvailabilitySlot).filter_by(listener_id=listener.user_id).all()
    starts = {s for s in _starts(day, zone, windows, duration) if s > now}
    if not starts:
        return []

    # The old booking API allowed up to 120 minutes. Include those reservations.
    midnight = datetime.combine(day, time.min, timezone.utc)
    busy = db.query(Booking.listener_id, Booking.scheduled_at, Booking.duration_minutes).filter(
        or_(Booking.listener_id == listener.user_id, Booking.ventor_id == ventor_id),
        Booking.status.in_(RESERVED),
        Booking.scheduled_at >= midnight - timedelta(minutes=120) - gap,
        Booking.scheduled_at < midnight + timedelta(days=1) + duration + gap,
        or_(Booking.status != SessionStatus.requested, Booking.scheduled_at > now),
    )
    if exclude is not None:
        busy = busy.filter(Booking.id != exclude)
    for other_listener, scheduled_at, length in busy:
        before = scheduled_at if scheduled_at.tzinfo else scheduled_at.replace(tzinfo=timezone.utc)
        after = before + timedelta(minutes=length)
        pause = gap if other_listener == listener.user_id else timedelta()
        starts = {s for s in starts if s + duration + pause <= before or s >= after + pause}
    return sorted(starts)


def require_slot(db: Session, listener: ListenerProfile, ventor_id: UUID,
                 start: datetime, minutes: int, now: datetime, *, exclude: UUID | None = None) -> None:
    if start not in available_starts(db, listener, ventor_id, start.date(), minutes, now, exclude=exclude):
        raise conflict("Slot is unavailable", ar="الموعد غير متاح")


def cancel_booking(db: Session, session: Booking, now: datetime, reason: str | None) -> None:
    start = session.scheduled_at
    if start and start.tzinfo is None:
        start = start.replace(tzinfo=timezone.utc)
    if (session.status not in (SessionStatus.requested, SessionStatus.accepted)
            or start is None or start <= now):
        raise conflict("Session cannot be cancelled", ar="لا يمكن إلغاء الجلسة")
    if session.request_id:
        request = db.get(SessionRequest, session.request_id)
        if request:
            request.status = SessionRequestStatus.cancelled
    session.status = SessionStatus.cancelled
    session.cancelled_at = now
    session.cancel_reason = reason
