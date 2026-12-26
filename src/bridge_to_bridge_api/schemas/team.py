import uuid
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, EmailStr

TeamRole = Literal["leader", "steer", "member"]


class TeamBase(BaseModel):
    name: str
    boat_type: str


class TeamCreate(TeamBase):
    pass


class TeamUpdate(BaseModel):
    name: str | None = None
    boat_type: str | None = None


class Team(TeamBase):
    id: uuid.UUID
    my_role: str | None = None
    member_count: int = 0

    model_config = ConfigDict(from_attributes=True)


class TeamMemberBase(BaseModel):
    role: str


class TeamMember(TeamMemberBase):
    id: uuid.UUID
    team_id: uuid.UUID
    user_id: uuid.UUID

    model_config = ConfigDict(from_attributes=True)


class TeamMemberRoleUpdate(BaseModel):
    role: TeamRole


class TeamRosterMember(BaseModel):
    user_id: uuid.UUID
    name: str | None = None
    email: str | None = None
    role: str
    preferred_positions: list[str] = []


class TeamPendingInvite(BaseModel):
    id: uuid.UUID
    email: str
    role: str
    invited_at: datetime


class TeamRosterResponse(BaseModel):
    team_id: uuid.UUID
    members: list[TeamRosterMember]
    pending_invites: list[TeamPendingInvite]


class InviteRequest(BaseModel):
    email: EmailStr
    role: TeamRole = "member"
