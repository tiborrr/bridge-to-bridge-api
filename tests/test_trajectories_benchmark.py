import uuid
from datetime import UTC, datetime, timedelta

from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from bridge_to_bridge_api.auth.keycloak import get_current_user
from bridge_to_bridge_api.main import app
from bridge_to_bridge_api.models.race_session import RaceSession
from bridge_to_bridge_api.models.team import Team
from bridge_to_bridge_api.models.trajectory import Trajectory


def _make_trajectory(db: Session, name: str) -> Trajectory:
    traj = Trajectory(
        name=name,
        start_bridge_name="Start",
        start_north_lat=52.25,
        start_north_lng=6.14,
        start_south_lat=52.24,
        start_south_lng=6.15,
        start_direction_bearing=150.0,
        finish_bridge_name="Finish",
        finish_north_lat=52.23,
        finish_north_lng=6.16,
        finish_south_lat=52.22,
        finish_south_lng=6.17,
        finish_direction_bearing=150.0,
    )
    db.add(traj)
    db.commit()
    db.refresh(traj)
    return traj


def test_trajectory_benchmark_empty_and_404(client: TestClient, db_session: Session):
    traj = _make_trajectory(db_session, "Empty Benchmark Course")
    app.dependency_overrides[get_current_user] = lambda: {"sub": "bench-user"}

    res = client.get(f"/api/v1/trajectories/{traj.id}/benchmark")
    assert res.status_code == 200
    assert res.json() == {
        "trajectory_id": str(traj.id),
        "team_best_time_seconds": None,
        "team_best_speed_kmh": None,
        "team_best_team_name": None,
        "course_record_time_seconds": None,
        "course_record_speed_kmh": None,
        "course_record_team_name": None,
        "course_record_boat_type": None,
    }

    missing = client.get(f"/api/v1/trajectories/{uuid.uuid4()}/benchmark")
    assert missing.status_code == 404


def test_trajectory_benchmark_course_record_and_team_best(
    client: TestClient, db_session: Session
):
    traj = _make_trajectory(db_session, "Benchmark IJssel")
    other_traj = _make_trajectory(db_session, "Other Course")

    team_fast = Team(name="Team Fast", boat_type="8+")
    team_mine = Team(name="Team Mine", boat_type="C4+")
    db_session.add_all([team_fast, team_mine])
    db_session.flush()

    now = datetime.now(UTC)
    db_session.add_all(
        [
            # Fastest overall on traj
            RaceSession(
                team_id=team_fast.id,
                trajectory_id=traj.id,
                start_time=now - timedelta(minutes=10),
                end_time=now - timedelta(minutes=5),
                total_time_seconds=240.5,
                average_speed_kmh=15.2,
                average_stroke_rate=31.0,
            ),
            # Slower run for team_mine on traj
            RaceSession(
                team_id=team_mine.id,
                trajectory_id=traj.id,
                start_time=now - timedelta(minutes=20),
                end_time=now - timedelta(minutes=15),
                total_time_seconds=310.0,
                average_speed_kmh=12.0,
                average_stroke_rate=26.0,
            ),
            # Best run for team_mine on traj
            RaceSession(
                team_id=team_mine.id,
                trajectory_id=traj.id,
                start_time=now - timedelta(minutes=8),
                end_time=now - timedelta(minutes=3),
                total_time_seconds=275.0,
                average_speed_kmh=13.5,
                average_stroke_rate=28.5,
            ),
            # Even faster session on a DIFFERENT trajectory — must be ignored
            RaceSession(
                team_id=team_mine.id,
                trajectory_id=other_traj.id,
                start_time=now - timedelta(minutes=4),
                end_time=now - timedelta(minutes=1),
                total_time_seconds=120.0,
                average_speed_kmh=18.0,
                average_stroke_rate=34.0,
            ),
        ]
    )
    db_session.commit()

    app.dependency_overrides[get_current_user] = lambda: {"sub": "bench-user"}

    # Without team_id: only course record populated
    res_no_team = client.get(f"/api/v1/trajectories/{traj.id}/benchmark")
    assert res_no_team.status_code == 200
    assert res_no_team.json() == {
        "trajectory_id": str(traj.id),
        "team_best_time_seconds": None,
        "team_best_speed_kmh": None,
        "team_best_team_name": None,
        "course_record_time_seconds": 240.5,
        "course_record_speed_kmh": 15.2,
        "course_record_team_name": "Team Fast",
        "course_record_boat_type": "8+",
    }

    # With team_id: both team best and course record populated
    res_with_team = client.get(
        f"/api/v1/trajectories/{traj.id}/benchmark",
        params={"team_id": str(team_mine.id)},
    )
    assert res_with_team.status_code == 200
    assert res_with_team.json() == {
        "trajectory_id": str(traj.id),
        "team_best_time_seconds": 275.0,
        "team_best_speed_kmh": 13.5,
        "team_best_team_name": "Team Mine",
        "course_record_time_seconds": 240.5,
        "course_record_speed_kmh": 15.2,
        "course_record_team_name": "Team Fast",
        "course_record_boat_type": "8+",
    }


def test_dashboard_live_backward_compatible(client: TestClient):
    app.dependency_overrides[get_current_user] = lambda: {"sub": "bench-user"}
    res = client.get("/api/v1/dashboard/live")
    assert res.status_code == 200
    data = res.json()
    assert "speed_kmh" in data
    assert "stroke_rate" in data
    assert "opponent" in data
