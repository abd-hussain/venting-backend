import base64
import hashlib
import json
from datetime import datetime, timedelta, timezone

import jwt
import pytest

from app.services import livekit
from app.services.livekit import CallEvent

KEY, SECRET = "APIkey123", "s" * 40
T0 = datetime(2026, 12, 19, 12, 0, tzinfo=timezone.utc)


def _t(seconds: int) -> datetime:
    return T0 + timedelta(seconds=seconds)


def _signed(body: bytes, *, secret: str = SECRET, key: str = KEY) -> str:
    claims = {
        "iss": key,
        "exp": int((datetime.now(timezone.utc) + timedelta(minutes=5)).timestamp()),
        "sha256": base64.b64encode(hashlib.sha256(body).digest()).decode(),
    }
    return jwt.encode(claims, secret, algorithm="HS256")


def test_join_token_claims():
    token, expires = livekit.create_join_token(
        api_key=KEY, api_secret=SECRET, room="venting-ab", identity="u1",
        name=None, ttl=timedelta(minutes=45), now=T0,
    )
    claims = jwt.decode(token, SECRET, algorithms=["HS256"], options={"verify_exp": False, "verify_nbf": False})
    assert claims["iss"] == KEY
    assert claims["sub"] == "u1"
    assert claims["exp"] - claims["nbf"] == 45 * 60
    assert expires == T0 + timedelta(minutes=45)
    assert "name" not in claims  # anonymous
    assert claims["video"] == {
        "room": "venting-ab", "roomJoin": True, "canPublish": True,
        "canSubscribe": True, "canPublishData": False,
        "canPublishSources": ["microphone"],
    }


def test_webhook_valid_with_and_without_bearer():
    body = json.dumps({"event": "room_started", "id": "EV_1"}).encode()
    for header in (_signed(body), "Bearer " + _signed(body)):
        assert livekit.verify_webhook(body=body, auth_header=header, api_key=KEY, api_secret=SECRET)["id"] == "EV_1"


@pytest.mark.parametrize(
    "header_for",
    [
        lambda body: None,
        lambda body: _signed(body + b" "),  # tampered body
        lambda body: _signed(body, secret="x" * 40),  # wrong secret
        lambda body: _signed(body, key="other"),  # wrong issuer
    ],
)
def test_webhook_rejected(header_for):
    body = b'{"event":"room_started"}'
    with pytest.raises(livekit.WebhookVerificationError):
        livekit.verify_webhook(body=body, auth_header=header_for(body), api_key=KEY, api_secret=SECRET)


def test_event_time_accepts_string_or_int():
    assert livekit.event_time("1766145600", T0) == datetime.fromtimestamp(1766145600, timezone.utc)
    assert livekit.event_time(1766145600, T0) == datetime.fromtimestamp(1766145600, timezone.utc)
    assert livekit.event_time(None, T0) == T0


def _talk(events, end=_t(10_000), cap=3600):
    return livekit.talk_seconds(events, ventor_identity="v", listener_identity="l", end=end, cap_seconds=cap)


def test_talk_counts_only_overlap():
    events = [
        CallEvent("participant_joined", "v", _t(0)),
        CallEvent("participant_joined", "l", _t(60)),
        CallEvent("participant_left", "v", _t(660)),
        CallEvent("participant_left", "l", _t(670)),
        CallEvent("room_finished", None, _t(700)),
    ]
    assert _talk(events) == (600, _t(60))


def test_talk_excludes_reconnect_gap():
    events = [
        CallEvent("participant_joined", "v", _t(0)),
        CallEvent("participant_joined", "l", _t(0)),
        CallEvent("participant_connection_aborted", "l", _t(100)),
        CallEvent("participant_joined", "l", _t(130)),
        CallEvent("participant_left", "v", _t(300)),
    ]
    assert _talk(events, end=_t(400)) == (270, _t(0))


def test_talk_is_capped_and_closed_by_room_finished():
    events = [
        CallEvent("participant_joined", "v", _t(0)),
        CallEvent("participant_joined", "l", _t(0)),
        CallEvent("room_finished", None, _t(5000)),
    ]
    assert _talk(events, cap=1800) == (1800, _t(0))
    assert _talk(events, cap=99_999) == (5000, _t(0))


def test_talk_zero_when_only_one_joins():
    events = [CallEvent("participant_joined", "v", _t(0)), CallEvent("participant_left", "v", _t(500))]
    assert _talk(events) == (0, None)


def test_both_present_since_when_second_joins():
    events = [CallEvent("participant_joined", "v", _t(0)), CallEvent("participant_joined", "l", _t(30))]
    assert livekit.both_present_since(events, ventor_identity="v", listener_identity="l") == _t(30)


def test_both_present_since_none_if_first_left_before_second_joined():
    events = [
        CallEvent("participant_joined", "v", _t(0)),
        CallEvent("participant_left", "v", _t(10)),
        CallEvent("participant_joined", "l", _t(30)),
    ]
    assert livekit.both_present_since(events, ventor_identity="v", listener_identity="l") is None
