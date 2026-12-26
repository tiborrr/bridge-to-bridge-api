from datetime import datetime

from pydantic import BaseModel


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
    average_speed_kmh: float
    average_stroke_rate: int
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
    average_speed_kmh: float
    average_stroke_rate: int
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


class RaceSessionCreate(BaseModel):
    team_id: str
    trajectory_id: str
    start_time: datetime
    end_time: datetime
    total_time_seconds: float
    average_speed_kmh: float
    average_stroke_rate: float
    sync_score: int | None = None
    wind_conditions: str | None = None
    weather_conditions: str | None = None
    notes: str | None = None


class RaceSessionUpdate(BaseModel):
    wind_conditions: str | None = None
    weather_conditions: str | None = None
    notes: str | None = None
