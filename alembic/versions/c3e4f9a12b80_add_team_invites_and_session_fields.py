"""add team_invites and race_session sync_score and notes

Revision ID: c3e4f9a12b80
Revises: 9b866b99f872
Create Date: 2026-12-26 09:45:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "c3e4f9a12b80"
down_revision: str | Sequence[str] | None = "9b866b99f872"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        "team_invites",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("team_id", sa.Uuid(), nullable=False),
        sa.Column("email", sa.String(), nullable=False),
        sa.Column("role", sa.String(), nullable=False, server_default="member"),
        sa.Column("invited_by_user_id", sa.Uuid(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["team_id"], ["teams.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(
            ["invited_by_user_id"], ["users.id"], ondelete="SET NULL"
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(op.f("ix_team_invites_id"), "team_invites", ["id"], unique=False)
    op.create_index(
        op.f("ix_team_invites_team_id"), "team_invites", ["team_id"], unique=False
    )
    op.create_index(
        op.f("ix_team_invites_email"), "team_invites", ["email"], unique=False
    )

    op.add_column("race_sessions", sa.Column("sync_score", sa.Integer(), nullable=True))
    op.add_column("race_sessions", sa.Column("notes", sa.String(), nullable=True))


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_column("race_sessions", "notes")
    op.drop_column("race_sessions", "sync_score")

    op.drop_index(op.f("ix_team_invites_email"), table_name="team_invites")
    op.drop_index(op.f("ix_team_invites_team_id"), table_name="team_invites")
    op.drop_index(op.f("ix_team_invites_id"), table_name="team_invites")
    op.drop_table("team_invites")
