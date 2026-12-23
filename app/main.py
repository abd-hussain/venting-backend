import asyncio
from contextlib import asynccontextmanager, suppress
from os import stat_result
from pathlib import Path

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles

from app.api.v1.health import router as health_router
from app.api.v1.router import api_router
from app.api.v1.sessions.deadlines import monitor_bookings
from app.api.v1.sessions.room_cleanup import monitor_rooms
from app.core.config import get_settings
from app.core.handlers import register_exception_handlers
from app.services.identity_files import migrate_identity_files


class PublicStaticFiles(StaticFiles):
    def lookup_path(self, path: str) -> tuple[str, stat_result | None]:
        # Keep old URLs closed even if a backup restores the directory later.
        full_path, metadata = super().lookup_path(path)
        if metadata is not None:
            relative = Path(full_path).relative_to(Path(self.directory).resolve())
            if relative.as_posix().casefold().startswith("uploads/identity/"):
                return "", None
        return full_path, metadata


def create_app() -> FastAPI:
    settings = get_settings()

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        migrate_identity_files(settings)
        monitors = [asyncio.create_task(monitor_bookings())]
        if settings.livekit_configured:
            monitors.append(asyncio.create_task(monitor_rooms(settings)))
        try:
            yield
        finally:
            for monitor in monitors:
                monitor.cancel()
            for monitor in monitors:
                with suppress(asyncio.CancelledError):
                    await monitor

    app = FastAPI(title=settings.app_name, debug=settings.debug, lifespan=lifespan)
    register_exception_handlers(app)

    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins,
        allow_origin_regex=r"https?://(localhost|127\.0\.0\.1)(:\d+)?",
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    # Ensure static exists on Heroku (ephemeral FS; may not be in the slug).
    static_dir = Path(settings.static_dir)
    static_dir.mkdir(parents=True, exist_ok=True)
    (static_dir / settings.upload_subdir).mkdir(parents=True, exist_ok=True)
    app.mount("/static", PublicStaticFiles(directory=str(static_dir)), name="static")

    # Legal / Help WebView HTML (same files for all app flavors).
    web_content = Path(__file__).resolve().parent.parent / "docs" / "static-web"
    app.mount(
        "/legal",
        StaticFiles(directory=str(web_content / "legal")),
        name="legal-web",
    )
    app.mount(
        "/help",
        StaticFiles(directory=str(web_content / "help")),
        name="help-web",
    )
    app.mount(
        "/auth",
        StaticFiles(directory=str(web_content / "auth")),
        name="auth-web",
    )

    # Platform / local probes at `/`; versioned API under `/v1`.
    app.include_router(health_router)
    app.include_router(api_router, prefix=settings.api_v1_prefix)

    return app


app = create_app()
