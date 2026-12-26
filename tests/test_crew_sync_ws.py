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
        assert telemetry_update["rate_source"] == "stroke"
        assert telemetry_update["active_rowers"] == 1
        assert telemetry_update["sync_score"] is None
        assert telemetry_update["reference_source"] is None
        assert telemetry_update["reference_clock_uncertainty_ms"] is None
        assert telemetry_update["seat_precisions"][0]["offset_ms"] is None
        assert telemetry_update["seat_conflicts"] == []

        ws.send_json(
            {
                "type": "boat_status",
                "speed_kmh": 15.2,
                "race_state": "racing",
                "elapsed_seconds": 90.0,
                "distance_to_target_m": 600.0,
                "run_id": "run-uuid-1",
                "started_by_gate": True,
            }
        )
        boat_update = ws.receive_json()
        assert boat_update["type"] == "team_update"
        assert boat_update["boat_status"] == {
            "speed_kmh": 15.2,
            "race_state": "racing",
            "elapsed_seconds": 90.0,
            "distance_to_target_m": 600.0,
            "run_id": "run-uuid-1",
            "started_by_gate": True,
            "saved_session_id": None,
            "is_reset": False,
            "cancelled_run_id": None,
            "reset_sequence": 0,
            "steer_connected": True,
            "updated_at_ms": 1_700_000_500_500,
            "sequence": 1,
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
        assert msg_ws2["sync_score"] is None
        assert msg_ws2["reference_source"] is None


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
        assert first_update["sync_score"] is None
        assert first_update["reference_source"] is None
        assert first_update["rate_source"] == "stroke"
        assert first_update["active_rowers"] == 1
        assert first_update["seat_precisions"][0]["offset_ms"] is None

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
        assert update["rate_source"] == "stroke"
        assert update["active_rowers"] == 2
        assert update["reference_source"] == "stroke"
        assert update["seat_conflicts"] == []
        assert update["boat_status"] is None

        precisions = {p["seat"]: p for p in update["seat_precisions"]}
        assert precisions[8] == {
            "seat": 8,
            "side": "port",
            "role": "stroke",
            "offset_ms": 0.0,
            "spm": 30.0,
            "clock_uncertainty_ms": None,
        }
        assert precisions[7] == {
            "seat": 7,
            "side": "starboard",
            "role": "rower",
            "offset_ms": -40.0,
            "spm": 30.0,
            "clock_uncertainty_ms": None,
        }
        # Reference stroke (0.0) is excluded -> mean_abs_offset = 40 -> 100 - 40/4 = 90
        assert update["sync_score"] == 90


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
        # Stroke (0.0) excluded -> mean_abs = (50 + 40) / 2 = 45 -> 100 - 11.25 = 89
        assert update["sync_score"] == round(100.0 - (45.0 / 4.0))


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
        # Group median of same-stroke catches [10000, 10020, 10100] is 10020.0
        assert offsets == {3: 80.0, 2: 0.0, 1: -20.0}
        assert last["stroke_spm"] == 28.0
        assert last["rate_source"] == "average"
        assert last["active_rowers"] == 3
        assert last["reference_source"] == "median"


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
                "run_id": None,
                "started_by_gate": None,
                "saved_session_id": None,
                "is_reset": False,
                "cancelled_run_id": None,
                "reset_sequence": 0,
                "steer_connected": True,
                "updated_at_ms": 10_000_000,
                "sequence": 1,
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
        assert after_stale["sync_score"] is None
        assert after_stale["reference_source"] is None
        assert after_stale["boat_status"]["race_state"] == "finished"
        assert after_stale["boat_status"]["steer_connected"] is True
        assert after_stale["boat_status"]["sequence"] == 2


def test_ws_catch_server_ms_missing_catch_and_reference_source(
    client: TestClient, db_session: Session
):
    clock = FakeClock(4_000.0)  # server_now_ms = 4_000_000
    manager = ConnectionManager(clock=clock)
    team, member = _seed_ws_team_and_member(db_session, slug="ntp-sync")
    app.dependency_overrides[get_connection_manager] = lambda: manager
    app.dependency_overrides[get_current_user_ws] = lambda: {"sub": member.keycloak_id}

    with (
        client.websocket_connect(f"/ws/team/{team.id}") as ws_stroke,
        client.websocket_connect(f"/ws/team/{team.id}") as ws_seven,
        client.websocket_connect(f"/ws/team/{team.id}") as ws_six,
    ):
        # Stroke sends NTP catch_server_ms (must take precedence over pick_in_time_ms)
        ws_stroke.send_json(
            {
                "type": "rower_telemetry",
                "seat_number": 8,
                "side": "port",
                "role": "stroke",
                "spm": 30.0,
                "catch_server_ms": 3_999_800.0,
                "clock_uncertainty_ms": 12.5,
                "client_sent_ms": 9_999_999,
                "pick_in_time_ms": 9_999_000,
            }
        )
        u1 = ws_stroke.receive_json()
        ws_seven.receive_json()
        ws_six.receive_json()
        # Only 1 qualified seat -> never self-reference
        assert u1["sync_score"] is None
        assert u1["reference_source"] is None
        assert u1["seat_precisions"][0]["offset_ms"] is None

        # Seat 6 sends telemetry WITHOUT any catch timestamp -> never invent server_now
        ws_six.send_json(
            {
                "type": "rower_telemetry",
                "seat_number": 6,
                "side": "port",
                "role": "rower",
                "spm": 30.0,
            }
        )
        u2 = ws_six.receive_json()
        ws_stroke.receive_json()
        ws_seven.receive_json()
        assert u2["active_rowers"] == 2
        # Only 1 seat has a valid catch -> sync_score & ALL offsets MUST remain None
        assert u2["sync_score"] is None
        assert u2["reference_source"] is None
        prec_u2 = {p["seat"]: p for p in u2["seat_precisions"]}
        assert prec_u2[8]["offset_ms"] is None
        assert prec_u2[8]["clock_uncertainty_ms"] == 12.5
        assert prec_u2[6]["offset_ms"] is None
        assert prec_u2[6]["clock_uncertainty_ms"] is None

        # Seat 7 sends NTP catch_server_ms 20ms after stroke -> now 2 qualified catches!
        ws_seven.send_json(
            {
                "type": "rower_telemetry",
                "seat_number": 7,
                "side": "starboard",
                "role": "rower",
                "spm": 30.0,
                "catch_server_ms": 3_999_820.0,
                "clock_uncertainty_ms": 8.0,
            }
        )
        u3 = ws_seven.receive_json()
        ws_stroke.receive_json()
        ws_six.receive_json()
        assert u3["active_rowers"] == 3
        assert u3["reference_source"] == "stroke"
        assert u3["reference_clock_uncertainty_ms"] == 12.5
        prec_u3 = {p["seat"]: p for p in u3["seat_precisions"]}
        assert prec_u3[8]["offset_ms"] == 0.0
        assert prec_u3[7]["offset_ms"] == 20.0
        assert prec_u3[6]["offset_ms"] is None
        # Reference stroke (0) excluded -> seat 7 (20) -> 100 - 20/4 = 95
        assert u3["sync_score"] == 95

        # Stroke sends 1 Hz non-catch packet 1s later -> MUST preserve last valid catch
        clock.advance(1.0)
        ws_stroke.send_json(
            {
                "type": "rower_telemetry",
                "seat_number": 8,
                "side": "port",
                "role": "stroke",
                "spm": 30.0,
            }
        )
        u4 = ws_stroke.receive_json()
        ws_seven.receive_json()
        ws_six.receive_json()
        assert u4["reference_source"] == "stroke"
        assert u4["sync_score"] == 95
        prec_u4 = {p["seat"]: p for p in u4["seat_precisions"]}
        assert prec_u4[8]["offset_ms"] == 0.0
        assert prec_u4[7]["offset_ms"] == 20.0
        assert prec_u4[6]["offset_ms"] is None

        # Advance past stroke's catch TTL (2.2 * 2.0s = 4.4s; total elapsed = 5.0s)
        # while seat 7 refreshes its own catch -> stroke's catch expires, <2 qualified!
        clock.advance(4.0)
        ws_seven.send_json(
            {
                "type": "rower_telemetry",
                "seat_number": 7,
                "side": "starboard",
                "role": "rower",
                "spm": 30.0,
                "catch_server_ms": 4_004_820.0,
                "clock_uncertainty_ms": 8.0,
            }
        )
        u5 = ws_seven.receive_json()
        ws_stroke.receive_json()
        ws_six.receive_json()
        assert u5["reference_source"] is None
        assert u5["sync_score"] is None
        prec_u5 = {p["seat"]: p for p in u5["seat_precisions"]}
        assert prec_u5[8]["offset_ms"] is None
        assert prec_u5[7]["offset_ms"] is None
        assert prec_u5[6]["offset_ms"] is None


def test_ws_seat_conflicts_detected_and_cleared(
    client: TestClient, db_session: Session
):
    clock = FakeClock(7_000.0)
    manager = ConnectionManager(clock=clock)
    team, member = _seed_ws_team_and_member(db_session, slug="conflict-team")
    app.dependency_overrides[get_connection_manager] = lambda: manager
    app.dependency_overrides[get_current_user_ws] = lambda: {"sub": member.keycloak_id}

    with client.websocket_connect(f"/ws/team/{team.id}") as ws_a:
        with client.websocket_connect(f"/ws/team/{team.id}") as ws_b:
            ws_a.send_json(
                {
                    "type": "rower_telemetry",
                    "seat_number": 4,
                    "side": "port",
                    "role": "rower",
                    "spm": 28.0,
                    "catch_server_ms": 7_000_000.0,
                }
            )
            u1 = ws_a.receive_json()
            ws_b.receive_json()
            assert u1["seat_conflicts"] == []

            # Second socket claims the same seat 4 -> conflict flagged
            ws_b.send_json(
                {
                    "type": "rower_telemetry",
                    "seat_number": 4,
                    "side": "port",
                    "role": "rower",
                    "spm": 28.0,
                    "catch_server_ms": 7_000_010.0,
                }
            )
            u2 = ws_a.receive_json()
            ws_b.receive_json()
            assert u2["seat_conflicts"] == [4]

        # After ws_b disconnects, conflict clears and ws_a remains on seat 4
        ws_a.send_json(
            {
                "type": "rower_telemetry",
                "seat_number": 4,
                "side": "port",
                "role": "rower",
                "spm": 28.0,
                "catch_server_ms": 7_002_000.0,
            }
        )
        u3 = ws_a.receive_json()
        assert u3["seat_conflicts"] == []
        assert [p["seat"] for p in u3["seat_precisions"]] == [4]


def test_ws_steer_expiry_reset_run_saved_and_disconnect(
    client: TestClient, db_session: Session
):
    clock = FakeClock(20_000.0)
    manager = ConnectionManager(clock=clock)
    team, member = _seed_ws_team_and_member(db_session, slug="steer-lifecycle")
    app.dependency_overrides[get_connection_manager] = lambda: manager
    app.dependency_overrides[get_current_user_ws] = lambda: {"sub": member.keycloak_id}

    with client.websocket_connect(f"/ws/team/{team.id}") as ws_rower:
        with client.websocket_connect(f"/ws/team/{team.id}") as ws_steer:
            # Steer starts racing with run_id and started_by_gate
            ws_steer.send_json(
                {
                    "type": "boat_status",
                    "speed_kmh": 14.0,
                    "race_state": "racing",
                    "elapsed_seconds": 42.0,
                    "distance_to_target_m": 1200.0,
                    "run_id": "run-abc-777",
                    "started_by_gate": True,
                }
            )
            u1 = ws_rower.receive_json()
            ws_steer.receive_json()
            assert u1["boat_status"]["steer_connected"] is True
            assert u1["boat_status"]["sequence"] == 1
            assert u1["boat_status"]["updated_at_ms"] == 20_000_000
            assert u1["boat_status"]["saved_session_id"] is None
            assert u1["boat_status"]["run_id"] == "run-abc-777"
            assert u1["boat_status"]["started_by_gate"] is True
            assert u1["boat_status"]["is_reset"] is False

            # Advance clock > 8.0s without Steer update -> rower update sees expired
            clock.advance(8.5)
            ws_rower.send_json(
                {
                    "type": "rower_telemetry",
                    "seat_number": 8,
                    "side": "port",
                    "role": "stroke",
                    "spm": 30.0,
                    "catch_server_ms": 20_008_400.0,
                }
            )
            u_expired = ws_rower.receive_json()
            ws_steer.receive_json()
            assert u_expired["boat_status"]["steer_connected"] is False
            assert u_expired["boat_status"]["run_id"] == "run-abc-777"

            # Steer triggers false-start race_reset -> resets state & increments seq
            clock.advance(1.5)  # now = 20_010.0
            ws_steer.send_json(
                {
                    "type": "race_reset",
                    "distance_to_target_m": 2000.0,
                }
            )
            u_reset = ws_rower.receive_json()
            ws_steer.receive_json()
            assert u_reset["boat_status"] == {
                "race_state": "waiting",
                "elapsed_seconds": 0.0,
                "speed_kmh": 0.0,
                "distance_to_target_m": 2000.0,
                "run_id": None,
                "started_by_gate": False,
                "saved_session_id": None,
                "is_reset": True,
                "cancelled_run_id": "run-abc-777",
                "reset_sequence": 1,
                "steer_connected": True,
                "updated_at_ms": 20_010_000,
                "sequence": 2,
            }

            # Subsequent 1 Hz waiting boat_status frames MUST preserve cancelled_run_id
            # and reset_sequence so phones reconnecting 2s later still see the reset!
            clock.advance(2.0)  # now = 20_012.0
            ws_steer.send_json(
                {
                    "type": "boat_status",
                    "speed_kmh": 0.2,
                    "race_state": "waiting",
                    "elapsed_seconds": 0.0,
                    "distance_to_target_m": 2000.0,
                }
            )
            u_waiting_after_reset = ws_rower.receive_json()
            ws_steer.receive_json()
            assert u_waiting_after_reset["boat_status"]["is_reset"] is False
            assert (
                u_waiting_after_reset["boat_status"]["cancelled_run_id"]
                == "run-abc-777"
            )
            assert u_waiting_after_reset["boat_status"]["reset_sequence"] == 1
            assert u_waiting_after_reset["boat_status"]["sequence"] == 3

            # Starting a genuinely new run_id in racing clears cancelled_run_id
            clock.advance(1.0)  # now = 20_013.0
            ws_steer.send_json(
                {
                    "type": "boat_status",
                    "speed_kmh": 13.5,
                    "race_state": "racing",
                    "elapsed_seconds": 1.0,
                    "distance_to_target_m": 1990.0,
                    "run_id": "run-new-999",
                    "started_by_gate": True,
                }
            )
            u_new_run = ws_rower.receive_json()
            ws_steer.receive_json()
            assert u_new_run["boat_status"]["run_id"] == "run-new-999"
            assert u_new_run["boat_status"]["cancelled_run_id"] is None
            assert u_new_run["boat_status"]["reset_sequence"] == 1
            assert u_new_run["boat_status"]["sequence"] == 4

            # Steer finishes and emits run_saved -> saved_session_id recorded
            clock.advance(2.0)  # now = 20_015.0
            ws_steer.send_json(
                {
                    "type": "run_saved",
                    "saved_session_id": "sess-9876",
                    "race_state": "finished",
                    "elapsed_seconds": 295.4,
                    "speed_kmh": 13.9,
                    "distance_to_target_m": 0.0,
                }
            )
            u_saved = ws_rower.receive_json()
            ws_steer.receive_json()
            assert u_saved["boat_status"]["saved_session_id"] == "sess-9876"
            assert u_saved["boat_status"]["is_reset"] is False
            assert u_saved["boat_status"]["steer_connected"] is True
            assert u_saved["boat_status"]["sequence"] == 5
            assert u_saved["boat_status"]["updated_at_ms"] == 20_015_000

        # Steer disconnects -> rowers IMMEDIATELY receive steer_connected=False
        # while preserving saved_session_id!
        u_disc = ws_rower.receive_json()
        assert u_disc["type"] == "team_update"
        assert u_disc["boat_status"]["steer_connected"] is False
        assert u_disc["boat_status"]["saved_session_id"] == "sess-9876"
        assert u_disc["boat_status"]["sequence"] == 6


def test_ws_eight_rower_1hz_catch_retention_no_flicker():
    """Simulate an 8+ crew at 28 SPM sending 1 Hz telemetry with catches every ~2.14s.

    Verifies zero flickering None offsets and zero false 0 ms offsets when Slag
    or any other rower sends an in-between non-catch packet.
    """
    clock = FakeClock(30_000.0)
    manager = ConnectionManager(clock=clock)
    room_id = "eight-plus-1hz"
    spm = 28.0
    period_s = 60.0 / spm  # ~2.142857s

    # Use distinct sentinel objects as sockets for the 8 seats
    sockets = {seat: object() for seat in range(1, 9)}
    # True seat catch offsets relative to stroke seat 8 (in ms)
    seat_offsets_ms = {
        8: 0.0,
        7: 15.0,
        6: -20.0,
        5: 30.0,
        4: -10.0,
        3: 25.0,
        2: -35.0,
        1: 40.0,
    }
    last_stroke_idx = dict.fromkeys(range(1, 9), -1)

    # Simulate 10 seconds at 1 Hz
    for tick in range(10):
        now_s = 30_000.0 + tick
        clock.now = now_s
        for seat in range(1, 9):
            stroke_idx = int(tick / period_s)
            has_new_catch = stroke_idx > last_stroke_idx[seat]
            payload: dict[str, object] = {
                "type": "rower_telemetry",
                "seat_number": seat,
                "side": "port" if seat % 2 == 0 else "starboard",
                "role": "stroke" if seat == 8 else "rower",
                "spm": spm,
                "clock_uncertainty_ms": 10.0,
            }
            if has_new_catch:
                last_stroke_idx[seat] = stroke_idx
                catch_ms = (
                    30_000.0 + stroke_idx * period_s
                ) * 1000.0 + seat_offsets_ms[seat]
                payload["catch_server_ms"] = catch_ms
            else:
                payload["catch_server_ms"] = None
                payload["pick_in_time_ms"] = None

            manager.handle_rower_telemetry(room_id, sockets[seat], payload)  # ty: ignore[invalid-argument-type]

        update = manager.build_team_update(room_id)
        assert update["active_rowers"] == 8
        assert update["reference_source"] == "stroke"
        assert update["rate_source"] == "stroke"
        assert update["sync_score"] is not None

        precisions = {
            p["seat"]: p
            for p in update["seat_precisions"]  # ty: ignore[not-iterable]
        }
        for seat in range(1, 9):
            assert precisions[seat]["offset_ms"] is not None, (
                f"Seat {seat} flickered to None on tick {tick}"
            )
            expected = seat_offsets_ms[seat]
            assert abs(precisions[seat]["offset_ms"] - expected) <= 0.2
            if seat != 8:
                # Non-stroke seats must never collapse to a false 0.0 ms
                assert precisions[seat]["offset_ms"] != 0.0

    # Stop catches for seat 1 and advance past TTL (~4.71s at 28 SPM) -> expires cleanly
    clock.now = 30_015.0
    for seat in range(2, 9):
        manager.handle_rower_telemetry(
            room_id,
            sockets[seat],  # ty: ignore[invalid-argument-type]
            {
                "type": "rower_telemetry",
                "seat_number": seat,
                "side": "port" if seat % 2 == 0 else "starboard",
                "role": "stroke" if seat == 8 else "rower",
                "spm": spm,
                "catch_server_ms": 30_015_000.0 + seat_offsets_ms[seat],
                "clock_uncertainty_ms": 10.0,
            },
        )
    # Seat 1 sends a non-catch heartbeat well past its catch TTL
    manager.handle_rower_telemetry(
        room_id,
        sockets[1],  # ty: ignore[invalid-argument-type]
        {
            "type": "rower_telemetry",
            "seat_number": 1,
            "side": "starboard",
            "role": "rower",
            "spm": spm,
            "catch_server_ms": None,
            "pick_in_time_ms": None,
        },
    )
    after_ttl = manager.build_team_update(room_id)
    prec_after = {
        p["seat"]: p
        for p in after_ttl["seat_precisions"]  # ty: ignore[not-iterable]
    }
    assert prec_after[1]["offset_ms"] is None
    for seat in range(2, 9):
        assert prec_after[seat]["offset_ms"] is not None


def test_ws_circular_phase_mean_and_slag_excluded_sync_score(
    client: TestClient, db_session: Session
):
    clock = FakeClock(40_000.0)
    manager = ConnectionManager(clock=clock)
    team, member = _seed_ws_team_and_member(db_session, slug="phase-score")
    app.dependency_overrides[get_connection_manager] = lambda: manager
    app.dependency_overrides[get_current_user_ws] = lambda: {"sub": member.keycloak_id}

    # Part 1: Two non-stroke rowers exactly 1 stroke (2000ms at 30 SPM) apart
    # Circular phase mean must wrap to 0 ms offset and 100% sync (NOT 0%!)
    with (
        client.websocket_connect(f"/ws/team/{team.id}") as ws1,
        client.websocket_connect(f"/ws/team/{team.id}") as ws2,
    ):
        ws1.send_json(
            {
                "type": "rower_telemetry",
                "seat_number": 2,
                "side": "port",
                "role": "rower",
                "spm": 30.0,
                "catch_server_ms": 100_000.0,
                "clock_uncertainty_ms": 12.0,
            }
        )
        ws1.receive_json()
        ws2.receive_json()

        ws2.send_json(
            {
                "type": "rower_telemetry",
                "seat_number": 3,
                "side": "starboard",
                "role": "rower",
                "spm": 30.0,
                "catch_server_ms": 102_000.0,
                "clock_uncertainty_ms": 16.0,
            }
        )
        u_circ = ws2.receive_json()
        ws1.receive_json()

        assert u_circ["reference_source"] == "median"
        assert u_circ["rate_source"] == "average"
        assert u_circ["reference_clock_uncertainty_ms"] == 14.0
        assert u_circ["sync_score"] == 100
        offsets = {p["seat"]: p["offset_ms"] for p in u_circ["seat_precisions"]}
        assert offsets == {3: 0.0, 2: 0.0}

    # Part 2: 2-seat boat with Stroke and 1 rower 400ms off -> Slag excluded => 0%
    with (
        client.websocket_connect(f"/ws/team/{team.id}") as ws_stroke,
        client.websocket_connect(f"/ws/team/{team.id}") as ws_bow,
    ):
        ws_stroke.send_json(
            {
                "type": "rower_telemetry",
                "seat_number": 8,
                "side": "port",
                "role": "stroke",
                "spm": 30.0,
                "catch_server_ms": 200_000.0,
                "clock_uncertainty_ms": 10.0,
            }
        )
        ws_stroke.receive_json()
        ws_bow.receive_json()

        ws_bow.send_json(
            {
                "type": "rower_telemetry",
                "seat_number": 7,
                "side": "starboard",
                "role": "rower",
                "spm": 30.0,
                "catch_server_ms": 200_400.0,
                "clock_uncertainty_ms": 12.0,
            }
        )
        u_pair = ws_bow.receive_json()
        ws_stroke.receive_json()

        assert u_pair["reference_source"] == "stroke"
        assert u_pair["rate_source"] == "stroke"
        assert u_pair["reference_clock_uncertainty_ms"] == 10.0
        assert u_pair["sync_score"] == 0


def test_ws_high_clock_uncertainty_excluded_from_sync(
    client: TestClient, db_session: Session
):
    clock = FakeClock(50_000.0)
    manager = ConnectionManager(clock=clock)
    team, member = _seed_ws_team_and_member(db_session, slug="uncert-filter")
    app.dependency_overrides[get_connection_manager] = lambda: manager
    app.dependency_overrides[get_current_user_ws] = lambda: {"sub": member.keycloak_id}

    with (
        client.websocket_connect(f"/ws/team/{team.id}") as ws_stroke,
        client.websocket_connect(f"/ws/team/{team.id}") as ws_noisy,
        client.websocket_connect(f"/ws/team/{team.id}") as ws_clean,
    ):
        ws_stroke.send_json(
            {
                "type": "rower_telemetry",
                "seat_number": 8,
                "side": "port",
                "role": "stroke",
                "spm": 30.0,
                "catch_server_ms": 300_000.0,
                "clock_uncertainty_ms": 15.0,
            }
        )
        for ws in (ws_stroke, ws_noisy, ws_clean):
            ws.receive_json()

        # Seat 7 has clock_uncertainty_ms = 65.0 (> 60 ms) -> unqualified!
        ws_noisy.send_json(
            {
                "type": "rower_telemetry",
                "seat_number": 7,
                "side": "starboard",
                "role": "rower",
                "spm": 30.0,
                "catch_server_ms": 300_010.0,
                "clock_uncertainty_ms": 65.0,
            }
        )
        u_noisy = ws_noisy.receive_json()
        ws_stroke.receive_json()
        ws_clean.receive_json()

        # Fewer than 2 qualified seats -> no reference, no sync_score, all offsets None
        assert u_noisy["reference_source"] is None
        assert u_noisy["reference_clock_uncertainty_ms"] is None
        assert u_noisy["sync_score"] is None
        prec_noisy = {p["seat"]: p for p in u_noisy["seat_precisions"]}
        assert prec_noisy[8]["offset_ms"] is None
        assert prec_noisy[8]["clock_uncertainty_ms"] == 15.0
        assert prec_noisy[7]["offset_ms"] is None
        assert prec_noisy[7]["clock_uncertainty_ms"] == 65.0

        # Seat 6 joins with uncertainty 25.0 (<= 60 ms) and 40ms offset
        ws_clean.send_json(
            {
                "type": "rower_telemetry",
                "seat_number": 6,
                "side": "port",
                "role": "rower",
                "spm": 30.0,
                "catch_server_ms": 300_040.0,
                "clock_uncertainty_ms": 25.0,
            }
        )
        u_clean = ws_clean.receive_json()
        ws_stroke.receive_json()
        ws_noisy.receive_json()

        assert u_clean["reference_source"] == "stroke"
        assert u_clean["reference_clock_uncertainty_ms"] == 15.0
        prec_clean = {p["seat"]: p for p in u_clean["seat_precisions"]}
        assert prec_clean[8]["offset_ms"] == 0.0
        assert prec_clean[6]["offset_ms"] == 40.0
        assert prec_clean[7]["offset_ms"] is None  # still excluded (> 60ms)
        assert u_clean["sync_score"] == 90


def test_ws_nearest_catch_pairing_under_jitter_and_spm_ramp():
    """2 oar phones with 4% stroke-to-stroke jitter and a 26->34 SPM ramp.

    Rower is consistently +40ms late on every stroke while reporting asynchronously
    at 1 Hz (so Slag and Rower frequently hold different latest strokes). Rolling
    catch pairing must yield ZERO false >80ms episodes.
    """
    clock = FakeClock(60_000.0)
    manager = ConnectionManager(clock=clock)
    room_id = "ramp-jitter-pair"
    ws_stroke = object()
    ws_rower = object()

    # Deterministic +/-4% stroke-to-stroke timing jitter pattern
    jitter_pattern = (1.04, 0.96, 1.03, 0.97, 1.04, 0.96, 1.02, 0.98)
    stroke_times_s: list[float] = []
    stroke_spms: list[float] = []
    t_s = 60_000.0
    for idx in range(16):
        # Ramp linearly from 26 SPM to 34 SPM across 16 strokes
        spm = 26.0 + (8.0 * idx / 15.0)
        stroke_times_s.append(t_s)
        stroke_spms.append(spm)
        period_s = (60.0 / spm) * jitter_pattern[idx % len(jitter_pattern)]
        t_s += period_s

    rower_offset_ms = 40.0
    false_spike_count = 0
    observed_ticks = 0

    # Simulate asynchronous 1 Hz delivery (Slag at t+0.0s, Rower at t+0.45s)
    end_s = int(stroke_times_s[-1]) + 1
    last_stroke_sent = -1
    last_rower_sent = -1
    for sec in range(60_000, end_s):
        # Slag tick
        clock.now = float(sec)
        slag_idx = max(
            (i for i, ts in enumerate(stroke_times_s) if ts <= clock.now),
            default=-1,
        )
        slag_spm = stroke_spms[slag_idx] if slag_idx >= 0 else 26.0
        slag_payload: dict[str, object] = {
            "type": "rower_telemetry",
            "seat_number": 8,
            "side": "port",
            "role": "stroke",
            "spm": round(slag_spm, 1),
            "clock_uncertainty_ms": 8.0,
        }
        if slag_idx > last_stroke_sent:
            last_stroke_sent = slag_idx
            slag_payload["catch_server_ms"] = stroke_times_s[slag_idx] * 1000.0
        manager.handle_rower_telemetry(room_id, ws_stroke, slag_payload)  # ty: ignore[invalid-argument-type]

        if last_rower_sent >= 0:
            upd = manager.build_team_update(room_id)
            prec = {
                p["seat"]: p
                for p in upd["seat_precisions"]  # ty: ignore[not-iterable]
            }
            offset = prec[7]["offset_ms"]
            assert offset is not None
            observed_ticks += 1
            if abs(offset) > 80.0:
                false_spike_count += 1
            assert abs(offset - rower_offset_ms) <= 0.5

        # Rower tick 450ms later
        clock.now = float(sec) + 0.45
        rower_idx = max(
            (
                i
                for i, ts in enumerate(stroke_times_s)
                if (ts + rower_offset_ms / 1000.0) <= clock.now
            ),
            default=-1,
        )
        rower_spm = stroke_spms[rower_idx] if rower_idx >= 0 else 26.0
        rower_payload: dict[str, object] = {
            "type": "rower_telemetry",
            "seat_number": 7,
            "side": "starboard",
            "role": "rower",
            "spm": round(rower_spm, 1),
            "clock_uncertainty_ms": 9.0,
        }
        if rower_idx > last_rower_sent:
            last_rower_sent = rower_idx
            rower_payload["catch_server_ms"] = (
                stroke_times_s[rower_idx] * 1000.0 + rower_offset_ms
            )
        manager.handle_rower_telemetry(room_id, ws_rower, rower_payload)  # ty: ignore[invalid-argument-type]

        if last_stroke_sent >= 0 and last_rower_sent >= 0:
            upd2 = manager.build_team_update(room_id)
            prec2 = {
                p["seat"]: p
                for p in upd2["seat_precisions"]  # ty: ignore[not-iterable]
            }
            offset2 = prec2[7]["offset_ms"]
            assert offset2 is not None
            observed_ticks += 1
            if abs(offset2) > 80.0:
                false_spike_count += 1
            assert abs(offset2 - rower_offset_ms) <= 0.5

    assert observed_ticks >= 25
    assert false_spike_count == 0


def test_ws_unsynchronized_ntp_slag_excluded_until_synced(
    client: TestClient, db_session: Session
):
    clock = FakeClock(70_000.0)
    manager = ConnectionManager(clock=clock)
    team, member = _seed_ws_team_and_member(db_session, slug="ntp-strict-slag")
    app.dependency_overrides[get_connection_manager] = lambda: manager
    app.dependency_overrides[get_current_user_ws] = lambda: {"sub": member.keycloak_id}

    with (
        client.websocket_connect(f"/ws/team/{team.id}") as ws_slag,
        client.websocket_connect(f"/ws/team/{team.id}") as ws_seven,
        client.websocket_connect(f"/ws/team/{team.id}") as ws_six,
    ):
        # Seats 7 and 6 are NTP-synced (catch_server_ms + clock_uncertainty_ms <= 60)
        ws_seven.send_json(
            {
                "type": "rower_telemetry",
                "seat_number": 7,
                "side": "starboard",
                "role": "rower",
                "spm": 30.0,
                "catch_server_ms": 70_000_000.0,
                "clock_uncertainty_ms": 12.0,
            }
        )
        for ws in (ws_slag, ws_seven, ws_six):
            ws.receive_json()

        ws_six.send_json(
            {
                "type": "rower_telemetry",
                "seat_number": 6,
                "side": "port",
                "role": "rower",
                "spm": 30.0,
                "catch_server_ms": 70_000_040.0,
                "clock_uncertainty_ms": 16.0,
            }
        )
        for ws in (ws_slag, ws_seven, ws_six):
            ws.receive_json()

        # Slag hasn't completed ping/pong yet -> sends fallback pick_in_time_ms
        # without catch_server_ms / clock_uncertainty_ms -> MUST be excluded!
        ws_slag.send_json(
            {
                "type": "rower_telemetry",
                "seat_number": 8,
                "side": "port",
                "role": "stroke",
                "spm": 30.0,
                "client_sent_ms": 70_000_100.0,
                "pick_in_time_ms": 70_000_000.0,
            }
        )
        u_unsynced = ws_slag.receive_json()
        ws_seven.receive_json()
        ws_six.receive_json()
        assert u_unsynced["reference_source"] == "median"
        prec_unsynced = {p["seat"]: p for p in u_unsynced["seat_precisions"]}
        assert prec_unsynced[8]["offset_ms"] is None
        assert prec_unsynced[7]["offset_ms"] == -20.0
        assert prec_unsynced[6]["offset_ms"] == 20.0

        # Slag sends catch_server_ms but STILL has clock_uncertainty_ms=None -> excluded
        ws_slag.send_json(
            {
                "type": "rower_telemetry",
                "seat_number": 8,
                "side": "port",
                "role": "stroke",
                "spm": 30.0,
                "catch_server_ms": 70_000_000.0,
                "clock_uncertainty_ms": None,
            }
        )
        u_no_uncert = ws_slag.receive_json()
        ws_seven.receive_json()
        ws_six.receive_json()
        assert u_no_uncert["reference_source"] == "median"
        prec_no_uncert = {p["seat"]: p for p in u_no_uncert["seat_precisions"]}
        assert prec_no_uncert[8]["offset_ms"] is None

        # Slag completes NTP ping/pong (clock_uncertainty_ms=11.0) -> becomes reference
        ws_slag.send_json(
            {
                "type": "rower_telemetry",
                "seat_number": 8,
                "side": "port",
                "role": "stroke",
                "spm": 30.0,
                "catch_server_ms": 70_000_000.0,
                "clock_uncertainty_ms": 11.0,
            }
        )
        u_synced = ws_slag.receive_json()
        ws_seven.receive_json()
        ws_six.receive_json()
        assert u_synced["reference_source"] == "stroke"
        assert u_synced["reference_clock_uncertainty_ms"] == 11.0
        prec_synced = {p["seat"]: p for p in u_synced["seat_precisions"]}
        assert prec_synced[8]["offset_ms"] == 0.0
        assert prec_synced[7]["offset_ms"] == 0.0
        assert prec_synced[6]["offset_ms"] == 40.0
