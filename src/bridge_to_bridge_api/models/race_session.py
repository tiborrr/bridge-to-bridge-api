import uuid
from datetime import datetime

import sqlalchemy as sa
from sqlalchemy import Boolean, DateTime, Float, ForeignKey, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from bridge_to_bridge_api.core.database import Base


class RaceSession(Base):
    __tablename__ = "race_sessions"

    id: Mapped[uuid.UUID] = mapped_column(
        primary_key=True, default=uuid.uuid4, index=True
    )
    team_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("teams.id", ondelete="CASCADE")
    )
    trajectory_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("trajectories.id", ondelete="CASCADE")
    )
    user_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )  # the user who recorded it

    start_time: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    end_time: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    total_time_seconds: Mapped[float] = mapped_column()

    average_speed_kmh: Mapped[float | None] = mapped_column(
        Float, nullable=True, default=None
    )
    average_stroke_rate: Mapped[float | None] = mapped_column(
        Float, nullable=True, default=None
    )

    wind_conditions: Mapped[str | None] = mapped_column(default=None)
    weather_conditions: Mapped[str | None] = mapped_column(default=None)
    sync_score: Mapped[int | None] = mapped_column(default=None)
    notes: Mapped[str | None] = mapped_column(default=None)

    client_session_id: Mapped[str | None] = mapped_column(
        String(64), nullable=True, index=True, default=None
    )
    timing_source: Mapped[str] = mapped_column(
        String(20), nullable=False, server_default="gate", default="gate"
    )
    is_valid_for_ranking: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=sa.true(), default=True
    )
    splits_json: Mapped[str | None] = mapped_column(Text, nullable=True, default=None)
    personal_sync_pct: Mapped[float | None] = mapped_column(
        Float, nullable=True, default=None
    )
    personal_avg_offset_ms: Mapped[float | None] = mapped_column(
        Float, nullable=True, default=None
    )
