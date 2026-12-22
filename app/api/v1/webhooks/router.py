"""Inbound provider webhooks (server-to-server, no user auth)."""

import logging

from fastapi import APIRouter, Request, status
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

from app.api.deps import DbSession, SettingsDep
from app.api.v1.sessions.service import record_livekit_event
from app.services import livekit

logger = logging.getLogger(__name__)

router = APIRouter()


@router.post(
    "/livekit",
    summary="LiveKit webhook (room and participant events)",
    include_in_schema=False,
)
async def post_livekit_webhook(request: Request, db: DbSession, settings: SettingsDep):
    if not settings.livekit_configured:
        return JSONResponse({"ok": False}, status_code=status.HTTP_503_SERVICE_UNAVAILABLE)
    body = await request.body()
    try:
        payload = livekit.verify_webhook(
            body=body,
            auth_header=request.headers.get("Authorization"),
            api_key=settings.livekit_api_key,
            api_secret=settings.livekit_api_secret,
        )
    except livekit.WebhookVerificationError as exc:
        logger.warning("Rejected LiveKit webhook: %s", exc)
        return JSONResponse({"ok": False}, status_code=status.HTTP_401_UNAUTHORIZED)
    await run_in_threadpool(record_livekit_event, db, payload)
    return {"ok": True}
