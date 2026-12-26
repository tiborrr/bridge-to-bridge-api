from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field

TimingSource = Literal["gate", "manual", "partial", "simulated"]


class TeamInfo(BaseModel):
    id: str
    name: str
    boat_type: str


class LeaderboardEntry(BaseModel):
    position: int
    team: TeamInfo
    wind_conditions: str
    weather_conditions: str
    time_str: str
    total_time_seconds: float
    average_speed_kmh: float | None = None
    average_stroke_rate: int | None = None
    date: datetime
    delta_seconds: float = 0.0
    is_my_team: bool = False


class LiveTelemetry(BaseModel):
    speed_kmh: float
    stroke_rate: int
    heart_rate: int
    distance_km: float
    time_lead_seconds: int
    user_progress_percent: int
    opponent_progress_percent: int
    opponent: TeamInfo


class HistorySession(BaseModel):
    id: str
    date: datetime
    segment_name: str
    time_str: str
    average_speed_kmh: float | None = None
    average_stroke_rate: int | None = None
    trajectory_id: str
    team_id: str
    team_name: str
    boat_type: str
    total_time_seconds: float
    sync_score: int | None = None
    wind_conditions: str | None = None
    weather_conditions: str | None = None
    notes: str | None = None
    is_personal_best: bool = False
    client_session_id: str | None = None
    timing_source: str = "gate"
    is_valid_for_ranking: bool = True
    splits: list[dict[str, object]] = Field(default_factory=list)
    personal_sync_pct: float | None = None
    personal_avg_offset_ms: float | None = None


class RaceSessionCreate(BaseModel):
    team_id: str
    trajectory_id: str
    start_time: datetime
    end_time: datetime
    total_time_seconds: float = Field(..., gt=0, le=86400)
    average_speed_kmh: float | None = None
    average_stroke_rate: float | None = None
    sync_score: int | None = None
    wind_conditions: str | None = None
    weather_conditions: str | None = None
    notes: str | None = None
    client_session_id: str | None = Field(default=None, max_length=64)
    timing_source: TimingSource = "gate"
    is_valid_for_ranking: bool | None = None
    splits: list[dict[str, object]] | None = None
    personal_sync_pct: float | None = None
    personal_avg_offset_ms: float | None = None


class RaceSessionUpdate(BaseModel):
    wind_conditions: str | None = None
    weather_conditions: str | None = None
    notes: str | None = None
