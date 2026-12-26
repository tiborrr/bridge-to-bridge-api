# Bridge to Bridge API — Agent Guide

FastAPI + SQLAlchemy + Alembic backend for the Bridge to Bridge rowing app, with Keycloak authentication.

## Pre-flight Verification

CI and the runtime image use Python 3.12 (`psycopg-binary` has no wheels for 3.15+); bootstrap a fresh worktree with `uv sync --locked --python 3.12`.

Before committing or opening a PR, run the full check suite (or the T3 `check` project script):

```sh
uv run ruff check . && uv run ruff format --check . && uv run ty check && uv run pytest -q
```

## Database Migrations

`src/bridge_to_bridge_api/core/lifespan.py` runs `alembic upgrade head` automatically on container startup, so a broken migration crashes production startup.

Whenever adding or changing SQLAlchemy models or Alembic revisions, verify a full `upgrade head` -> `downgrade -1` -> `upgrade head` cycle locally (see `tests/test_migrations.py`) before opening a PR.

## Production Deployment Safety

Pushing or merging to `main` automatically runs `.github/workflows/ci.yml`, builds the API and Keycloak images, pushes them to the private registry on **Omarchy**, and rolls them out to production (restarting Keycloak for ~1 minute).

- Always work on a feature branch and open a PR against `main`.
- Wait for explicit user approval before merging to `main`; never push or merge to `main` directly.
- See `README.md` when changes touch `docker-compose.yml`, `.env`, or `keycloak/realm-config/` (those are deployed manually on Omarchy).

## Companion App & WebSocket Contract

The Flutter client lives in `tiborrr/bridge-to-bridge-app` (`~/Repositories/bridge-to-bridge-app`). Coordinate API schema and WebSocket protocol changes across both repos.

- **`WS /ws/team/{team_id}`** (`src/bridge_to_bridge_api/api/routes/team.py`):
  - **Auth:** Keycloak JWT via `?token=<jwt>` (used by Flutter's `WebsocketService`, which refreshes on reconnect) or `Authorization: Bearer <jwt>`. Missing, invalid, or expired tokens close with `4401`.
  - **Authorization:** Authenticated user must be a `TeamMember` of `team_id` (pending `TeamInvite` rows matching `user.email` are auto-accepted). Non-members and invalid or unknown `team_id` values close with `4403`.
  - **Messages:** Client sends `ping`, `rower_telemetry`, or `boat_status`; server replies with `pong` or broadcasts `team_update`.
  - **Testing:** Override `get_current_user_ws` or `get_keycloak_openid` via `app.dependency_overrides` for fast, offline tests.
