from fastapi.testclient import TestClient

from bridge_to_bridge_api.api.routes.team import (
    ConnectionManager,
    get_connection_manager,
)
from bridge_to_bridge_api.main import app


class FakeClock:
    def __init__(self, initial: float = 1_700_000_000.0):
        self.now = initial

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def test_ws_ping_pong_replies_only_to_sender(client: TestClient):
    clock = FakeClock(1_700_000_100.25)
    manager = ConnectionManager(clock=clock)
    app.dependency_overrides[get_connection_manager] = lambda: manager

    team_id = "ws-ping-team"
    with (
        client.websocket_connect(f"/ws/team/{team_id}") as ws1,
        client.websocket_connect(f"/ws/team/{team_id}") as ws2,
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


def test_ws_clock_skew_adjustment_and_sync_score(client: TestClient):
    clock = FakeClock(2_000.0)  # server_now_ms = 2_000_000
    manager = ConnectionManager(clock=clock)
    app.dependency_overrides[get_connection_manager] = lambda: manager

    team_id = "ws-skew-team"
    with (
        client.websocket_connect(f"/ws/team/{team_id}") as ws_stroke,
        client.websocket_connect(f"/ws/team/{team_id}") as ws_seven,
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


def test_ws_cycle_boundary_wrapping(client: TestClient):
    clock = FakeClock(5_000.0)
    manager = ConnectionManager(clock=clock)
    app.dependency_overrides[get_connection_manager] = lambda: manager

    team_id = "ws-wrap-team"
    with (
        client.websocket_connect(f"/ws/team/{team_id}") as ws_stroke,
        client.websocket_connect(f"/ws/team/{team_id}") as ws_seven,
        client.websocket_connect(f"/ws/team/{team_id}") as ws_six,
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


def test_ws_median_reference_without_stroke(client: TestClient):
    clock = FakeClock(6_000.0)
    manager = ConnectionManager(clock=clock)
    app.dependency_overrides[get_connection_manager] = lambda: manager

    team_id = "ws-median-team"
    with (
        client.websocket_connect(f"/ws/team/{team_id}") as ws1,
        client.websocket_connect(f"/ws/team/{team_id}") as ws2,
        client.websocket_connect(f"/ws/team/{team_id}") as ws3,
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


def test_ws_boat_status_stale_pruning_and_disconnect(client: TestClient):
    clock = FakeClock(10_000.0)
    manager = ConnectionManager(clock=clock)
    app.dependency_overrides[get_connection_manager] = lambda: manager

    team_id = "ws-lifecycle-team"
    with (
        client.websocket_connect(f"/ws/team/{team_id}") as ws_stroke,
        client.websocket_connect(f"/ws/team/{team_id}") as ws_steer,
    ):
        with client.websocket_connect(f"/ws/team/{team_id}") as ws_bow:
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
