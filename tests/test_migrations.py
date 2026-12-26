import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect, text

from bridge_to_bridge_api.core import config as app_config


def test_alembic_upgrade_and_downgrade(tmp_path: Path, monkeypatch):
    db_file = tmp_path / "migration_test.db"
    db_url = f"sqlite:///{db_file}"
    monkeypatch.setattr(
        app_config, "get_settings", lambda: SimpleNamespace(DATABASE_URL=db_url)
    )

    alembic_cfg = Config("alembic.ini")
    command.upgrade(alembic_cfg, "head")

    engine = create_engine(db_url)
    inspector = inspect(engine)
    tables = set(inspector.get_table_names())
    assert "team_invites" in tables
    assert "race_sessions" in tables

    rs_cols_by_name = {
        col["name"]: col for col in inspector.get_columns("race_sessions")
    }
    new_cols = {
        "client_session_id",
        "timing_source",
        "is_valid_for_ranking",
        "splits_json",
        "personal_sync_pct",
        "personal_avg_offset_ms",
    }
    assert {"sync_score", "notes", *new_cols}.issubset(rs_cols_by_name)
    assert rs_cols_by_name["average_speed_kmh"]["nullable"] is True
    assert rs_cols_by_name["average_stroke_rate"]["nullable"] is True

    rs_indexes = {idx["name"] for idx in inspector.get_indexes("race_sessions")}
    assert "ix_race_sessions_client_session_id" in rs_indexes

    ti_cols = {col["name"] for col in inspector.get_columns("team_invites")}
    assert {
        "id",
        "team_id",
        "email",
        "role",
        "invited_by_user_id",
        "created_at",
    }.issubset(ti_cols)

    # Downgrade one revision and verify new columns/index are removed cleanly
    command.downgrade(alembic_cfg, "-1")
    inspector_down = inspect(engine)
    assert "team_invites" in set(inspector_down.get_table_names())
    rs_cols_down = {
        col["name"]: col for col in inspector_down.get_columns("race_sessions")
    }
    assert new_cols.isdisjoint(rs_cols_down)
    assert rs_cols_down["average_speed_kmh"]["nullable"] is False
    assert rs_cols_down["average_stroke_rate"]["nullable"] is False
    rs_indexes_down = {
        idx["name"] for idx in inspector_down.get_indexes("race_sessions")
    }
    assert "ix_race_sessions_client_session_id" not in rs_indexes_down

    # Upgrade back to head cleanly
    command.upgrade(alembic_cfg, "head")
    inspector_up = inspect(engine)
    rs_cols_up = {col["name"] for col in inspector_up.get_columns("race_sessions")}
    assert new_cols.issubset(rs_cols_up)
    engine.dispose()


def test_alembic_backfills_preexisting_short_and_legacy_sessions(
    tmp_path: Path, monkeypatch
):
    db_file = tmp_path / "migration_backfill.db"
    db_url = f"sqlite:///{db_file}"
    monkeypatch.setattr(
        app_config, "get_settings", lambda: SimpleNamespace(DATABASE_URL=db_url)
    )

    alembic_cfg = Config("alembic.ini")
    command.upgrade(alembic_cfg, "c3e4f9a12b80")

    engine = create_engine(db_url)
    team_id = uuid.uuid4().hex
    traj_id = uuid.uuid4().hex
    short_id = uuid.uuid4().hex
    legacy_id = uuid.uuid4().hex
    now = datetime.now(UTC)

    with engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO teams (id, name, boat_type) VALUES (:id, 'Club 8+', '8+')"
            ),
            {"id": team_id},
        )
        conn.execute(
            text(
                "INSERT INTO trajectories ("
                "id, name, start_bridge_name, start_north_lat, start_north_lng, "
                "start_south_lat, start_south_lng, start_direction_bearing, "
                "finish_bridge_name, finish_north_lat, finish_north_lng, "
                "finish_south_lat, finish_south_lng, finish_direction_bearing"
                ") VALUES ("
                ":id, 'Course', 'A', 52.0, 6.0, 52.1, 6.1, 150.0, "
                "'B', 52.2, 6.2, 52.3, 6.3, 150.0)"
            ),
            {"id": traj_id},
        )
        conn.execute(
            text(
                "INSERT INTO race_sessions ("
                "id, team_id, trajectory_id, start_time, end_time, "
                "total_time_seconds, average_speed_kmh, average_stroke_rate"
                ") VALUES ("
                ":id, :team_id, :traj_id, :start_time, :end_time, "
                ":total_time, 14.0, 28.0)"
            ),
            [
                {
                    "id": short_id,
                    "team_id": team_id,
                    "traj_id": traj_id,
                    "start_time": (now - timedelta(seconds=12)).isoformat(),
                    "end_time": now.isoformat(),
                    "total_time": 12.5,
                },
                {
                    "id": legacy_id,
                    "team_id": team_id,
                    "traj_id": traj_id,
                    "start_time": (now - timedelta(minutes=5)).isoformat(),
                    "end_time": now.isoformat(),
                    "total_time": 285.0,
                },
            ],
        )

    command.upgrade(alembic_cfg, "head")

    with engine.connect() as conn:
        rows = {
            row[0]: (row[1], bool(row[2]))
            for row in conn.execute(
                text(
                    "SELECT id, timing_source, is_valid_for_ranking FROM race_sessions"
                )
            ).all()
        }

    assert rows[short_id] == ("partial", False)
    assert rows[legacy_id] == ("legacy", True)
    engine.dispose()
