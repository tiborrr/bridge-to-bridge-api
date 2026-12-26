import uuid

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from bridge_to_bridge_api.auth.keycloak import get_current_user
from bridge_to_bridge_api.core.database import get_db
from bridge_to_bridge_api.models.race_session import RaceSession
from bridge_to_bridge_api.models.team import Team
from bridge_to_bridge_api.models.trajectory import Trajectory
from bridge_to_bridge_api.schemas.trajectory import (
    TrajectoryBenchmark,
    TrajectoryCreate,
    TrajectoryResponse,
    TrajectoryUpdate,
)

router = APIRouter(dependencies=[Depends(get_current_user)])


@router.get("/", response_model=list[TrajectoryResponse])
def get_trajectories(db: Session = Depends(get_db)):
    """Retrieve all active trajectories."""
    trajectories = db.execute(select(Trajectory)).scalars().all()
    return trajectories


@router.get("/{trajectory_id}/benchmark", response_model=TrajectoryBenchmark)
def get_trajectory_benchmark(
    trajectory_id: uuid.UUID,
    team_id: uuid.UUID | None = None,
    boat_type: str | None = None,
    db: Session = Depends(get_db),
):
    """Retrieve course record and optional team best benchmark for a trajectory."""
    db_trajectory = db.get(Trajectory, trajectory_id)
    if not db_trajectory:
        raise HTTPException(status_code=404, detail="Trajectory not found")

    course_stmt = (
        select(RaceSession, Team)
        .join(Team, RaceSession.team_id == Team.id)
        .where(
            RaceSession.trajectory_id == trajectory_id,
            RaceSession.is_valid_for_ranking.is_(True),
        )
    )
    if boat_type:
        course_stmt = course_stmt.where(Team.boat_type == boat_type)

    course_row = db.execute(
        course_stmt.order_by(
            RaceSession.total_time_seconds.asc(), RaceSession.end_time.desc()
        ).limit(1)
    ).first()

    team_row = None
    if team_id is not None:
        team_row = db.execute(
            select(RaceSession, Team)
            .join(Team, RaceSession.team_id == Team.id)
            .where(
                RaceSession.trajectory_id == trajectory_id,
                RaceSession.team_id == team_id,
                RaceSession.is_valid_for_ranking.is_(True),
            )
            .order_by(RaceSession.total_time_seconds.asc(), RaceSession.end_time.desc())
            .limit(1)
        ).first()

    return TrajectoryBenchmark(
        trajectory_id=str(trajectory_id),
        team_best_time_seconds=(
            team_row[0].total_time_seconds if team_row is not None else None
        ),
        team_best_speed_kmh=(
            team_row[0].average_speed_kmh if team_row is not None else None
        ),
        team_best_team_name=team_row[1].name if team_row is not None else None,
        course_record_time_seconds=(
            course_row[0].total_time_seconds if course_row is not None else None
        ),
        course_record_speed_kmh=(
            course_row[0].average_speed_kmh if course_row is not None else None
        ),
        course_record_team_name=(
            course_row[1].name if course_row is not None else None
        ),
        course_record_boat_type=(
            course_row[1].boat_type if course_row is not None else None
        ),
    )


@router.get("/{trajectory_id}", response_model=TrajectoryResponse)
def get_trajectory(trajectory_id: uuid.UUID, db: Session = Depends(get_db)):
    """Retrieve a specific trajectory by ID."""
    db_trajectory = db.get(Trajectory, trajectory_id)
    if not db_trajectory:
        raise HTTPException(status_code=404, detail="Trajectory not found")
    return db_trajectory


@router.post(
    "/", response_model=TrajectoryResponse, status_code=status.HTTP_201_CREATED
)
def create_trajectory(trajectory: TrajectoryCreate, db: Session = Depends(get_db)):
    """Create a new trajectory."""
    db_trajectory = Trajectory(**trajectory.model_dump())
    db.add(db_trajectory)
    db.commit()
    db.refresh(db_trajectory)
    return db_trajectory


@router.put("/{trajectory_id}", response_model=TrajectoryResponse)
def update_trajectory(
    trajectory_id: uuid.UUID,
    trajectory: TrajectoryUpdate,
    db: Session = Depends(get_db),
):
    """Update an existing trajectory."""
    db_trajectory = db.get(Trajectory, trajectory_id)
    if not db_trajectory:
        raise HTTPException(status_code=404, detail="Trajectory not found")

    for key, value in trajectory.model_dump().items():
        setattr(db_trajectory, key, value)

    db.commit()
    db.refresh(db_trajectory)
    return db_trajectory


@router.delete("/{trajectory_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_trajectory(trajectory_id: uuid.UUID, db: Session = Depends(get_db)):
    """Delete a trajectory."""
    db_trajectory = db.get(Trajectory, trajectory_id)
    if not db_trajectory:
        raise HTTPException(status_code=404, detail="Trajectory not found")

    db.delete(db_trajectory)
    db.commit()
    return None
