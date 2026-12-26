"""add race_session validity, idempotency, splits, and nullable averages

Revision ID: f4a9c2d81e50
Revises: c3e4f9a12b80
Create Date: 2026-12-26 18:40:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "f4a9c2d81e50"
down_revision: str | Sequence[str] | None = "c3e4f9a12b80"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    with op.batch_alter_table("race_sessions") as batch_op:
        batch_op.add_column(
            sa.Column("client_session_id", sa.String(length=64), nullable=True)
        )
        batch_op.add_column(
            sa.Column(
                "timing_source",
                sa.String(length=20),
                nullable=False,
                server_default="gate",
            )
        )
        batch_op.add_column(
            sa.Column(
                "is_valid_for_ranking",
                sa.Boolean(),
                nullable=False,
                server_default=sa.true(),
            )
        )
        batch_op.add_column(sa.Column("splits_json", sa.Text(), nullable=True))
        batch_op.add_column(sa.Column("personal_sync_pct", sa.Float(), nullable=True))
        batch_op.add_column(
            sa.Column("personal_avg_offset_ms", sa.Float(), nullable=True)
        )
        batch_op.alter_column(
            "average_speed_kmh", existing_type=sa.Float(), nullable=True
        )
        batch_op.alter_column(
            "average_stroke_rate", existing_type=sa.Float(), nullable=True
        )
        batch_op.create_index(
            op.f("ix_race_sessions_client_session_id"),
            ["client_session_id"],
            unique=False,
        )

    race_sessions = sa.table(
        "race_sessions",
        sa.column("total_time_seconds", sa.Float()),
        sa.column("timing_source", sa.String(length=20)),
        sa.column("is_valid_for_ranking", sa.Boolean()),
    )
    op.execute(
        race_sessions.update()
        .where(race_sessions.c.total_time_seconds < 30.0)
        .values(timing_source="partial", is_valid_for_ranking=sa.false())
    )
    op.execute(
        race_sessions.update()
        .where(race_sessions.c.total_time_seconds >= 30.0)
        .values(timing_source="legacy", is_valid_for_ranking=sa.true())
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.execute(
        "UPDATE race_sessions SET average_speed_kmh = 0.0 "
        "WHERE average_speed_kmh IS NULL"
    )
    op.execute(
        "UPDATE race_sessions SET average_stroke_rate = 0.0 "
        "WHERE average_stroke_rate IS NULL"
    )
    with op.batch_alter_table("race_sessions") as batch_op:
        batch_op.drop_index(op.f("ix_race_sessions_client_session_id"))
        batch_op.alter_column(
            "average_stroke_rate", existing_type=sa.Float(), nullable=False
        )
        batch_op.alter_column(
            "average_speed_kmh", existing_type=sa.Float(), nullable=False
        )
        batch_op.drop_column("personal_avg_offset_ms")
        batch_op.drop_column("personal_sync_pct")
        batch_op.drop_column("splits_json")
        batch_op.drop_column("is_valid_for_ranking")
        batch_op.drop_column("timing_source")
        batch_op.drop_column("client_session_id")
