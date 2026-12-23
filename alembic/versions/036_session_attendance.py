"""Record Venter absence alongside Listener absence without guessing historical data."""

import sqlalchemy as sa
from alembic import op

revision = "036_session_attendance"
down_revision = "035_scheduled_bookings"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("sessions", sa.Column("missed_by_ventor", sa.Boolean(), nullable=True))
    op.create_index("ix_sessions_status_scheduled", "sessions", ["status", "scheduled_at"])


def downgrade() -> None:
    op.drop_index("ix_sessions_status_scheduled", table_name="sessions")
    op.drop_column("sessions", "missed_by_ventor")
