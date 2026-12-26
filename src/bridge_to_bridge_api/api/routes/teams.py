import logging
import uuid

from fastapi import APIRouter, Depends, HTTPException, status
from keycloak import KeycloakAdmin
from keycloak.exceptions import KeycloakError
from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from bridge_to_bridge_api.auth.keycloak import get_current_user, get_keycloak_admin
from bridge_to_bridge_api.core.database import get_db
from bridge_to_bridge_api.models.race_session import RaceSession
from bridge_to_bridge_api.models.team import Team, TeamInvite, TeamMember
from bridge_to_bridge_api.models.user import User
from bridge_to_bridge_api.schemas.team import (
    InviteRequest,
    TeamCreate,
    TeamMemberRoleUpdate,
    TeamPendingInvite,
    TeamRosterMember,
    TeamRosterResponse,
    TeamUpdate,
)
from bridge_to_bridge_api.schemas.team import Team as TeamSchema

router = APIRouter()
logger = logging.getLogger(__name__)


def accept_pending_invites(db: Session, user: User) -> int:
    """Convert any pending TeamInvite rows matching user.email into TeamMember rows."""
    if not user.email:
        return 0

    normalized_email = user.email.strip().lower()
    invites = (
        db.execute(
            select(TeamInvite).where(func.lower(TeamInvite.email) == normalized_email)
        )
        .scalars()
        .all()
    )
    if not invites:
        return 0

    accepted = 0
    for invite in invites:
        existing_member = db.scalar(
            select(TeamMember).where(
                TeamMember.team_id == invite.team_id,
                TeamMember.user_id == user.id,
            )
        )
        if existing_member is None:
            db.add(
                TeamMember(
                    team_id=invite.team_id,
                    user_id=user.id,
                    role=invite.role,
                )
            )
            accepted += 1
        db.delete(invite)

    db.commit()
    return accepted


def _get_user_or_404(db: Session, current_user: dict[str, object]) -> User:
    keycloak_id = current_user.get("sub")
    user = db.scalar(select(User).where(User.keycloak_id == keycloak_id))
    if not user:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="User profile not found",
        )
    return user


def _get_team_or_404(db: Session, team_id: uuid.UUID) -> Team:
    team = db.get(Team, team_id)
    if not team:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Team not found",
        )
    return team


def _get_membership(
    db: Session, team_id: uuid.UUID, user_id: uuid.UUID
) -> TeamMember | None:
    return db.scalar(
        select(TeamMember).where(
            TeamMember.team_id == team_id,
            TeamMember.user_id == user_id,
        )
    )


def _require_leader(
    db: Session, team_id: uuid.UUID, user_id: uuid.UUID, detail: str
) -> TeamMember:
    membership = _get_membership(db, team_id, user_id)
    if not membership or membership.role != "leader":
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=detail)
    return membership


def _count_leaders(db: Session, team_id: uuid.UUID) -> int:
    count = db.scalar(
        select(func.count(TeamMember.id)).where(
            TeamMember.team_id == team_id,
            TeamMember.role == "leader",
        )
    )
    return int(count or 0)


def _count_members(db: Session, team_id: uuid.UUID) -> int:
    count = db.scalar(
        select(func.count(TeamMember.id)).where(TeamMember.team_id == team_id)
    )
    return int(count or 0)


@router.get("/", response_model=list[TeamSchema])
def get_my_teams(
    db: Session = Depends(get_db),
    current_user: dict[str, object] = Depends(get_current_user),
):
    keycloak_id = current_user.get("sub")
    user = db.scalar(select(User).where(User.keycloak_id == keycloak_id))
    if not user:
        return []

    token_email = current_user.get("email")
    if not user.email and isinstance(token_email, str) and token_email:
        user.email = token_email
        db.commit()

    accept_pending_invites(db, user)

    memberships = (
        db.execute(select(TeamMember).where(TeamMember.user_id == user.id))
        .scalars()
        .all()
    )
    if not memberships:
        return []

    role_by_team = {m.team_id: m.role for m in memberships}
    team_ids = list(role_by_team.keys())

    teams = db.execute(select(Team).where(Team.id.in_(team_ids))).scalars().all()
    count_rows = db.execute(
        select(TeamMember.team_id, func.count(TeamMember.id))
        .where(TeamMember.team_id.in_(team_ids))
        .group_by(TeamMember.team_id)
    ).all()
    count_by_team = {team_id: int(count) for team_id, count in count_rows}

    return [
        TeamSchema(
            id=team.id,
            name=team.name,
            boat_type=team.boat_type,
            my_role=role_by_team.get(team.id),
            member_count=count_by_team.get(team.id, 0),
        )
        for team in teams
    ]


@router.post("/", response_model=TeamSchema)
def create_team(
    team_data: TeamCreate,
    db: Session = Depends(get_db),
    current_user: dict[str, object] = Depends(get_current_user),
):
    keycloak_id = current_user.get("sub")
    user = db.scalar(select(User).where(User.keycloak_id == keycloak_id))
    if not user:
        raise HTTPException(
            status_code=404, detail="User profile not found. Please load profile first."
        )

    new_team = Team(name=team_data.name, boat_type=team_data.boat_type)
    db.add(new_team)
    db.commit()
    db.refresh(new_team)

    member = TeamMember(team_id=new_team.id, user_id=user.id, role="leader")
    db.add(member)
    db.commit()

    return TeamSchema(
        id=new_team.id,
        name=new_team.name,
        boat_type=new_team.boat_type,
        my_role="leader",
        member_count=1,
    )


@router.patch("/{team_id}", response_model=TeamSchema)
def update_team(
    team_id: uuid.UUID,
    team_data: TeamUpdate,
    db: Session = Depends(get_db),
    current_user: dict[str, object] = Depends(get_current_user),
):
    user = _get_user_or_404(db, current_user)
    team = _get_team_or_404(db, team_id)
    membership = _require_leader(db, team_id, user.id, "Not authorized to update team")

    if team_data.name is not None:
        team.name = team_data.name
    if team_data.boat_type is not None:
        team.boat_type = team_data.boat_type

    db.commit()
    db.refresh(team)

    return TeamSchema(
        id=team.id,
        name=team.name,
        boat_type=team.boat_type,
        my_role=membership.role,
        member_count=_count_members(db, team_id),
    )


@router.delete("/{team_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_team(
    team_id: uuid.UUID,
    db: Session = Depends(get_db),
    current_user: dict[str, object] = Depends(get_current_user),
):
    user = _get_user_or_404(db, current_user)
    team = _get_team_or_404(db, team_id)
    _require_leader(db, team_id, user.id, "Not authorized to delete team")

    db.execute(delete(TeamInvite).where(TeamInvite.team_id == team_id))
    db.execute(delete(TeamMember).where(TeamMember.team_id == team_id))
    db.execute(delete(RaceSession).where(RaceSession.team_id == team_id))
    db.delete(team)
    db.commit()
    return None


@router.get("/{team_id}/members", response_model=TeamRosterResponse)
def get_team_members(
    team_id: uuid.UUID,
    db: Session = Depends(get_db),
    current_user: dict[str, object] = Depends(get_current_user),
):
    user = _get_user_or_404(db, current_user)
    _get_team_or_404(db, team_id)

    membership = _get_membership(db, team_id, user.id)
    if not membership:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Not a member of this team",
        )

    member_rows = db.execute(
        select(TeamMember, User)
        .join(User, TeamMember.user_id == User.id)
        .where(TeamMember.team_id == team_id)
    ).all()

    invite_rows = (
        db.execute(
            select(TeamInvite)
            .where(TeamInvite.team_id == team_id)
            .order_by(TeamInvite.created_at.desc())
        )
        .scalars()
        .all()
    )

    return TeamRosterResponse(
        team_id=team_id,
        members=[
            TeamRosterMember(
                user_id=member_user.id,
                name=member_user.name,
                email=member_user.email,
                role=tm.role,
                preferred_positions=list(member_user.preferred_positions or []),
            )
            for tm, member_user in member_rows
        ],
        pending_invites=[
            TeamPendingInvite(
                id=inv.id,
                email=inv.email,
                role=inv.role,
                invited_at=inv.created_at,
            )
            for inv in invite_rows
        ],
    )


@router.post("/{team_id}/invite")
def invite_user(
    team_id: uuid.UUID,
    invite: InviteRequest,
    db: Session = Depends(get_db),
    current_user: dict[str, object] = Depends(get_current_user),
    keycloak_admin: KeycloakAdmin = Depends(get_keycloak_admin),
):
    user = _get_user_or_404(db, current_user)
    _get_team_or_404(db, team_id)
    _require_leader(db, team_id, user.id, "Not authorized to invite")

    normalized_email = invite.email.strip().lower()

    # If the user already exists in DB, add them directly and idempotently.
    existing_user = db.scalar(
        select(User).where(func.lower(User.email) == normalized_email)
    )
    if existing_user is not None:
        existing_membership = _get_membership(db, team_id, existing_user.id)
        if existing_membership is None:
            db.add(
                TeamMember(
                    team_id=team_id,
                    user_id=existing_user.id,
                    role=invite.role,
                )
            )
        # Clean up any leftover invite for this email on this team.
        db.execute(
            delete(TeamInvite).where(
                TeamInvite.team_id == team_id,
                func.lower(TeamInvite.email) == normalized_email,
            )
        )
        db.commit()
        return {"status": "added", "message": f"{invite.email} added to team"}

    # Persist TeamInvite idempotently so membership is granted on first login.
    existing_invite = db.scalar(
        select(TeamInvite).where(
            TeamInvite.team_id == team_id,
            func.lower(TeamInvite.email) == normalized_email,
        )
    )
    if existing_invite is None:
        db.add(
            TeamInvite(
                team_id=team_id,
                email=normalized_email,
                role=invite.role,
                invited_by_user_id=user.id,
            )
        )
    else:
        existing_invite.role = invite.role
    db.commit()

    # Attempt Keycloak invite without failing the persisted invite on transient errors.
    try:
        new_user_id = keycloak_admin.create_user(
            {
                "email": invite.email,
                "username": invite.email,
                "enabled": True,
                "emailVerified": False,
            },
            exist_ok=True,
        )

        if new_user_id:
            keycloak_admin.send_update_account(
                user_id=new_user_id, payload=["UPDATE_PASSWORD"]
            )
            return {"status": "success", "message": f"Invite sent to {invite.email}"}
        return {"status": "exists", "message": "User already exists in Keycloak"}

    except KeycloakError as e:
        logger.warning("Keycloak invite failed for %s: %s", invite.email, e)
        return {
            "status": "pending",
            "message": f"Invite saved for {invite.email}; Keycloak notification failed",
        }


@router.patch("/{team_id}/members/{user_id}", response_model=TeamRosterMember)
def update_member_role(
    team_id: uuid.UUID,
    user_id: uuid.UUID,
    payload: TeamMemberRoleUpdate,
    db: Session = Depends(get_db),
    current_user: dict[str, object] = Depends(get_current_user),
):
    caller = _get_user_or_404(db, current_user)
    _get_team_or_404(db, team_id)
    _require_leader(db, team_id, caller.id, "Not authorized to update member roles")

    target_membership = _get_membership(db, team_id, user_id)
    if not target_membership:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Team member not found",
        )

    if (
        target_membership.role == "leader"
        and payload.role != "leader"
        and _count_leaders(db, team_id) <= 1
    ):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Cannot demote the last leader of the team",
        )

    target_membership.role = payload.role
    db.commit()
    db.refresh(target_membership)

    target_user = db.get(User, user_id)
    return TeamRosterMember(
        user_id=user_id,
        name=target_user.name if target_user else None,
        email=target_user.email if target_user else None,
        role=target_membership.role,
        preferred_positions=list(target_user.preferred_positions or [])
        if target_user
        else [],
    )


@router.delete("/{team_id}/members/{user_id}", status_code=status.HTTP_204_NO_CONTENT)
def remove_or_leave_member(
    team_id: uuid.UUID,
    user_id: uuid.UUID,
    db: Session = Depends(get_db),
    current_user: dict[str, object] = Depends(get_current_user),
):
    caller = _get_user_or_404(db, current_user)
    _get_team_or_404(db, team_id)

    caller_membership = _get_membership(db, team_id, caller.id)
    if not caller_membership:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Not a member of this team",
        )

    is_self = caller.id == user_id
    if not is_self and caller_membership.role != "leader":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Not authorized to remove team members",
        )

    target_membership = _get_membership(db, team_id, user_id)
    if not target_membership:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Team member not found",
        )

    if target_membership.role == "leader" and _count_leaders(db, team_id) <= 1:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Cannot remove the last leader of the team",
        )

    db.delete(target_membership)
    db.commit()
    return None


@router.delete("/{team_id}/invites/{invite_id}", status_code=status.HTTP_204_NO_CONTENT)
def revoke_invite(
    team_id: uuid.UUID,
    invite_id: uuid.UUID,
    db: Session = Depends(get_db),
    current_user: dict[str, object] = Depends(get_current_user),
):
    caller = _get_user_or_404(db, current_user)
    _get_team_or_404(db, team_id)
    _require_leader(db, team_id, caller.id, "Not authorized to revoke invites")

    invite = db.scalar(
        select(TeamInvite).where(
            TeamInvite.id == invite_id,
            TeamInvite.team_id == team_id,
        )
    )
    if not invite:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Invite not found",
        )

    db.delete(invite)
    db.commit()
    return None
