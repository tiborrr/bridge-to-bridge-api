import uuid

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session
from starlette.websockets import WebSocketDisconnect

from bridge_to_bridge_api.api.routes.team import (
    ConnectionManager,
    get_connection_manager,
)
from bridge_to_bridge_api.auth.keycloak import (
    WS_CLOSE_FORBIDDEN,
    WS_CLOSE_UNAUTHORIZED,
    get_current_user_ws,
    get_keycloak_openid,
)
from bridge_to_bridge_api.main import app
from bridge_to_bridge_api.models.team import Team, TeamInvite, TeamMember
from bridge_to_bridge_api.models.user import User


class FakeClock:
    def __init__(self, initial: float = 1_700_000_000.0):
        self.now = initial

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class FakeKeycloakOpenID:
    def __init__(self, valid_tokens: dict[str, dict[str, object]]):
        self._valid_tokens = valid_tokens

    def decode_token(self, token: str) -> dict[str, object]:
        if token not in self._valid_tokens:
            raise ValueError("Invalid or expired token")
        return self._valid_tokens[token]


def _seed_ws_team_and_member(
    db_session: Session,
    *,
    slug: str,
    team_name: str = "WS Crew",
) -> tuple[Team, User]:
    user = User(
        keycloak_id=f"ws-{slug}-sub",
        email=f"ws.{slug}@example.com",
        name=f"Rower {slug}",
    )
    team = Team(name=team_name, boat_type="8+")
    db_session.add_all([user, team])
    db_session.flush()
    db_session.add(TeamMember(team_id=team.id, user_id=user.id, role="member"))
    db_session.commit()
    return team, user


def test_ws_rejects_missing_token_with_4401(client: TestClient, db_session: Session):
    manager = ConnectionManager()
    team, _member = _seed_ws_team_and_member(db_session, slug="missing-tok")
    app.dependency_overrides[get_connection_manager] = lambda: manager
    app.dependency_overrides[get_keycloak_openid] = lambda: FakeKeycloakOpenID({})

    # No query param and no Authorization header
    with (
        pytest.raises(WebSocketDisconnect) as exc_info,
        client.websocket_connect(f"/ws/team/{team.id}"),
    ):
        pass
    assert exc_info.value.code == WS_CLOSE_UNAUTHORIZED
    assert manager.active_connections == {}

    # Empty query token and non-Bearer Authorization header
    with (
        pytest.raises(WebSocketDisconnect) as exc_info_basic,
        client.websocket_connect(
            f"/ws/team/{team.id}?token=",
            headers={"Authorization": "Basic dXNlcjpwYXNz"},
        ),
    ):
        pass
    assert exc_info_basic.value.code == WS_CLOSE_UNAUTHORIZED
    assert manager.active_connections == {}


def test_ws_rejects_invalid_or_expired_token_with_4401(
    client: TestClient, db_session: Session
):
    manager = ConnectionManager()
    team, member = _seed_ws_team_and_member(db_session, slug="expired-tok")
    app.dependency_overrides[get_connection_manager] = lambda: manager
    app.dependency_overrides[get_keycloak_openid] = lambda: FakeKeycloakOpenID(
        {"good-token": {"sub": member.keycloak_id, "email": member.email}}
    )

    with (
        pytest.raises(WebSocketDisconnect) as exc_query,
        client.websocket_connect(f"/ws/team/{team.id}?token=expired-jwt"),
    ):
        pass
    assert exc_query.value.code == WS_CLOSE_UNAUTHORIZED

    with (
        pytest.raises(WebSocketDisconnect) as exc_header,
        client.websocket_connect(
            f"/ws/team/{team.id}",
            headers={"Authorization": "Bearer expired-jwt"},
        ),
    ):
        pass
    assert exc_header.value.code == WS_CLOSE_UNAUTHORIZED
    assert manager.active_connections == {}


def test_ws_rejects_non_member_and_invalid_team_with_4403(
    client: TestClient, db_session: Session
):
    manager = ConnectionManager()
    team, _member = _seed_ws_team_and_member(db_session, slug="member-only")
    outsider = User(
        keycloak_id="ws-outsider-sub",
        email="ws.outsider@example.com",
        name="Outsider",
    )
    db_session.add(outsider)
    db_session.commit()

    app.dependency_overrides[get_connection_manager] = lambda: manager
    app.dependency_overrides[get_keycloak_openid] = lambda: FakeKeycloakOpenID(
        {
            "outsider-token": {"sub": outsider.keycloak_id, "email": outsider.email},
            "ghost-token": {"sub": "unknown-keycloak-sub"},
        }
    )

    # Valid authenticated user who is NOT a member of this team -> 4403
    with (
        pytest.raises(WebSocketDisconnect) as exc_outsider,
        client.websocket_connect(f"/ws/team/{team.id}?token=outsider-token"),
    ):
        pass
    assert exc_outsider.value.code == WS_CLOSE_FORBIDDEN

    # Valid authenticated user with no DB profile -> 4403
    with (
        pytest.raises(WebSocketDisconnect) as exc_ghost,
        client.websocket_connect(f"/ws/team/{team.id}?token=ghost-token"),
    ):
        pass
    assert exc_ghost.value.code == WS_CLOSE_FORBIDDEN

    # Invalid (non-UUID) team_id -> 4403
    with (
        pytest.raises(WebSocketDisconnect) as exc_bad_id,
        client.websocket_connect("/ws/team/not-a-uuid?token=outsider-token"),
    ):
        pass
    assert exc_bad_id.value.code == WS_CLOSE_FORBIDDEN

    # Non-existent team UUID -> 4403
    with (
        pytest.raises(WebSocketDisconnect) as exc_missing_team,
        client.websocket_connect(f"/ws/team/{uuid.uuid4()}?token=outsider-token"),
    ):
        pass
    assert exc_missing_team.value.code == WS_CLOSE_FORBIDDEN
    assert manager.active_connections == {}


def test_ws_accepts_member_via_query_token_for_ping_telemetry_and_boat_status(
    client: TestClient, db_session: Session
):
    clock = FakeClock(1_700_000_500.5)
    manager = ConnectionManager(clock=clock)
    team, member = _seed_ws_team_and_member(db_session, slug="query-auth")

    app.dependency_overrides[get_connection_manager] = lambda: manager
    app.dependency_overrides[get_keycloak_openid] = lambda: FakeKeycloakOpenID(
        {"member-jwt": {"sub": member.keycloak_id, "email": member.email}}
    )

    with client.websocket_connect(f"/ws/team/{team.id}?token=member-jwt") as ws:
        ws.send_json({"type": "ping", "client_ms": 123_456})
        assert ws.receive_json() == {
            "type": "pong",
            "client_ms": 123_456,
            "server_ms": 1_700_000_500_500,
        }

        ws.send_json(
            {
                "type": "rower_telemetry",
                "seat_number": 8,
                "side": "port",
                "role": "stroke",
                "spm": 31.0,
                "pick_in_time_ms": 50_000,
            }
        )
        telemetry_update = ws.receive_json()
        assert telemetry_update["type"] == "team_update"
        assert telemetry_update["stroke_spm"] == 31.0
        assert telemetry_update["active_rowers"] == 1
        assert telemetry_update["sync_score"] == 100

        ws.send_json(
            {
                "type": "boat_status",
                "speed_kmh": 15.2,
                "race_state": "racing",
                "elapsed_seconds": 90.0,
                "distance_to_target_m": 600.0,
            }
        )
        boat_update = ws.receive_json()
        assert boat_update["type"] == "team_update"
        assert boat_update["boat_status"] == {
            "speed_kmh": 15.2,
            "race_state": "racing",
            "elapsed_seconds": 90.0,
            "distance_to_target_m": 600.0,
        }


def test_ws_accepts_member_via_bearer_header(client: TestClient, db_session: Session):
    clock = FakeClock(1_700_000_600.0)
    manager = ConnectionManager(clock=clock)
    team, member = _seed_ws_team_and_member(db_session, slug="bearer-auth")

    app.dependency_overrides[get_connection_manager] = lambda: manager
    app.dependency_overrides[get_keycloak_openid] = lambda: FakeKeycloakOpenID(
        {"bearer-jwt": {"sub": member.keycloak_id, "email": member.email}}
    )

    with client.websocket_connect(
        f"/ws/team/{team.id}",
        headers={"Authorization": "Bearer bearer-jwt"},
    ) as ws:
        ws.send_json({"type": "ping", "client_ms": 42})
        assert ws.receive_json() == {
            "type": "pong",
            "client_ms": 42,
            "server_ms": 1_700_000_600_000,
        }

        ws.send_json(
            {
                "type": "rower_telemetry",
                "seat_number": 4,
                "side": "starboard",
                "role": "rower",
                "spm": 27.5,
            }
        )
        update = ws.receive_json()
        assert update["type"] == "team_update"
        assert update["active_rowers"] == 1


def test_ws_auto_accepts_pending_team_invite(client: TestClient, db_session: Session):
    manager = ConnectionManager()
    team, leader = _seed_ws_team_and_member(db_session, slug="invite-leader")
    invited_user = User(
        keycloak_id="ws-invited-sub",
        email="ws.invited@example.com",
        name="Invited Rower",
    )
    db_session.add(invited_user)
    db_session.add(
        TeamInvite(
            team_id=team.id,
            email="WS.INVITED@example.com",
            role="member",
            invited_by_user_id=leader.id,
        )
    )
    db_session.commit()

    app.dependency_overrides[get_connection_manager] = lambda: manager
    app.dependency_overrides[get_keycloak_openid] = lambda: FakeKeycloakOpenID(
        {"invited-jwt": {"sub": invited_user.keycloak_id, "email": invited_user.email}}
    )

    with client.websocket_connect(f"/ws/team/{team.id}?token=invited-jwt") as ws:
        ws.send_json({"type": "ping", "client_ms": 7})
        assert ws.receive_json()["type"] == "pong"


def test_ws_ping_pong_replies_only_to_sender(client: TestClient, db_session: Session):
    clock = FakeClock(1_700_000_100.25)
    manager = ConnectionManager(clock=clock)
    team, member = _seed_ws_team_and_member(db_session, slug="ping-team")
    app.dependency_overrides[get_connection_manager] = lambda: manager
    app.dependency_overrides[get_current_user_ws] = lambda: {"sub": member.keycloak_id}

    with (
        client.websocket_connect(f"/ws/team/{team.id}") as ws1,
        client.websocket_connect(f"/ws/team/{team.id}") as ws2,
    ):
        ws1.send_json({"type": "ping", "client_ms": 999_001})
        pong = ws1.receive_json()
        assert pong == {
            "type": "pong",
            "client_ms": 999_001,
            "server_ms": 1_700_000_100_250,
        }

        # Verify ws2 was not spammed by ping by sending telemetry and seeing team_update
        ws2.send_json(
            {
                "type": "rower_telemetry",
                "seat_number": 8,
                "side": "port",
                "role": "stroke",
                "spm": 28.0,
            }
        )
        msg_ws2 = ws2.receive_json()
        assert msg_ws2["type"] == "team_update"
        assert msg_ws2["active_rowers"] == 1
        assert msg_ws2["sync_score"] == 100


def test_ws_clock_skew_adjustment_and_sync_score(
    client: TestClient, db_session: Session
):
    clock = FakeClock(2_000.0)  # server_now_ms = 2_000_000
    manager = ConnectionManager(clock=clock)
    team, member = _seed_ws_team_and_member(db_session, slug="skew-team")
    app.dependency_overrides[get_connection_manager] = lambda: manager
    app.dependency_overrides[get_current_user_ws] = lambda: {"sub": member.keycloak_id}

    with (
        client.websocket_connect(f"/ws/team/{team.id}") as ws_stroke,
        client.websocket_connect(f"/ws/team/{team.id}") as ws_seven,
    ):
        # Stroke clock +5000ms ahead of server; catch happened 100ms before send
        ws_stroke.send_json(
            {
                "type": "rower_telemetry",
                "seat_number": 8,
                "side": "port",
                "role": "stroke",
                "spm": 30.0,
                "client_sent_ms": 2_005_100,
                "pick_in_time_ms": 2_005_000,
                "pick_out_time_ms": 2_005_600,
                "pick_in_pitch": 12.5,
                "pick_in_roll": -1.2,
            }
        )
        first_update = ws_stroke.receive_json()
        _ = ws_seven.receive_json()
        assert first_update["sync_score"] == 100
        assert first_update["active_rowers"] == 1

        # Seat 7 phone clock is -3000ms behind server; catch happened 140ms before send
        # (so 40ms earlier than stroke, despite 8000ms clock skew between phones!)
        ws_seven.send_json(
            {
                "type": "rower_telemetry",
                "seat_number": 7,
                "side": "starboard",
                "role": "rower",
                "spm": 30.0,
                "client_sent_ms": 1_997_140,
                "pick_in_time_ms": 1_997_000,
            }
        )
        update = ws_seven.receive_json()
        _ = ws_stroke.receive_json()

        assert update["type"] == "team_update"
        assert update["stroke_spm"] == 30.0
        assert update["active_rowers"] == 2
        assert update["boat_status"] is None

        precisions = {p["seat"]: p for p in update["seat_precisions"]}
        assert precisions[8] == {
            "seat": 8,
            "side": "port",
            "role": "stroke",
            "offset_ms": 0.0,
            "spm": 30.0,
        }
        assert precisions[7] == {
            "seat": 7,
            "side": "starboard",
            "role": "rower",
            "offset_ms": -40.0,
            "spm": 30.0,
        }
        # mean_abs_offset = (0 + 40) / 2 = 20 -> 100 - 20/4 = 95
        assert update["sync_score"] == 95


def test_ws_cycle_boundary_wrapping(client: TestClient, db_session: Session):
    clock = FakeClock(5_000.0)
    manager = ConnectionManager(clock=clock)
    team, member = _seed_ws_team_and_member(db_session, slug="wrap-team")
    app.dependency_overrides[get_connection_manager] = lambda: manager
    app.dependency_overrides[get_current_user_ws] = lambda: {"sub": member.keycloak_id}

    with (
        client.websocket_connect(f"/ws/team/{team.id}") as ws_stroke,
        client.websocket_connect(f"/ws/team/{team.id}") as ws_seven,
        client.websocket_connect(f"/ws/team/{team.id}") as ws_six,
    ):
        # Stroke at 30 SPM => period = 2000ms, half_period = 1000ms
        ws_stroke.send_json(
            {
                "type": "rower_telemetry",
                "seat_number": 8,
                "side": "port",
                "role": "stroke",
                "spm": 30.0,
                "pick_in_time_ms": 100_000,
            }
        )
        for ws in (ws_stroke, ws_seven, ws_six):
            ws.receive_json()

        # Seat 7 is on next stroke + 50ms => raw offset +2050ms => wrapped +50.0ms
        ws_seven.send_json(
            {
                "type": "rower_telemetry",
                "seat_number": 7,
                "side": "starboard",
                "role": "rower",
                "spm": 30.0,
                "pick_in_time_ms": 102_050,
            }
        )
        for ws in (ws_stroke, ws_seven, ws_six):
            ws.receive_json()

        # Seat 6 is 40ms early on next stroke => raw offset +1960ms => wrapped -40.0ms
        ws_six.send_json(
            {
                "type": "rower_telemetry",
                "seat_number": 6,
                "side": "port",
                "role": "rower",
                "spm": 30.0,
                "pick_in_time_ms": 101_960,
            }
        )
        update = ws_six.receive_json()
        ws_stroke.receive_json()
        ws_seven.receive_json()

        offsets = {p["seat"]: p["offset_ms"] for p in update["seat_precisions"]}
        assert offsets == {8: 0.0, 7: 50.0, 6: -40.0}
        # mean_abs_offset = (0 + 50 + 40) / 3 = 30 -> 100 - 7.5 = 92 (round(92.5) == 92)
        assert update["sync_score"] == round(100.0 - (30.0 / 4.0))


def test_ws_median_reference_without_stroke(client: TestClient, db_session: Session):
    clock = FakeClock(6_000.0)
    manager = ConnectionManager(clock=clock)
    team, member = _seed_ws_team_and_member(db_session, slug="median-team")
    app.dependency_overrides[get_connection_manager] = lambda: manager
    app.dependency_overrides[get_current_user_ws] = lambda: {"sub": member.keycloak_id}

    with (
        client.websocket_connect(f"/ws/team/{team.id}") as ws1,
        client.websocket_connect(f"/ws/team/{team.id}") as ws2,
        client.websocket_connect(f"/ws/team/{team.id}") as ws3,
    ):
        for ws, seat, catch_ms in (
            (ws1, 1, 10_000),
            (ws2, 2, 10_020),
            (ws3, 3, 10_100),
        ):
            ws.send_json(
                {
                    "type": "rower_telemetry",
                    "seat_number": seat,
                    "side": "port",
                    "role": "rower",
                    "spm": 28.0,
                    "pick_in_time_ms": catch_ms,
                }
            )
            last = ws1.receive_json()
            ws2.receive_json()
            ws3.receive_json()

        offsets = {p["seat"]: p["offset_ms"] for p in last["seat_precisions"]}
        # median of [10000, 10020, 10100] is 10020
        assert offsets == {3: 80.0, 2: 0.0, 1: -20.0}
        assert last["stroke_spm"] == 28.0
        assert last["active_rowers"] == 3


def test_ws_boat_status_stale_pruning_and_disconnect(
    client: TestClient, db_session: Session
):
    clock = FakeClock(10_000.0)
    manager = ConnectionManager(clock=clock)
    team, member = _seed_ws_team_and_member(db_session, slug="lifecycle-team")
    app.dependency_overrides[get_connection_manager] = lambda: manager
    app.dependency_overrides[get_current_user_ws] = lambda: {"sub": member.keycloak_id}

    with (
        client.websocket_connect(f"/ws/team/{team.id}") as ws_stroke,
        client.websocket_connect(f"/ws/team/{team.id}") as ws_steer,
    ):
        with client.websocket_connect(f"/ws/team/{team.id}") as ws_bow:
            ws_stroke.send_json(
                {
                    "type": "rower_telemetry",
                    "seat_number": 8,
                    "side": "port",
                    "role": "stroke",
                    "spm": 29.0,
                    "pick_in_time_ms": 50_000,
                }
            )
            for ws in (ws_stroke, ws_steer, ws_bow):
                ws.receive_json()

            ws_bow.send_json(
                {
                    "type": "rower_telemetry",
                    "seat_number": 1,
                    "side": "starboard",
                    "role": "rower",
                    "spm": 29.0,
                    "pick_in_time_ms": 50_020,
                }
            )
            for ws in (ws_stroke, ws_steer, ws_bow):
                msg = ws.receive_json()
            assert msg["active_rowers"] == 2

            # Steer sends boat_status; not counted as an active rower
            ws_steer.send_json(
                {
                    "type": "boat_status",
                    "speed_kmh": 14.6,
                    "race_state": "racing",
                    "elapsed_seconds": 125.5,
                    "distance_to_target_m": 850.0,
                }
            )
            for ws in (ws_stroke, ws_steer, ws_bow):
                boat_msg = ws.receive_json()
            assert boat_msg["active_rowers"] == 2
            assert boat_msg["boat_status"] == {
                "speed_kmh": 14.6,
                "race_state": "racing",
                "elapsed_seconds": 125.5,
                "distance_to_target_m": 850.0,
            }

        # ws_bow disconnected: its seat should be removed immediately
        ws_stroke.send_json(
            {
                "type": "rower_telemetry",
                "seat_number": 8,
                "side": "port",
                "role": "stroke",
                "spm": 29.5,
                "pick_in_time_ms": 52_000,
            }
        )
        after_disconnect = ws_stroke.receive_json()
        ws_steer.receive_json()
        assert after_disconnect["active_rowers"] == 1
        assert [p["seat"] for p in after_disconnect["seat_precisions"]] == [8]

        # Advance clock past 12s staleness; steer sends status -> stroke pruned
        clock.advance(13.0)
        ws_steer.send_json(
            {
                "role": "steer",
                "speed_kmh": 0.0,
                "race_state": "finished",
                "elapsed_seconds": 300.0,
                "distance_to_target_m": 0.0,
            }
        )
        after_stale = ws_steer.receive_json()
        ws_stroke.receive_json()
        assert after_stale["active_rowers"] == 0
        assert after_stale["seat_precisions"] == []
        assert after_stale["boat_status"]["race_state"] == "finished"
