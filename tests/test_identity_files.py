"""Private image storage, API access and compatibility with pre-move uploads."""

from datetime import datetime, timezone
from pathlib import Path
from secrets import token_hex
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.api.v1.listeners import service
from app.core.config import Settings, get_settings
from app.core.exceptions import MainAPIException
from app.core.rate_limit import SlidingWindowRateLimiter
from app.core.security import create_access_token, create_admin_access_token
from app.db.base import Base
from app.db.session import get_db
from app.main import create_app
from app.models.admin import (
    AdminPermission,
    AdminRole,
    AdminRolePermission,
    AdminUser,
    AdminUserRole,
)
from app.models.auth import User
from app.models.enums import AdminStatus, ProfileStatus, UserRole
from app.models.profiles import ListenerIdentityVerification, ListenerProfile
from app.services.identity_files import identity_path, migrate_identity_files


@compiles(JSONB, "sqlite")
def _sqlite_json(element, compiler, **kwargs):
    return "JSON"


@pytest.fixture
def db():
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    models = (
        User, ListenerProfile, ListenerIdentityVerification, AdminUser,
        AdminPermission, AdminRole, AdminRolePermission, AdminUserRole,
    )
    Base.metadata.create_all(engine, tables=[model.__table__ for model in models])
    with Session(engine) as session:
        yield session
    engine.dispose()


@pytest.fixture
def settings(tmp_path, monkeypatch):
    settings = Settings(static_dir=str(tmp_path / "static"), secret_key=token_hex(32))
    monkeypatch.setattr("app.main.get_settings", lambda: settings)
    # Lifespan runs against a profile-only fixture with no booking database.
    monkeypatch.setattr("app.api.v1.sessions.deadlines.scan_bookings", lambda now: None)
    return settings


@pytest.fixture
def owner(db):
    user = User(
        email="owner@example.org", role=UserRole.listener, registration_complete=False,
        registration_completed_steps=["profile"], is_active=True,
        listener_profile=ListenerProfile(full_name="Listener", time_zone_id="Asia/Dubai"),
    )
    db.add(user)
    db.commit()
    return user


def _auth(user, settings):
    if isinstance(user, AdminUser):
        token = create_admin_access_token(admin_id=user.id, settings=settings)
    else:
        token = create_access_token(user_id=user.id, role=user.role.value, settings=settings)
    return {"Authorization": f"Bearer {token}"}


def _client(db, settings):
    app = create_app()
    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[get_settings] = lambda: settings
    return TestClient(app)


def _admin(db, *, can_read):
    admin = AdminUser(
        email=f"{uuid4()}@example.org", full_name="Reviewer", status=AdminStatus.active,
        password_hash="unused",
    )
    if can_read:
        admin.roles = [AdminRole(
            key="reviewer", name="Reviewer", permissions=[AdminPermission(key="identity:read")]
        )]
    db.add(admin)
    db.commit()
    return admin


UPLOAD = "/v1/listeners/register/steps/identity"
PHOTOS = {"identity_document": ("id.jpg", b"ID"), "selfie": ("me.png", b"SELFIE")}


def test_upload_private_and_access_control(db, settings, owner):
    stranger = User(email="other@example.org", role=UserRole.listener, is_active=True)
    ventor = User(email="venter@example.org", role=UserRole.ventor, is_active=True)
    db.add_all([stranger, ventor])
    reviewer = _admin(db, can_read=True)
    staff = _admin(db, can_read=False)
    with _client(db, settings) as client:
        response = client.patch(UPLOAD, files=PHOTOS, headers=_auth(owner, settings))
        assert response.status_code == 200, response.text
        links = response.json()["data"]["saved"]["identity"]
        assert not any(p.is_file() for p in Path(settings.static_dir).rglob("*"))
        for kind, (_, content) in PHOTOS.items():
            url = links[f"{kind}_url"]
            assert url.startswith("/v1/listeners/identity-files/")
            for actor in (owner, reviewer):
                image = client.get(url, headers=_auth(actor, settings))
                assert image.status_code == 200, image.text
                assert image.content == content
                assert image.headers["cache-control"] == "private, no-store"
                assert image.headers["x-content-type-options"] == "nosniff"
                assert image.headers["content-type"] == (
                    "image/png" if kind == "selfie" else "image/jpeg"
                )
            for actor in (stranger, ventor, staff):
                denied = client.get(url, headers=_auth(actor, settings))
                assert denied.status_code == 403
                assert denied.json()["error"]["code"] == 103
            assert client.get(url).status_code == 401
            invalid = client.get(url, headers={"Authorization": "Bearer invalid"})
            assert invalid.status_code == 401


def test_limits_reads_and_rechecks_account_status(db, settings, owner, monkeypatch):
    monkeypatch.setattr(service, "_identity_reads", SlidingWindowRateLimiter(max_requests=1))
    auth = _auth(owner, settings)
    with _client(db, settings) as client:
        upload = client.patch(UPLOAD, files=PHOTOS, headers=auth)
        url = upload.json()["data"]["saved"]["identity"]["selfie_url"]
        assert client.get(url, headers=auth).status_code == 200
        assert client.get(url, headers=auth).status_code == 429
        owner.is_active = False
        db.commit()
        assert client.get(url, headers=auth).status_code == 401


def test_old_uploads_after_restart_and_partial_replacement(db, settings, owner):
    public = Path(settings.static_dir)
    folder = public / "uploads" / "identity" / str(owner.id)
    folder.mkdir(parents=True)
    (folder / "identity_document.jpg").write_bytes(b"original")
    (folder / "selfie.png").write_bytes(b"old selfie")
    (public / "avatar.png").write_bytes(b"public")
    old_url = f"/static/uploads/identity/{owner.id}"
    original = ListenerIdentityVerification(
        listener_id=owner.id, identity_document_url=f"{old_url}/identity_document.jpg",
        selfie_url=f"{old_url}/selfie.png", created_at=datetime(2025, 1, 1, tzinfo=timezone.utc),
    )
    owner.registration_completed_steps = ["profile", "identity"]
    db.add(original)
    reviewer = _admin(db, can_read=True)
    auth = _auth(owner, settings)
    with _client(db, settings) as client:
        assert not folder.exists()
        assert client.get(original.identity_document_url).status_code == 404
        assert client.get(original.selfie_url).status_code == 404
        assert client.get("/static/avatar.png").content == b"public"
        progress = client.get("/v1/listeners/register/progress", headers=auth)
        links = progress.json()["data"]["saved"]["identity"]
        details = client.get(
            f"/v1/admin/listeners/{owner.id}/identity", headers=_auth(reviewer, settings)
        ).json()["data"]
        assert details["identity_document_url"] == links["identity_document_url"]
        assert details["document_front_url"] == links["identity_document_url"]
        assert details["selfie_url"] == links["selfie_url"]
        assert details["document_back_url"] is None
        document = client.get(details["document_front_url"], headers=_auth(reviewer, settings))
        assert document.content == b"original"
        assert client.get(links["selfie_url"], headers=auth).content == b"old selfie"
    with _client(db, settings) as client:
        response = client.patch(UPLOAD, files={"selfie": PHOTOS["selfie"]}, headers=auth)
        updated = response.json()["data"]["saved"]["identity"]
        assert client.get(updated["identity_document_url"], headers=auth).content == b"original"
        assert client.get(updated["selfie_url"], headers=auth).content == b"SELFIE"
        # A stale worker or restore must not reopen the old public URL.
        folder.mkdir(parents=True)
        (folder / "selfie.png").write_bytes(b"restored")
        assert client.get(original.selfie_url).status_code == 404


def test_rejected_resubmission_and_missing_files(db, settings, owner):
    owner.listener_profile.profile_status = ProfileStatus.rejected
    db.commit()
    auth = _auth(owner, settings)
    with _client(db, settings) as client:
        result = client.post(
            "/v1/listeners/me/identity-verification", headers=auth, files=PHOTOS,
        )
        assert result.json()["data"] == {"status": "pending"}
        row = db.query(ListenerIdentityVerification).one()
        base = f"/v1/listeners/identity-files/{row.id}"
        assert client.get(f"{base}/selfie", headers=auth).content == b"SELFIE"
        assert client.get(f"{base}/identity_document", headers=auth).content == b"ID"
        assert not (Path(settings.static_dir) / "uploads/identity").exists()
        assert client.get(f"{base}/avatar", headers=auth).status_code == 422
        missing = f"/v1/listeners/identity-files/{uuid4()}/selfie"
        assert client.get(missing, headers=auth).status_code == 404
        row.selfie_url = "missing.png"
        db.commit()
        assert client.get(f"{base}/selfie", headers=auth).status_code == 404


def test_legacy_reference_cannot_point_outside_owner_directory(settings):
    listener_id = uuid4()
    other = uuid4()
    folder = Path(settings.static_dir) / "uploads/identity"
    (folder / str(other)).mkdir(parents=True)
    (folder / str(other) / "selfie.png").write_bytes(b"other")
    (folder / str(listener_id)).mkdir()
    (folder / str(listener_id) / "selfie.png").symlink_to(f"../{other}/selfie.png")
    migrate_identity_files(settings)
    row = ListenerIdentityVerification(listener_id=listener_id)
    for reference in (
        f"/static/uploads/identity/{other}/selfie.png",
        f"/static/uploads/identity/{listener_id}/../{other}/selfie.png",
        f"/static/uploads/identity/{listener_id}/selfie.png",
        "https://example.org/selfie.png",
    ):
        row.selfie_url = reference
        with pytest.raises(MainAPIException) as exc:
            identity_path(settings, row, "selfie")
        assert exc.value.http_status == 404


def test_migration_never_overwrites_a_previous_move(settings):
    source = Path(settings.static_dir) / "uploads/identity"
    source.mkdir(parents=True)
    (source / "photo.jpg").write_bytes(b"first")
    migrate_identity_files(settings)
    source.mkdir()
    (source / "photo.jpg").write_bytes(b"second")
    with pytest.raises(OSError):
        migrate_identity_files(settings)
    private = source.parents[2] / "static-private/legacy"
    assert (private / "photo.jpg").read_bytes() == b"first"
    assert (source / "photo.jpg").read_bytes() == b"second"
