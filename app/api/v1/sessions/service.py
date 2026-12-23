"""Sessions business logic — booking, join, feedback."""

from __future__ import annotations

import secrets
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from uuid import UUID

from sqlalchemy import and_, func, or_
from sqlalchemy.orm import Session

from app.api.v1.catalogs.service import assert_active_language
from app.api.v1.sessions.booking import (
    available_starts,
    cancel_booking,
    eligible_listener,
    lock_calendars,
    require_slot,
)
from app.api.v1.sessions.schemas import (
    BookableSlot,
    BookableSlotsResponse,
    AcceptRequestResponse,
    BookSessionRequest,
    CancelSessionRequest,
    CancelSessionResponse,
    EndSessionRequest,
    EndSessionResponse,
    FeedbackRequest,
    JoinCallResponse,
    ListenerSessionItem,
    ListenerSessionsResponse,
    OkResponse,
    PaymentInfo,
    RatingRequest,
    RatingResponse,
    ReportRequest,
    ReportResponse,
    SessionRequestItem,
    SessionRequestsResponse,
    SessionStatsResponse,
    VentorBookedSession,
    VentorSessionsResponse,
)
from app.core.config import Settings
from app.core.errors import (
    call_service_unavailable,
    conflict,
    forbidden,
    not_found,
    offer_expired,
    rate_limited,
    validation_error,
)
from app.core.pagination import clamp_page
from app.core.rate_limit import SlidingWindowRateLimiter
from app.models.auth import User
from app.models.enums import (
    CallMode,
    PaymentStatus,
    ReportReason,
    ReportedRole,
    SessionRequestStatus,
    SessionStatus,
    SessionTimeMode,
    UserRole,
)
from app.models.profiles import ListenerProfile, VentorProfile
from app.models.promo import PromoCode, PromoRedemption
from app.models.rewards import RewardOffer
from app.services import livekit
from app.services.reward_offers import is_offer_expired
from app.models.sessions import (
    Session as VentingSession,
)
from app.models.sessions import (
    SessionCallEvent,
    SessionListenerFeedback,
    SessionPayment,
    SessionRating,
    SessionReport,
    SessionRequest,
)

VOICE_CHANGE_FEE = Decimal("1.00")
ROOM_GRACE = timedelta(seconds=30)
_join_limiter = SlidingWindowRateLimiter(max_requests=30)
_book_limiter = SlidingWindowRateLimiter(max_requests=30)
_slots_limiter = SlidingWindowRateLimiter(max_requests=60)

# No-shows predating migration 036 retain their original Listener classification.
_LISTENER_MISSED = and_(
    VentingSession.status == SessionStatus.no_show,
    or_(VentingSession.missed_by_listener.is_(True), VentingSession.missed_by_ventor.is_(None)),
)


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _iso(value: datetime | None) -> str | None:
    if value is None:
        return None
    return _as_utc(value).isoformat().replace("+00:00", "Z")


def _payment_for(db: Session, session_id: UUID) -> SessionPayment | None:
    return (
        db.query(SessionPayment)
        .filter(SessionPayment.session_id == session_id)
        .one_or_none()
    )


def bookable_slots(
    db: Session, ventor: User, listener_id: UUID, day: date, minutes: int
) -> BookableSlotsResponse:
    if not _slots_limiter.allow(str(ventor.id)):
        raise rate_limited()
    listener = eligible_listener(db, listener_id)
    starts = available_starts(db, listener, ventor.id, day, minutes, _utc_now())
    return BookableSlotsResponse(slots=[
        BookableSlot(scheduled_at=_iso(start), duration_minutes=minutes) for start in starts
    ])


def _ventor_avg_rating(db: Session, ventor_id: UUID) -> float | None:
    value = (
        db.query(func.avg(SessionListenerFeedback.stars))
        .filter(SessionListenerFeedback.ventor_id == ventor_id)
        .scalar()
    )
    if value is None:
        return None
    return round(float(value), 1)


def _booked_session(
    db: Session,
    session: VentingSession,
    *,
    include_payment: bool = False,
) -> VentorBookedSession:
    listener = db.get(ListenerProfile, session.listener_id)
    payment = _payment_for(db, session.id)
    amount = float(payment.amount_paid) if payment else 0.0
    refunded = float(payment.refunded_amount) if payment and payment.refunded_amount else None
    payload = VentorBookedSession(
        id=str(session.id),
        listener_id=str(session.listener_id),
        listener_name=listener.full_name if listener else "Listener",
        listener_avatar_url=listener.avatar_url if listener else None,
        duration_minutes=session.duration_minutes,
        status=session.status.value,
        call_mode=session.call_mode.value,
        speech_language=session.speech_language,
        amount_paid=amount,
        voice_change_enabled=session.voice_change_enabled,
        scheduled_at=_iso(session.scheduled_at),
        refunded_to_balance=refunded if refunded else None,
    )
    if include_payment and payment is not None:
        payload.payment = PaymentInfo(
            amount_paid=float(payment.amount_paid),
            currency=payment.currency,
            voice_change_fee=float(payment.voice_change_fee),
            discount_amount=float(payment.discount_amount),
        )
    return payload


def _quote_price(
    listener: ListenerProfile,
    *,
    duration_minutes: int,
    voice_change_enabled: bool,
    promo: PromoCode | None,
    offer: RewardOffer | None,
) -> tuple[Decimal, Decimal, Decimal]:
    base = Decimal(listener.rate_per_minute) * Decimal(duration_minutes)
    voice_fee = VOICE_CHANGE_FEE if voice_change_enabled else Decimal("0")
    discount = Decimal("0")
    if promo is not None:
        if promo.percent_off:
            discount += (base * Decimal(promo.percent_off) / Decimal(100)).quantize(Decimal("0.01"))
        if promo.fixed_amount:
            discount += Decimal(promo.fixed_amount)
    if offer is not None and offer.percent_off:
        discount += (base * Decimal(offer.percent_off) / Decimal(100)).quantize(Decimal("0.01"))
    if offer is not None and offer.free_minutes:
        free_value = Decimal(listener.rate_per_minute) * Decimal(min(offer.free_minutes, duration_minutes))
        discount += free_value
    discount = min(discount, base)
    amount = (base + voice_fee - discount).quantize(Decimal("0.01"))
    if amount < 0:
        amount = Decimal("0")
    return amount, voice_fee, discount


def book_session(
    db: Session,
    ventor: User,
    payload: BookSessionRequest,
) -> VentorBookedSession:
    if ventor.role != UserRole.ventor:
        raise forbidden()
    if not _book_limiter.allow(str(ventor.id)):
        raise rate_limited()
    assert_active_language(db, payload.speech_language)
    listener_id = payload.listener_id
    listener = lock_calendars(db, ventor.id, listener_id)
    scheduled_at = payload.scheduled_at
    now = _utc_now()
    if scheduled_at <= now:
        raise validation_error("Choose a future start", ar="اختر موعدًا في المستقبل")
    require_slot(db, listener, ventor.id, scheduled_at, payload.duration_minutes, now)

    promo = None
    if payload.promo_code:
        promo = (
            db.query(PromoCode)
            .filter(PromoCode.code == payload.promo_code.strip().upper(), PromoCode.is_active.is_(True))
            .one_or_none()
        )
        if promo is None:
            raise validation_error("Invalid promo code")

    offer = None
    if payload.reward_offer_id:
        try:
            offer = db.get(RewardOffer, UUID(payload.reward_offer_id))
        except ValueError as exc:
            raise validation_error("Invalid reward_offer_id") from exc
        if offer is None or not offer.is_active:
            raise validation_error("Invalid reward offer")
        if is_offer_expired(offer):
            raise offer_expired()

    amount, _, _ = _quote_price(
        listener,
        duration_minutes=payload.duration_minutes,
        voice_change_enabled=payload.voice_change_enabled,
        promo=promo,
        offer=offer,
    )

    request = SessionRequest(
        ventor_id=ventor.id,
        listener_id=listener_id,
        status=SessionRequestStatus.requested,
        expires_at=scheduled_at,
        duration_minutes=payload.duration_minutes,
        time_mode=SessionTimeMode.scheduled,
        scheduled_at=scheduled_at,
        call_mode=CallMode.voice,
        speech_language=payload.speech_language,
        voice_change_enabled=payload.voice_change_enabled,
        promo_code_id=promo.id if promo else None,
        reward_offer_id=offer.id if offer else None,
        quoted_amount=amount,
    )
    db.add(request)
    db.flush()

    session = VentingSession(
        request_id=request.id,
        ventor_id=ventor.id,
        listener_id=listener_id,
        status=SessionStatus.requested,
        duration_minutes=payload.duration_minutes,
        time_mode=SessionTimeMode.scheduled,
        scheduled_at=scheduled_at,
        started_at=None,
        call_mode=CallMode.voice,
        speech_language=payload.speech_language,
        voice_change_enabled=payload.voice_change_enabled,
    )
    db.add(session)
    db.flush()
    request.session_id = session.id

    db.commit()
    db.refresh(session)
    return _booked_session(db, session, include_payment=True)


def list_ventor_sessions(
    db: Session,
    ventor: User,
    *,
    status: str | None = None,
    page: int = 1,
    page_size: int = 20,
) -> VentorSessionsResponse:
    page, page_size = clamp_page(page, page_size)
    query = db.query(VentingSession).filter(VentingSession.ventor_id == ventor.id)
    if status == "upcoming":
        query = query.filter(VentingSession.status.in_([SessionStatus.requested, SessionStatus.accepted]))
    elif status:
        try:
            query = query.filter(VentingSession.status == SessionStatus(status))
        except ValueError as exc:
            raise validation_error("Invalid status") from exc
    total = query.with_entities(func.count(VentingSession.id)).scalar() or 0
    rows = (
        query.order_by(VentingSession.scheduled_at.desc().nullslast())
        .offset((page - 1) * page_size)
        .limit(page_size)
        .all()
    )
    return VentorSessionsResponse(
        items=[_booked_session(db, row) for row in rows],
        total=int(total),
        page=page,
        page_size=page_size,
    )


def get_ventor_session(db: Session, ventor: User, session_id: UUID) -> VentorBookedSession:
    session = db.get(VentingSession, session_id)
    if session is None or session.ventor_id != ventor.id:
        raise not_found("Session")
    return _booked_session(db, session, include_payment=True)


def cancel_ventor_session(
    db: Session,
    ventor: User,
    session_id: UUID,
    payload: CancelSessionRequest | None = None,
) -> CancelSessionResponse:
    session = db.get(VentingSession, session_id, with_for_update=True)
    if session is None or session.ventor_id != ventor.id:
        raise not_found("Session")

    payment = _payment_for(db, session.id)

    # Idempotent: already cancelled → return current refund state.
    if session.status == SessionStatus.cancelled:
        refunded = float(payment.refunded_amount or 0) if payment else 0.0
        booked = _booked_session(db, session)
        booked.refunded_to_balance = refunded
        return CancelSessionResponse(session=booked, refunded_to_balance=refunded)

    cancel_booking(db, session, _utc_now(), payload.reason if payload else None)

    refunded = float(payment.amount_paid) if payment else 0.0
    if payment is not None:
        payment.refunded_amount = payment.amount_paid
        payment.status = PaymentStatus.refunded

    db.commit()
    db.refresh(session)
    booked = _booked_session(db, session)
    booked.refunded_to_balance = refunded
    return CancelSessionResponse(session=booked, refunded_to_balance=refunded)


def _call_window(session: VentingSession) -> tuple[datetime, datetime]:
    # Only legacy rows can lack a scheduled start. Never restart the clock on join.
    start = _as_utc(session.scheduled_at or session.started_at or session.created_at)
    cutoff = start + timedelta(minutes=session.duration_minutes) + ROOM_GRACE
    if session.room_close_at is not None:
        cutoff = min(cutoff, _as_utc(session.room_close_at))
    return start, cutoff


def list_listener_sessions(
    db: Session,
    listener: User,
    *,
    filter_name: str = "upcoming",
    page: int = 1,
    page_size: int = 20,
) -> ListenerSessionsResponse:
    page, page_size = clamp_page(page, page_size)
    query = db.query(VentingSession).filter(VentingSession.listener_id == listener.id)
    if filter_name == "upcoming":
        query = query.filter(
            VentingSession.status.in_([SessionStatus.accepted, SessionStatus.live])
        )
    elif filter_name == "missed":
        query = query.filter(_LISTENER_MISSED)
    else:
        query = query.filter(
            VentingSession.status.in_(
                [SessionStatus.completed, SessionStatus.cancelled, SessionStatus.no_show,
                 SessionStatus.expired, SessionStatus.declined]
            )
        )
    total = query.with_entities(func.count(VentingSession.id)).scalar() or 0
    rows = (
        query.add_columns(_LISTENER_MISSED.label("is_missed"))
        .order_by(VentingSession.scheduled_at.desc().nullslast())
        .offset((page - 1) * page_size)
        .limit(page_size)
        .all()
    )
    items: list[ListenerSessionItem] = []
    now = _utc_now()
    for session, is_missed in rows:
        ventor = db.get(VentorProfile, session.ventor_id)
        payment = _payment_for(db, session.id)
        start, cutoff = _call_window(session)
        can_join = start <= now < cutoff and session.status in {
            SessionStatus.accepted, SessionStatus.live
        }
        items.append(
            ListenerSessionItem(
                id=str(session.id),
                scheduled_at=_iso(session.scheduled_at),
                duration_minutes=session.duration_minutes,
                ventor_name=ventor.nickname if ventor else "Ventor",
                ventor_avatar_url=ventor.avatar_url if ventor else None,
                message=session.message,
                chosen_reason=session.chosen_reason,
                tags=list(session.tags) if session.tags else None,
                speech_language=session.speech_language,
                is_waiting=session.status == SessionStatus.accepted,
                can_join_now=can_join,
                is_video_call=session.call_mode == CallMode.video,
                ventor_rating=_ventor_avg_rating(db, session.ventor_id),
                status_label=session.status.value,
                session_cost=float(payment.amount_paid) if payment else None,
                is_missed=is_missed,
                history_outcome=session.listener_history_outcome,
            )
        )
    return ListenerSessionsResponse(
        items=items,
        total=int(total),
        page=page,
        page_size=page_size,
    )


def session_stats(db: Session, listener: User) -> SessionStatsResponse:
    accepted = (
        db.query(func.count(SessionRequest.id))
        .filter(
            SessionRequest.listener_id == listener.id,
            SessionRequest.status == SessionRequestStatus.accepted,
        )
        .scalar()
        or 0
    )
    declined = (
        db.query(func.count(SessionRequest.id))
        .filter(
            SessionRequest.listener_id == listener.id,
            SessionRequest.status == SessionRequestStatus.declined,
        )
        .scalar()
        or 0
    )
    missed = (
        db.query(func.count(VentingSession.id))
        .filter(
            VentingSession.listener_id == listener.id,
            _LISTENER_MISSED,
        )
        .scalar()
        or 0
    )
    return SessionStatsResponse(
        accepted_count=int(accepted),
        declined_count=int(declined),
        missed_count=int(missed),
    )


def list_session_requests(db: Session, listener: User) -> SessionRequestsResponse:
    now = _utc_now()
    rows = (
        db.query(SessionRequest)
        .join(VentingSession, VentingSession.request_id == SessionRequest.id)
        .filter(
            SessionRequest.listener_id == listener.id,
            VentingSession.listener_id == listener.id,
            VentingSession.status == SessionStatus.requested,
            VentingSession.scheduled_at > now,
            (SessionRequest.expires_at.is_(None) | (SessionRequest.expires_at > now)),
        )
        .order_by(SessionRequest.created_at.desc())
        .all()
    )
    items: list[SessionRequestItem] = []
    for req in rows:
        ventor = db.get(VentorProfile, req.ventor_id)
        items.append(
            SessionRequestItem(
                id=str(req.id),
                ventor_name=ventor.nickname if ventor else "Ventor",
                ventor_avatar_url=ventor.avatar_url if ventor else None,
                message=req.message,
                chosen_reason=req.chosen_reason,
                scheduled_at=_iso(req.scheduled_at),
                duration_minutes=req.duration_minutes,
                tags=list(req.tags) if req.tags else None,
                received_at=_iso(req.created_at) or _iso(_utc_now()) or "",
                speech_language=req.speech_language,
                is_video_call=req.call_mode == CallMode.video,
                ventor_rating=_ventor_avg_rating(db, req.ventor_id),
            )
        )
    return SessionRequestsResponse(items=items)


def _locked_request(
    db: Session, listener: User, request_id: UUID,
) -> tuple[VentingSession, SessionRequest]:
    if listener.role != UserRole.listener:
        raise forbidden()
    result = (
        db.query(VentingSession, SessionRequest)
        .join(SessionRequest, SessionRequest.id == VentingSession.request_id)
        .filter(
            VentingSession.request_id == request_id,
            VentingSession.listener_id == listener.id,
            SessionRequest.listener_id == listener.id,
            SessionRequest.session_id == VentingSession.id,
        )
        .with_for_update(of=VentingSession)
        .populate_existing()
        .one_or_none()
    )
    if result is None:
        raise not_found("Session request")
    return result[0], result[1]


def _require_open(session: VentingSession, req: SessionRequest, now: datetime) -> None:
    if (session.status != SessionStatus.requested or session.scheduled_at is None
            or _as_utc(session.scheduled_at) <= now
            or (req.expires_at and _as_utc(req.expires_at) <= now)):
        raise conflict("Request is closed", ar="الطلب مغلق")


def accept_session_request(
    db: Session,
    listener: User,
    request_id: UUID,
) -> AcceptRequestResponse:
    session, req = _locked_request(db, listener, request_id)
    if session.status == SessionStatus.accepted:
        return AcceptRequestResponse(session_id=str(session.id), status="accepted")
    profile = lock_calendars(db, session.ventor_id, listener.id)
    ventor = db.get(User, session.ventor_id, with_for_update=True, populate_existing=True)
    now = _utc_now()
    _require_open(session, req, now)
    if (
        ventor is None
        or not ventor.is_active
        or ventor.deleted_at is not None
        or (ventor.suspended_until is not None and _as_utc(ventor.suspended_until) > now)
    ):
        raise conflict("Ventor account is unavailable", ar="حساب المتحدث غير متاح")
    require_slot(db, profile, session.ventor_id, _as_utc(session.scheduled_at),
                 session.duration_minutes, now, exclude=session.id)
    req.status = SessionRequestStatus.accepted
    session.status = SessionStatus.accepted
    session.listener_history_outcome = "accepted"
    db.add(
        SessionPayment(
            session_id=session.id,
            session_price=req.quoted_amount,
            amount_paid=req.quoted_amount,
            status=PaymentStatus.paid,
            promo_code_id=req.promo_code_id,
            reward_offer_id=req.reward_offer_id,
        )
    )
    if req.promo_code_id is not None:
        promo = db.get(PromoCode, req.promo_code_id)
        if promo is not None:
            promo.redemption_count = (promo.redemption_count or 0) + 1
            db.add(
                PromoRedemption(
                    promo_code_id=promo.id,
                    ventor_id=req.ventor_id,
                    session_id=session.id,
                    discount_amount=Decimal("0"),
                )
            )
    if req.reward_offer_id is not None:
        ventor_profile = db.get(VentorProfile, req.ventor_id)
        if (
            ventor_profile is not None
            and ventor_profile.active_reward_offer_id == req.reward_offer_id
        ):
            ventor_profile.active_reward_offer_id = None
    db.commit()
    return AcceptRequestResponse(session_id=str(session.id), status="accepted")


def decline_session_request(
    db: Session,
    listener: User,
    request_id: UUID,
    reason: str | None = None,
) -> OkResponse:
    session, req = _locked_request(db, listener, request_id)
    if session.status == SessionStatus.declined:
        return OkResponse(ok=True)
    _require_open(session, req, _utc_now())
    session.status = SessionStatus.declined
    session.listener_history_outcome = "declined"
    req.status = SessionRequestStatus.declined
    if reason:
        req.message = (req.message or "") + f"\n[declined: {reason}]"
    db.commit()
    return OkResponse(ok=True)


def join_session(
    db: Session,
    user: User,
    session_id: UUID,
    settings: Settings,
) -> JoinCallResponse:
    if not _join_limiter.allow(str(user.id)):
        raise rate_limited()
    session = db.get(VentingSession, session_id, with_for_update=True)
    if session is None:
        raise not_found("Session")
    if user.id not in {session.ventor_id, session.listener_id}:
        raise forbidden()
    if session.status not in {SessionStatus.accepted, SessionStatus.live}:
        raise conflict("Session is not joinable")
    eligible_listener(db, session.listener_id)
    if not settings.livekit_configured:
        raise call_service_unavailable()
    now = _utc_now()
    start, cutoff = _call_window(session)
    if not start <= now < cutoff:
        raise conflict(
            "Outside the booked call window",
            ar="لا يمكن الانضمام خارج وقت المكالمة المحجوز.",
        )
    # started_at is set from LiveKit webhooks once both people are in the room.
    if session.status == SessionStatus.accepted:
        session.status = SessionStatus.live
    if not session.call_channel_id:
        session.call_channel_id = f"venting-{secrets.token_hex(8)}"
    session.room_close_at = cutoff
    # No display name: participants stay anonymous to each other at the media layer.
    token, expires = livekit.create_join_token(
        api_key=settings.livekit_api_key,
        api_secret=settings.livekit_api_secret,
        room=session.call_channel_id,
        identity=str(user.id),
        name=None,
        ttl=cutoff - now,
        now=now,
    )
    db.commit()
    return JoinCallResponse(
        call_token=token,
        channel_id=session.call_channel_id,
        expires_at=_iso(expires) or "",
        server_url=settings.livekit_url,
        max_duration_seconds=(session.duration_minutes or 0) * 60,
        ice_servers=None,
    )


_CALL_EVENTS = {
    "participant_joined",
    "participant_left",
    "participant_connection_aborted",
    "room_finished",
}


def _call_events(db: Session, session_ids: list[UUID]) -> dict[UUID, list[livekit.CallEvent]]:
    by_session = defaultdict(list)
    rows = (
        db.query(SessionCallEvent.session_id, SessionCallEvent.event,
                 SessionCallEvent.identity, SessionCallEvent.occurred_at)
        .filter(SessionCallEvent.session_id.in_(session_ids))
        .order_by(SessionCallEvent.session_id, SessionCallEvent.occurred_at, SessionCallEvent.created_at)
    )
    for row in rows:
        by_session[row.session_id].append(
            livekit.CallEvent(row.event, row.identity, _as_utc(row.occurred_at))
        )
    return by_session


def _attendance(
    session: VentingSession, events: list[livekit.CallEvent], end: datetime | None = None,
) -> livekit.Attendance:
    start, cutoff = _call_window(session)
    return livekit.attendance(
        events,
        ventor_identity=str(session.ventor_id),
        listener_identity=str(session.listener_id),
        start=start,
        end=min(end, cutoff) if end else cutoff,
    )


def _apply_attendance(session: VentingSession, result: livekit.Attendance) -> None:
    """Apply a closed window, including corrections from delayed signed events."""
    session.started_at = result.first_overlap
    if result.first_overlap is None:
        session.status = SessionStatus.no_show
        session.missed_by_ventor = not result.ventor_present
        session.missed_by_listener = not result.listener_present
        session.ended_at = _call_window(session)[1]
        session.actual_duration_seconds = 0
    elif session.status == SessionStatus.no_show:
        # The join window remains closed. Only the normal end paths can complete it.
        session.status = SessionStatus.live
        session.missed_by_ventor = None
        session.missed_by_listener = False
        session.ended_at = None
        session.actual_duration_seconds = None


def check_no_shows(db: Session, sessions: list[VentingSession], now: datetime) -> None:
    """Read the batch's events after taking session locks shared with webhooks."""
    if not sessions:
        return
    events = _call_events(db, [s.id for s in sessions])
    for session in sessions:
        if (session.status in (SessionStatus.accepted, SessionStatus.live)
                and session.started_at is None and now >= _call_window(session)[1]):
            _apply_attendance(session, _attendance(session, events[session.id]))


def _complete_session(
    db: Session, session: VentingSession, ended_at: datetime, ended_by: str | None
) -> None:
    session.status = SessionStatus.completed
    session.ended_at = ended_at
    if ended_by:
        session.ended_by = ended_by
    # Match calendar lock order when updating both profiles.
    ventor = db.get(VentorProfile, session.ventor_id, with_for_update=True)
    listener = db.get(ListenerProfile, session.listener_id, with_for_update=True)
    if listener is not None:
        listener.session_count = (listener.session_count or 0) + 1
    if ventor is not None:
        ventor.completed_sessions_count = (ventor.completed_sessions_count or 0) + 1
        ventor.points_balance = (ventor.points_balance or 0) + 10


def end_session(
    db: Session,
    user: User,
    session_id: UUID,
    payload: EndSessionRequest | None = None,
) -> EndSessionResponse:
    session = db.get(VentingSession, session_id, with_for_update=True)
    if session is None:
        raise not_found("Session")
    if user.id not in {session.ventor_id, session.listener_id}:
        raise forbidden()
    # Idempotent: already completed.
    if session.status == SessionStatus.completed:
        return EndSessionResponse(session_id=str(session.id), status="completed")
    if session.status != SessionStatus.live:
        raise conflict("Only live sessions can end", ar="يمكن إنهاء الجلسات الجارية فقط")
    now = _utc_now()
    events = _call_events(db, [session.id])[session.id]
    result = _attendance(session, events, now)
    if session.started_at is None and result.first_overlap is None:
        raise conflict(
            "Both participants must connect before ending the session",
            ar="يجب أن يتصل الطرفان معًا قبل إنهاء الجلسة",
        )
    if events:
        session.actual_duration_seconds = min(result.seconds, session.duration_minutes * 60)
        session.started_at = session.started_at or result.first_overlap
    _complete_session(db, session, now, user.role.value)
    db.commit()
    return EndSessionResponse(session_id=str(session.id), status="completed")


def record_livekit_event(db: Session, payload: dict) -> None:
    """Store a verified LiveKit webhook event and update the session it belongs to."""
    event = payload.get("event")
    room = (payload.get("room") or {}).get("name")
    event_id = payload.get("id")
    if event not in _CALL_EVENTS or not room or not event_id:
        return
    # Autoflush is off. Preserve pending changes before refreshing the locked row.
    db.flush()
    session = (
        db.query(VentingSession)
        .filter(VentingSession.call_channel_id == room)
        .with_for_update()
        .populate_existing()
        .one_or_none()
    )
    if session is None:
        return
    exists = (
        db.query(SessionCallEvent.id)
        .filter(SessionCallEvent.provider_event_id == event_id)
        .first()
    )
    if exists is not None:
        return  # redelivered webhook
    now = _utc_now()
    at = livekit.event_time(payload.get("createdAt"), now)
    if event == "participant_joined":
        # A legacy token can recreate a room even while DeleteRoom is returning.
        # Queue it immediately with a new timestamp so the old scan can't clear it.
        _, cutoff = _call_window(session)
        if session.room_close_at is None or now >= cutoff:
            session.room_close_at = max(now, cutoff)
    identity = (payload.get("participant") or {}).get("identity")
    db.add(
        SessionCallEvent(
            session_id=session.id,
            provider_event_id=event_id,
            event=event,
            identity=identity,
            occurred_at=at,
        )
    )
    db.flush()

    assessed = session.status == SessionStatus.no_show and session.missed_by_ventor is not None
    if assessed or session.status in (SessionStatus.live, SessionStatus.completed):
        events = _call_events(db, [session.id])[session.id]
        result = _attendance(session, events)
        if assessed:
            _apply_attendance(session, result)
        elif session.status == SessionStatus.live:
            session.started_at = result.first_overlap
        # A delayed join can follow its finish webhook. Use the first finish
        # after shared time, ignoring empty waiting rooms and later recreations.
        finish = next((
            e.at for e in events if e.event == "room_finished"
            and (result.first_overlap is None or e.at > result.first_overlap)
        ), None)
        if finish and session.status in (SessionStatus.live, SessionStatus.completed):
            final = _attendance(session, events, finish)
            session.actual_duration_seconds = min(final.seconds, session.duration_minutes * 60)
            if session.status == SessionStatus.live and final.first_overlap is not None:
                _complete_session(db, session, finish, "system")
    db.commit()


def rate_session(
    db: Session,
    ventor: User,
    session_id: UUID,
    payload: RatingRequest,
) -> RatingResponse:
    session = db.get(VentingSession, session_id, with_for_update=True)
    if session is None or session.ventor_id != ventor.id:
        raise not_found("Session")
    if session.status != SessionStatus.completed:
        raise conflict("Session is not completed", ar="لم تكتمل الجلسة بعد")
    existing = (
        db.query(SessionRating).filter(SessionRating.session_id == session_id).one_or_none()
    )
    if existing is not None:
        raise conflict("Session already rated")

    tip = None
    if payload.tip_amount is not None:
        if payload.tip_amount not in {2, 5, 10}:
            raise validation_error("tip_amount must be 2, 5, or 10")
        tip = Decimal(str(payload.tip_amount))

    rating = SessionRating(
        session_id=session_id,
        ventor_id=ventor.id,
        listener_id=session.listener_id,
        stars=payload.stars,
        review=payload.review,
        tip_amount=tip,
    )
    db.add(rating)

    listener = db.get(ListenerProfile, session.listener_id, with_for_update=True)
    if listener is not None:
        total = (listener.rating_avg or 0) * (listener.rating_count or 0) + payload.stars
        listener.rating_count = (listener.rating_count or 0) + 1
        listener.rating_avg = Decimal(total) / Decimal(listener.rating_count)

    if tip is not None:
        payment = _payment_for(db, session_id)
        if payment is not None:
            payment.tip_amount = tip
            payment.amount_paid = Decimal(payment.amount_paid) + tip

    if payload.report is not None:
        try:
            reason = ReportReason(payload.report.reason)
        except ValueError as exc:
            raise validation_error("Invalid report reason") from exc
        db.add(
            SessionReport(
                session_id=session_id,
                reporter_user_id=ventor.id,
                reported_role=ReportedRole.listener,
                reason=reason,
                details=payload.report.details,
            )
        )

    db.commit()
    return RatingResponse(ok=True, tip_charged=float(tip) if tip is not None else None)


def submit_feedback(
    db: Session,
    listener: User,
    session_id: UUID,
    payload: FeedbackRequest,
) -> OkResponse:
    session = db.get(VentingSession, session_id, with_for_update=True)
    if session is None or session.listener_id != listener.id:
        raise not_found("Session")
    if session.status != SessionStatus.completed:
        raise conflict("Session is not completed", ar="لم تكتمل الجلسة بعد")
    existing = (
        db.query(SessionListenerFeedback)
        .filter(SessionListenerFeedback.session_id == session_id)
        .one_or_none()
    )
    if existing is not None:
        raise conflict("Feedback already submitted")
    db.add(
        SessionListenerFeedback(
            session_id=session_id,
            listener_id=listener.id,
            ventor_id=session.ventor_id,
            stars=payload.stars,
            felt_heard=payload.felt_heard,
            talk_again=payload.talk_again,
        )
    )
    db.commit()
    return OkResponse(ok=True)


def report_session(
    db: Session,
    user: User,
    session_id: UUID,
    payload: ReportRequest,
) -> ReportResponse:
    session = db.get(VentingSession, session_id)
    if session is None:
        raise not_found("Session")
    if user.id not in {session.ventor_id, session.listener_id}:
        raise forbidden()
    try:
        reason = ReportReason(payload.reason)
        role = ReportedRole(payload.reported_role)
    except ValueError as exc:
        raise validation_error("Invalid reason or reported_role") from exc
    report = SessionReport(
        session_id=session_id,
        reporter_user_id=user.id,
        reported_role=role,
        reason=reason,
        details=payload.details,
    )
    db.add(report)
    db.commit()
    db.refresh(report)
    return ReportResponse(ok=True, report_id=str(report.id))
