"""Org contacts: computed member∪manual list, manual CRUD, member phones.

GET    /contacts        - cursor-paginated union list (members live from
                           users/members; manual rows)
POST   /contacts        - create manual contact (phone and/or email)
PATCH  /contacts/{id}   - manual only; member:* ids are managed via membership
DELETE /contacts/{id}   - manual only
PUT    /members/{user_id|me}/phone - self or org owner/admin
DELETE /members/{user_id|me}/phone

A phone change or a contact delete re-checks inbound registration for every
number whose call flow rings that person.
"""

from __future__ import annotations

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from fastapi import status as http_status
from hailhq.api.deps import Principal, get_current_principal, organization_member_role
from hailhq.api.errors import unprocessable
from hailhq.api.pagination import fetch_cursor_page
from hailhq.api.ratelimit import GENERAL_RATE_LIMITED_RESPONSES
from hailhq.api.routes.calls import get_livekit_optional
from hailhq.core.call_flows import numbers_targeting, numbers_using, recheck_numbers
from hailhq.core.contacts import MEMBER_ID_PREFIX, contact_to_entry, contacts_union_stmt
from hailhq.core.db import get_session, org_lock
from hailhq.core.livekit import LiveKitClient
from hailhq.core.models import CallFlowTarget, Contact, User
from hailhq.core.schemas import (
    ContactCreate,
    ContactEntry,
    ContactListResponse,
    ContactPatch,
    MemberPhonePut,
)
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

router = APIRouter(tags=["contacts"], responses=GENERAL_RATE_LIMITED_RESPONSES)

_MEMBER_ID_DETAIL = "member contacts are managed via membership"
_DEFAULT_LIMIT = 100
_MAX_LIMIT = 500


def _manual_uuid_or_422(contact_id: str) -> UUID:
    if contact_id.startswith(MEMBER_ID_PREFIX):
        raise unprocessable(_MEMBER_ID_DETAIL, loc=["path", "contact_id"])
    try:
        return UUID(contact_id)
    except ValueError as exc:
        raise unprocessable(
            f"invalid contact id: {contact_id}", loc=["path", "contact_id"]
        ) from exc


async def _get_manual_or_404(
    db: AsyncSession, org_id: UUID, contact_id: str
) -> Contact:
    cid = _manual_uuid_or_422(contact_id)
    row = (
        await db.execute(
            select(Contact).where(Contact.id == cid, Contact.organization_id == org_id)
        )
    ).scalar_one_or_none()
    if row is None:
        raise HTTPException(
            status_code=http_status.HTTP_404_NOT_FOUND, detail="contact not found"
        )
    return row


@router.get(
    "/contacts",
    response_model=ContactListResponse,
)
async def list_contacts(
    principal: Annotated[Principal, Depends(get_current_principal)],
    db: Annotated[AsyncSession, Depends(get_session)],
    q: str | None = Query(default=None),
    cursor: str | None = Query(default=None),
    limit: int = Query(default=_DEFAULT_LIMIT, ge=1, le=_MAX_LIMIT),
) -> ContactListResponse:
    """List contacts for the caller's organization, newest first.

    Merges two sources into one list: org members (kind="member", ids
    prefixed "member:", managed via membership — not editable here) and
    manually-created contacts (kind="manual", editable via PATCH/DELETE
    /contacts/{contact_id}). Cursor-paginated; q does a substring search
    over name/phone/email.
    """
    u = contacts_union_stmt(principal.organization_id, q).subquery()
    rows, next_cursor = await fetch_cursor_page(
        db,
        select(u),
        u.c.created_at,
        u.c.id_uuid,
        cursor=cursor,
        limit=limit,
        scalars=False,
    )
    items = [
        ContactEntry(
            id=row.id_text,
            kind=row.kind,
            name=row.name,
            phone_e164=row.phone_e164,
            email=row.email,
            extension=row.extension,
            role=row.role,
        )
        for row in rows
    ]
    return ContactListResponse(items=items, next_cursor=next_cursor)


@router.post(
    "/contacts",
    response_model=ContactEntry,
    status_code=http_status.HTTP_201_CREATED,
)
async def create_contact(
    body: ContactCreate,
    principal: Annotated[Principal, Depends(get_current_principal)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> ContactEntry:
    """Create a manual contact with a phone, an email or an extension.

    Requires at least one of phone_e164, email or extension (an extension
    on your connected phone system, for handover). Fails with 409 if a
    contact with the same phone or email already exists in this
    organization.
    """
    row = Contact(
        organization_id=principal.organization_id,
        name=body.name,
        phone_e164=body.phone_e164,
        email=body.email,
        extension=body.extension,
        created_by=principal.user_id,
    )
    db.add(row)
    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise HTTPException(
            status_code=http_status.HTTP_409_CONFLICT,
            detail="a contact with that phone or email already exists",
        ) from exc
    await db.refresh(row)
    return contact_to_entry(row)


@router.patch(
    "/contacts/{contact_id}",
    response_model=ContactEntry,
)
async def patch_contact(
    contact_id: str,
    body: ContactPatch,
    principal: Annotated[Principal, Depends(get_current_principal)],
    db: Annotated[AsyncSession, Depends(get_session)],
    lk: Annotated[LiveKitClient | None, Depends(get_livekit_optional)],
) -> ContactEntry:
    """Update a manual contact's fields. Only fields present in the body change.

    Manual contacts only — a member: id (org members synced from
    membership) returns 422; edit those via the membership APIs instead.
    The contact must still have at least one of phone_e164, email or
    extension after the update. Fails with 409 on a duplicate phone/email.
    """
    # The lock flow saves take: a save in progress commits before this
    # change, so the re-check below sees its flow.
    await org_lock(db, principal.organization_id)
    row = await _get_manual_or_404(db, principal.organization_id, contact_id)
    data = body.model_dump(exclude_unset=True)
    next_phone = data.get("phone_e164", row.phone_e164)
    next_email = data.get("email", row.email)
    next_extension = data.get("extension", row.extension)
    if next_phone is None and next_email is None and next_extension is None:
        raise unprocessable(
            "a contact needs at least one of phone_e164, email or extension"
        )
    reach_changed = (next_phone, next_extension) != (row.phone_e164, row.extension)
    for field, value in data.items():
        setattr(row, field, value)
    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise HTTPException(
            status_code=http_status.HTTP_409_CONFLICT,
            detail="a contact with that phone or email already exists",
        ) from exc
    await db.refresh(row)
    entry = contact_to_entry(row)
    if reach_changed:
        # Last: it commits per number, which expires ``row``.
        number_ids = await numbers_using(
            db, organization_id=principal.organization_id, contact_id=row.id
        )
        await recheck_numbers(db, lk, number_ids)
    return entry


@router.delete(
    "/contacts/{contact_id}",
    status_code=http_status.HTTP_204_NO_CONTENT,
)
async def delete_contact(
    contact_id: str,
    principal: Annotated[Principal, Depends(get_current_principal)],
    db: Annotated[AsyncSession, Depends(get_session)],
    lk: Annotated[LiveKitClient | None, Depends(get_livekit_optional)],
) -> Response:
    """Permanently remove a manual contact.

    Manual contacts only — a member: id returns 422; org members are
    removed via the membership APIs, not this route. Irreversible.
    """
    # The lock flow saves take: no flow starts ringing the contact between
    # the lookup and the delete. Found before the delete, which removes the
    # contact's targets.
    await org_lock(db, principal.organization_id)
    row = await _get_manual_or_404(db, principal.organization_id, contact_id)
    number_ids = await numbers_using(
        db, organization_id=principal.organization_id, contact_id=row.id
    )
    await db.delete(row)
    await db.commit()
    await recheck_numbers(db, lk, number_ids)
    return Response(status_code=http_status.HTTP_204_NO_CONTENT)


async def _resolve_phone_target(
    db: AsyncSession, principal: Principal, user_id: str
) -> UUID:
    """Resolve `me`/UUID, enforce self-or-admin, and same-org membership."""
    if user_id == "me":
        if principal.user_id is None:
            raise HTTPException(
                status_code=http_status.HTTP_403_FORBIDDEN,
                detail="this credential has no user identity; pass an explicit user id",
            )
        target = principal.user_id
    else:
        try:
            target = UUID(user_id)
        except ValueError as exc:
            raise unprocessable(
                f"invalid user id: {user_id}", loc=["path", "user_id"]
            ) from exc

    target_role = await organization_member_role(db, principal.organization_id, target)
    if target_role is None:
        raise HTTPException(
            status_code=http_status.HTTP_404_NOT_FOUND, detail="member not found"
        )

    if target != principal.user_id:
        caller_role = (
            "owner"
            if principal.superadmin
            else await organization_member_role(
                db, principal.organization_id, principal.user_id
            )
        )
        if caller_role not in ("owner", "admin"):
            raise HTTPException(
                status_code=http_status.HTTP_403_FORBIDDEN,
                detail="only the member themselves or an org owner/admin can set a member phone",
            )
    return target


async def _recheck_member_numbers(
    db: AsyncSession, lk: LiveKitClient | None, org_id: UUID, user_id: UUID
) -> None:
    """The phone is on the user, so every workspace's flows that ring the
    member are re-checked, not only this one's."""
    # The lock flow saves take: a save in progress in this workspace commits
    # first, so the lookup sees its flow.
    await org_lock(db, org_id)
    number_ids = await numbers_targeting(db, CallFlowTarget.user_id == user_id)
    await recheck_numbers(db, lk, number_ids)


@router.put(
    "/members/{user_id}/phone",
)
async def put_member_phone(
    user_id: str,
    body: MemberPhonePut,
    principal: Annotated[Principal, Depends(get_current_principal)],
    db: Annotated[AsyncSession, Depends(get_session)],
    lk: Annotated[LiveKitClient | None, Depends(get_livekit_optional)],
) -> dict[str, str]:
    """Set an org member's phone number.

    Pass user_id="me" to set your own, or a member's user id — setting
    another member's phone requires the caller to be an org owner or
    admin. Returns 404 if the target is not a member of this organization.
    """
    target = await _resolve_phone_target(db, principal, user_id)
    await db.execute(
        update(User).where(User.id == target).values(phone_number=body.phone_e164)
    )
    await db.commit()
    await _recheck_member_numbers(db, lk, principal.organization_id, target)
    return {"user_id": str(target), "phone_e164": body.phone_e164}


@router.delete(
    "/members/{user_id}/phone",
    status_code=http_status.HTTP_204_NO_CONTENT,
)
async def delete_member_phone(
    user_id: str,
    principal: Annotated[Principal, Depends(get_current_principal)],
    db: Annotated[AsyncSession, Depends(get_session)],
    lk: Annotated[LiveKitClient | None, Depends(get_livekit_optional)],
) -> Response:
    """Clear an org member's phone number.

    Pass user_id="me" to clear your own, or a member's user id — clearing
    another member's phone requires the caller to be an org owner or
    admin. Returns 404 if the target is not a member of this organization.
    """
    target = await _resolve_phone_target(db, principal, user_id)
    await db.execute(update(User).where(User.id == target).values(phone_number=None))
    await db.commit()
    await _recheck_member_numbers(db, lk, principal.organization_id, target)
    return Response(status_code=http_status.HTTP_204_NO_CONTENT)
