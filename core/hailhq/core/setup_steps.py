"""The next setup steps of a workspace that never paid, sent by text or email
after its person talked to the agent from the browser.

Hail writes them from what the workspace still has to do, read from Hail's
own tables. The agent only offers them and says where they went
(``hailhq.core.agent_tools.send_setup_steps``). Each way is used once per
workspace: the message row carries ``SETUP_STEPS_META``.

A text goes only when the person asks for one on the conversation: the
agreement given with a phone covers the agent's test messages and codes, not
these steps. The one Hail sends by itself after a conversation is an email.
"""

from __future__ import annotations

from typing import Literal, get_args
from uuid import UUID

from hailhq.core.handover import load_handover
from hailhq.core.models import (
    Agent,
    Email,
    KnowledgeDocument,
    NumberOffer,
    PhoneNumber,
    Sms,
)
from hailhq.core.pool import proved_phones
from sqlalchemy import exists, select
from sqlalchemy.ext.asyncio import AsyncSession

Way = Literal["text", "email"]
WAYS: tuple[Way, ...] = get_args(Way)

_NOT_ARRIVED = ("failed", "undelivered", "bounced")

# On the sms or emails row that carried the steps.
SETUP_STEPS_META = "setup_steps"
# In a browser conversation's dispatch: the ways the agent can send them.
# Absent or empty: it offers nothing.
SETUP_WAYS_META = "setup_steps"
# Where setup goes on, signed in, from the step the person left.
SETUP_URL = "https://hail.so/welcome"
# Carrier segments the steps take as a trial text, however many are left.
TEXT_SEGMENTS = 2


async def steps_left(db: AsyncSession, org_id: UUID, agent: Agent | None) -> list[str]:
    """The 3 to 6 things left to do, in the order setup asks for them. Only
    for a workspace that never paid: the plan is always one of them."""
    steps = [f"Open {SETUP_URL}"]
    hands_over = agent is not None and (await load_handover(db, [agent.id])).get(
        agent.id
    )
    if hands_over and not await proved_phones(db, org_id):
        steps.append("Confirm your phone with a code")
    if not await db.scalar(
        select(exists().where(KnowledgeDocument.organization_id == org_id))
    ):
        steps.append("Add files your agent can answer from")
    has_number = await db.scalar(
        select(
            exists().where(
                PhoneNumber.organization_id == org_id,
                PhoneNumber.released_at.is_(None),
            )
        )
    )
    waiting = await db.scalar(
        select(
            exists().where(
                NumberOffer.organization_id == org_id,
                NumberOffer.buy_when_approved_at.is_not(None),
                NumberOffer.buy_stopped_at.is_(None),
                NumberOffer.number_id.is_(None),
            )
        )
    )
    if not (has_number or waiting):
        steps.append("Pick a phone number for your agent")
    steps.append("Pick a plan")
    steps.append(
        "Call your number to hear your agent answer"
        if agent is None or agent.voice_enabled
        else "Send your agent a message to see it answer"
    )
    return steps


def _numbered(steps: list[str]) -> str:
    return "\n".join(f"{n}. {step}" for n, step in enumerate(steps, 1))


def text_body(steps: list[str]) -> str:
    """Plain characters only: others make a text cost more parts."""
    return f"To get your AI agent working:\n{_numbered(steps)}"


def email_subject(steps: list[str]) -> str:
    return f"{len(steps)} steps to get your AI agent working"


def email_body(steps: list[str], name: str | None) -> str:
    return (
        f"Hi{f' {name}' if name else ''},\n\n"
        "You talked to your AI agent on Hail. To get it working for you:\n\n"
        f"{_numbered(steps)}\n\n"
        "Your setup is saved, so you start where you stopped."
    )


async def ways_used(db: AsyncSession, org_id: UUID, *, failed: bool = True) -> set[Way]:
    """The ways the steps were sent, or tried, in this workspace. A try that
    failed counts: whether it arrived is not always known. ``failed`` False
    leaves those out: the ways the person can have the steps by."""
    used: set[Way] = set()
    for way, model in (("text", Sms), ("email", Email)):
        if await db.scalar(
            select(
                exists().where(
                    model.organization_id == org_id,
                    # As text: a customer's own metadata may hold the key
                    # with any value, and a cast to boolean would fail on it.
                    model.metadata_[SETUP_STEPS_META].astext == "true",
                    *([] if failed else [model.status.not_in(_NOT_ARRIVED)]),
                )
            )
        ):
            used.add(way)
    return used


__all__ = [
    "SETUP_STEPS_META",
    "SETUP_URL",
    "SETUP_WAYS_META",
    "TEXT_SEGMENTS",
    "WAYS",
    "Way",
    "email_body",
    "email_subject",
    "steps_left",
    "text_body",
    "ways_used",
]
