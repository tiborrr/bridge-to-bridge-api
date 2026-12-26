import uuid
from datetime import UTC, datetime, timedelta

from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from bridge_to_bridge_api.auth.keycloak import get_current_user
from bridge_to_bridge_api.main import app
from bridge_to_bridge_api.models.race_session import RaceSession
from bridge_to_bridge_api.models.team import Team, TeamMember
from bridge_to_bridge_api.models.trajectory import Trajectory
from bridge_to_bridge_api.models.user import User


def _make_trajectory(db: Session, name: str) -> Trajectory:
    traj = Trajectory(
        name=name,
        start_bridge_name="Start",
        start_north_lat=52.25,
        start_north_lng=6.14,
        start_south_lat=52.24,
        start_south_lng=6.15,
        start_direction_bearing=155.0,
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


def test_history_create_visibility_scopes_pb_and_delete(
    client: TestClient, db_session: Session
):
    leader = User(
        keycloak_id="hist-leader", email="hist.leader@example.com", name="Lead"
    )
    teammate = User(keycloak_id="hist-mate", email="hist.mate@example.com", name="Mate")
    outsider = User(
        keycloak_id="hist-outsider", email="hist.out@example.com", name="Out"
    )
    team = Team(name="History Crew", boat_type="C4+")
    other_team = Team(name="Rival Crew", boat_type="8+")
    traj = _make_trajectory(db_session, "History Segment")

    db_session.add_all([leader, teammate, outsider, team, other_team])
    db_session.flush()
    db_session.add_all(
        [
            TeamMember(team_id=team.id, user_id=leader.id, role="leader"),
            TeamMember(team_id=team.id, user_id=teammate.id, role="member"),
            TeamMember(team_id=other_team.id, user_id=outsider.id, role="leader"),
        ]
    )
    db_session.commit()

    now = datetime.now(UTC)

    # Non-existent team -> 404
    app.dependency_overrides[get_current_user] = lambda: {"sub": leader.keycloak_id}
    res_404 = client.post(
        "/api/v1/history/",
        json={
            "team_id": str(uuid.uuid4()),
            "trajectory_id": str(traj.id),
            "start_time": (now - timedelta(minutes=6)).isoformat(),
            "end_time": now.isoformat(),
            "total_time_seconds": 300.0,
            "average_speed_kmh": 12.5,
            "average_stroke_rate": 27.0,
        },
    )
    assert res_404.status_code == 404

    # Non-member posting for team -> 403
    app.dependency_overrides[get_current_user] = lambda: {"sub": outsider.keycloak_id}
    res_403 = client.post(
        "/api/v1/history/",
        json={
            "team_id": str(team.id),
            "trajectory_id": str(traj.id),
            "start_time": (now - timedelta(minutes=6)).isoformat(),
            "end_time": now.isoformat(),
            "total_time_seconds": 300.0,
            "average_speed_kmh": 12.5,
            "average_stroke_rate": 27.0,
        },
    )
    assert res_403.status_code == 403

    # Outsider records a session on other_team (should not appear in leader's history)
    res_other = client.post(
        "/api/v1/history/",
        json={
            "team_id": str(other_team.id),
            "trajectory_id": str(traj.id),
            "start_time": (now - timedelta(minutes=10)).isoformat(),
            "end_time": (now - timedelta(minutes=5)).isoformat(),
            "total_time_seconds": 250.0,
            "average_speed_kmh": 15.0,
            "average_stroke_rate": 32.0,
        },
    )
    assert res_other.status_code == 200

    # Leader records slower session first -> PB at creation time
    app.dependency_overrides[get_current_user] = lambda: {"sub": leader.keycloak_id}
    res_s1 = client.post(
        "/api/v1/history/",
        json={
            "team_id": str(team.id),
            "trajectory_id": str(traj.id),
            "start_time": (now - timedelta(minutes=12)).isoformat(),
            "end_time": (now - timedelta(minutes=7)).isoformat(),
            "total_time_seconds": 310.0,
            "average_speed_kmh": 12.2,
            "average_stroke_rate": 26.8,
            "sync_score": 84,
            "wind_conditions": "ZW 3 Bft",
            "weather_conditions": "Zonnig",
            "notes": "Warm-up piece",
        },
    )
    assert res_s1.status_code == 200
    s1 = res_s1.json()
    assert s1["segment_name"] == "History Segment"
    assert s1["trajectory_id"] == str(traj.id)
    assert s1["team_id"] == str(team.id)
    assert s1["team_name"] == "History Crew"
    assert s1["boat_type"] == "C4+"
    assert s1["total_time_seconds"] == 310.0
    assert s1["sync_score"] == 84
    assert s1["wind_conditions"] == "ZW 3 Bft"
    assert s1["weather_conditions"] == "Zonnig"
    assert s1["notes"] == "Warm-up piece"
    assert s1["is_personal_best"] is True

    # Teammate records a FASTER session on same team + trajectory -> becomes new PB
    app.dependency_overrides[get_current_user] = lambda: {"sub": teammate.keycloak_id}
    res_s2 = client.post(
        "/api/v1/history/",
        json={
            "team_id": str(team.id),
            "trajectory_id": str(traj.id),
            "start_time": (now - timedelta(minutes=6)).isoformat(),
            "end_time": (now - timedelta(minutes=1)).isoformat(),
            "total_time_seconds": 285.5,
            "average_speed_kmh": 13.8,
            "average_stroke_rate": 29.4,
            "sync_score": 93,
            "wind_conditions": "W 2 Bft",
            "weather_conditions": "Bewolkt",
            "notes": "Race pace!",
        },
    )
    assert res_s2.status_code == 200
    s2 = res_s2.json()
    assert s2["is_personal_best"] is True

    # Leader queries GET /api/v1/history/ with scope=all -> sees both s1 and s2
    app.dependency_overrides[get_current_user] = lambda: {"sub": leader.keycloak_id}
    all_hist = client.get(
        "/api/v1/history/",
        params={"trajectory_id": str(traj.id), "scope": "all"},
    )
    assert all_hist.status_code == 200
    all_items = all_hist.json()
    assert [item["id"] for item in all_items] == [s2["id"], s1["id"]]
    assert all_items[0]["is_personal_best"] is True
    assert all_items[1]["is_personal_best"] is False

    # scope=mine returns only s1 (and is_personal_best is still False vs team's s2!)
    mine_hist = client.get(
        "/api/v1/history/",
        params={"team_id": str(team.id), "scope": "mine"},
    )
    assert mine_hist.status_code == 200
    mine_items = mine_hist.json()
    assert [item["id"] for item in mine_items] == [s1["id"]]
    assert mine_items[0]["is_personal_best"] is False

    # scope=team returns both s2 and s1
    team_hist = client.get("/api/v1/history/", params={"scope": "team"})
    assert team_hist.status_code == 200
    assert {item["id"] for item in team_hist.json()} == {s1["id"], s2["id"]}

    # Delete permissions:
    # Teammate (regular member) cannot delete leader's s1 -> 403
    app.dependency_overrides[get_current_user] = lambda: {"sub": teammate.keycloak_id}
    assert client.delete(f"/api/v1/history/{s1['id']}").status_code == 403

    # Leader CAN delete teammate's s2 -> 204
    app.dependency_overrides[get_current_user] = lambda: {"sub": leader.keycloak_id}
    assert client.delete(f"/api/v1/history/{s2['id']}").status_code == 204

    # Leader (creator) deletes own s1 -> 204
    assert client.delete(f"/api/v1/history/{s1['id']}").status_code == 204
    assert (
        client.get("/api/v1/history/", params={"trajectory_id": str(traj.id)}).json()
        == []
    )


def test_history_patch_creator_leader_403_and_404(
    client: TestClient, db_session: Session
):
    leader = User(
        keycloak_id="patch-leader", email="patch.leader@example.com", name="Lead"
    )
    steer = User(
        keycloak_id="patch-steer", email="patch.steer@example.com", name="Steer"
    )
    member = User(
        keycloak_id="patch-member", email="patch.member@example.com", name="Member"
    )
    team = Team(name="Patch Crew", boat_type="C4+")
    traj = _make_trajectory(db_session, "Patch Segment")

    db_session.add_all([leader, steer, member, team])
    db_session.flush()
    db_session.add_all(
        [
            TeamMember(team_id=team.id, user_id=leader.id, role="leader"),
            TeamMember(team_id=team.id, user_id=steer.id, role="steer"),
            TeamMember(team_id=team.id, user_id=member.id, role="member"),
        ]
    )
    db_session.commit()

    now = datetime.now(UTC)

    # Steer records an auto-saved session with no wind/weather/notes yet
    app.dependency_overrides[get_current_user] = lambda: {"sub": steer.keycloak_id}
    created = client.post(
        "/api/v1/history/",
        json={
            "team_id": str(team.id),
            "trajectory_id": str(traj.id),
            "start_time": (now - timedelta(minutes=6)).isoformat(),
            "end_time": now.isoformat(),
            "total_time_seconds": 290.0,
            "average_speed_kmh": 13.4,
            "average_stroke_rate": 29.0,
            "sync_score": 91,
        },
    )
    assert created.status_code == 200
    session_id = created.json()["id"]

    # Creator (steer) adds wind, weather, and notes -> 200 enriched HistorySession
    patch_creator = client.patch(
        f"/api/v1/history/{session_id}",
        json={
            "wind_conditions": "ZW 3 Bft",
            "weather_conditions": "Zonnig",
            "notes": "Clean start, strong finish",
        },
    )
    assert patch_creator.status_code == 200
    body = patch_creator.json()
    assert body["id"] == session_id
    assert body["team_name"] == "Patch Crew"
    assert body["boat_type"] == "C4+"
    assert body["sync_score"] == 91
    assert body["wind_conditions"] == "ZW 3 Bft"
    assert body["weather_conditions"] == "Zonnig"
    assert body["notes"] == "Clean start, strong finish"
    assert body["is_personal_best"] is True

    # Non-creator regular member gets 403
    app.dependency_overrides[get_current_user] = lambda: {"sub": member.keycloak_id}
    patch_403 = client.patch(
        f"/api/v1/history/{session_id}",
        json={"notes": "Unauthorized edit"},
    )
    assert patch_403.status_code == 403

    # Team leader can update notes only while preserving wind/weather
    app.dependency_overrides[get_current_user] = lambda: {"sub": leader.keycloak_id}
    patch_leader = client.patch(
        f"/api/v1/history/{session_id}",
        json={"notes": "Leader review: great catch timing"},
    )
    assert patch_leader.status_code == 200
    leader_body = patch_leader.json()
    assert leader_body["wind_conditions"] == "ZW 3 Bft"
    assert leader_body["weather_conditions"] == "Zonnig"
    assert leader_body["notes"] == "Leader review: great catch timing"

    # Non-existent session -> 404
    patch_404 = client.patch(
        f"/api/v1/history/{uuid.uuid4()}",
        json={"notes": "Missing"},
    )
    assert patch_404.status_code == 404


def test_leaderboard_winning_row_delta_my_team_and_boat_type_filter(
    client: TestClient, db_session: Session
):
    me = User(keycloak_id="lb-me", email="lb.me@example.com", name="Me")
    traj = _make_trajectory(db_session, "Leaderboard Course")

    team_fast = Team(name="Lightning 8+", boat_type="8+")
    team_mine = Team(name="My Club C4+", boat_type="C4+")
    team_other_c4 = Team(name="Other C4+", boat_type="C4+")
    db_session.add_all([me, team_fast, team_mine, team_other_c4])
    db_session.flush()
    db_session.add(TeamMember(team_id=team_mine.id, user_id=me.id, role="member"))

    now = datetime.now(UTC)
    winning_date = now - timedelta(hours=2)
    slower_date = now - timedelta(hours=1)

    db_session.add_all(
        [
            # team_fast: slower run (newer) with different conditions
            RaceSession(
                team_id=team_fast.id,
                trajectory_id=traj.id,
                start_time=slower_date - timedelta(minutes=5),
                end_time=slower_date,
                total_time_seconds=260.0,
                average_speed_kmh=14.0,
                average_stroke_rate=29.0,
                wind_conditions="N 5 Bft",
                weather_conditions="Regen",
            ),
            # team_fast: WINNING run — leaderboard must pick THIS row's metadata
            RaceSession(
                team_id=team_fast.id,
                trajectory_id=traj.id,
                start_time=winning_date - timedelta(minutes=4),
                end_time=winning_date,
                total_time_seconds=240.0,
                average_speed_kmh=15.5,
                average_stroke_rate=32.4,
                wind_conditions="ZW 2 Bft",
                weather_conditions="Helder",
            ),
            # team_mine: winning run with NULL wind/weather -> should serialize as ""
            RaceSession(
                team_id=team_mine.id,
                trajectory_id=traj.id,
                start_time=now - timedelta(minutes=30),
                end_time=now - timedelta(minutes=25),
                total_time_seconds=255.5,
                average_speed_kmh=14.1,
                average_stroke_rate=28.6,
                wind_conditions=None,
                weather_conditions=None,
            ),
            # team_other_c4: slower C4+
            RaceSession(
                team_id=team_other_c4.id,
                trajectory_id=traj.id,
                start_time=now - timedelta(minutes=20),
                end_time=now - timedelta(minutes=15),
                total_time_seconds=270.0,
                average_speed_kmh=13.2,
                average_stroke_rate=27.0,
                wind_conditions="O 1 Bft",
                weather_conditions="Bewolkt",
            ),
        ]
    )
    db_session.commit()

    app.dependency_overrides[get_current_user] = lambda: {"sub": me.keycloak_id}

    # All boats on this trajectory
    res = client.get("/api/v1/leaderboard/", params={"trajectory_id": str(traj.id)})
    assert res.status_code == 200
    entries = res.json()
    assert len(entries) == 3

    assert entries[0]["position"] == 1
    assert entries[0]["team"]["name"] == "Lightning 8+"
    assert entries[0]["wind_conditions"] == "ZW 2 Bft"
    assert entries[0]["weather_conditions"] == "Helder"
    assert entries[0]["average_speed_kmh"] == 15.5
    assert entries[0]["average_stroke_rate"] == 32
    assert entries[0]["total_time_seconds"] == 240.0
    assert entries[0]["delta_seconds"] == 0.0
    assert entries[0]["is_my_team"] is False

    assert entries[1]["position"] == 2
    assert entries[1]["team"]["name"] == "My Club C4+"
    assert entries[1]["wind_conditions"] == ""
    assert entries[1]["weather_conditions"] == ""
    assert entries[1]["total_time_seconds"] == 255.5
    assert entries[1]["delta_seconds"] == 15.5
    assert entries[1]["is_my_team"] is True

    assert entries[2]["position"] == 3
    assert entries[2]["delta_seconds"] == 30.0
    assert entries[2]["is_my_team"] is False

    # Filter by boat_type=C4+ -> My Club C4+ is now #1 with delta 0.0
    res_c4 = client.get(
        "/api/v1/leaderboard/",
        params={"trajectory_id": str(traj.id), "boat_type": "C4+"},
    )
    assert res_c4.status_code == 200
    c4_entries = res_c4.json()
    assert len(c4_entries) == 2
    assert c4_entries[0]["team"]["name"] == "My Club C4+"
    assert c4_entries[0]["position"] == 1
    assert c4_entries[0]["delta_seconds"] == 0.0
    assert c4_entries[0]["is_my_team"] is True
    assert c4_entries[1]["team"]["name"] == "Other C4+"
    assert c4_entries[1]["delta_seconds"] == 14.5


def test_history_idempotency_validity_splits_and_nullable_averages(
    client: TestClient, db_session: Session
):
    leader = User(
        keycloak_id="idem-leader", email="idem.leader@example.com", name="Lead"
    )
    teammate = User(keycloak_id="idem-mate", email="idem.mate@example.com", name="Mate")
    team = Team(name="Idempotent Crew", boat_type="8+")
    traj = _make_trajectory(db_session, "Idempotent Segment")

    db_session.add_all([leader, teammate, team])
    db_session.flush()
    db_session.add_all(
        [
            TeamMember(team_id=team.id, user_id=leader.id, role="leader"),
            TeamMember(team_id=team.id, user_id=teammate.id, role="member"),
        ]
    )
    db_session.commit()

    now = datetime.now(UTC)
    app.dependency_overrides[get_current_user] = lambda: {"sub": leader.keycloak_id}

    splits_payload = [
        {"distance_m": 500, "elapsed_seconds": 100.2, "speed_kmh": 14.5},
        {"distance_m": 1000, "elapsed_seconds": 202.8, "speed_kmh": 14.1},
    ]

    # First save with client_session_id, nullable averages, splits, personal sync stats
    payload = {
        "team_id": str(team.id),
        "trajectory_id": str(traj.id),
        "start_time": (now - timedelta(minutes=5)).isoformat(),
        "end_time": now.isoformat(),
        "total_time_seconds": 295.0,
        "average_speed_kmh": None,
        "average_stroke_rate": None,
        "client_session_id": "client-run-abc-123",
        "timing_source": "gate",
        "splits": splits_payload,
        "personal_sync_pct": 91.5,
        "personal_avg_offset_ms": -14.2,
    }
    res1 = client.post("/api/v1/history/", json=payload)
    assert res1.status_code == 200
    body1 = res1.json()
    assert body1["client_session_id"] == "client-run-abc-123"
    assert body1["timing_source"] == "gate"
    assert body1["is_valid_for_ranking"] is True
    assert body1["is_personal_best"] is True
    assert body1["average_speed_kmh"] is None
    assert body1["average_stroke_rate"] is None
    assert body1["splits"] == splits_payload
    assert body1["personal_sync_pct"] == 91.5
    assert body1["personal_avg_offset_ms"] == -14.2

    # Retry with same client_session_id by same user -> returns SAME row, no duplicate
    res_retry = client.post("/api/v1/history/", json=payload)
    assert res_retry.status_code == 200
    assert res_retry.json()["id"] == body1["id"]

    # Retry with same client_session_id by teammate on same team -> SAME row
    app.dependency_overrides[get_current_user] = lambda: {"sub": teammate.keycloak_id}
    res_mate_retry = client.post("/api/v1/history/", json=payload)
    assert res_mate_retry.status_code == 200
    assert res_mate_retry.json()["id"] == body1["id"]

    # Faster manual, partial, and simulated runs (even if client sends is_valid=True)
    # MUST force is_valid_for_ranking=False and MUST NOT steal PB or leaderboard!
    app.dependency_overrides[get_current_user] = lambda: {"sub": leader.keycloak_id}
    invalid_ids: list[str] = []
    for idx, source in enumerate(("manual", "partial", "simulated")):
        res_inv = client.post(
            "/api/v1/history/",
            json={
                "team_id": str(team.id),
                "trajectory_id": str(traj.id),
                "start_time": (now - timedelta(minutes=3 - idx)).isoformat(),
                "end_time": (now + timedelta(seconds=idx + 1)).isoformat(),
                "total_time_seconds": 180.0 + idx,  # much faster than 295.0!
                "timing_source": source,
                "is_valid_for_ranking": True,  # server must override to False
            },
        )
        assert res_inv.status_code == 200
        inv_body = res_inv.json()
        assert inv_body["timing_source"] == source
        assert inv_body["is_valid_for_ranking"] is False
        assert inv_body["is_personal_best"] is False
        assert inv_body["splits"] == []
        invalid_ids.append(inv_body["id"])

    # GET /api/v1/history/ returns all 4 runs, with ONLY the gate run marked PB
    hist = client.get("/api/v1/history/", params={"trajectory_id": str(traj.id)})
    assert hist.status_code == 200
    hist_by_id = {item["id"]: item for item in hist.json()}
    assert len(hist_by_id) == 4
    assert hist_by_id[body1["id"]]["is_personal_best"] is True
    for inv_id in invalid_ids:
        assert hist_by_id[inv_id]["is_personal_best"] is False

    # GET /api/v1/leaderboard/ includes ONLY the valid gate run (with nullable averages)
    lb = client.get("/api/v1/leaderboard/", params={"trajectory_id": str(traj.id)})
    assert lb.status_code == 200
    lb_items = lb.json()
    assert len(lb_items) == 1
    assert lb_items[0]["total_time_seconds"] == 295.0
    assert lb_items[0]["average_speed_kmh"] is None
    assert lb_items[0]["average_stroke_rate"] is None


def test_history_total_time_validation_and_idempotent_metadata_merge(
    client: TestClient, db_session: Session
):
    leader = User(
        keycloak_id="merge-leader", email="merge.leader@example.com", name="Lead"
    )
    team = Team(name="Merge Crew", boat_type="C4+")
    traj = _make_trajectory(db_session, "Merge Segment")
    db_session.add_all([leader, team])
    db_session.flush()
    db_session.add(TeamMember(team_id=team.id, user_id=leader.id, role="leader"))
    db_session.commit()

    now = datetime.now(UTC)
    app.dependency_overrides[get_current_user] = lambda: {"sub": leader.keycloak_id}

    # Invalid total_time_seconds (<= 0 or > 86400) -> 422
    for bad_time in (-5.0, 0.0, 86401.0):
        res_bad = client.post(
            "/api/v1/history/",
            json={
                "team_id": str(team.id),
                "trajectory_id": str(traj.id),
                "start_time": (now - timedelta(minutes=5)).isoformat(),
                "end_time": now.isoformat(),
                "total_time_seconds": bad_time,
            },
        )
        assert res_bad.status_code == 422

    # Initial save succeeds on server without wind/weather/notes/splits/personal sync
    base_payload = {
        "team_id": str(team.id),
        "trajectory_id": str(traj.id),
        "start_time": (now - timedelta(minutes=5)).isoformat(),
        "end_time": now.isoformat(),
        "total_time_seconds": 302.5,
        "client_session_id": "retry-merge-run-1",
        "timing_source": "gate",
    }
    res_initial = client.post("/api/v1/history/", json=base_payload)
    assert res_initial.status_code == 200
    initial_body = res_initial.json()
    assert initial_body["wind_conditions"] is None
    assert initial_body["weather_conditions"] is None
    assert initial_body["notes"] is None
    assert initial_body["splits"] == []
    assert initial_body["personal_sync_pct"] is None
    assert initial_body["personal_avg_offset_ms"] is None

    # Retry after lost HTTP response carries wind, weather, notes, splits, personal sync
    splits_data = [{"distance_m": 500, "elapsed_seconds": 101.0}]
    res_merge = client.post(
        "/api/v1/history/",
        json={
            **base_payload,
            "wind_conditions": "NW 4 Bft",
            "weather_conditions": "Half bewolkt",
            "notes": "Strong push through second bridge",
            "splits": splits_data,
            "personal_sync_pct": 88.4,
            "personal_avg_offset_ms": 11.2,
        },
    )
    assert res_merge.status_code == 200
    merged_body = res_merge.json()
    assert merged_body["id"] == initial_body["id"]
    assert merged_body["wind_conditions"] == "NW 4 Bft"
    assert merged_body["weather_conditions"] == "Half bewolkt"
    assert merged_body["notes"] == "Strong push through second bridge"
    assert merged_body["splits"] == splits_data
    assert merged_body["personal_sync_pct"] == 88.4
    assert merged_body["personal_avg_offset_ms"] == 11.2

    # A later retry with empty/None optional fields MUST NOT clobber merged metadata
    res_empty_retry = client.post(
        "/api/v1/history/",
        json={
            **base_payload,
            "wind_conditions": "   ",
            "weather_conditions": "",
            "notes": None,
            "splits": [],
        },
    )
    assert res_empty_retry.status_code == 200
    after_empty = res_empty_retry.json()
    assert after_empty["id"] == initial_body["id"]
    assert after_empty["wind_conditions"] == "NW 4 Bft"
    assert after_empty["weather_conditions"] == "Half bewolkt"
    assert after_empty["notes"] == "Strong push through second bridge"
    assert after_empty["splits"] == splits_data
    assert after_empty["personal_sync_pct"] == 88.4
    assert after_empty["personal_avg_offset_ms"] == 11.2

    # Verify DB still contains exactly 1 row for this trajectory
    hist = client.get("/api/v1/history/", params={"trajectory_id": str(traj.id)})
    assert hist.status_code == 200
    assert len(hist.json()) == 1
    assert hist.json()[0]["notes"] == "Strong push through second bridge"


def test_history_gate_precedence_no_clobber_and_start_time_guard(
    client: TestClient, db_session: Session
):
    steer = User(keycloak_id="prec-steer", email="prec.steer@example.com", name="Steer")
    rower = User(keycloak_id="prec-rower", email="prec.rower@example.com", name="Rower")
    team = Team(name="Precedence Crew", boat_type="8+")
    traj = _make_trajectory(db_session, "Precedence Course")
    db_session.add_all([steer, rower, team])
    db_session.flush()
    db_session.add_all(
        [
            TeamMember(team_id=team.id, user_id=steer.id, role="leader"),
            TeamMember(team_id=team.id, user_id=rower.id, role="member"),
        ]
    )
    db_session.commit()

    run1_start = datetime.now(UTC) - timedelta(minutes=25)
    run1_end = run1_start + timedelta(seconds=310.0)
    rower_splits = [{"distance_m": 500, "elapsed_seconds": 109.5}]
    steer_splits = [
        {"distance_m": 500, "elapsed_seconds": 98.2},
        {"distance_m": 1000, "elapsed_seconds": 197.6},
    ]

    # 1. Rower's manual fallback arrives FIRST while Steer lost 4G
    app.dependency_overrides[get_current_user] = lambda: {"sub": rower.keycloak_id}
    res_rower_first = client.post(
        "/api/v1/history/",
        json={
            "team_id": str(team.id),
            "trajectory_id": str(traj.id),
            "start_time": run1_start.isoformat(),
            "end_time": run1_end.isoformat(),
            "total_time_seconds": 310.0,
            "average_speed_kmh": 12.1,
            "average_stroke_rate": 28.0,
            "client_session_id": "shared-run-id-42",
            "timing_source": "manual",
            "splits": rower_splits,
            "personal_sync_pct": 89.2,
            "personal_avg_offset_ms": -9.5,
        },
    )
    assert res_rower_first.status_code == 200
    b1 = res_rower_first.json()
    assert b1["timing_source"] == "manual"
    assert b1["is_valid_for_ranking"] is False
    assert b1["total_time_seconds"] == 310.0

    # 2. Steer's canonical gate run arrives SECOND with same client_session_id
    # -> MUST upgrade timing, validity, and splits while preserving rower personal sync
    app.dependency_overrides[get_current_user] = lambda: {"sub": steer.keycloak_id}
    res_steer_gate = client.post(
        "/api/v1/history/",
        json={
            "team_id": str(team.id),
            "trajectory_id": str(traj.id),
            "start_time": (run1_start + timedelta(seconds=2)).isoformat(),
            "end_time": (run1_start + timedelta(seconds=294.4)).isoformat(),
            "total_time_seconds": 292.4,
            "average_speed_kmh": 13.9,
            "average_stroke_rate": 29.8,
            "sync_score": 94,
            "client_session_id": "shared-run-id-42",
            "timing_source": "gate",
            "splits": steer_splits,
            "wind_conditions": "ZW 2 Bft",
        },
    )
    assert res_steer_gate.status_code == 200
    b2 = res_steer_gate.json()
    assert b2["id"] == b1["id"]
    assert b2["timing_source"] == "gate"
    assert b2["is_valid_for_ranking"] is True
    assert b2["is_personal_best"] is True
    assert b2["total_time_seconds"] == 292.4
    assert b2["average_speed_kmh"] == 13.9
    assert b2["average_stroke_rate"] == 30
    assert b2["sync_score"] == 94
    assert b2["splits"] == steer_splits
    assert b2["wind_conditions"] == "ZW 2 Bft"
    assert b2["personal_sync_pct"] == 89.2
    assert b2["personal_avg_offset_ms"] == -9.5

    # 3. Subsequent rower retry MUST NOT clobber Steer's gate time, splits, or wind,
    # while filling previously missing notes
    app.dependency_overrides[get_current_user] = lambda: {"sub": rower.keycloak_id}
    res_rower_retry = client.post(
        "/api/v1/history/",
        json={
            "team_id": str(team.id),
            "trajectory_id": str(traj.id),
            "start_time": run1_start.isoformat(),
            "end_time": run1_end.isoformat(),
            "total_time_seconds": 315.0,
            "client_session_id": "shared-run-id-42",
            "timing_source": "manual",
            "splits": [{"distance_m": 500, "elapsed_seconds": 120.0}],
            "wind_conditions": "N 6 Bft",
            "notes": "Felt smooth through the middle 1k",
        },
    )
    assert res_rower_retry.status_code == 200
    b3 = res_rower_retry.json()
    assert b3["id"] == b1["id"]
    assert b3["timing_source"] == "gate"
    assert b3["is_valid_for_ranking"] is True
    assert b3["total_time_seconds"] == 292.4
    assert b3["splits"] == steer_splits
    assert b3["wind_conditions"] == "ZW 2 Bft"
    assert b3["notes"] == "Felt smooth through the middle 1k"

    # 4. Reused client_session_id for Run 2 (>120s different start_time) MUST NOT
    # swallow Run 2 into Run 1 — creates a separate row with disambiguated ID!
    run2_start = run1_start + timedelta(minutes=15)
    app.dependency_overrides[get_current_user] = lambda: {"sub": steer.keycloak_id}
    res_run2 = client.post(
        "/api/v1/history/",
        json={
            "team_id": str(team.id),
            "trajectory_id": str(traj.id),
            "start_time": run2_start.isoformat(),
            "end_time": (run2_start + timedelta(seconds=288.0)).isoformat(),
            "total_time_seconds": 288.0,
            "average_speed_kmh": 14.2,
            "average_stroke_rate": 30.5,
            "client_session_id": "shared-run-id-42",
            "timing_source": "gate",
        },
    )
    assert res_run2.status_code == 200
    b_run2 = res_run2.json()
    assert b_run2["id"] != b1["id"]
    assert b_run2["client_session_id"].startswith("shared-run-id-42__dup_")
    assert len(b_run2["client_session_id"]) <= 64
    assert b_run2["total_time_seconds"] == 288.0
    assert b_run2["is_personal_best"] is True

    # Retrying Run 2 with the exact same start_time stays idempotent (still 2 rows)
    res_run2_retry = client.post(
        "/api/v1/history/",
        json={
            "team_id": str(team.id),
            "trajectory_id": str(traj.id),
            "start_time": run2_start.isoformat(),
            "end_time": (run2_start + timedelta(seconds=288.0)).isoformat(),
            "total_time_seconds": 288.0,
            "client_session_id": "shared-run-id-42",
            "timing_source": "gate",
        },
    )
    assert res_run2_retry.status_code == 200
    assert res_run2_retry.json()["id"] == b_run2["id"]

    hist = client.get("/api/v1/history/", params={"trajectory_id": str(traj.id)})
    assert hist.status_code == 200
    assert len(hist.json()) == 2
