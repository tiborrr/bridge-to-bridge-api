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

    rs_cols = {col["name"] for col in inspector.get_columns("race_sessions")}
    assert "sync_score" in rs_cols
    assert "notes" in rs_cols

    ti_cols = {col["name"] for col in inspector.get_columns("team_invites")}
    assert {
        "id",
        "team_id",
        "email",
        "role",
        "invited_by_user_id",
        "created_at",
    }.issubset(ti_cols)

    # Downgrade one revision and upgrade back to head cleanly
    command.downgrade(alembic_cfg, "-1")
    inspector_down = inspect(engine)
    assert "team_invites" not in set(inspector_down.get_table_names())
    rs_cols_down = {col["name"] for col in inspector_down.get_columns("race_sessions")}
    assert "sync_score" not in rs_cols_down
    assert "notes" not in rs_cols_down

    command.upgrade(alembic_cfg, "head")
    engine.dispose()
