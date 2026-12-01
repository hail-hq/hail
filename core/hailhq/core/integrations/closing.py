"""Delete the connections of closed workspaces: the retry of the
account-closing step, run by the verification worker's pass. Apart from
``store`` so the agent tools never import the retention module."""

from __future__ import annotations

import logging
from datetime import datetime

from hailhq.core.integrations import nango
from hailhq.core.integrations.store import delete_org_connections
from hailhq.core.models import IntegrationConnection
from hailhq.core.retention import closed_org_ids
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

__all__ = ["delete_closed_org_connections"]

logger = logging.getLogger(__name__)


async def delete_closed_org_connections(db: AsyncSession, now: datetime) -> int:
    """The connections of every workspace closed by ``now``: the retry of
    the account-closing step (run by the verification worker's pass).
    A workspace whose delete fails is logged and tried again next pass.
    Nothing to do while Nango is not set up: no sign-in can be deleted."""
    if not nango.configured():
        return 0
    orgs = (
        (
            await db.execute(
                select(IntegrationConnection.organization_id)
                .where(IntegrationConnection.organization_id.in_(closed_org_ids(now)))
                .distinct()
            )
        )
        .scalars()
        .all()
    )
    deleted = 0
    for org in orgs:
        try:
            deleted += await delete_org_connections(db, org)
        except Exception as exc:
            await db.rollback()
            logger.warning(
                "closed org %s: integration connections not deleted (%s); "
                "retried next pass",
                org,
                type(exc).__name__,
            )
    return deleted
