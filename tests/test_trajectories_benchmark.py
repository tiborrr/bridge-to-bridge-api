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


def test_trajectory_benchmark_excludes_invalid_and_supports_boat_type_filter(
    client: TestClient, db_session: Session
):
    traj = _make_trajectory(db_session, "Class Benchmark Course")
    team_eight = Team(name="Fast Eight", boat_type="8+")
    team_c4_fast = Team(name="Fast C4+", boat_type="C4+")
    team_c4_mine = Team(name="Mine C4+", boat_type="C4+")
    db_session.add_all([team_eight, team_c4_fast, team_c4_mine])
    db_session.flush()

    now = datetime.now(UTC)
    db_session.add_all(
        [
            # Valid 8+ overall course record
            RaceSession(
                team_id=team_eight.id,
                trajectory_id=traj.id,
                start_time=now - timedelta(minutes=20),
                end_time=now - timedelta(minutes=16),
                total_time_seconds=230.0,
                average_speed_kmh=16.0,
                average_stroke_rate=33.0,
                timing_source="gate",
                is_valid_for_ranking=True,
            ),
            # Faster INVALID simulated run on C4+ — MUST be ignored!
            RaceSession(
                team_id=team_c4_mine.id,
                trajectory_id=traj.id,
                start_time=now - timedelta(minutes=15),
                end_time=now - timedelta(minutes=13),
                total_time_seconds=150.0,
                average_speed_kmh=24.0,
                average_stroke_rate=36.0,
                timing_source="simulated",
                is_valid_for_ranking=False,
            ),
            # Valid C4+ class record
            RaceSession(
                team_id=team_c4_fast.id,
                trajectory_id=traj.id,
                start_time=now - timedelta(minutes=12),
                end_time=now - timedelta(minutes=7),
                total_time_seconds=270.0,
                average_speed_kmh=13.8,
                average_stroke_rate=29.0,
                timing_source="gate",
                is_valid_for_ranking=True,
            ),
            # Valid slower C4+ run for team_c4_mine
            RaceSession(
                team_id=team_c4_mine.id,
                trajectory_id=traj.id,
                start_time=now - timedelta(minutes=6),
                end_time=now - timedelta(minutes=1),
                total_time_seconds=290.0,
                average_speed_kmh=12.9,
                average_stroke_rate=None,
                timing_source="gate",
                is_valid_for_ranking=True,
            ),
        ]
    )
    db_session.commit()

    app.dependency_overrides[get_current_user] = lambda: {"sub": "bench-user"}

    # Overall benchmark: ignores simulated 150s run, returns 8+ 230s record & 290s team
    res_all = client.get(
        f"/api/v1/trajectories/{traj.id}/benchmark",
        params={"team_id": str(team_c4_mine.id)},
    )
    assert res_all.status_code == 200
    assert res_all.json() == {
        "trajectory_id": str(traj.id),
        "team_best_time_seconds": 290.0,
        "team_best_speed_kmh": 12.9,
        "team_best_team_name": "Mine C4+",
        "course_record_time_seconds": 230.0,
        "course_record_speed_kmh": 16.0,
        "course_record_team_name": "Fast Eight",
        "course_record_boat_type": "8+",
    }

    # Boat-class filtered benchmark (?boat_type=C4+): returns Fast C4+ 270s record
    res_c4 = client.get(
        f"/api/v1/trajectories/{traj.id}/benchmark",
        params={"team_id": str(team_c4_mine.id), "boat_type": "C4+"},
    )
    assert res_c4.status_code == 200
    assert res_c4.json() == {
        "trajectory_id": str(traj.id),
        "team_best_time_seconds": 290.0,
        "team_best_speed_kmh": 12.9,
        "team_best_team_name": "Mine C4+",
        "course_record_time_seconds": 270.0,
        "course_record_speed_kmh": 13.8,
        "course_record_team_name": "Fast C4+",
        "course_record_boat_type": "C4+",
    }

    # Boat-class with no valid sessions returns None for course record
    res_1x = client.get(
        f"/api/v1/trajectories/{traj.id}/benchmark",
        params={"boat_type": "1x"},
    )
    assert res_1x.status_code == 200
    assert res_1x.json()["course_record_time_seconds"] is None


def test_dashboard_live_backward_compatible(client: TestClient):
    app.dependency_overrides[get_current_user] = lambda: {"sub": "bench-user"}
    res = client.get("/api/v1/dashboard/live")
    assert res.status_code == 200
    data = res.json()
    assert "speed_kmh" in data
    assert "stroke_rate" in data
    assert "opponent" in data
