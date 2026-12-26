import json
import logging
import statistics
import time
import uuid
from collections.abc import Callable, Generator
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
    adjusted_catch_ms: float
    last_seen: float
    websocket: WebSocket | None = None


@dataclass
class TeamRoomState:
    seats: dict[int, SeatState] = field(default_factory=dict)
    socket_to_seat: dict[WebSocket, int] = field(default_factory=dict)
    boat_status: dict[str, object] | None = None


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

    def disconnect(self, websocket: WebSocket, team_id: str) -> None:
        room = self.team_state.get(team_id)
        if room is not None:
            seat_num = room.socket_to_seat.pop(websocket, None)
            if seat_num is not None:
                seat = room.seats.get(seat_num)
                if seat is not None and seat.websocket is websocket:
                    del room.seats[seat_num]

        if team_id in self.active_connections:
            if websocket in self.active_connections[team_id]:
                self.active_connections[team_id].remove(websocket)
            if not self.active_connections[team_id]:
                del self.active_connections[team_id]
                self.team_state.pop(team_id, None)

    def prune_stale_seats(self, team_id: str, now_s: float | None = None) -> None:
        room = self.team_state.get(team_id)
        if room is None:
            return
        current_s = self.now_s() if now_s is None else now_s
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
            old_state = room.seats.get(previous_seat)
            if old_state is not None and old_state.websocket is websocket:
                del room.seats[previous_seat]

        spm = _to_float(payload.get("spm")) or 0.0
        pick_in_time_ms = _to_float(payload.get("pick_in_time_ms"))
        if pick_in_time_ms is None:
            pick_in_time_ms = _to_float(payload.get("catch_time"))
        pick_out_time_ms = _to_float(payload.get("pick_out_time_ms"))
        pick_in_pitch = _to_float(payload.get("pick_in_pitch"))
        pick_in_roll = _to_float(payload.get("pick_in_roll"))
        client_sent_ms = _to_float(payload.get("client_sent_ms"))

        if client_sent_ms is not None and pick_in_time_ms is not None:
            adjusted_catch_ms = float(server_now_ms) - max(
                0.0, client_sent_ms - pick_in_time_ms
            )
        elif pick_in_time_ms is not None:
            adjusted_catch_ms = pick_in_time_ms
        else:
            adjusted_catch_ms = float(server_now_ms)

        room.seats[seat_number] = SeatState(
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
            websocket=websocket,
        )
        room.socket_to_seat[websocket] = seat_number

    def handle_boat_status(
        self,
        team_id: str,
        payload: dict[str, object],
    ) -> None:
        room = self.team_state.setdefault(team_id, TeamRoomState())
        self.prune_stale_seats(team_id)
        room.boat_status = {
            "speed_kmh": _to_float(payload.get("speed_kmh")),
            "race_state": payload.get("race_state"),
            "elapsed_seconds": _to_float(payload.get("elapsed_seconds")),
            "distance_to_target_m": _to_float(payload.get("distance_to_target_m")),
        }

    def build_team_update(self, team_id: str) -> dict[str, object]:
        room = self.team_state.get(team_id)
        if room is None:
            return {
                "type": "team_update",
                "stroke_spm": 0.0,
                "sync_score": 100,
                "active_rowers": 0,
                "seat_precisions": [],
                "boat_status": None,
            }

        self.prune_stale_seats(team_id)
        active_seats = sorted(room.seats.values(), key=lambda s: s.seat, reverse=True)

        stroke_seats = [s for s in active_seats if s.role == "stroke"]
        if stroke_seats:
            stroke_seat = max(stroke_seats, key=lambda s: (s.last_seen, s.seat))
            stroke_spm = stroke_seat.spm
            ref_catch_ms = stroke_seat.adjusted_catch_ms
        elif active_seats:
            positive_spms = [s.spm for s in active_seats if s.spm > 0]
            stroke_spm = (
                round(sum(positive_spms) / len(positive_spms), 1)
                if positive_spms
                else 0.0
            )
            ref_catch_ms = float(
                statistics.median(s.adjusted_catch_ms for s in active_seats)
            )
        else:
            stroke_spm = 0.0
            ref_catch_ms = 0.0

        seat_precisions: list[dict[str, object]] = []
        abs_offsets: list[float] = []
        for seat in active_seats:
            offset_ms = _wrap_offset_ms(
                seat.adjusted_catch_ms - ref_catch_ms, stroke_spm
            )
            abs_offsets.append(abs(offset_ms))
            seat_precisions.append(
                {
                    "seat": seat.seat,
                    "side": seat.side,
                    "role": seat.role,
                    "offset_ms": offset_ms,
                    "spm": seat.spm,
                }
            )

        if len(seat_precisions) <= 1:
            sync_score = 100
        else:
            mean_abs_offset = sum(abs_offsets) / len(abs_offsets)
            sync_score = max(0, min(100, round(100.0 - (mean_abs_offset / 4.0))))

        return {
            "type": "team_update",
            "stroke_spm": stroke_spm,
            "sync_score": sync_score,
            "active_rowers": len(seat_precisions),
            "seat_precisions": seat_precisions,
            "boat_status": room.boat_status,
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

            if msg_type == "boat_status" or payload.get("role") == "steer":
                manager.handle_boat_status(room_id, payload)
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
                    "role",
                )
            ):
                manager.handle_rower_telemetry(room_id, websocket, payload)
                response = manager.build_team_update(room_id)
                await manager.broadcast_to_team(response, room_id)

    except WebSocketDisconnect:
        manager.disconnect(websocket, room_id)
