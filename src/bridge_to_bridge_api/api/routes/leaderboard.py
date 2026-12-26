import uuid

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from bridge_to_bridge_api.auth.keycloak import get_current_user
from bridge_to_bridge_api.core.database import get_db
from bridge_to_bridge_api.models.race_session import RaceSession
from bridge_to_bridge_api.models.team import Team, TeamMember
from bridge_to_bridge_api.models.user import User
from bridge_to_bridge_api.schemas.rowing import LeaderboardEntry, TeamInfo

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


@router.get("/", response_model=list[LeaderboardEntry])
async def get_leaderboard(
    trajectory_id: str | None = Query(None),
    boat_type: str | None = Query(None),
    user: dict[str, object] = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    keycloak_id = user.get("sub")
    my_team_ids: set[uuid.UUID] = set()
    db_user = db.scalar(select(User).where(User.keycloak_id == keycloak_id))
    if db_user is not None:
        my_team_ids = set(
            db.execute(
                select(TeamMember.team_id).where(TeamMember.user_id == db_user.id)
            )
            .scalars()
            .all()
        )

    rn = (
        func.row_number()
        .over(
            partition_by=RaceSession.team_id,
            order_by=(
                RaceSession.total_time_seconds.asc(),
                RaceSession.end_time.desc(),
            ),
        )
        .label("rn")
    )

    ranked_subq = (
        select(RaceSession.id.label("session_id"), rn)
        .join(Team, RaceSession.team_id == Team.id)
        .where(RaceSession.is_valid_for_ranking.is_(True))
    )
    if trajectory_id:
        ranked_subq = ranked_subq.where(
            RaceSession.trajectory_id == _parse_uuid(trajectory_id, "trajectory_id")
        )
    if boat_type:
        ranked_subq = ranked_subq.where(Team.boat_type == boat_type)

    ranked_cte = ranked_subq.subquery()

    stmt = (
        select(RaceSession, Team)
        .join(ranked_cte, RaceSession.id == ranked_cte.c.session_id)
        .join(Team, RaceSession.team_id == Team.id)
        .where(ranked_cte.c.rn == 1)
        .order_by(RaceSession.total_time_seconds.asc(), RaceSession.end_time.desc())
        .limit(100)
    )

    results = db.execute(stmt).all()
    if not results:
        return []

    fastest_time = results[0][0].total_time_seconds

    leaderboard: list[LeaderboardEntry] = []
    for index, (session, team) in enumerate(results):
        leaderboard.append(
            LeaderboardEntry(
                position=index + 1,
                team=TeamInfo(
                    id=str(team.id),
                    name=team.name,
                    boat_type=team.boat_type,
                ),
                wind_conditions=session.wind_conditions or "",
                weather_conditions=session.weather_conditions or "",
                time_str=format_time(session.total_time_seconds),
                total_time_seconds=session.total_time_seconds,
                average_speed_kmh=session.average_speed_kmh,
                average_stroke_rate=(
                    round(session.average_stroke_rate)
                    if session.average_stroke_rate is not None
                    else None
                ),
                date=session.end_time,
                delta_seconds=round(session.total_time_seconds - fastest_time, 2),
                is_my_team=team.id in my_team_ids,
            )
        )

    return leaderboard
