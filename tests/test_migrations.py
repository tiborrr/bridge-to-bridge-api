from pathlib import Path
from types import SimpleNamespace

from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect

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
