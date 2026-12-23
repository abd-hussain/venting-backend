"""Queue LiveKit room deletion at the booked cutoff."""

import sqlalchemy as sa
from alembic import op

revision = "034_room_close_at"
down_revision = "033_session_call_events"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("sessions", sa.Column("room_close_at", sa.DateTime(timezone=True)))
    op.execute(
        """
        UPDATE sessions
        SET room_close_at = COALESCE(scheduled_at, started_at, created_at)
                          + make_interval(mins => duration_minutes, secs => 30)
        WHERE status = 'live' AND call_channel_id IS NOT NULL
        """
    )
    op.create_index(
        "ix_sessions_room_close_at",
        "sessions",
        ["room_close_at"],
        postgresql_where=sa.text("room_close_at IS NOT NULL"),
    )


def downgrade() -> None:
    op.drop_index("ix_sessions_room_close_at", table_name="sessions")
    op.drop_column("sessions", "room_close_at")
