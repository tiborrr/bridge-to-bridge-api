from unittest.mock import create_autospec

from fastapi.testclient import TestClient
from keycloak import KeycloakAdmin
from keycloak.exceptions import KeycloakError
from sqlalchemy.orm import Session

from bridge_to_bridge_api.auth.keycloak import get_current_user, get_keycloak_admin
from bridge_to_bridge_api.main import app
from bridge_to_bridge_api.models.team import Team, TeamInvite, TeamMember
from bridge_to_bridge_api.models.user import User


def _make_user(
    db: Session,
    sub: str,
    email: str,
    name: str,
    positions: list[str] | None = None,
) -> User:
    user = User(
        keycloak_id=sub,
        email=email,
        name=name,
        preferred_positions=positions or [],
    )
    db.add(user)
    db.commit()
    db.refresh(user)
    return user


def test_team_crud_enriched_list_and_roster(client: TestClient, db_session: Session):
    leader = _make_user(
        db_session,
        sub="tm-leader-1",
        email="tm.leader1@example.com",
        name="Captain Jan",
        positions=["stroke"],
    )
    rower = _make_user(
        db_session,
        sub="tm-rower-1",
        email="tm.rower1@example.com",
        name="Rower Piet",
        positions=["bow"],
    )
    outsider = _make_user(
        db_session,
        sub="tm-outsider-1",
        email="tm.outsider1@example.com",
        name="Outsider",
    )

    app.dependency_overrides[get_current_user] = lambda: {
        "sub": leader.keycloak_id,
        "email": leader.email,
    }

    # Create team
    created = client.post(
        "/api/v1/teams/",
        json={"name": "De IJssel Acht", "boat_type": "8+"},
    )
    assert created.status_code == 200
    team_data = created.json()
    team_id = team_data["id"]
    assert team_data["my_role"] == "leader"
    assert team_data["member_count"] == 1

    # Invite existing user directly (case-insensitive email)
    fake_admin = create_autospec(KeycloakAdmin, instance=True)
    app.dependency_overrides[get_keycloak_admin] = lambda: fake_admin

    inv_existing = client.post(
        f"/api/v1/teams/{team_id}/invite",
        json={"email": "TM.ROWER1@EXAMPLE.COM", "role": "steer"},
    )
    assert inv_existing.status_code == 200
    assert inv_existing.json()["status"] == "added"
    fake_admin.create_user.assert_not_called()

    # Inviting the same existing user again is idempotent
    inv_again = client.post(
        f"/api/v1/teams/{team_id}/invite",
        json={"email": "tm.rower1@example.com"},
    )
    assert inv_again.status_code == 200
    assert inv_again.json()["status"] == "added"

    # Invite a new email -> creates TeamInvite & invokes Keycloak
    fake_admin.create_user.return_value = "kc-pending-1"
    inv_new = client.post(
        f"/api/v1/teams/{team_id}/invite",
        json={"email": "pending.rower@example.com", "role": "member"},
    )
    assert inv_new.status_code == 200
    assert inv_new.json()["status"] == "success"

    # GET /api/v1/teams/ shows my_role and updated member_count=2
    my_teams = client.get("/api/v1/teams/")
    assert my_teams.status_code == 200
    matched = [t for t in my_teams.json() if t["id"] == team_id]
    assert len(matched) == 1
    assert matched[0]["my_role"] == "leader"
    assert matched[0]["member_count"] == 2

    # GET /api/v1/teams/{team_id}/members returns members and pending invites
    roster = client.get(f"/api/v1/teams/{team_id}/members")
    assert roster.status_code == 200
    roster_data = roster.json()
    assert roster_data["team_id"] == team_id
    members_by_email = {m["email"]: m for m in roster_data["members"]}
    assert members_by_email["tm.leader1@example.com"]["role"] == "leader"
    assert members_by_email["tm.leader1@example.com"]["preferred_positions"] == [
        "stroke"
    ]
    assert members_by_email["tm.rower1@example.com"]["role"] == "steer"
    assert members_by_email["tm.rower1@example.com"]["preferred_positions"] == ["bow"]
    assert len(roster_data["pending_invites"]) == 1
    invite_id = roster_data["pending_invites"][0]["id"]
    assert roster_data["pending_invites"][0]["email"] == "pending.rower@example.com"
    assert "invited_at" in roster_data["pending_invites"][0]

    # Outsider cannot view roster
    app.dependency_overrides[get_current_user] = lambda: {"sub": outsider.keycloak_id}
    assert client.get(f"/api/v1/teams/{team_id}/members").status_code == 403

    # Regular member / steer can view roster, but cannot PATCH team or revoke invite
    app.dependency_overrides[get_current_user] = lambda: {"sub": rower.keycloak_id}
    assert client.get(f"/api/v1/teams/{team_id}/members").status_code == 200
    assert (
        client.patch(f"/api/v1/teams/{team_id}", json={"name": "Nope"}).status_code
        == 403
    )
    assert (
        client.delete(f"/api/v1/teams/{team_id}/invites/{invite_id}").status_code == 403
    )

    # Leader updates team & revokes invite
    app.dependency_overrides[get_current_user] = lambda: {"sub": leader.keycloak_id}
    patched = client.patch(
        f"/api/v1/teams/{team_id}",
        json={"name": "De IJssel Acht Pro", "boat_type": "C4+"},
    )
    assert patched.status_code == 200
    assert patched.json()["name"] == "De IJssel Acht Pro"
    assert patched.json()["boat_type"] == "C4+"
    assert patched.json()["member_count"] == 2

    revoked = client.delete(f"/api/v1/teams/{team_id}/invites/{invite_id}")
    assert revoked.status_code == 204
    assert (
        client.get(f"/api/v1/teams/{team_id}/members").json()["pending_invites"] == []
    )

    # Delete team: non-leader forbidden, leader succeeds
    app.dependency_overrides[get_current_user] = lambda: {"sub": rower.keycloak_id}
    assert client.delete(f"/api/v1/teams/{team_id}").status_code == 403

    app.dependency_overrides[get_current_user] = lambda: {"sub": leader.keycloak_id}
    assert client.delete(f"/api/v1/teams/{team_id}").status_code == 204
    assert client.get(f"/api/v1/teams/{team_id}/members").status_code == 404


def test_invite_auto_accept_on_preferences_and_teams_list(
    client: TestClient, db_session: Session
):
    leader = _make_user(
        db_session,
        sub="inv-leader-2",
        email="inv.leader2@example.com",
        name="Leader 2",
    )
    team_a = Team(name="Alpha Crew", boat_type="4+")
    team_b = Team(name="Beta Crew", boat_type="2x")
    db_session.add_all([team_a, team_b])
    db_session.flush()
    db_session.add_all(
        [
            TeamMember(team_id=team_a.id, user_id=leader.id, role="leader"),
            TeamMember(team_id=team_b.id, user_id=leader.id, role="leader"),
        ]
    )
    db_session.commit()

    # Keycloak fails gracefully while still persisting the TeamInvite
    failing_admin = create_autospec(KeycloakAdmin, instance=True)
    failing_admin.create_user.side_effect = KeycloakError("SMTP down")
    app.dependency_overrides[get_current_user] = lambda: {"sub": leader.keycloak_id}
    app.dependency_overrides[get_keycloak_admin] = lambda: failing_admin

    res = client.post(
        f"/api/v1/teams/{team_a.id}/invite",
        json={"email": "New.Member@Example.com", "role": "steer"},
    )
    assert res.status_code == 200
    assert res.json()["status"] == "pending"

    # Re-inviting is idempotent (only 1 TeamInvite row)
    res2 = client.post(
        f"/api/v1/teams/{team_a.id}/invite",
        json={"email": "new.member@example.com", "role": "steer"},
    )
    assert res2.status_code == 200
    assert (
        db_session.query(TeamInvite).filter(TeamInvite.team_id == team_a.id).count()
        == 1
    )

    # New user signs in and loads preferences -> invite is auto-accepted!
    app.dependency_overrides[get_current_user] = lambda: {
        "sub": "new-member-sub",
        "email": "NEW.MEMBER@example.com",
        "preferred_username": "Newbie",
    }
    pref_res = client.get("/api/v1/users/me/preferences")
    assert pref_res.status_code == 200

    # Pending invite consumed and user is now a steer on Alpha Crew
    assert (
        db_session.query(TeamInvite).filter(TeamInvite.team_id == team_a.id).count()
        == 0
    )
    teams_res = client.get("/api/v1/teams/")
    assert teams_res.status_code == 200
    teams_by_id = {t["id"]: t for t in teams_res.json()}
    assert str(team_a.id) in teams_by_id
    assert teams_by_id[str(team_a.id)]["my_role"] == "steer"

    # Also test auto-accept via GET /api/v1/teams/ for a pending TeamInvite on team_b
    db_session.add(
        TeamInvite(
            team_id=team_b.id,
            email="new.member@example.com",
            role="member",
            invited_by_user_id=leader.id,
        )
    )
    db_session.commit()

    teams_res_2 = client.get("/api/v1/teams/")
    assert teams_res_2.status_code == 200
    teams_by_id_2 = {t["id"]: t for t in teams_res_2.json()}
    assert str(team_b.id) in teams_by_id_2
    assert teams_by_id_2[str(team_b.id)]["my_role"] == "member"
    assert (
        db_session.query(TeamInvite).filter(TeamInvite.team_id == team_b.id).count()
        == 0
    )


def test_member_role_changes_leave_and_last_leader_protection(
    client: TestClient, db_session: Session
):
    leader = _make_user(
        db_session, sub="role-leader", email="role.leader@example.com", name="Lead"
    )
    member_a = _make_user(
        db_session, sub="role-member-a", email="role.a@example.com", name="Member A"
    )
    member_b = _make_user(
        db_session, sub="role-member-b", email="role.b@example.com", name="Member B"
    )

    team = Team(name="Role Test Crew", boat_type="4x")
    db_session.add(team)
    db_session.flush()
    db_session.add_all(
        [
            TeamMember(team_id=team.id, user_id=leader.id, role="leader"),
            TeamMember(team_id=team.id, user_id=member_a.id, role="member"),
            TeamMember(team_id=team.id, user_id=member_b.id, role="member"),
        ]
    )
    db_session.commit()

    # Last leader cannot demote themselves or leave
    app.dependency_overrides[get_current_user] = lambda: {"sub": leader.keycloak_id}
    assert (
        client.patch(
            f"/api/v1/teams/{team.id}/members/{leader.id}",
            json={"role": "member"},
        ).status_code
        == 400
    )
    assert (
        client.delete(f"/api/v1/teams/{team.id}/members/{leader.id}").status_code == 400
    )

    # Non-leader cannot change roles or remove others
    app.dependency_overrides[get_current_user] = lambda: {"sub": member_a.keycloak_id}
    assert (
        client.patch(
            f"/api/v1/teams/{team.id}/members/{member_b.id}",
            json={"role": "steer"},
        ).status_code
        == 403
    )
    assert (
        client.delete(f"/api/v1/teams/{team.id}/members/{member_b.id}").status_code
        == 403
    )

    # Member B can leave themselves
    app.dependency_overrides[get_current_user] = lambda: {"sub": member_b.keycloak_id}
    assert (
        client.delete(f"/api/v1/teams/{team.id}/members/{member_b.id}").status_code
        == 204
    )

    # Leader promotes Member A to steer, then to leader
    app.dependency_overrides[get_current_user] = lambda: {"sub": leader.keycloak_id}
    steer_res = client.patch(
        f"/api/v1/teams/{team.id}/members/{member_a.id}",
        json={"role": "steer"},
    )
    assert steer_res.status_code == 200
    assert steer_res.json()["role"] == "steer"

    promote_res = client.patch(
        f"/api/v1/teams/{team.id}/members/{member_a.id}",
        json={"role": "leader"},
    )
    assert promote_res.status_code == 200
    assert promote_res.json()["role"] == "leader"

    # Now original leader can demote themselves AND leave
    demote_self = client.patch(
        f"/api/v1/teams/{team.id}/members/{leader.id}",
        json={"role": "member"},
    )
    assert demote_self.status_code == 200
    assert demote_self.json()["role"] == "member"

    # Member A (now leader) can remove original leader
    app.dependency_overrides[get_current_user] = lambda: {"sub": member_a.keycloak_id}
    assert (
        client.delete(f"/api/v1/teams/{team.id}/members/{leader.id}").status_code == 204
    )
