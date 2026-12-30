"""Who may use the knowledge base, and how much.

Nothing is free: the knowledge base is off for every workspace until its
``organization_knowledge`` row exists. On Hail's cloud the billing site's
plan sync writes it while a Pro, Business or Enterprise plan is on; staff
can also add it, and a self-hosted Hail's operator adds it
(docs/operations/knowledge-base.md). A workspace with no row gets 403
(``knowledge_off_detail``) when it searches documents, and its agents
answer without the knowledge base even when ``agents.knowledge`` is on.

It can still add files: people set up their agent before they pay. Such a
file is ``held`` (stored, never read) under ``held_limits``, the limits of
the smallest plan that includes the knowledge base (``upload_limits``).
Once the row exists, the ingest worker releases every held file into the
normal queue. On Hail's cloud, held files of a workspace that never gets
the knowledge base are deleted ``HELD_KEEP`` after they were added, if
never queued for reading, while no plan is open (``delete_expired_held``).

On top of every workspace's own limits, ``GLOBAL_MAX_BYTES`` caps all
knowledge data together, counted from the live rows (``knowledge_bytes``):
each current piece's text and search words plus ``PIECE_VECTOR_BYTES`` for
its vector and ``PIECE_ROW_BYTES`` for its row and index entries
(``piece_bytes``), whether or not the vector is written yet. Each document
keeps its pieces' total in ``knowledge_documents.stored_bytes``, so the
count is a sum over documents, never a scan of the pieces. Dead rows and
table bloat never count, so replacing vectors (a model change) never moves
it. Past the cap, new uploads and documents are refused, and the ingest
worker refuses to write more pieces. The real database size has its own
daily alert (``db_size_alert``).

A workspace's ``max_total_bytes`` (set from its plan; NULL: none) caps the
size of its uploaded files (``workspace_full``), because plans sell file
size. It is checked when a link or a document is created, never by the
ingest worker: a file is counted once it is added.

Each workspace's own limits are checked under ``knowledge_lock`` (an
advisory lock per workspace) when a link or a document is created; the
upload body check takes no lock and only refuses early. Where pieces are
written (``ingest``), the global byte cap is checked under one
``knowledge:global-cap`` advisory lock held until commit, so two workspaces
never both take the last room. The API's checks (upload links, upload
bodies, documents) are early refusals with no bytes added and without that
lock.
"""

from __future__ import annotations

import asyncio
import logging
import sys
from collections.abc import Awaitable, Collection
from datetime import datetime, timedelta, timezone
from typing import TypeVar
from uuid import UUID

from hailhq.core.config import settings
from hailhq.core.db import key_lock, session_scope
from hailhq.core.file_uploads import (
    KNOWLEDGE_DOCUMENTS_PREFIX,
    delete_upload_objects,
    knowledge_max_bytes,
    object_prefix,
)
from hailhq.core.internal_webhook import quotes_enabled
from hailhq.core.models import (
    Agent,
    FileUpload,
    KnowledgeDocument,
    KnowledgeDocumentTag,
    KnowledgeTagValue,
    OrganizationKnowledge,
    OrganizationPlan,
    PlanAllowance,
)
from hailhq.core.s3_mail import S3MailClient
from sqlalchemy import (
    ColumnElement,
    case,
    delete,
    func,
    select,
    text,
    update,
)
from sqlalchemy.exc import DBAPIError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

__all__ = [
    "GLOBAL_MAX_BYTES",
    "HELD_KEEP",
    "KNOWLEDGE_OFF",
    "KNOWLEDGE_OFF_SELF_HOST",
    "MEMORY_MAX_PIECES",
    "PIECE_ROW_BYTES",
    "PIECE_VECTOR_BYTES",
    "PLAN_END_GRACE",
    "PLAN_END_PAYMENT_HOLD",
    "PLAN_END_WINDOW",
    "STORAGE_FULL",
    "WORKSPACE_FULL",
    "FolderSweepFailed",
    "PlanEndDeleteFailed",
    "agent_uses_knowledge",
    "agents_use_knowledge",
    "delete_ended_plan_knowledge",
    "delete_expired_held",
    "delete_org_knowledge",
    "ended_plan_knowledge_due",
    "file_limit",
    "held_limits",
    "involves_database",
    "knowledge_bytes",
    "knowledge_limits",
    "knowledge_lock",
    "knowledge_off_detail",
    "largest_file",
    "log_failure",
    "piece_bytes",
    "plan_end_keeps",
    "plan_end_pending",
    "prune_unused_tag_values",
    "short_cause",
    "storage_full",
    "upload_limits",
    "workspace_full",
]

logger = logging.getLogger(__name__)
T = TypeVar("T")

GLOBAL_MAX_BYTES = 300 * 1024 * 1024
# What one piece's vector counts toward ``GLOBAL_MAX_BYTES``: about 3 KB of
# halfvec(1536) and about as much for its entry in the HNSW index.
PIECE_VECTOR_BYTES = 6 * 1024
# A piece row's header, ids, locators and its btree and GIN index entries.
PIECE_ROW_BYTES = 256
# A workspace with more pieces than this is searched in SQL during calls
# instead of being loaded into each call's memory (hailhq.voicebot.knowledge).
# 5,000 pieces is about 7.5 MB of vectors plus their text per call.
MEMORY_MAX_PIECES = 5000

# The 403 detail when a workspace has no knowledge base. Hail's cloud
# sells it with plans; a self-hosted Hail turns it on by hand.
KNOWLEDGE_OFF = (
    "the knowledge base is not turned on for this workspace; it comes with "
    "the Pro, Business and Enterprise plans, which an owner or admin can "
    "choose in the console under Usage & billing"
)
KNOWLEDGE_OFF_SELF_HOST = (
    "the knowledge base is not turned on for this workspace; your Hail "
    "operator can turn it on"
)


def knowledge_off_detail() -> str:
    """``KNOWLEDGE_OFF`` on Hail's cloud (billing on), else the
    self-hosted wording."""
    return KNOWLEDGE_OFF if quotes_enabled() else KNOWLEDGE_OFF_SELF_HOST


def ask_for_more(limits: OrganizationKnowledge) -> str:
    """The tail of a "limit reached" detail: who can raise a count limit.
    A plan row already has the highest document and piece counts any
    plan gives (the CHECK limits), so nobody can; a staff row is raised by
    Hail support (cloud) or the operator (self-host)."""
    if limits.source == "plan":
        return ""
    who = "Hail support" if quotes_enabled() else "your Hail operator"
    return f"; {who} can raise it"


def documents_full_detail(limits: OrganizationKnowledge) -> str:
    """The 409 detail when a workspace holds its most documents."""
    return (
        f"the workspace holds its limit of {limits.max_documents} documents"
        f"{ask_for_more(limits)}"
    )


def largest_file(limits: OrganizationKnowledge, content_type: str) -> int:
    """Over this, a file is too large whatever room there is (413). A plan
    sells storage, so a plan row has no file limit of its own, only the
    type's. A staff or self-hosted row keeps its ``max_file_bytes``."""
    largest = knowledge_max_bytes(content_type)
    if limits.source == "plan" and limits.max_total_bytes is not None:
        return largest
    return min(largest, limits.max_file_bytes)


def file_limit(limits: OrganizationKnowledge, content_type: str) -> int:
    """The largest file of this type the workspace may add: at most all of
    its storage. A file between this and ``largest_file`` has no room (409),
    and a larger plan takes it."""
    largest = largest_file(limits, content_type)
    if limits.max_total_bytes is None:
        return largest
    return min(largest, limits.max_total_bytes)


WORKSPACE_FULL = (
    "this workspace's knowledge base is full: the file needs more storage than "
    "is left"
)
STORAGE_FULL = (
    "Hail's knowledge storage is full for now; no new documents can be "
    "added. Contact Hail support"
)


# The limits of a workspace's held files: those of the smallest plan that
# includes the knowledge base (Pro), as the billing site's plan sync writes
# them (hail-website ``lib/plans.ts``, ``KNOWLEDGE_*``). Change both
# together.
_HELD_MAX_DOCUMENTS = 1000
_HELD_MAX_FILE_BYTES = 100 * 1024 * 1024
_HELD_MAX_PIECES = 100_000
_HELD_MAX_TOTAL_BYTES = 100 * 1024 * 1024
# On Hail's cloud, a held file is deleted this long after it was held
# (added while off and never queued for reading: ``released_at`` NULL) if
# its workspace still has no knowledge base and no open plan then: no plan
# was bought, and storage is not free.
HELD_KEEP = timedelta(days=30)
# Held files one ``delete_expired_held`` call deletes: their storage calls
# run under the workspace's knowledge lock, which the billing site's plan
# sync waits on, so a payment never waits long. The next tick takes more.
HELD_DELETE_BATCH = 25


async def knowledge_limits(
    db: AsyncSession, organization_id: UUID
) -> OrganizationKnowledge | None:
    """The workspace's limits, or None when the knowledge base is off."""
    return await db.get(OrganizationKnowledge, organization_id)


def held_limits(organization_id: UUID) -> OrganizationKnowledge:
    """The limits a workspace with no knowledge base adds files under: the
    smallest plan's. Never added to a session: there is no row."""
    return OrganizationKnowledge(
        organization_id=organization_id,
        max_documents=_HELD_MAX_DOCUMENTS,
        max_file_bytes=_HELD_MAX_FILE_BYTES,
        max_pieces=_HELD_MAX_PIECES,
        max_total_bytes=_HELD_MAX_TOTAL_BYTES,
        # Like a plan row: nobody raises these counts (``ask_for_more``).
        source="plan",
    )


async def upload_limits(
    db: AsyncSession, organization_id: UUID
) -> OrganizationKnowledge:
    """The limits a new knowledge file is checked against: the workspace's
    own, or ``held_limits`` when its knowledge base is off (the file is
    then held). The one gate for every upload and document route."""
    return await knowledge_limits(db, organization_id) or held_limits(organization_id)


def _paid_plan() -> ColumnElement[bool]:
    """True for an ``organization_plans`` row that was paid: the billing
    site writes a ``plan_allowances`` row only while a Pro or Business plan
    is active, and an Enterprise plan is set up by staff. A checkout never
    paid (``incomplete_expired``, or ``incomplete`` then canceled by a new
    checkout) has neither, and its end deletes no file. Same rule as the
    billing site's own reminder emails."""
    return (OrganizationPlan.status != "incomplete_expired") & (
        (OrganizationPlan.tier == "enterprise")
        | select(PlanAllowance.id)
        .where(PlanAllowance.plan_id == OrganizationPlan.id)
        .exists()
    )


def plan_end_keeps(upload_id, created_at, organization_id) -> ColumnElement[bool]:
    """True for an upload (``upload_id``, its ``created_at`` and
    ``organization_id``: columns or values) a plan's end keeps: made after
    the workspace's latest paid plan ended (a link or direct upload not
    finished yet, or a held file), or its document is held and was added
    after that end. Such a file has its own 30-day clock
    (``delete_expired_held``). A file added during the plan and held again
    because the plan stopped before it was read is the plan's file, and
    goes with the others, and so does a file made after the end that was
    read anyway (the end reached Hail late, so the plan's knowledge base
    was still on), or queued for reading and held again when the row went
    (``released_at`` set: the 30-day delete never takes it, so keeping it
    would keep it for good): only a file with no document yet, or one held
    and never queued, is kept. False when no paid plan ended."""
    last_end = (
        select(func.max(OrganizationPlan.ended_at))
        .where(
            OrganizationPlan.organization_id == organization_id,
            OrganizationPlan.ended_at.is_not(None),
            _paid_plan(),
        )
        # Explicit: auto-correlation reaches only the directly enclosing
        # SELECT, so inside ``held_after`` it would add ``file_uploads`` as
        # its own FROM (every workspace's latest end, a cross join).
        .correlate_except(OrganizationPlan)
        .scalar_subquery()
    )
    held_after = (
        select(KnowledgeDocument.id)
        .where(
            KnowledgeDocument.file_upload_id == upload_id,
            KnowledgeDocument.status == "held",
            KnowledgeDocument.released_at.is_(None),
            KnowledgeDocument.created_at > last_end,
        )
        .exists()
    )
    read_doc = (
        select(KnowledgeDocument.id)
        .where(
            KnowledgeDocument.file_upload_id == upload_id,
            (KnowledgeDocument.status != "held")
            | KnowledgeDocument.released_at.is_not(None),
        )
        .exists()
    )
    # NULL-safe: with no paid end this is FALSE, never NULL, so
    # ``~plan_end_keeps(...)`` still matches the upload.
    return last_end.is_not(None) & (((created_at > last_end) & ~read_doc) | held_after)


def plan_end_pending(organization_id, created_at, now: datetime) -> ColumnElement[bool]:
    """True for a held file (``created_at``) of a paid plan whose plan-end
    delete may still come: the plan ended after the file was added, no
    longer ago than ``PLAN_END_PAYMENT_HOLD`` plus ``PLAN_END_WINDOW``.
    That delete decides (a plan Stripe ended for failed payments keeps its
    files through the hold), so ``delete_expired_held`` leaves the file
    until it has passed. Also True while the workspace has an open plan of
    any status: a failed payment keeps the plan open and its files, as
    ``ended_plan_knowledge_due`` does, while the plan sync has removed the
    knowledge base row."""
    ended = (
        select(OrganizationPlan.id)
        .where(
            OrganizationPlan.organization_id == organization_id,
            OrganizationPlan.ended_at.is_not(None),
            _paid_plan(),
            OrganizationPlan.ended_at >= created_at,
            OrganizationPlan.ended_at >= now - PLAN_END_PAYMENT_HOLD - PLAN_END_WINDOW,
        )
        .exists()
    )
    open_plan = (
        select(OrganizationPlan.id)
        .where(
            OrganizationPlan.organization_id == organization_id,
            OrganizationPlan.ended_at.is_(None),
        )
        .exists()
    )
    return ended | open_plan


async def knowledge_lock(db: AsyncSession, organization_id: UUID) -> None:
    """Serialize cap checks for one workspace until the transaction ends.
    Its own key: never the workspace lock, which carrier calls hold."""
    await key_lock(db, f"knowledge:{organization_id}")


def piece_bytes(text_: str, terms: list[str]) -> int:
    """What one piece counts toward ``GLOBAL_MAX_BYTES``: its text and
    search words, its vector (written or not) and its row overhead."""
    words = sum(len(t.encode()) + 4 for t in terms)
    return len(text_.encode()) + words + PIECE_VECTOR_BYTES + PIECE_ROW_BYTES


async def knowledge_bytes(
    db: AsyncSession, *, excluding_document: UUID | None = None
) -> int:
    """The live knowledge data: the sum of every document's
    ``stored_bytes``, without ``excluding_document`` (a document being read
    again replaces its own pieces)."""
    return int(
        (
            await db.execute(
                text(
                    "SELECT coalesce(sum(stored_bytes), 0) FROM knowledge_documents "
                    "WHERE id IS DISTINCT FROM :excluding"
                ),
                {"excluding": excluding_document},
            )
        ).scalar_one()
    )


async def storage_full(
    db: AsyncSession,
    *,
    adding: int = 0,
    excluding_document: UUID | None = None,
) -> bool:
    """True when the live data plus ``adding`` bytes reaches
    ``GLOBAL_MAX_BYTES``."""
    used = await knowledge_bytes(db, excluding_document=excluding_document)
    return used + adding >= GLOBAL_MAX_BYTES


async def workspace_full(
    db: AsyncSession,
    limits: OrganizationKnowledge,
    *,
    adding: int = 0,
) -> bool:
    """True when the workspace's files plus a new file of ``adding`` bytes
    go past its ``max_total_bytes`` (False when it has none); with ``adding``
    0, True once its files reach it. Plans sell file size, so this counts
    the uploaded files (``size_bytes``), not the stored text
    (``storage_full`` counts that). Every document counts, failed ones
    too, until it is deleted: the customer sees the storage each one
    takes."""
    if limits.max_total_bytes is None:
        return False
    used = (
        await db.execute(
            text(
                "SELECT coalesce(sum(size_bytes), 0) FROM knowledge_documents "
                "WHERE organization_id = :org"
            ),
            {"org": limits.organization_id},
        )
    ).scalar_one()
    if adding:
        return int(used) + adding > limits.max_total_bytes
    return int(used) >= limits.max_total_bytes


async def agent_uses_knowledge(
    db: AsyncSession, organization_id: UUID, agent_id: UUID
) -> bool:
    """The agent has ``knowledge`` on, its workspace has the knowledge base
    turned on, and the workspace has a document that is read or will be
    (held, queued, being read or ready; one still being read already gives
    the "do not guess" rule). A file that failed to read does not count:
    there is nothing to answer from, so no documents price.
    The switch is on by default, so a workspace with no document at all
    gets neither the documents rules nor the documents price. Read from
    the database, never from call metadata."""
    return await agents_use_knowledge(db, organization_id, [agent_id])


async def agents_use_knowledge(
    db: AsyncSession, organization_id: UUID, agent_ids: Collection[UUID]
) -> bool:
    """True when any of ``agent_ids`` uses the knowledge base
    (``agent_uses_knowledge``)."""
    if not agent_ids:
        return False
    found = (
        await db.execute(
            select(Agent.id)
            .join(
                OrganizationKnowledge,
                OrganizationKnowledge.organization_id == Agent.organization_id,
            )
            .where(
                Agent.id.in_(list(agent_ids)),
                Agent.organization_id == organization_id,
                Agent.knowledge.is_(True),
                select(KnowledgeDocument.id)
                .where(
                    KnowledgeDocument.organization_id == organization_id,
                    KnowledgeDocument.status != "failed",
                )
                .exists(),
            )
            .limit(1)
        )
    ).first()
    return found is not None


def involves_database(exc: BaseException) -> bool:
    """True when ``exc``, any error it was raised from or during, or any
    error in an exception group is a SQLAlchemy error: its traceback could
    print statements and values."""
    seen: set[int] = set()
    stack: list[BaseException] = [exc]
    while stack:
        current = stack.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        if isinstance(current, SQLAlchemyError) or type(current).__module__.startswith(
            ("asyncpg", "psycopg")
        ):
            return True
        # An exception group (Python 3.11+) prints every member.
        members = getattr(current, "exceptions", None)
        if isinstance(members, tuple):
            stack.extend(m for m in members if isinstance(m, BaseException))
        stack.extend(e for e in (current.__cause__, current.__context__) if e)
    return False


def _where(exc: BaseException) -> str:
    """ " at <file>:<line>" of the deepest frame in Hail's code (a path with
    a ``hailhq`` folder, shown from there), else of the deepest frame (file
    name only)."""
    tb, ours, last = exc.__traceback__, None, None
    while tb is not None:
        last = tb
        if "/hailhq/" in tb.tb_frame.f_code.co_filename:
            ours = tb
        tb = tb.tb_next
    frame = ours or last
    if frame is None:
        return ""
    path = frame.tb_frame.f_code.co_filename
    shown = (
        "hailhq/" + path.rsplit("/hailhq/", 1)[-1] if ours else path.rsplit("/", 1)[-1]
    )
    return f" at {shown}:{frame.tb_lineno}"


_MAX_PARTS = 10


def _chain(exc: BaseException, seen: set[int], depth: int = 0) -> str:
    """The chain from ``exc`` as Python prints it (cause, else context
    unless suppressed), joined with " <- "; exception group members, each
    with its own chain, in brackets. At most ten of each, three groups
    deep; a cycle is never walked twice."""
    parts: list[str] = []
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        if len(parts) == _MAX_PARTS:
            parts.append("...")
            break
        seen.add(id(current))
        code = getattr(current, "sqlstate", None) or getattr(
            getattr(current, "orig", None), "sqlstate", None
        )
        text = f"{type(current).__name__}{f' {code}' if code else ''}"
        text += _where(current)
        members = getattr(current, "exceptions", None)
        if isinstance(members, tuple) and members and depth < 3:
            inner = [
                _chain(m, seen, depth + 1)
                for m in members[:_MAX_PARTS]
                if isinstance(m, BaseException) and id(m) not in seen
            ]
            more = len(members) - _MAX_PARTS
            text += " [" + " | ".join(inner)
            text += f" | {more} more]" if more > 0 else "]"
        parts.append(text)
        current = current.__cause__ or (
            None if current.__suppress_context__ else current.__context__
        )
    return " <- ".join(parts)


def log_failure(
    log: logging.Logger,
    message: str,
    exc: BaseException,
    *,
    level: int = logging.ERROR,
) -> None:
    """Log ``message`` with the failure's shape only: each error in its
    chain (exception group members in brackets) as type, SQL state and
    where it was raised, never a message. At most ten of each. Messages here can hold statements, values or
    text from the customer's file."""
    log.log(level, "%s (%s)", message, _chain(exc, set()))


def short_cause(exc: BaseException) -> str:
    """ ": <first line of the error, at most 200 characters>", or "" when the
    error has no text."""
    if isinstance(exc, SQLAlchemyError):
        # A database message can quote statements and values: type and code
        # only.
        orig = getattr(exc, "orig", None)
        code = getattr(orig, "sqlstate", None)
        name = type(orig).__name__ if orig is not None else ""
        return (f": {name}" if name else "") + (f" {code}" if code else "")
    if involves_database(exc):
        return ""
    try:
        first = (str(exc).strip().splitlines() or [""])[0][:200]
    except Exception:
        return ""
    return f": {first}" if first else ""


class PlanEndDeleteFailed(Exception):
    """A plan-end delete failed after it started deleting files: some may
    be gone while the rows were rolled back. The next tick retries while
    the workspace is still due; otherwise run the knowledge delete by
    hand."""

    def __init__(self, cause: BaseException) -> None:
        super().__init__(
            f"plan-end delete stopped while deleting files; some may be gone "
            f"({short_cause(cause)})"
        )


class FolderSweepFailed(RuntimeError):
    """The rows are deleted (``documents`` of them); only the final folder
    sweep failed. Run the delete again to finish it."""

    def __init__(self, documents: int, cause: Exception) -> None:
        why = type(cause).__name__ + short_cause(cause)
        super().__init__(
            f"deleted {documents} document(s), but the folder sweep failed "
            f"({why}); run the delete again (docs/operations/knowledge-base.md)"
        )
        self.documents = documents


async def _end(db: AsyncSession, work: Awaitable[T]) -> T:
    """Run ``work`` and commit; on any error roll back and raise the first
    error. A failed rollback is logged and never replaces it."""
    try:
        result = await work
        await db.commit()
        return result
    except BaseException:
        try:
            await db.rollback()
        except Exception as exc:
            logger.warning("knowledge: rollback failed (%s)", type(exc).__name__)
        raise


async def prune_unused_tag_values(db: AsyncSession, organization_id: UUID) -> None:
    """Remove orphaned tag values while the workspace's knowledge lock is held."""
    assigned = (
        select(KnowledgeDocumentTag.document_id)
        .where(
            KnowledgeDocumentTag.organization_id == KnowledgeTagValue.organization_id,
            KnowledgeDocumentTag.type == KnowledgeTagValue.type,
            KnowledgeDocumentTag.value_key == KnowledgeTagValue.value_key,
        )
        .exists()
    )
    await db.execute(
        delete(KnowledgeTagValue).where(
            KnowledgeTagValue.organization_id == organization_id, ~assigned
        )
    )


async def _turn_off(
    db: AsyncSession, organization_id: UUID, *, keep_held: bool = False
) -> list[tuple[UUID, str]]:
    """Off and links stopped, under the workspace's knowledge lock. Returns
    the knowledge uploads that exist now (id, storage key); with
    ``keep_held``, without those a plan's end keeps (``plan_end_keeps``)."""
    await knowledge_lock(db, organization_id)
    # The upload sweep may hold an upload row during a storage delete: wait
    # a bounded time, then fail (safe to run again) instead of holding the
    # workspace's lock for as long.
    await db.execute(text("SET LOCAL lock_timeout = '5s'"))
    # With ``keep_held``, uploads a plan's end keeps are left alone: a link
    # or direct upload made after the end stays usable.
    mine = (
        FileUpload.organization_id == organization_id,
        FileUpload.purpose == "knowledge_document",
    )
    if keep_held:
        mine = (
            *mine,
            ~plan_end_keeps(FileUpload.id, FileUpload.created_at, organization_id),
        )
    await db.execute(
        update(FileUpload)
        .where(*mine, FileUpload.token_hash.is_not(None))
        .values(token_hash=None)
    )
    # Its files go in step 2: no upload may become a document from now on
    # (409). If the delete stops, running it again removes these rows.
    await db.execute(
        update(FileUpload)
        .where(*mine, FileUpload.first_used_at.is_(None))
        .values(first_used_at=func.now())
    )
    await db.execute(
        delete(OrganizationKnowledge).where(
            OrganizationKnowledge.organization_id == organization_id
        )
    )
    # A workspace with no remaining uploads will have no rows to sweep on retry.
    await prune_unused_tag_values(db, organization_id)
    rows = await db.execute(select(FileUpload.id, FileUpload.s3_key).where(*mine))
    return [(r.id, r.s3_key) for r in rows]


async def _delete_rows(
    db: AsyncSession, organization_id: UUID, upload_ids: list[UUID]
) -> int:
    """Delete the listed uploads and their documents, pieces and tags
    under the lock. Return the number of documents deleted."""
    await knowledge_lock(db, organization_id)
    count = (
        await db.execute(
            select(func.count())
            .select_from(KnowledgeDocument)
            .where(
                KnowledgeDocument.organization_id == organization_id,
                KnowledgeDocument.file_upload_id.in_(upload_ids),
            )
        )
    ).scalar_one()
    await db.execute(
        delete(FileUpload).where(
            FileUpload.organization_id == organization_id,
            FileUpload.id.in_(upload_ids),
        )
    )
    await prune_unused_tag_values(db, organization_id)
    return int(count)


async def _sweep_folder(
    db: AsyncSession, organization_id: UUID, s3: S3MailClient
) -> None:
    """Delete the objects in the workspace's folder that no knowledge
    upload points to (a cut-off PUT, a failed sweep delete), under the
    knowledge lock and only while the workspace is still off, so a
    workspace turned on again keeps its new files. Every upload left (a
    held file kept by a plan's end, or added since the delete began, or a
    link whose PUT is running) keeps its objects. Upload rows are written
    under the same lock before their objects, so none is missed."""
    await knowledge_lock(db, organization_id)
    if await db.get(OrganizationKnowledge, organization_id) is not None:
        return
    keys = (
        await db.execute(
            select(FileUpload.s3_key).where(
                FileUpload.organization_id == organization_id,
                FileUpload.purpose == "knowledge_document",
            )
        )
    ).scalars()
    await s3.delete_prefix(
        f"{KNOWLEDGE_DOCUMENTS_PREFIX}{organization_id}/",
        keep_under={object_prefix(key) for key in keys},
    )


async def delete_org_knowledge(
    db: AsyncSession,
    organization_id: UUID,
    s3: S3MailClient | None,
) -> int:
    """Delete a workspace's knowledge base: its files from the bucket, its
    upload rows (their documents and pieces go with them) and its limits
    row, which turns it off. The one function for every such delete: today
    an account closing (``org_closures`` route and the ingest worker) and
    Hail by hand (``python -m hailhq.core.knowledge.access delete <org-id>``,
    docs/operations/knowledge-base.md). A paid plan's end uses
    ``delete_ended_plan_knowledge`` (the same steps in one locked
    transaction). Returns the
    documents deleted. Safe to run again after any failure.

    1. Under the workspace's knowledge lock: unused upload links stop
       working, uploads not yet documents can no longer become ones (409),
       the limits row is deleted, and the uploads that exist are listed.
       Committed. A PUT already reading its body then cannot mark its
       link, so it deletes its own object. A link or document made after
       this is a new held file, which this delete leaves alone.
    2. The listed uploads' objects (every attempt) are deleted, with no
       lock held. A failure raises with the workspace off and its rows
       kept, so a retry (the closed-account sweep finds the workspace by
       its uploads, or the command run again) finds them.
    3. The listed rows are deleted, under the lock. Committed: the
       customer's text is gone.
    4. Under the lock and only while the workspace is still off, the
       objects in its folder that no upload points to are deleted. A failure here raises ``FolderSweepFailed`` after the
       rows are gone; running the delete again sweeps the rest.

    If any step fails, run the delete again before turning the workspace
    on. The closed-account sweep retries steps 1 to 3 by itself (it finds
    the workspace by its uploads); a failed step 4 is logged as an action
    for Hail (run the delete by hand).

    With no bucket configured (``s3`` None) no file can exist (every upload
    needs the bucket), so only rows go.
    """
    uploads = await _end(db, _turn_off(db, organization_id))
    if s3 is not None:
        for _, key in uploads:
            await delete_upload_objects(s3, key)
    count = await _end(db, _delete_rows(db, organization_id, [i for i, _ in uploads]))
    if s3 is not None:
        try:
            await _end(db, _sweep_folder(db, organization_id, s3))
        except Exception as exc:
            raise FolderSweepFailed(count, exc) from exc
    return count


# A paid plan's knowledge files are deleted this long after its end was
# written (room for a quick new plan, and for a late end webhook, whose
# ended_at is already old), and only while the end is at most
# ``PLAN_END_WINDOW`` old: a workspace that staff turn off long after its
# plan ended keeps its files, as turning off promises.
PLAN_END_GRACE = timedelta(hours=1)
PLAN_END_WINDOW = timedelta(days=7)
# A plan Stripe ended because every card retry failed (``end_reason =
# 'payment_failed'``) keeps its knowledge files this much longer, so a
# customer who pays (a new plan) gets them back.
# A plan with no reason recorded (NULL) is held the same way.
PLAN_END_PAYMENT_HOLD = timedelta(days=30)


def ended_plan_knowledge_due(
    organization_id, now: datetime, *, overdue: bool = False
) -> ColumnElement[bool]:
    """True for a workspace (``organization_id``: a column or a value)
    whose paid plan is due for its files' delete: from its end, or
    ``PLAN_END_PAYMENT_HOLD`` after it when Stripe ended it for failed
    payments, inside the window from then, at least ``PLAN_END_GRACE``
    after the end was written, with no open plan (any status: a failed
    payment keeps the plan open, and its files) and no knowledge base row
    (a staff row, or a new plan's row, keeps the files). A checkout never
    paid (``_paid_plan``) is not a paid plan. ``overdue``: the same
    workspaces, but whose due date left the window in the last 3 days: a delete
    that never finished, or a workspace staff kept and then turned off
    (Hail checks which)."""
    paid_end = (
        OrganizationPlan.organization_id == organization_id,
        OrganizationPlan.ended_at.is_not(None),
        _paid_plan(),
    )
    # Correlated per workspace (scalar subqueries, never a FROM item). The
    # files are due at the end, or after the hold for a failed payment.
    # A NULL reason holds too: the billing site writes no reason before it
    # records one (and for a reason Stripe did not give), and keeping files
    # longer is the safe side.
    due_at = OrganizationPlan.ended_at + case(
        (
            OrganizationPlan.end_reason.is_(None)
            | (OrganizationPlan.end_reason == "payment_failed"),
            PLAN_END_PAYMENT_HOLD,
        ),
        else_=timedelta(0),
    )
    # The most recent paid end sets the date: an older failed-payment end
    # never holds back a later cancel's delete.
    ended = (
        select(due_at)
        .where(*paid_end)
        .order_by(OrganizationPlan.ended_at.desc())
        .limit(1)
    )
    written = select(
        func.max(func.greatest(OrganizationPlan.ended_at, OrganizationPlan.updated_at))
    ).where(*paid_end)
    open_plan = select(OrganizationPlan.id).where(
        OrganizationPlan.organization_id == organization_id,
        OrganizationPlan.ended_at.is_(None),
    )
    row = select(OrganizationKnowledge.organization_id).where(
        OrganizationKnowledge.organization_id == organization_id
    )
    if overdue:
        # Left the window in the last 3 days with files still there.
        when = (ended.scalar_subquery() < now - PLAN_END_WINDOW) & (
            ended.scalar_subquery() >= now - PLAN_END_WINDOW - timedelta(days=3)
        )
    else:
        when = (
            (ended.scalar_subquery() >= now - PLAN_END_WINDOW)
            & (ended.scalar_subquery() <= now)
            & (written.scalar_subquery() <= now - PLAN_END_GRACE)
        )
    return when & ~open_plan.exists() & ~row.exists()


async def delete_ended_plan_knowledge(
    db: AsyncSession,
    organization_id: UUID,
    s3: S3MailClient | None,
    now: datetime | None = None,
) -> int | None:
    """Delete a workspace's knowledge base after its paid plan ended
    (``ended_plan_knowledge_due``), as the cancel notices promise: its
    files, upload rows, documents and pieces. Held documents added after
    the plan ended stay, with their own clock (``plan_end_keeps``). Returns the documents deleted, or None when
    it is not due (checked under the lock), deleting nothing.

    One transaction under the workspace's knowledge lock, storage deletes
    included. The billing site's plan sync takes the same lock before it
    writes a plan, so a new plan is written either before (this sees it
    and deletes nothing) or after the whole delete. Any failure rolls the
    rows back for the next tick; files already gone from storage stay gone,
    so a failure is logged for Hail to finish by hand if a plan starts
    before the retry."""
    now = now or datetime.now(timezone.utc)
    touched = False
    try:
        await knowledge_lock(db, organization_id)
        due = (
            await db.execute(select(ended_plan_knowledge_due(organization_id, now)))
        ).scalar_one()
        if not due:
            await db.rollback()
            return None
        uploads = await _turn_off(db, organization_id, keep_held=True)
        if s3 is not None:
            for _, key in uploads:
                # Set before the call: a failed call may have deleted some.
                touched = True
                await delete_upload_objects(s3, key)
        count = await _delete_rows(db, organization_id, [i for i, _ in uploads])
        if s3 is not None:
            touched = True
            await _sweep_folder(db, organization_id, s3)
        await db.commit()
        return count
    except BaseException as exc:
        try:
            await db.rollback()
        except Exception as rollback_exc:
            logger.warning(
                "knowledge: rollback failed (%s)", type(rollback_exc).__name__
            )
        if not touched:
            raise
        if not isinstance(exc, Exception):
            # Cancelled (a shutdown): no caller logs it, so log it here.
            logger.error(
                "knowledge: plan-end delete of %s stopped while deleting files; "
                "some may be gone. A later tick retries while it is due",
                organization_id,
            )
            raise
        # Files may be gone while the rows came back: a retry finishes it
        # while still due; past that, Hail checks it by hand.
        raise PlanEndDeleteFailed(exc) from exc


async def delete_expired_held(
    db: AsyncSession,
    organization_id: UUID,
    s3: S3MailClient | None,
    now: datetime | None = None,
) -> int:
    """Delete the workspace's held files held for more than ``HELD_KEEP``
    (added while off, ``released_at`` NULL: a file put back to held was
    queued once, and a turn-off keeps it), while it
    still has no knowledge base: their objects, upload rows and documents,
    at most ``HELD_DELETE_BATCH`` oldest first (the next tick takes more).
    Returns the documents deleted.

    One transaction under the workspace's knowledge lock, checked again
    under it. The billing site's plan sync takes the same lock, so a new
    plan is written either before (nothing is deleted, and the worker
    reads the files) or after. Each file's objects go first, and its rows
    only once they are gone: a failed object delete keeps that file whole
    (logged; the next tick tries again), so no object is left without a
    row and no document without its file. Once every expired file is
    gone, objects no upload points to are swept (``_sweep_folder``)."""
    now = now or datetime.now(timezone.utc)
    try:
        await knowledge_lock(db, organization_id)
        if await knowledge_limits(db, organization_id) is not None:
            await db.rollback()
            return 0
        rows = (
            await db.execute(
                select(FileUpload.id, FileUpload.s3_key)
                .join(
                    KnowledgeDocument, KnowledgeDocument.file_upload_id == FileUpload.id
                )
                .where(
                    FileUpload.organization_id == organization_id,
                    KnowledgeDocument.organization_id == organization_id,
                    KnowledgeDocument.status == "held",
                    KnowledgeDocument.released_at.is_(None),
                    KnowledgeDocument.created_at < now - HELD_KEEP,
                    ~plan_end_pending(
                        organization_id, KnowledgeDocument.created_at, now
                    ),
                )
                .order_by(KnowledgeDocument.created_at)
                .limit(HELD_DELETE_BATCH)
            )
        ).all()
        if not rows:
            await db.rollback()
            return 0
        gone = []
        for row in rows:
            if s3 is not None:
                try:
                    await delete_upload_objects(s3, row.s3_key)
                except Exception as exc:
                    logger.warning(
                        "knowledge: held file of %s kept; its delete failed "
                        "and runs again next tick (%s)",
                        organization_id,
                        type(exc).__name__,
                    )
                    continue
            gone.append(row.id)
        if not gone:
            await db.rollback()
            return 0
        await db.execute(
            delete(FileUpload).where(
                FileUpload.organization_id == organization_id,
                FileUpload.id.in_(gone),
            )
        )
        await prune_unused_tag_values(db, organization_id)
        # Committed before the sweep: these files' objects are gone, so a
        # failed sweep must not bring their rows back.
        await db.commit()
    except BaseException:
        try:
            await db.rollback()
        except Exception as exc:
            logger.warning("knowledge: rollback failed (%s)", type(exc).__name__)
        raise
    if s3 is not None and len(gone) == len(rows):
        # Every expired file gone: objects no row points to go too (a
        # cut-off PUT, a failed sweep delete). ``_sweep_folder`` checks
        # again under the lock and keeps the files still held.
        try:
            await _sweep_folder(db, organization_id, s3)
            await db.commit()
        except Exception as exc:
            await db.rollback()
            logger.warning(
                "knowledge: held files of %s deleted; the folder sweep failed "
                "and runs with the next delete (%s)",
                organization_id,
                type(exc).__name__,
            )
    return len(gone)


async def _delete_main(organization_id: UUID) -> None:
    if not settings.hail_mail_bucket:
        # The files would stay with nothing pointing to them.
        sys.exit("HAIL_MAIL_BUCKET is not set: refusing to delete only the rows")
    store = S3MailClient(bucket=settings.hail_mail_bucket)
    async with session_scope() as db:
        try:
            deleted = await delete_org_knowledge(db, organization_id, store)
        except FolderSweepFailed as exc:
            sys.exit(str(exc))
        except DBAPIError as exc:
            if getattr(exc.orig, "sqlstate", None) != "55P03":
                raise
            sys.exit("a knowledge row is busy for a moment; run the same command again")
    print(f"deleted {deleted} document(s); the knowledge base is off")


if __name__ == "__main__":
    if len(sys.argv) != 3 or sys.argv[1] != "delete":
        sys.exit("usage: python -m hailhq.core.knowledge.access delete <org-id>")
    asyncio.run(_delete_main(UUID(sys.argv[2])))
