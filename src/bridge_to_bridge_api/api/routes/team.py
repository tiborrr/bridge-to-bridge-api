import json
import logging
import math
import statistics
import time
import uuid
from collections import deque
from collections.abc import Callable, Generator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from functools import lru_cache

from fastapi import (
    APIRouter,
    Depends,
    WebSocket,
    WebSocketDisconnect,
    WebSocketException,
)
from sqlalchemy import select
from sqlalchemy.orm import Session

from bridge_to_bridge_api.api.routes.teams import accept_pending_invites
from bridge_to_bridge_api.auth.keycloak import (
    WS_CLOSE_FORBIDDEN,
    WS_CLOSE_UNAUTHORIZED,
    get_current_user_ws,
)
from bridge_to_bridge_api.core.database import get_db
from bridge_to_bridge_api.models.team import Team, TeamMember
from bridge_to_bridge_api.models.user import User

router = APIRouter()
logger = logging.getLogger(__name__)

STALE_SEAT_SECONDS = 12.0
STALE_BOAT_STATUS_SECONDS = 8.0
MAX_CLOCK_UNCERTAINTY_MS = 60.0


@dataclass
class SeatState:
    seat: int
    side: str
    role: str
    spm: float
    pick_in_time_ms: float | None
    pick_out_time_ms: float | None
    pick_in_pitch: float | None
    pick_in_roll: float | None
    adjusted_catch_ms: float | None
    last_seen: float
    catch_updated_at: float | None = None
    clock_uncertainty_ms: float | None = None
    uses_ntp_catch: bool = False
    recent_catches_ms: deque[float] = field(default_factory=lambda: deque(maxlen=4))
    recent_catch_received_at: deque[float] = field(
        default_factory=lambda: deque(maxlen=4)
    )
    websocket: WebSocket | None = None


@dataclass
class TeamRoomState:
    seats: dict[int, SeatState] = field(default_factory=dict)
    seat_sockets: dict[int, dict[WebSocket, SeatState]] = field(default_factory=dict)
    socket_to_seat: dict[WebSocket, int] = field(default_factory=dict)
    boat_status: dict[str, object] | None = None
    steer_websocket: WebSocket | None = None
    boat_status_updated_at: float | None = None
    boat_status_sequence: int = 0
    reset_sequence: int = 0
    cancelled_run_id: str | None = None


def _to_optional_str(value: object) -> str | None:
    if isinstance(value, str) and value:
        return value
    return None


def _to_optional_bool(value: object) -> bool | None:
    if isinstance(value, bool):
        return value
    return None


def _catch_ttl_seconds(spm: float) -> float:
    return min(6.0, max(3.5, 2.2 * (60.0 / max(spm, 15.0))))


def _prune_seat_catches(seat: SeatState, now_s: float) -> None:
    ttl_s = _catch_ttl_seconds(seat.spm)
    while (
        seat.recent_catch_received_at
        and (now_s - seat.recent_catch_received_at[0]) > ttl_s
    ):
        seat.recent_catch_received_at.popleft()
        if seat.recent_catches_ms:
            seat.recent_catches_ms.popleft()

    if seat.recent_catches_ms:
        seat.adjusted_catch_ms = seat.recent_catches_ms[-1]
        if seat.recent_catch_received_at:
            seat.catch_updated_at = seat.recent_catch_received_at[-1]
    elif (
        seat.adjusted_catch_ms is not None
        and seat.catch_updated_at is not None
        and (now_s - seat.catch_updated_at) > ttl_s
    ):
        seat.adjusted_catch_ms = None
        seat.catch_updated_at = None
        seat.uses_ntp_catch = False


def _is_catch_qualified(seat: SeatState, *, require_ntp: bool) -> bool:
    if seat.adjusted_catch_ms is None:
        return False
    if require_ntp:
        return (
            seat.uses_ntp_catch
            and seat.clock_uncertainty_ms is not None
            and seat.clock_uncertainty_ms <= MAX_CLOCK_UNCERTAINTY_MS
        )
    return (
        seat.clock_uncertainty_ms is None
        or seat.clock_uncertainty_ms <= MAX_CLOCK_UNCERTAINTY_MS
    )


def _pair_nearest_catch_offset_ms(
    seat_catches_ms: Sequence[float],
    ref_catches_ms: Sequence[float],
    stroke_spm: float,
) -> float | None:
    if not seat_catches_ms or not ref_catches_ms or stroke_spm <= 0:
        return None
    max_diff_ms = 0.45 * (60000.0 / stroke_spm)
    for seat_c in reversed(seat_catches_ms):
        best_diff: float | None = None
        for ref_c in reversed(ref_catches_ms):
            diff = seat_c - ref_c
            if abs(diff) <= max_diff_ms and (
                best_diff is None or abs(diff) < abs(best_diff)
            ):
                best_diff = diff
        if best_diff is not None:
            rounded = round(best_diff, 1)
            return 0.0 if rounded == 0.0 else rounded
    return None


def _nearest_catch_to_timestamp_ms(
    seat_catches_ms: Sequence[float],
    target_ms: float,
    stroke_spm: float,
) -> float | None:
    if not seat_catches_ms or stroke_spm <= 0:
        return None
    max_diff_ms = 0.45 * (60000.0 / stroke_spm)
    best_diff: float | None = None
    for seat_c in reversed(seat_catches_ms):
        diff = seat_c - target_ms
        if abs(diff) <= max_diff_ms and (
            best_diff is None or abs(diff) < abs(best_diff)
        ):
            best_diff = diff
    if best_diff is None:
        return None
    rounded = round(best_diff, 1)
    return 0.0 if rounded == 0.0 else rounded


def _group_median_stroke_ms(
    seats: Sequence[SeatState], stroke_spm: float
) -> float | None:
    if stroke_spm <= 0 or len(seats) < 2:
        return None
    max_diff_ms = 0.45 * (60000.0 / stroke_spm)
    candidates: list[float] = []
    for seat in seats:
        if seat.recent_catches_ms:
            candidates.extend(seat.recent_catches_ms)
        elif seat.adjusted_catch_ms is not None:
            candidates.append(seat.adjusted_catch_ms)

    best_count = 0
    best_median: float | None = None
    for anchor in sorted(set(candidates), reverse=True):
        matched: list[float] = []
        for seat in seats:
            catches = (
                list(seat.recent_catches_ms)
                if seat.recent_catches_ms
                else (
                    [seat.adjusted_catch_ms]
                    if seat.adjusted_catch_ms is not None
                    else []
                )
            )
            closest: float | None = None
            for c in catches:
                if abs(c - anchor) <= max_diff_ms and (
                    closest is None or abs(c - anchor) < abs(closest - anchor)
                ):
                    closest = c
            if closest is not None:
                matched.append(closest)
        if len(matched) >= 2:
            cluster_median = float(statistics.median(matched))
            if len(matched) > best_count or (
                len(matched) == best_count
                and (best_median is None or cluster_median > best_median)
            ):
                best_count = len(matched)
                best_median = cluster_median
    return best_median


def _circular_phase_mean_ms(timestamps_ms: list[float], stroke_spm: float) -> float:
    if stroke_spm <= 0:
        return float(statistics.median(timestamps_ms))
    period_ms = 60000.0 / stroke_spm
    base_ms = timestamps_ms[0]
    two_pi = 2.0 * math.pi
    sin_sum = 0.0
    cos_sum = 0.0
    for ts in timestamps_ms:
        phase = ((ts - base_ms) % period_ms) / period_ms * two_pi
        sin_sum += math.sin(phase)
        cos_sum += math.cos(phase)
    if abs(sin_sum) < 1e-9 and abs(cos_sum) < 1e-9:
        wrapped = [(ts - base_ms) % period_ms for ts in timestamps_ms]
        return base_ms + float(statistics.median(wrapped))
    mean_angle = math.atan2(sin_sum, cos_sum)
    if mean_angle < 0:
        mean_angle += two_pi
    return base_ms + (mean_angle / two_pi) * period_ms


def _to_float(value: object) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value)
        except ValueError:
            return None
    return None


def _to_int(value: object) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    if isinstance(value, str):
        try:
            return int(value)
        except ValueError:
            return None
    return None


def _wrap_offset_ms(offset_ms: float, stroke_spm: float) -> float:
    if stroke_spm > 0:
        period_ms = 60000.0 / stroke_spm
        half_period = period_ms / 2.0
        offset_ms = ((offset_ms + half_period) % period_ms) - half_period
    rounded = round(offset_ms, 1)
    return 0.0 if rounded == 0.0 else rounded


class ConnectionManager:
    def __init__(self, clock: Callable[[], float] | None = None):
        self._clock: Callable[[], float] = clock or time.time
        # Maps team_id to a list of connected WebSockets
        self.active_connections: dict[str, list[WebSocket]] = {}
        # Maps team_id to live room state (active seats + boat status)
        self.team_state: dict[str, TeamRoomState] = {}

    def now_s(self) -> float:
        return self._clock()

    def now_ms(self) -> int:
        return round(self._clock() * 1000)

    async def connect(self, websocket: WebSocket, team_id: str) -> None:
        await websocket.accept()
        if team_id not in self.active_connections:
            self.active_connections[team_id] = []
            self.team_state[team_id] = TeamRoomState()
        self.active_connections[team_id].append(websocket)
        logger.info("Client connected to team %s", team_id)

    def disconnect(self, websocket: WebSocket, team_id: str) -> bool:
        steer_disconnected = False
        room = self.team_state.get(team_id)
        if room is not None:
            seat_num = room.socket_to_seat.pop(websocket, None)
            if seat_num is not None:
                sockets_on_seat = room.seat_sockets.get(seat_num)
                if sockets_on_seat is not None:
                    sockets_on_seat.pop(websocket, None)
                    if sockets_on_seat:
                        room.seats[seat_num] = max(
                            sockets_on_seat.values(), key=lambda s: s.last_seen
                        )
                    else:
                        del room.seat_sockets[seat_num]
                        room.seats.pop(seat_num, None)
                else:
                    seat = room.seats.get(seat_num)
                    if seat is not None and seat.websocket is websocket:
                        del room.seats[seat_num]

            if room.steer_websocket is websocket:
                room.steer_websocket = None
                steer_disconnected = True
                if room.boat_status is not None:
                    room.boat_status_sequence += 1
                    room.boat_status = {
                        **room.boat_status,
                        "steer_connected": False,
                        "updated_at_ms": self.now_ms(),
                        "sequence": room.boat_status_sequence,
                    }

        if team_id in self.active_connections:
            if websocket in self.active_connections[team_id]:
                self.active_connections[team_id].remove(websocket)
            if not self.active_connections[team_id]:
                del self.active_connections[team_id]
                self.team_state.pop(team_id, None)
                return False

        return steer_disconnected

    def prune_stale_seats(self, team_id: str, now_s: float | None = None) -> None:
        room = self.team_state.get(team_id)
        if room is None:
            return
        current_s = self.now_s() if now_s is None else now_s

        empty_seat_nums: list[int] = []
        for seat_num, sockets_on_seat in room.seat_sockets.items():
            stale_sockets = [
                ws
                for ws, state in sockets_on_seat.items()
                if (current_s - state.last_seen) > STALE_SEAT_SECONDS
            ]
            for ws in stale_sockets:
                del sockets_on_seat[ws]
                if room.socket_to_seat.get(ws) == seat_num:
                    del room.socket_to_seat[ws]
            if sockets_on_seat:
                room.seats[seat_num] = max(
                    sockets_on_seat.values(), key=lambda s: s.last_seen
                )
            else:
                empty_seat_nums.append(seat_num)

        for seat_num in empty_seat_nums:
            del room.seat_sockets[seat_num]
            room.seats.pop(seat_num, None)

        stale_keys = [
            seat_num
            for seat_num, seat in room.seats.items()
            if (current_s - seat.last_seen) > STALE_SEAT_SECONDS
        ]
        for seat_num in stale_keys:
            seat = room.seats.pop(seat_num)
            if (
                seat.websocket is not None
                and room.socket_to_seat.get(seat.websocket) == seat_num
            ):
                del room.socket_to_seat[seat.websocket]

    def _resolve_seat_number(
        self,
        room: TeamRoomState,
        websocket: WebSocket,
        payload: dict[str, object],
        role: str,
    ) -> int:
        explicit = _to_int(payload.get("seat_number"))
        if explicit is None:
            explicit = _to_int(payload.get("seat"))
        if explicit is not None:
            return explicit

        existing = room.socket_to_seat.get(websocket)
        if existing is not None:
            return existing

        if role == "stroke" and 8 not in room.seats:
            return 8

        candidate = 1
        while candidate in room.seats:
            candidate += 1
        return candidate

    def handle_rower_telemetry(
        self,
        team_id: str,
        websocket: WebSocket,
        payload: dict[str, object],
    ) -> None:
        room = self.team_state.setdefault(team_id, TeamRoomState())
        now_s = self.now_s()
        server_now_ms = round(now_s * 1000)
        self.prune_stale_seats(team_id, now_s=now_s)

        role_raw = payload.get("role")
        role = str(role_raw) if isinstance(role_raw, str) and role_raw else "rower"
        side_raw = payload.get("side")
        side = str(side_raw) if isinstance(side_raw, str) and side_raw else "unknown"
        seat_number = self._resolve_seat_number(room, websocket, payload, role)

        # If this websocket moved from another seat, release the old seat.
        previous_seat = room.socket_to_seat.get(websocket)
        if previous_seat is not None and previous_seat != seat_number:
            prev_sockets = room.seat_sockets.get(previous_seat)
            if prev_sockets is not None:
                prev_sockets.pop(websocket, None)
                if prev_sockets:
                    room.seats[previous_seat] = max(
                        prev_sockets.values(), key=lambda s: s.last_seen
                    )
                else:
                    del room.seat_sockets[previous_seat]
                    room.seats.pop(previous_seat, None)
            else:
                old_state = room.seats.get(previous_seat)
                if old_state is not None and old_state.websocket is websocket:
                    del room.seats[previous_seat]

        prev_socket_state = room.seat_sockets.get(seat_number, {}).get(websocket)

        spm = _to_float(payload.get("spm")) or 0.0
        catch_server_ms = _to_float(payload.get("catch_server_ms"))
        has_clock_uncertainty = "clock_uncertainty_ms" in payload
        clock_uncertainty_ms = _to_float(payload.get("clock_uncertainty_ms"))
        pick_in_time_ms = _to_float(payload.get("pick_in_time_ms"))
        if pick_in_time_ms is None:
            pick_in_time_ms = _to_float(payload.get("catch_time"))
        pick_out_time_ms = _to_float(payload.get("pick_out_time_ms"))
        pick_in_pitch = _to_float(payload.get("pick_in_pitch"))
        pick_in_roll = _to_float(payload.get("pick_in_roll"))
        client_sent_ms = _to_float(payload.get("client_sent_ms"))

        ttl_spm = (
            spm
            if spm > 0
            else (prev_socket_state.spm if prev_socket_state is not None else 0.0)
        )
        ttl_s = _catch_ttl_seconds(ttl_spm)

        recent_catches_ms: deque[float] = deque(maxlen=4)
        recent_catch_received_at: deque[float] = deque(maxlen=4)
        prev_uses_ntp = False
        if prev_socket_state is not None:
            prev_uses_ntp = prev_socket_state.uses_ntp_catch
            for c_ms, seen_at in zip(
                prev_socket_state.recent_catches_ms,
                prev_socket_state.recent_catch_received_at,
                strict=False,
            ):
                if (now_s - seen_at) <= ttl_s:
                    recent_catches_ms.append(c_ms)
                    recent_catch_received_at.append(seen_at)

        fresh_catch_ms: float | None = None
        uses_ntp_catch = False
        if catch_server_ms is not None:
            fresh_catch_ms = catch_server_ms
            uses_ntp_catch = True
        elif client_sent_ms is not None and pick_in_time_ms is not None:
            fresh_catch_ms = float(server_now_ms) - max(
                0.0, client_sent_ms - pick_in_time_ms
            )
            uses_ntp_catch = False
        elif pick_in_time_ms is not None:
            fresh_catch_ms = pick_in_time_ms
            uses_ntp_catch = False

        adjusted_catch_ms: float | None
        catch_updated_at: float | None
        if fresh_catch_ms is not None:
            if prev_uses_ntp != uses_ntp_catch:
                recent_catches_ms.clear()
                recent_catch_received_at.clear()
            if not recent_catches_ms or recent_catches_ms[-1] != fresh_catch_ms:
                recent_catches_ms.append(fresh_catch_ms)
                recent_catch_received_at.append(now_s)
            adjusted_catch_ms = recent_catches_ms[-1]
            catch_updated_at = recent_catch_received_at[-1]
        elif recent_catches_ms and prev_socket_state is not None:
            adjusted_catch_ms = recent_catches_ms[-1]
            catch_updated_at = recent_catch_received_at[-1]
            uses_ntp_catch = prev_uses_ntp
            if not has_clock_uncertainty:
                clock_uncertainty_ms = prev_socket_state.clock_uncertainty_ms
        else:
            adjusted_catch_ms = None
            catch_updated_at = None
            uses_ntp_catch = False

        seat_state = SeatState(
            seat=seat_number,
            side=side,
            role=role,
            spm=spm,
            pick_in_time_ms=pick_in_time_ms,
            pick_out_time_ms=pick_out_time_ms,
            pick_in_pitch=pick_in_pitch,
            pick_in_roll=pick_in_roll,
            adjusted_catch_ms=adjusted_catch_ms,
            last_seen=now_s,
            catch_updated_at=catch_updated_at,
            clock_uncertainty_ms=clock_uncertainty_ms,
            uses_ntp_catch=uses_ntp_catch,
            recent_catches_ms=recent_catches_ms,
            recent_catch_received_at=recent_catch_received_at,
            websocket=websocket,
        )
        room.seat_sockets.setdefault(seat_number, {})[websocket] = seat_state
        room.seats[seat_number] = seat_state
        room.socket_to_seat[websocket] = seat_number

    def handle_boat_status(
        self,
        team_id: str,
        payload: dict[str, object],
        websocket: WebSocket | None = None,
    ) -> None:
        room = self.team_state.setdefault(team_id, TeamRoomState())
        now_s = self.now_s()
        self.prune_stale_seats(team_id, now_s=now_s)
        if websocket is not None:
            room.steer_websocket = websocket
        room.boat_status_updated_at = now_s
        room.boat_status_sequence += 1

        race_state = payload.get("race_state")
        if "saved_session_id" in payload:
            saved_session_id = _to_optional_str(payload.get("saved_session_id"))
        elif room.boat_status is not None and race_state not in ("waiting", "racing"):
            saved_session_id = _to_optional_str(
                room.boat_status.get("saved_session_id")
            )
        else:
            saved_session_id = None

        if "run_id" in payload:
            run_id = _to_optional_str(payload.get("run_id"))
        elif room.boat_status is not None and race_state != "waiting":
            run_id = _to_optional_str(room.boat_status.get("run_id"))
        else:
            run_id = None

        if "started_by_gate" in payload:
            started_by_gate = _to_optional_bool(payload.get("started_by_gate"))
        elif room.boat_status is not None and race_state != "waiting":
            started_by_gate = _to_optional_bool(room.boat_status.get("started_by_gate"))
        else:
            started_by_gate = None

        if (
            race_state == "racing"
            and run_id is not None
            and run_id != room.cancelled_run_id
        ):
            room.cancelled_run_id = None

        room.boat_status = {
            "speed_kmh": _to_float(payload.get("speed_kmh")),
            "race_state": race_state,
            "elapsed_seconds": _to_float(payload.get("elapsed_seconds")),
            "distance_to_target_m": _to_float(payload.get("distance_to_target_m")),
            "run_id": run_id,
            "started_by_gate": started_by_gate,
            "saved_session_id": saved_session_id,
            "is_reset": False,
            "cancelled_run_id": room.cancelled_run_id,
            "reset_sequence": room.reset_sequence,
            "steer_connected": True,
            "updated_at_ms": round(now_s * 1000),
            "sequence": room.boat_status_sequence,
        }

    def handle_race_reset(
        self,
        team_id: str,
        payload: dict[str, object],
        websocket: WebSocket | None = None,
    ) -> None:
        room = self.team_state.setdefault(team_id, TeamRoomState())
        now_s = self.now_s()
        self.prune_stale_seats(team_id, now_s=now_s)
        if websocket is not None:
            room.steer_websocket = websocket
        room.boat_status_updated_at = now_s
        room.boat_status_sequence += 1

        prev_run_id = (
            _to_optional_str(payload.get("cancelled_run_id"))
            or (
                _to_optional_str(room.boat_status.get("run_id"))
                if room.boat_status is not None
                else None
            )
            or _to_optional_str(payload.get("run_id"))
        )
        room.reset_sequence += 1
        room.cancelled_run_id = prev_run_id

        room.boat_status = {
            "race_state": "waiting",
            "elapsed_seconds": 0.0,
            "speed_kmh": 0.0,
            "distance_to_target_m": _to_float(payload.get("distance_to_target_m")),
            "run_id": None,
            "started_by_gate": False,
            "saved_session_id": None,
            "is_reset": True,
            "cancelled_run_id": room.cancelled_run_id,
            "reset_sequence": room.reset_sequence,
            "steer_connected": True,
            "updated_at_ms": round(now_s * 1000),
            "sequence": room.boat_status_sequence,
        }

    def handle_run_saved(
        self,
        team_id: str,
        payload: dict[str, object],
        websocket: WebSocket | None = None,
    ) -> None:
        room = self.team_state.setdefault(team_id, TeamRoomState())
        now_s = self.now_s()
        self.prune_stale_seats(team_id, now_s=now_s)
        if websocket is not None:
            room.steer_websocket = websocket
        room.boat_status_updated_at = now_s
        room.boat_status_sequence += 1

        saved_session_id = _to_optional_str(
            payload.get("saved_session_id")
        ) or _to_optional_str(payload.get("session_id"))

        base: dict[str, object] = (
            dict(room.boat_status)
            if room.boat_status is not None
            else {
                "speed_kmh": None,
                "race_state": "finished",
                "elapsed_seconds": None,
                "distance_to_target_m": None,
                "run_id": None,
                "started_by_gate": None,
            }
        )
        if "speed_kmh" in payload:
            base["speed_kmh"] = _to_float(payload.get("speed_kmh"))
        if "race_state" in payload:
            base["race_state"] = payload.get("race_state")
        if "elapsed_seconds" in payload:
            base["elapsed_seconds"] = _to_float(payload.get("elapsed_seconds"))
        if "distance_to_target_m" in payload:
            base["distance_to_target_m"] = _to_float(
                payload.get("distance_to_target_m")
            )
        if "run_id" in payload:
            base["run_id"] = _to_optional_str(payload.get("run_id"))
        if "started_by_gate" in payload:
            base["started_by_gate"] = _to_optional_bool(payload.get("started_by_gate"))

        base["saved_session_id"] = saved_session_id
        base["is_reset"] = False
        base["cancelled_run_id"] = room.cancelled_run_id
        base["reset_sequence"] = room.reset_sequence
        base["steer_connected"] = True
        base["updated_at_ms"] = round(now_s * 1000)
        base["sequence"] = room.boat_status_sequence
        room.boat_status = base

    def build_team_update(self, team_id: str) -> dict[str, object]:
        room = self.team_state.get(team_id)
        if room is None:
            return {
                "type": "team_update",
                "stroke_spm": 0.0,
                "rate_source": None,
                "sync_score": None,
                "reference_source": None,
                "reference_clock_uncertainty_ms": None,
                "seat_conflicts": [],
                "active_rowers": 0,
                "seat_precisions": [],
                "boat_status": None,
            }

        now_s = self.now_s()
        self.prune_stale_seats(team_id, now_s=now_s)
        active_seats = sorted(room.seats.values(), key=lambda s: s.seat, reverse=True)

        # Expire catches whose TTL has elapsed even if the seat itself is still active
        for seat in active_seats:
            _prune_seat_catches(seat, now_s)

        stroke_seats = [s for s in active_seats if s.role == "stroke"]
        positive_stroke_seats = [s for s in stroke_seats if s.spm > 0]
        rate_source: str | None
        if positive_stroke_seats:
            stroke_seat = max(
                positive_stroke_seats, key=lambda s: (s.last_seen, s.seat)
            )
            stroke_spm = stroke_seat.spm
            rate_source = "stroke"
        elif active_seats:
            positive_spms = [s.spm for s in active_seats if s.spm > 0]
            if positive_spms:
                stroke_spm = round(sum(positive_spms) / len(positive_spms), 1)
                rate_source = "average"
            else:
                stroke_spm = 0.0
                rate_source = None
        else:
            stroke_spm = 0.0
            rate_source = None

        room_uses_ntp = any(
            s.uses_ntp_catch or s.clock_uncertainty_ms is not None for s in active_seats
        )
        qualified_seats = [
            s for s in active_seats if _is_catch_qualified(s, require_ntp=room_uses_ntp)
        ]

        ref_catch_ms: float | None = None
        reference_source: str | None = None
        reference_clock_uncertainty_ms: float | None = None
        ref_stroke_seat: SeatState | None = None
        use_median_stroke_pairing = False

        if len(qualified_seats) >= 2:
            qualified_stroke_seats = [s for s in qualified_seats if s.role == "stroke"]
            if qualified_stroke_seats:
                ref_stroke_seat = max(
                    qualified_stroke_seats, key=lambda s: (s.last_seen, s.seat)
                )
                ref_catch_ms = ref_stroke_seat.adjusted_catch_ms
                reference_source = "stroke"
                reference_clock_uncertainty_ms = ref_stroke_seat.clock_uncertainty_ms
            else:
                group_median_ms = _group_median_stroke_ms(qualified_seats, stroke_spm)
                if group_median_ms is not None:
                    ref_catch_ms = group_median_ms
                    use_median_stroke_pairing = True
                else:
                    qualified_timestamps = [
                        s.adjusted_catch_ms
                        for s in qualified_seats
                        if s.adjusted_catch_ms is not None
                    ]
                    ref_catch_ms = _circular_phase_mean_ms(
                        qualified_timestamps, stroke_spm
                    )
                reference_source = "median"
                uncertainties = [
                    s.clock_uncertainty_ms
                    for s in qualified_seats
                    if s.clock_uncertainty_ms is not None
                ]
                reference_clock_uncertainty_ms = (
                    round(float(statistics.median(uncertainties)), 1)
                    if uncertainties
                    else None
                )

        seat_precisions: list[dict[str, object]] = []
        sync_abs_offsets: list[float] = []
        for seat in active_seats:
            offset_ms: float | None
            if (
                ref_catch_ms is None
                or seat.adjusted_catch_ms is None
                or not _is_catch_qualified(seat, require_ntp=room_uses_ntp)
            ):
                offset_ms = None
            elif reference_source == "stroke" and ref_stroke_seat is not None:
                if seat is ref_stroke_seat:
                    offset_ms = 0.0
                else:
                    paired = _pair_nearest_catch_offset_ms(
                        seat.recent_catches_ms,
                        ref_stroke_seat.recent_catches_ms,
                        stroke_spm,
                    )
                    offset_ms = (
                        paired
                        if paired is not None
                        else _wrap_offset_ms(
                            seat.adjusted_catch_ms - ref_catch_ms, stroke_spm
                        )
                    )
                    sync_abs_offsets.append(abs(offset_ms))
            else:
                paired_med = (
                    _nearest_catch_to_timestamp_ms(
                        seat.recent_catches_ms, ref_catch_ms, stroke_spm
                    )
                    if use_median_stroke_pairing
                    else None
                )
                offset_ms = (
                    paired_med
                    if paired_med is not None
                    else _wrap_offset_ms(
                        seat.adjusted_catch_ms - ref_catch_ms, stroke_spm
                    )
                )
                sync_abs_offsets.append(abs(offset_ms))

            seat_precisions.append(
                {
                    "seat": seat.seat,
                    "side": seat.side,
                    "role": seat.role,
                    "offset_ms": offset_ms,
                    "spm": seat.spm,
                    "clock_uncertainty_ms": seat.clock_uncertainty_ms,
                }
            )

        if len(qualified_seats) < 2 or not sync_abs_offsets:
            sync_score: int | None = None
        else:
            mean_abs_offset = sum(sync_abs_offsets) / len(sync_abs_offsets)
            sync_score = max(0, min(100, round(100.0 - (mean_abs_offset / 4.0))))

        seat_conflicts = sorted(
            seat_num
            for seat_num, sockets in room.seat_sockets.items()
            if len(sockets) > 1
        )

        boat_status: dict[str, object] | None = None
        if room.boat_status is not None:
            boat_status = dict(room.boat_status)
            if (
                room.boat_status_updated_at is not None
                and (now_s - room.boat_status_updated_at) > STALE_BOAT_STATUS_SECONDS
            ):
                boat_status["steer_connected"] = False
                room.boat_status["steer_connected"] = False

        return {
            "type": "team_update",
            "stroke_spm": stroke_spm,
            "rate_source": rate_source,
            "sync_score": sync_score,
            "reference_source": reference_source,
            "reference_clock_uncertainty_ms": reference_clock_uncertainty_ms,
            "seat_conflicts": seat_conflicts,
            "active_rowers": len(seat_precisions),
            "seat_precisions": seat_precisions,
            "boat_status": boat_status,
        }

    async def broadcast_to_team(self, message: dict[str, object], team_id: str) -> None:
        connections = list(self.active_connections.get(team_id, ()))
        for connection in connections:
            try:
                await connection.send_json(message)
            except Exception as e:
                logger.error("Error sending message to client: %s", e)


@lru_cache
def get_connection_manager() -> ConnectionManager:
    return ConnectionManager()


@contextmanager
def _handshake_db_session(websocket: WebSocket) -> Generator[Session, None, None]:
    """Open a DB session only for the WS handshake so connections aren't pinned."""
    db_dep = websocket.app.dependency_overrides.get(get_db, get_db)
    resource = db_dep()
    if isinstance(resource, Session):
        yield resource
        return
    try:
        yield next(resource)
    finally:
        resource.close()


def _parse_team_uuid(team_id: str) -> uuid.UUID:
    try:
        return uuid.UUID(team_id)
    except ValueError as exc:
        raise WebSocketException(
            code=WS_CLOSE_FORBIDDEN,
            reason="Invalid team ID",
        ) from exc


def _authorize_team_member(
    db: Session,
    team_uuid: uuid.UUID,
    current_user: dict[str, object],
) -> None:
    keycloak_id = current_user.get("sub")
    if not isinstance(keycloak_id, str) or not keycloak_id:
        raise WebSocketException(
            code=WS_CLOSE_UNAUTHORIZED,
            reason="Invalid authentication token payload",
        )

    user = db.scalar(select(User).where(User.keycloak_id == keycloak_id))
    if user is None:
        raise WebSocketException(
            code=WS_CLOSE_FORBIDDEN,
            reason="Not a member of this team",
        )

    membership = db.scalar(
        select(TeamMember)
        .join(Team, Team.id == TeamMember.team_id)
        .where(
            TeamMember.team_id == team_uuid,
            TeamMember.user_id == user.id,
        )
    )
    if membership is None:
        token_email = current_user.get("email")
        if not user.email and isinstance(token_email, str) and token_email:
            user.email = token_email
            db.commit()
        if accept_pending_invites(db, user) > 0:
            membership = db.scalar(
                select(TeamMember)
                .join(Team, Team.id == TeamMember.team_id)
                .where(
                    TeamMember.team_id == team_uuid,
                    TeamMember.user_id == user.id,
                )
            )

    if membership is None:
        raise WebSocketException(
            code=WS_CLOSE_FORBIDDEN,
            reason="Not a member of this team",
        )


@router.websocket("/{team_id}")
async def team_websocket(
    websocket: WebSocket,
    team_id: str,
    current_user: dict[str, object] = Depends(get_current_user_ws),
    manager: ConnectionManager = Depends(get_connection_manager),
):
    team_uuid = _parse_team_uuid(team_id)
    with _handshake_db_session(websocket) as db:
        _authorize_team_member(db, team_uuid, current_user)

    room_id = str(team_uuid)
    await manager.connect(websocket, room_id)
    try:
        while True:
            data = await websocket.receive_text()
            try:
                raw_payload = json.loads(data)
            except json.JSONDecodeError:
                continue

            if not isinstance(raw_payload, dict):
                continue

            payload: dict[str, object] = raw_payload
            msg_type = payload.get("type")

            if msg_type == "ping":
                await websocket.send_json(
                    {
                        "type": "pong",
                        "client_ms": payload.get("client_ms"),
                        "server_ms": manager.now_ms(),
                    }
                )
                continue

            if msg_type == "race_reset":
                manager.handle_race_reset(room_id, payload, websocket=websocket)
                response = manager.build_team_update(room_id)
                await manager.broadcast_to_team(response, room_id)
                continue

            if msg_type == "run_saved":
                manager.handle_run_saved(room_id, payload, websocket=websocket)
                response = manager.build_team_update(room_id)
                await manager.broadcast_to_team(response, room_id)
                continue

            if msg_type == "boat_status" or payload.get("role") == "steer":
                manager.handle_boat_status(room_id, payload, websocket=websocket)
                response = manager.build_team_update(room_id)
                await manager.broadcast_to_team(response, room_id)
                continue

            if msg_type == "rower_telemetry" or any(
                key in payload
                for key in (
                    "spm",
                    "seat_number",
                    "seat",
                    "pick_in_time_ms",
                    "catch_time",
                    "catch_server_ms",
                    "role",
                )
            ):
                manager.handle_rower_telemetry(room_id, websocket, payload)
                response = manager.build_team_update(room_id)
                await manager.broadcast_to_team(response, room_id)

    except WebSocketDisconnect:
        steer_disconnected = manager.disconnect(websocket, room_id)
        if steer_disconnected:
            response = manager.build_team_update(room_id)
            await manager.broadcast_to_team(response, room_id)
