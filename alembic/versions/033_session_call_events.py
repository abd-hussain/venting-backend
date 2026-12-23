"""Session call events (LiveKit webhooks)

Revision ID: 033_session_call_events
Revises: 032_drop_instant_call
Create Date: 2026-12-19 00:00:00.000000

"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "033_session_call_events"
down_revision: Union[str, Sequence[str], None] = "032_drop_instant_call"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "session_call_events",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "session_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("sessions.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("provider_event_id", sa.String(128), nullable=False, unique=True),
        sa.Column("event", sa.String(64), nullable=False),
        sa.Column("identity", sa.String(128), nullable=True),
        sa.Column("occurred_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
    )
    op.create_index(
        "ix_session_call_events_session_occurred",
        "session_call_events",
        ["session_id", "occurred_at"],
    )


def downgrade() -> None:
    op.drop_index(
        "ix_session_call_events_session_occurred", table_name="session_call_events"
    )
    op.drop_table("session_call_events")
