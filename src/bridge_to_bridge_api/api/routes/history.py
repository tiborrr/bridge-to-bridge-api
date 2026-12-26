import json
import uuid
from datetime import UTC, datetime
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from bridge_to_bridge_api.auth.keycloak import get_current_user
from bridge_to_bridge_api.core.database import get_db
from bridge_to_bridge_api.models.race_session import RaceSession
from bridge_to_bridge_api.models.team import Team, TeamMember
from bridge_to_bridge_api.models.trajectory import Trajectory
from bridge_to_bridge_api.models.user import User
from bridge_to_bridge_api.schemas.rowing import (
    HistorySession,
    RaceSessionCreate,
    RaceSessionUpdate,
)

router = APIRouter()


def format_time(seconds: float) -> str:
    m = int(seconds // 60)
    s = seconds % 60
    return f"{m:02d}:{s:04.1f}"


def _parse_uuid(value: str, field_name: str) -> uuid.UUID:
    try:
        return uuid.UUID(value)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=f"Invalid UUID for {field_name}",
        ) from exc


def _as_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _find_existing_by_client_session_id(
    db: Session,
    client_session_id: str,
    team_uuid: uuid.UUID,
    user_id: uuid.UUID,
) -> RaceSession | None:
    existing = db.scalar(
        select(RaceSession).where(
            RaceSession.client_session_id == client_session_id,
            RaceSession.team_id == team_uuid,
        )
    )
    if existing is None:
        existing = db.scalar(
            select(RaceSession).where(
                RaceSession.client_session_id == client_session_id,
                RaceSession.user_id == user_id,
            )
        )
    return existing


def _is_blank_text(value: str | None) -> bool:
    return value is None or not value.strip()


def _parse_splits(splits_json: str | None) -> list[dict[str, object]]:
    if not splits_json:
        return []
    try:
        parsed = json.loads(splits_json)
    except json.JSONDecodeError:
        return []
    if not isinstance(parsed, list):
        return []
    return [item for item in parsed if isinstance(item, dict)]


def _is_personal_best(db: Session, session: RaceSession) -> bool:
    if not session.is_valid_for_ranking:
        return False
    best_time = db.scalar(
        select(func.min(RaceSession.total_time_seconds)).where(
            RaceSession.team_id == session.team_id,
            RaceSession.trajectory_id == session.trajectory_id,
            RaceSession.is_valid_for_ranking.is_(True),
        )
    )
    return best_time is not None and session.total_time_seconds <= float(best_time)


def _to_history_session(
    session: RaceSession,
    trajectory: Trajectory,
    team: Team,
    *,
    is_personal_best: bool,
) -> HistorySession:
    return HistorySession(
        id=str(session.id),
        date=session.end_time,
        segment_name=trajectory.name,
        time_str=format_time(session.total_time_seconds),
        average_speed_kmh=session.average_speed_kmh,
        average_stroke_rate=(
            round(session.average_stroke_rate)
            if session.average_stroke_rate is not None
            else None
        ),
        trajectory_id=str(session.trajectory_id),
        team_id=str(session.team_id),
        team_name=team.name,
        boat_type=team.boat_type,
        total_time_seconds=session.total_time_seconds,
        sync_score=session.sync_score,
        wind_conditions=session.wind_conditions,
        weather_conditions=session.weather_conditions,
        notes=session.notes,
        is_personal_best=is_personal_best,
        client_session_id=session.client_session_id,
        timing_source=session.timing_source,
        is_valid_for_ranking=session.is_valid_for_ranking,
        splits=_parse_splits(session.splits_json),
        personal_sync_pct=session.personal_sync_pct,
        personal_avg_offset_ms=session.personal_avg_offset_ms,
    )


@router.get("/", response_model=list[HistorySession])
async def get_history(
    team_id: str | None = Query(None),
    trajectory_id: str | None = Query(None),
    scope: Literal["all", "mine", "team"] = Query("all"),
    user: dict[str, object] = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    keycloak_id = user["sub"]
    db_user = db.scalar(select(User).where(User.keycloak_id == keycloak_id))
    if not db_user:
        return []

    my_team_ids = list(
        db.execute(select(TeamMember.team_id).where(TeamMember.user_id == db_user.id))
        .scalars()
        .all()
    )

    stmt = (
        select(RaceSession, Trajectory, Team)
        .join(Trajectory, RaceSession.trajectory_id == Trajectory.id)
        .join(Team, RaceSession.team_id == Team.id)
    )

    if scope == "mine":
        stmt = stmt.where(RaceSession.user_id == db_user.id)
    elif scope == "team":
        if not my_team_ids:
            return []
        stmt = stmt.where(RaceSession.team_id.in_(my_team_ids))
    else:
        if my_team_ids:
            stmt = stmt.where(
                or_(
                    RaceSession.user_id == db_user.id,
                    RaceSession.team_id.in_(my_team_ids),
                )
            )
        else:
            stmt = stmt.where(RaceSession.user_id == db_user.id)

    if team_id is not None:
        stmt = stmt.where(RaceSession.team_id == _parse_uuid(team_id, "team_id"))
    if trajectory_id is not None:
        stmt = stmt.where(
            RaceSession.trajectory_id == _parse_uuid(trajectory_id, "trajectory_id")
        )

    stmt = stmt.order_by(RaceSession.end_time.desc())
    results = db.execute(stmt).all()
    if not results:
        return []

    result_team_ids = {session.team_id for session, _, _ in results}
    result_trajectory_ids = {session.trajectory_id for session, _, _ in results}
    pb_rows = db.execute(
        select(
            RaceSession.team_id,
            RaceSession.trajectory_id,
            func.min(RaceSession.total_time_seconds),
        )
        .where(
            RaceSession.team_id.in_(result_team_ids),
            RaceSession.trajectory_id.in_(result_trajectory_ids),
            RaceSession.is_valid_for_ranking.is_(True),
        )
        .group_by(RaceSession.team_id, RaceSession.trajectory_id)
    ).all()
    best_by_pair: dict[tuple[uuid.UUID, uuid.UUID], float] = {
        (t_id, traj_id): float(best_time) for t_id, traj_id, best_time in pb_rows
    }

    history_items: list[HistorySession] = []
    for session, trajectory, team in results:
        best_time = best_by_pair.get((session.team_id, session.trajectory_id))
        is_pb = (
            session.is_valid_for_ranking
            and best_time is not None
            and session.total_time_seconds <= best_time
        )
        history_items.append(
            _to_history_session(
                session,
                trajectory,
                team,
                is_personal_best=is_pb,
            )
        )
    return history_items


@router.post("/", response_model=HistorySession)
async def create_history(
    data: RaceSessionCreate,
    user: dict[str, object] = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    keycloak_id = user["sub"]
    db_user = db.scalar(select(User).where(User.keycloak_id == keycloak_id))
    if not db_user:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="User not found"
        )

    team_uuid = _parse_uuid(data.team_id, "team_id")
    trajectory_uuid = _parse_uuid(data.trajectory_id, "trajectory_id")

    team = db.get(Team, team_uuid)
    if not team:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Team not found"
        )

    membership = db.scalar(
        select(TeamMember).where(
            TeamMember.team_id == team_uuid,
            TeamMember.user_id == db_user.id,
        )
    )
    if not membership:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Not a member of this team",
        )

    trajectory = db.get(Trajectory, trajectory_uuid)
    if not trajectory:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Trajectory not found"
        )

    normalized_client_session_id = (
        data.client_session_id.strip() or None
        if data.client_session_id is not None
        else None
    )
    incoming_is_valid = data.timing_source == "gate" and (
        data.is_valid_for_ranking is not False
    )

    if normalized_client_session_id is not None:
        existing_session = _find_existing_by_client_session_id(
            db, normalized_client_session_id, team_uuid, db_user.id
        )
        if existing_session is not None:
            existing_utc = _as_utc(existing_session.start_time)
            incoming_utc = _as_utc(data.start_time)
            if abs((existing_utc - incoming_utc).total_seconds()) > 120.0:
                suffix = f"__dup_{int(incoming_utc.timestamp())}"
                max_prefix = 64 - len(suffix)
                normalized_client_session_id = (
                    f"{normalized_client_session_id[:max_prefix]}{suffix}"
                )
                existing_session = _find_existing_by_client_session_id(
                    db, normalized_client_session_id, team_uuid, db_user.id
                )

        if existing_session is not None:
            merged = False
            is_gate_upgrade = (
                data.timing_source == "gate"
                and incoming_is_valid
                and existing_session.timing_source != "gate"
            )
            if is_gate_upgrade:
                existing_session.start_time = data.start_time
                existing_session.end_time = data.end_time
                existing_session.total_time_seconds = data.total_time_seconds
                existing_session.average_speed_kmh = data.average_speed_kmh
                existing_session.average_stroke_rate = data.average_stroke_rate
                if data.sync_score is not None:
                    existing_session.sync_score = data.sync_score
                existing_session.timing_source = data.timing_source
                existing_session.is_valid_for_ranking = True
                if data.splits:
                    existing_session.splits_json = json.dumps(data.splits)
                merged = True
            elif data.splits and not _parse_splits(existing_session.splits_json):
                existing_session.splits_json = json.dumps(data.splits)
                merged = True

            if _is_blank_text(existing_session.wind_conditions) and not _is_blank_text(
                data.wind_conditions
            ):
                existing_session.wind_conditions = data.wind_conditions
                merged = True
            if _is_blank_text(
                existing_session.weather_conditions
            ) and not _is_blank_text(data.weather_conditions):
                existing_session.weather_conditions = data.weather_conditions
                merged = True
            if _is_blank_text(existing_session.notes) and not _is_blank_text(
                data.notes
            ):
                existing_session.notes = data.notes
                merged = True
            if (
                existing_session.personal_sync_pct is None
                and data.personal_sync_pct is not None
            ):
                existing_session.personal_sync_pct = data.personal_sync_pct
                merged = True
            if (
                existing_session.personal_avg_offset_ms is None
                and data.personal_avg_offset_ms is not None
            ):
                existing_session.personal_avg_offset_ms = data.personal_avg_offset_ms
                merged = True
            if merged:
                db.commit()
                db.refresh(existing_session)

            existing_trajectory = (
                db.get(Trajectory, existing_session.trajectory_id) or trajectory
            )
            existing_team = db.get(Team, existing_session.team_id) or team
            return _to_history_session(
                existing_session,
                existing_trajectory,
                existing_team,
                is_personal_best=_is_personal_best(db, existing_session),
            )

    splits_json = json.dumps(data.splits) if data.splits is not None else None

    new_session = RaceSession(
        team_id=team_uuid,
        trajectory_id=trajectory_uuid,
        user_id=db_user.id,
        start_time=data.start_time,
        end_time=data.end_time,
        total_time_seconds=data.total_time_seconds,
        average_speed_kmh=data.average_speed_kmh,
        average_stroke_rate=data.average_stroke_rate,
        sync_score=data.sync_score,
        wind_conditions=data.wind_conditions,
        weather_conditions=data.weather_conditions,
        notes=data.notes,
        client_session_id=normalized_client_session_id,
        timing_source=data.timing_source,
        is_valid_for_ranking=incoming_is_valid,
        splits_json=splits_json,
        personal_sync_pct=data.personal_sync_pct,
        personal_avg_offset_ms=data.personal_avg_offset_ms,
    )

    db.add(new_session)
    db.commit()
    db.refresh(new_session)

    return _to_history_session(
        new_session,
        trajectory,
        team,
        is_personal_best=_is_personal_best(db, new_session),
    )


@router.patch("/{session_id}", response_model=HistorySession)
async def update_history(
    session_id: uuid.UUID,
    data: RaceSessionUpdate,
    user: dict[str, object] = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    keycloak_id = user["sub"]
    db_user = db.scalar(select(User).where(User.keycloak_id == keycloak_id))
    if not db_user:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="User not found"
        )

    session = db.get(RaceSession, session_id)
    if not session:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Race session not found"
        )

    is_creator = session.user_id == db_user.id
    if not is_creator:
        leader_membership = db.scalar(
            select(TeamMember).where(
                TeamMember.team_id == session.team_id,
                TeamMember.user_id == db_user.id,
                TeamMember.role == "leader",
            )
        )
        if not leader_membership:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Not authorized to update this session",
            )

    if "wind_conditions" in data.model_fields_set:
        session.wind_conditions = data.wind_conditions
    if "weather_conditions" in data.model_fields_set:
        session.weather_conditions = data.weather_conditions
    if "notes" in data.model_fields_set:
        session.notes = data.notes

    db.commit()
    db.refresh(session)

    trajectory = db.get(Trajectory, session.trajectory_id)
    team = db.get(Team, session.team_id)
    if not trajectory or not team:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Associated team or trajectory not found",
        )

    return _to_history_session(
        session,
        trajectory,
        team,
        is_personal_best=_is_personal_best(db, session),
    )


@router.delete("/{session_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_history(
    session_id: uuid.UUID,
    user: dict[str, object] = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    keycloak_id = user["sub"]
    db_user = db.scalar(select(User).where(User.keycloak_id == keycloak_id))
    if not db_user:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="User not found"
        )

    session = db.get(RaceSession, session_id)
    if not session:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Race session not found"
        )

    is_creator = session.user_id == db_user.id
    if not is_creator:
        leader_membership = db.scalar(
            select(TeamMember).where(
                TeamMember.team_id == session.team_id,
                TeamMember.user_id == db_user.id,
                TeamMember.role == "leader",
            )
        )
        if not leader_membership:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Not authorized to delete this session",
            )

    db.delete(session)
    db.commit()
    return None
