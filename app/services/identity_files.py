"""Private Listener verification images. Only API paths leave the server."""

from pathlib import Path
from typing import Literal
from uuid import UUID

from app.core.config import Settings, get_settings
from app.core.errors import not_found
from app.models.profiles import ListenerIdentityVerification

IdentityKind = Literal["identity_document", "selfie"]
IMAGE_SUFFIXES = {".jpg", ".jpeg", ".png", ".webp", ".gif"}


def identity_url(verification_id: UUID, kind: IdentityKind) -> str:
    return f"{get_settings().api_v1_prefix}/listeners/identity-files/{verification_id}/{kind}"


def _private_root(settings: Settings) -> Path:
    static = Path(settings.static_dir).resolve()
    root = static.with_name(f"{static.name}-private")
    if root.is_symlink():
        raise RuntimeError("Private image directory cannot be a symlink")
    return root


def migrate_identity_files(settings: Settings) -> None:
    """Move the entire former public tree before accepting requests."""
    source = Path(settings.static_dir) / "uploads" / "identity"
    if source.is_symlink():
        raise RuntimeError("Invalid legacy identity directory")
    if not source.is_dir():
        return
    root = _private_root(settings)
    root.mkdir(mode=0o700, exist_ok=True)
    try:
        # Atomic on the same volume. Fail startup on conflicts or I/O errors.
        source.rename(root / "legacy")
    except FileNotFoundError:
        # Another worker may already have moved it.
        if not (root / "legacy").is_dir():
            raise


def identity_upload_dir(settings: Settings, listener_id: UUID) -> Path:
    root = _private_root(settings)
    root.mkdir(mode=0o700, exist_ok=True)
    directory = root / str(listener_id)
    if directory.is_symlink():
        raise RuntimeError("Invalid private image directory")
    return directory


def identity_path(
    settings: Settings, row: ListenerIdentityVerification, kind: IdentityKind
) -> Path:
    reference = row.selfie_url if kind == "selfie" else row.identity_document_url
    name = Path(reference).name
    if Path(name).suffix not in IMAGE_SUFFIXES:
        raise not_found("Identity image")

    root = _private_root(settings)
    if reference != name:
        # The old uploader stored "/" + the destination path stripped of "./".
        tail = Path("uploads", "identity", str(row.listener_id), name)
        old_path = Path(settings.static_dir) / tail
        if reference not in {f"/static/{tail}", "/" + old_path.as_posix().lstrip("./")}:
            raise not_found("Identity image")
        root = root / "legacy"

    path = root / str(row.listener_id) / name
    if path.resolve() != path or not path.is_file():
        raise not_found("Identity image")
    return path
