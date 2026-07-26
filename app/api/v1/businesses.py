"""Per-business endpoints — where the authorisation model is actually applied.

Every route here carries ``{business_slug}`` in its path, which is what the
``current_business`` → ``business_actor`` chain resolves against. Three shapes of
protection, one per route:

``GET /{business_slug}/me``
    Any authenticated caller. Reports the role they hold *here*, which for someone
    with no connection to this salon is ``customer``.
``GET /{business_slug}/members``
    Owners and managers. A barber has no business reading the roster's
    configuration; someone from another salon gets a 404, not a 403.
``PATCH /{business_slug}/members/{member_id}``
    Owners and managers for anybody's row, and any member for their own. The
    canonical "staff may only edit their own schedule" rule.
"""

from __future__ import annotations

from uuid import UUID

from fastapi import APIRouter, status

from app.core.dependencies import (
    BusinessActorDep,
    ManagerDep,
    MemberServiceDep,
    SelfOrManagerDep,
)
from app.schemas.auth import CurrentActorResponse
from app.schemas.business import MemberResponse, MemberUpdateRequest
from app.schemas.problem import problem_responses

router = APIRouter(prefix="/businesses", tags=["businesses"])

_DENIED = problem_responses(
    status.HTTP_401_UNAUTHORIZED,
    status.HTTP_403_FORBIDDEN,
    status.HTTP_404_NOT_FOUND,
)


@router.get(
    "/{business_slug}/me",
    summary="What role do I hold at this salon",
    response_model=CurrentActorResponse,
    responses=problem_responses(status.HTTP_401_UNAUTHORIZED, status.HTTP_404_NOT_FOUND),
)
async def my_role(actor: BusinessActorDep) -> CurrentActorResponse:
    """Resolve the caller's role at this business.

    Deliberately open to any authenticated caller: the answer for a stranger is
    ``customer``, which is public information about the booking page rather than
    about the salon's staff.
    """
    return CurrentActorResponse(
        user_id=actor.user_id,
        business_id=actor.business_id,
        role=actor.role,
        member_id=actor.member_id,
        customer_id=actor.customer_id,
    )


@router.get(
    "/{business_slug}/members",
    summary="List the staff roster",
    response_model=list[MemberResponse],
    responses=_DENIED,
)
async def list_members(actor: ManagerDep, members: MemberServiceDep) -> list[MemberResponse]:
    """Return this salon's roster. Owners and managers only."""
    roster = await members.roster()
    return [MemberResponse.of(member) for member in roster]


@router.patch(
    "/{business_slug}/members/{member_id}",
    summary="Update a roster entry",
    response_model=MemberResponse,
    responses=_DENIED,
)
async def update_member(
    member_id: UUID,
    payload: MemberUpdateRequest,
    actor: SelfOrManagerDep,
    members: MemberServiceDep,
) -> MemberResponse:
    """Update one member.

    A member may edit their own row; owners and managers may edit anybody's. The
    check is in the dependency, so the handler never has to compare ids — and a
    member id from another salon is invisible to the tenant-scoped repository,
    which is why this can 404 without asking whose it was.
    """
    updated = await members.update(
        member_id,
        is_bookable=payload.is_bookable,
        display_order=payload.display_order,
    )
    return MemberResponse.of(updated)
