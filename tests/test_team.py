from unittest.mock import create_autospec

from fastapi.testclient import TestClient
from keycloak import KeycloakAdmin
from sqlalchemy.orm import Session

from bridge_to_bridge_api.auth.keycloak import (
    get_current_user,
    get_current_user_ws,
    get_keycloak_admin,
)
from bridge_to_bridge_api.main import app
from bridge_to_bridge_api.models.team import Team, TeamMember
from bridge_to_bridge_api.models.user import User


def test_team_websocket(client: TestClient, db_session: Session):
    member = User(keycloak_id="ws-team-sub", email="ws.team@example.com", name="Stroke")
    team = Team(name="WS Test Team", boat_type="8+")
    db_session.add_all([member, team])
    db_session.flush()
    db_session.add(TeamMember(team_id=team.id, user_id=member.id, role="member"))
    db_session.commit()

    app.dependency_overrides[get_current_user_ws] = lambda: {"sub": member.keycloak_id}
    with client.websocket_connect(f"/ws/team/{team.id}") as websocket:
        # Simulate stroke seat sending data
        payload = {"role": "stroke", "spm": 34, "catch_time": 1000}
        websocket.send_json(payload)

        # We expect to receive a team_update response
        response = websocket.receive_json()
        assert response["type"] == "team_update"
        assert response["stroke_spm"] == 34
        assert "sync_score" in response


def test_invite_user_calls_send_update_account(client: TestClient, db_session: Session):
    leader = User(keycloak_id="leader-sub", email="leader@example.com", name="Leader")
    team = Team(name="Test Team", boat_type="C4+")
    db_session.add_all([leader, team])
    db_session.flush()
    db_session.add(TeamMember(team_id=team.id, user_id=leader.id, role="leader"))
    db_session.commit()

    fake_admin = create_autospec(KeycloakAdmin, instance=True)
    fake_admin.create_user.return_value = "new-kc-user-id"

    app.dependency_overrides[get_current_user] = lambda: {"sub": "leader-sub"}
    app.dependency_overrides[get_keycloak_admin] = lambda: fake_admin
    try:
        response = client.post(
            f"/api/v1/teams/{team.id}/invite",
            json={"email": "rower@example.com"},
        )
    finally:
        app.dependency_overrides.clear()

    assert response.status_code == 200
    assert response.json()["status"] == "success"
    fake_admin.send_update_account.assert_called_once_with(
        user_id="new-kc-user-id", payload=["UPDATE_PASSWORD"]
    )
