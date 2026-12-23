"""Use one session for the entire scheduled booking lifecycle."""

from alembic import op

revision = "035_scheduled_bookings"
down_revision = "034_room_close_at"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TYPE session_request_status RENAME VALUE 'pending' TO 'requested'")
    # Rebuild so new values are usable in this transaction, including the backfill.
    op.execute("ALTER TYPE session_status RENAME TO old_session_status")
    op.execute("""
        CREATE TYPE session_status AS ENUM
        ('requested', 'accepted', 'live', 'completed', 'declined', 'expired', 'cancelled', 'no_show')
    """)
    op.execute("""
        ALTER TABLE sessions ALTER COLUMN status TYPE session_status USING
        (CASE status::text WHEN 'upcoming' THEN 'accepted' WHEN 'missed' THEN 'no_show'
         ELSE status::text END)::session_status
    """)
    op.execute("DROP TYPE old_session_status")
    op.execute("""
        UPDATE session_requests r SET session_id = s.id
        FROM sessions s WHERE s.request_id = r.id AND r.session_id IS NULL
    """)
    op.execute("""
        INSERT INTO sessions (id, request_id, ventor_id, listener_id, status, duration_minutes,
                              time_mode, scheduled_at, call_mode, speech_language,
                              message, chosen_reason, tags, created_at)
        SELECT gen_random_uuid(), id, ventor_id, listener_id, 'requested', duration_minutes,
               time_mode, scheduled_at, call_mode, speech_language, message, chosen_reason,
               tags, created_at
        FROM session_requests
        WHERE status = 'requested' AND session_id IS NULL AND listener_id IS NOT NULL
          AND time_mode = 'scheduled' AND scheduled_at > now() AND call_mode = 'voice'
          AND NOT voice_change_enabled AND duration_minutes IN (15, 30, 45)
          AND (expires_at IS NULL OR expires_at > now())
    """)
    op.execute("""
        UPDATE session_requests r SET session_id = s.id
        FROM sessions s WHERE s.request_id = r.id AND r.session_id IS NULL
    """)
    op.execute("""
        UPDATE session_requests SET status = 'expired'
        WHERE status = 'requested' AND session_id IS NULL
    """)


def downgrade() -> None:
    # Older APIs create a session on accept. Detach unanswered requests first.
    op.execute("DELETE FROM sessions WHERE status = 'requested'")
    op.execute("ALTER TYPE session_request_status RENAME VALUE 'requested' TO 'pending'")
    op.execute("ALTER TYPE session_status RENAME TO old_session_status")
    op.execute("""
        CREATE TYPE session_status AS ENUM ('upcoming', 'live', 'completed', 'cancelled', 'missed')
    """)
    op.execute("""
        ALTER TABLE sessions ALTER COLUMN status TYPE session_status USING
        (CASE status::text WHEN 'accepted' THEN 'upcoming' WHEN 'no_show' THEN 'missed'
         WHEN 'declined' THEN 'cancelled' WHEN 'expired' THEN 'cancelled'
         ELSE status::text END)::session_status
    """)
    op.execute("DROP TYPE old_session_status")
