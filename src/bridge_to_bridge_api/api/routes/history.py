import uuid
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
        average_stroke_rate=round(session.average_stroke_rate),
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
        )
        .group_by(RaceSession.team_id, RaceSession.trajectory_id)
    ).all()
    best_by_pair: dict[tuple[uuid.UUID, uuid.UUID], float] = {
        (t_id, traj_id): float(best_time) for t_id, traj_id, best_time in pb_rows
    }

    return [
        _to_history_session(
            session,
            trajectory,
            team,
            is_personal_best=(
                session.total_time_seconds
                <= best_by_pair.get(
                    (session.team_id, session.trajectory_id),
                    session.total_time_seconds,
                )
            ),
        )
        for session, trajectory, team in results
    ]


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
    )

    db.add(new_session)
    db.commit()
    db.refresh(new_session)

    best_time = db.scalar(
        select(func.min(RaceSession.total_time_seconds)).where(
            RaceSession.team_id == team_uuid,
            RaceSession.trajectory_id == trajectory_uuid,
        )
    )
    is_pb = best_time is not None and new_session.total_time_seconds <= float(best_time)

    return _to_history_session(
        new_session,
        trajectory,
        team,
        is_personal_best=is_pb,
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

    best_time = db.scalar(
        select(func.min(RaceSession.total_time_seconds)).where(
            RaceSession.team_id == session.team_id,
            RaceSession.trajectory_id == session.trajectory_id,
        )
    )
    is_pb = best_time is not None and session.total_time_seconds <= float(best_time)

    return _to_history_session(
        session,
        trajectory,
        team,
        is_personal_best=is_pb,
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
