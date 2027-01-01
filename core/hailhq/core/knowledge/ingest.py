"""Background worker: turns uploaded knowledge files into searchable pieces.

``POST /knowledge/documents`` writes a ``knowledge_documents`` row in
``pending``, or ``held`` while the workspace has no knowledge base. Each
tick first releases the held rows of workspaces that have it now
(``pending``, ``released_at`` set), so a new plan or a staff row starts
the reading with no other step. A file claimed while the knowledge base
is off goes back to ``held``. Then this worker claims the oldest pending
one with ``FOR UPDATE SKIP LOCKED`` (several API processes never take the
same row), marks it ``processing`` and:

1. fetches the file from the mail bucket (at most its stored size);
2. checks its first bytes match its declared type;
3. decodes it in a credential-free child process (``decode``, run by
   ``run_isolated`` under CPU, memory and time limits), which leaves the
   text in a file;
4. in a second child (``cut``), so this process never holds the text, cuts
   prose into pieces (``text.chunk_blocks``, tokens estimated; a
   table in prose is kept whole under its heading, and a long one gets
   pieces of its own, each with its heading and header row) or
   tables (CSV, Excel) into pieces of up to 25 rows, each with its column
   names (``text.chunk_tables``). One file may give as many pieces as the
   workspace may hold: there is no limit of its own;
5. in a short transaction under the workspace's knowledge lock: checks the
   document is still there and still this claim's, checks the workspace's
   piece limit, then under one global lock (``knowledge:global-cap``, so two
   workspaces never both take the last room) checks the global cap (the sum of
   ``knowledge_documents.stored_bytes`` with this file's pieces counted by
   ``text.piece_bytes``) and records their bytes in ``stored_bytes``. Then,
   with only the document's row locked, writes the pieces (no vectors yet)
   and marks it ``ready`` in one transaction. Keyword search finds them from
   here on.
6. finds the file's brands and serial IDs (``tagger``) from the start of its
   text (made by ``cut``), in a task of its own beside the next files (at
   most ``MAX_PENDING_TAGS`` waiting; past it the file is left for the
   backfill; ``stop`` cancels them), and writes them in a short
   transaction. Best effort: any failure leaves the file ready with no
   automatic tags.

Then the embedding pass (``_embed_pieces``) sends every piece of a
workspace with the knowledge base on whose vector is missing or was made
by another model than the configured one to the embedding API
(``embed``), ``embed.BATCH`` per request, and stores vector and model id.
The same pass embeds new pieces, retries failed ones, and re-embeds
everything after a model change; meanwhile search uses keywords for those
pieces. An API error or timeout never fails a document: the pass logs a
warning and waits (the server's Retry-After, or 30 s doubling up to 10
minutes) before it tries again.

A batch the API refuses (a 400, 413 or 422) is checked with a short probe
text: a refused probe means the setting (a bad key or width), and the pass
backs off. Otherwise each piece is sent alone, and a piece refused alone
is marked (``embedding_refused`` = the model, with the time) and leaves
the queue, so it never holds up other pieces or other workspaces; it is
tried again after ``REFUSED_RETRY`` or when the model changes. Each
batch takes the first pieces of every workspace in turn, so one
workspace's large file never fills every batch.

No transaction stays open during an API request: pieces are read,
embedded, then written only where they still lack a vector of the model.
The pass never checks the size cap: the cap sums
``knowledge_documents.stored_bytes``, set when a document's pieces are
written (ready) and already counting every piece's vector, so replaced
vectors never change it, and new vectors and a model change always
finish. The API runs one worker process; several would at worst embed a
piece twice.

A file that cannot be used (wrong type, no text, over a limit) is
``failed`` with a reason for the customer in ``error``. Anything else (the
bucket, the database) puts the row back to ``pending`` for a
later tick, up to ``MAX_ATTEMPTS`` claims; a ``processing`` row whose claim
is older than ``LEASE`` is taken again (a crashed worker). A document
deleted while it is read is simply skipped at step 5.

Each tick also deletes the knowledge base of closed accounts
(``access.delete_org_knowledge``): documents, uploads never made into a
document, and the limits row. It does the same for a workspace whose paid
plan ended (``access.ended_plan_knowledge_due``): from the end, or 30 days
after it when Stripe ended it for failed payments
(``PLAN_END_PAYMENT_HOLD``); at least an hour after the end was written;
within a week of that date; no new plan and no knowledge base row. While
Stripe still retries a payment the plan stays open, so its files stay. A
failure at close is retried here while the workspace still has uploads or
its limits row; a failed final folder sweep (objects no row points to) is
logged and needs the delete run by hand.

On Hail's cloud each tick also deletes held files added while off more
than ``access.HELD_KEEP`` ago, never queued for reading, in workspaces that
still have no knowledge base and no open plan (``access.delete_expired_held``). A plan's end keeps held files added after
it: they have that clock instead. A self-hosted Hail keeps them until its operator turns
the knowledge base on or someone deletes them.

Same run_forever/tick/stop shape as ``OutboundForwardWorker``, started from
the API's lifespan when the mail bucket is configured. Nothing here logs
file names or text: only ids, counts and exception types.
"""

from __future__ import annotations

import asyncio
import errno
import json
import logging
import os
import shutil
import time
from collections.abc import AsyncIterator, Callable, Generator, Iterator
from contextlib import (
    AbstractAsyncContextManager,
    AsyncExitStack,
    asynccontextmanager,
    contextmanager,
)
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from itertools import islice
from pathlib import Path
from tempfile import TemporaryDirectory, gettempdir
from uuid import UUID

from botocore.exceptions import BotoCoreError, ClientError
from hailhq.core.db import key_lock
from hailhq.core.file_uploads import file_matches_type
from hailhq.core.internal_webhook import quotes_enabled
from hailhq.core.isolated_process import LARGE_FILE_BYTES, large_file_slot, run_isolated
from hailhq.core.knowledge import pdf_pages, tagger
from hailhq.core.knowledge.access import (
    HELD_KEEP,
    STORAGE_FULL,
    WORKSPACE_FULL,
    FolderSweepFailed,
    PlanEndDeleteFailed,
    ask_for_more,
    delete_ended_plan_knowledge,
    delete_expired_held,
    delete_org_knowledge,
    documents_full_detail,
    ended_plan_knowledge_due,
    file_limit,
    knowledge_limits,
    knowledge_lock,
    log_failure,
    plan_end_keeps,
    plan_end_pending,
    storage_full,
)
from hailhq.core.knowledge.cut import Job
from hailhq.core.knowledge.decode import PDF, cpu_seconds
from hailhq.core.knowledge.embed import (
    BATCH,
    Embedder,
    EmbeddingUnavailable,
    get_embedder,
)
from hailhq.core.knowledge.search import vector_literal
from hailhq.core.models import (
    FileUpload,
    KnowledgeDocument,
    KnowledgePiece,
    OrganizationKnowledge,
    OrgClosure,
)
from hailhq.core.retention import closed_org_ids
from hailhq.core.s3_mail import S3MailClient
from sqlalchemy import (
    Select,
    case,
    delete,
    func,
    literal,
    or_,
    select,
    text,
    true,
    tuple_,
    update,
)
from sqlalchemy.ext.asyncio import AsyncSession

__all__ = [
    "LEASE",
    "MAX_ATTEMPTS",
    "STALE_AFTER",
    "DecodedFile",
    "FileRefused",
    "KnowledgeIngestWorker",
    "PartsNotMade",
    "ReadTooSlow",
    "cut_file",
    "decode_file",
    "read_stored_file",
]

logger = logging.getLogger(__name__)

MAX_ATTEMPTS = 3
RETRY_MINUTES = 5
# Bucket errors that never clear: the object is gone or not ours to read.
_GONE = frozenset({"NoSuchKey", "404", "NotFound"})
# A 403 uses a try (the next ones 10 and 15 minutes later): a policy change
# can cause it and clear, and so can a missing object without list access.
_DENIED = frozenset({"AccessDenied", "403"})
# A document still not read this long after it was added (or released from
# held) fails, whatever held it up (an outage that never counted a try).
STALE_AFTER = timedelta(days=1)
_SPENT = "the file could not be read"
# Where a stored file is read from, and the disk space a large one leaves
# to the rest.
_FOLDER = "hail-knowledge-"
_DISK_KEPT_FREE = 2 * 1024**3  # or a twentieth of the disk, when that is less
_DISK_ERRORS = frozenset({errno.ENOSPC, errno.EDQUOT, errno.EROFS, errno.EACCES})
_DAMAGED = "the file is damaged, so it does not open"
_GONE_REASON = "the file is no longer stored"
LEASE = timedelta(minutes=20)
# A child's wall-clock limit is its CPU limit (``decode.cpu_seconds``) and this:
# a busy server. ``LEASE`` holds the longest read: a PDF's ``decode``, its
# pages (``pdf_pages.READ_SECONDS``) and two ``cut``s, each at its limit.
_CHILD_WAIT_SECONDS = 60.0
# The most a child writes back: the tag parts of a long file.
_MAX_CHILD_OUTPUT = 64 * 1024 * 1024
# Pieces embedded in one tick at most; the rest wait for the next tick.
EMBED_PER_TICK = 1000
# Waits after an embedding API failure: doubling from the first to the last.
EMBED_BACKOFF = (30.0, 600.0)
# Pieces sent in one request after a 429 (a quota counts each piece as a
# request): halved on each 429 down to this, doubled back to ``BATCH`` on
# each success.
EMBED_MIN_BATCH = 10
# A piece refused alone is tried again after this, in case the refusal was
# a passing fault or the setting was fixed under the same model.
REFUSED_RETRY = timedelta(days=1)
# Sent when a batch is refused: a refusal of this too means the setting.
_PROBE_TEXT = "Opening hours"
# Pieces written per INSERT.
_INSERT_BATCH = 100
# Automatic tag tasks running at once (each one model call at a time),
# and most waiting: past it, a file is left for the backfill.
TAG_TASKS = 2
MAX_PENDING_TAGS = 50

SessionFactory = Callable[[], AbstractAsyncContextManager[AsyncSession]]


class FileRefused(Exception):
    """The file cannot be used; the message is for the customer."""


class ReadTooSlow(FileRefused):
    """The read ran out of time: the file, or a busy server."""


class _ChildDied(FileRefused):
    """A child process was killed or crashed."""


class PartsNotMade(FileRefused):
    """The file's text was read, but its tag parts need more memory or CPU
    than a child process gets: the file's size, not damage."""


class _Held(Exception):
    """The workspace's knowledge base is off: the file goes back to
    ``held`` until it is on again."""


class _Unavailable(Exception):
    """The bucket is down: not the file's fault, so the try does not count
    toward ``MAX_ATTEMPTS``."""


def _claimable(now: datetime):
    # ``RETRY_MINUTES`` times (tries used + 1): 5 minutes after a wait that
    # used no try, 10 and 15 after the first and second tries.
    retry_after = func.make_interval(
        0, 0, 0, 0, 0, RETRY_MINUTES * (KnowledgeDocument.attempts + 1)
    )
    return (
        (KnowledgeDocument.status == "pending")
        & (
            KnowledgeDocument.claimed_at.is_(None)
            | (KnowledgeDocument.claimed_at < now - retry_after)
        )
    ) | (
        (KnowledgeDocument.status == "processing")
        & (KnowledgeDocument.claimed_at < now - LEASE)
    )


def _written_bytes():
    """``stored_bytes`` without the room a crashed worker took for pieces it
    never wrote."""
    return case(
        (KnowledgeDocument.piece_count == 0, 0),
        else_=KnowledgeDocument.stored_bytes,
    )


class KnowledgeIngestWorker:
    def __init__(
        self,
        *,
        session_factory: SessionFactory,
        s3_factory: Callable[[], S3MailClient],
        embedder: Callable[[], Embedder | None] = get_embedder,
        poll_interval: float = 5.0,
    ) -> None:
        self._session_factory = session_factory
        self._s3_factory = s3_factory
        self._s3: S3MailClient | None = None
        self._embedder = embedder
        self._poll_interval = poll_interval
        self._stop = asyncio.Event()
        # Closed orgs whose delete failed already: logged at error level
        # once, then as a warning on each retry.
        self._reported: set[tuple[str, UUID]] = set()
        # Ended plans past the window with files left: logged once each.
        self._overdue_reported: set[UUID] = set()
        # The embedding pass waits until this ``time.monotonic()`` after a
        # failure; ``_embed_failures`` failures in a row so far.
        self._embed_after = 0.0
        self._embed_failures = 0
        # Pieces per embedding request: smaller after a 429 (see
        # ``EMBED_MIN_BATCH``).
        self._embed_batch = BATCH
        # The probe text passed in the current pass: not sent again.
        self._probe_ok = False
        # The workspaces whose PDFs were read since none was waiting, the
        # latest last: the one read longest ago goes first.
        self._pdf_turns: list[UUID] = []
        # A PDF is stored beside another file: one at a time, so the second
        # counts the pieces of the first toward the workspace's limit.
        self._storing = asyncio.Lock()
        # Automatic tag tasks of files made ready, ``TAG_TASKS`` at once.
        self._tag_tasks: set[asyncio.Task] = set()
        self._tag_slots = asyncio.Semaphore(TAG_TASKS)

    def _get_s3(self) -> S3MailClient:
        if self._s3 is None:
            self._s3 = self._s3_factory()
        return self._s3

    async def run_forever(self) -> None:
        while not self._stop.is_set():
            try:
                await self.tick()
            except Exception as exc:  # pragma: no cover - defensive; retried
                log_failure(logger, "knowledge ingest tick failed", exc)
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=self._poll_interval)
            except asyncio.TimeoutError:
                pass

    async def stop(self) -> None:
        self._stop.set()
        await self.stop_tags()

    async def stop_tags(self) -> None:
        """Cancel the tag tasks still running and wait for them. A task
        stopped before its model call gives its reserved calls back
        (``tagger.find_and_write_tags``); its file has no automatic tags
        and the backfill picks it up later. A task stopped during its
        model call keeps that call counted, so the backfill skips it."""
        tasks = list(self._tag_tasks)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    async def wait_for_tags(self) -> None:
        """Wait for the tag tasks still running (tests, and a caller that
        wants the tags before it goes on)."""
        if self._tag_tasks:
            await asyncio.gather(*list(self._tag_tasks), return_exceptions=True)

    async def tick(self) -> int:
        """Delete closed accounts' knowledge, ingest documents until none is
        waiting, then embed pieces. Returns how many documents were
        finished."""
        try:
            await asyncio.to_thread(sweep_folders)
        except Exception as exc:  # Only a cleanup: the rest does not wait for it.
            logger.warning("knowledge: old folders not deleted (%s)", exc)
        await self._forget_closed_orgs()
        await self._forget_ended_plans()
        await self._expire_held()
        await self._release_held()
        await self._fail_spent()
        done = 0
        # A PDF's pages take minutes to read: one PDF at a time, beside the
        # other files and the embedding, so it holds neither up.
        pdf: asyncio.Task | None = None
        try:
            while not self._stop.is_set():
                if pdf is not None and pdf.done():
                    pdf.result()
                    pdf = None
                claimed = await self._claim(pdfs=pdf is None)
                if claimed is not None:
                    done += 1
                    document_id, attempt, is_pdf = claimed
                    if is_pdf:
                        pdf = asyncio.create_task(self._ingest(document_id, attempt))
                    else:
                        await self._ingest(document_id, attempt)
                    continue
                if pdf is None:
                    break
                # A queue of PDFs can keep this tick going for hours: a
                # workspace turned on meanwhile does not wait for its end.
                await self._release_held()
                await self._embed_pieces()
                await asyncio.wait({pdf}, timeout=self._poll_interval)
            if pdf is not None:
                await pdf
        except asyncio.CancelledError:
            if pdf is not None:
                pdf.cancel()
                await asyncio.gather(pdf, return_exceptions=True)
            raise
        except Exception:
            # A failure beside the PDF (a claim, the embedding): the PDF is
            # still read to its end.
            if pdf is not None:
                await asyncio.gather(pdf, return_exceptions=True)
            raise
        await self._embed_pieces()
        return done

    async def _embed_pieces(self) -> int:
        """Embed pieces with no vector of the configured model, document by
        document. Returns how many were embedded."""
        if time.monotonic() < self._embed_after:
            return 0
        embedder = self._embedder()
        if embedder is None:
            return 0
        self._probe_ok = False  # Each pass sends the probe again when needed.
        done = tried = 0
        while not self._stop.is_set() and tried < EMBED_PER_TICK:
            # Each workspace's pieces in turn (missing vectors first, then
            # those of another model), so no workspace fills every batch.
            turn = (
                func.row_number()
                .over(
                    partition_by=KnowledgePiece.organization_id,
                    order_by=(
                        # Pieces this model refused a day ago go last.
                        KnowledgePiece.embedding_refused.is_not_distinct_from(
                            embedder.model
                        ),
                        KnowledgePiece.embedding_model.is_not(None),
                        KnowledgePiece.document_id,
                        KnowledgePiece.ordinal,
                    ),
                )
                .label("turn")
            )
            queue = (
                select(
                    KnowledgePiece.id,
                    KnowledgePiece.text,
                    KnowledgePiece.embedding_model,
                    turn,
                )
                .where(
                    KnowledgePiece.embedding_model.is_distinct_from(embedder.model),
                    or_(
                        KnowledgePiece.embedding_refused.is_distinct_from(
                            embedder.model
                        ),
                        func.coalesce(
                            KnowledgePiece.embedding_refused_at,
                            text("'-infinity'::timestamptz"),
                        )
                        < func.now() - REFUSED_RETRY,
                    ),
                    KnowledgePiece.organization_id.in_(
                        select(OrganizationKnowledge.organization_id)
                    ),
                )
                .subquery()
            )
            query = (
                select(queue.c.id, queue.c.text, queue.c.embedding_model)
                .order_by(queue.c.turn, queue.c.id)
                .limit(min(BATCH, self._embed_batch))
            )
            async with self._session_factory() as db:
                rows = (await db.execute(query)).all()
            if not rows:
                break
            tried += len(rows)
            pairs, refused, failure = await self._embed_rows(embedder, rows)
            if refused:
                async with self._session_factory() as db:
                    await db.execute(
                        update(KnowledgePiece)
                        .where(
                            KnowledgePiece.id.in_([r.id for r in refused]),
                            KnowledgePiece.embedding_model.is_distinct_from(
                                embedder.model
                            ),
                        )
                        .values(
                            embedding_refused=embedder.model,
                            embedding_refused_at=func.now(),
                        )
                    )
                    await db.commit()
                for row in refused:
                    logger.warning(
                        "knowledge: the embedding API refused piece %s; it keeps "
                        "keyword search",
                        row.id,
                    )
            if pairs:
                async with self._session_factory() as db:
                    await db.execute(
                        _SET_EMBEDDING,
                        [
                            {
                                "id": r.id,
                                "embedding": vector_literal(v),
                                "model": embedder.model,
                            }
                            for r, v in pairs
                        ],
                    )
                    await db.commit()
                done += len(pairs)
            if failure is not None:
                self._back_off(failure, len(rows) - len(pairs) - len(refused))
                break
            self._embed_failures = 0
            self._embed_batch = min(BATCH, self._embed_batch * 2)
        if done:
            logger.info("knowledge: embedded %d piece(s)", done)
        return done

    async def _embed_rows(
        self, embedder: Embedder, rows
    ) -> tuple[list, list, EmbeddingUnavailable | None]:
        """The (row, vector) pairs for ``rows``, the rows the API refused on
        their own, and the failure that stopped it, if any. A refused batch
        is checked with a probe text (refused too: the setting, returned as
        the failure), then sent again one piece at a time. Vectors already
        made are kept when a later request fails."""
        try:
            vectors = await embedder.embed([r.text for r in rows])
            return list(zip(rows, vectors, strict=True)), [], None
        except EmbeddingUnavailable as exc:
            if not exc.refused:
                return [], [], exc
        if not self._probe_ok:
            try:
                await embedder.embed([_PROBE_TEXT])
            except EmbeddingUnavailable as exc:
                return [], [], exc
            self._probe_ok = True
        pairs: list = []
        refused: list = []
        for row in rows:
            try:
                pairs.append((row, (await embedder.embed([row.text]))[0]))
            except EmbeddingUnavailable as exc:
                if not exc.refused:
                    return pairs, refused, exc
                refused.append(row)
        return pairs, refused, None

    def _back_off(self, exc: EmbeddingUnavailable, pieces: int) -> None:
        self._embed_failures += 1
        if exc.status == 429:
            self._embed_batch = max(EMBED_MIN_BATCH, min(BATCH, self._embed_batch) // 2)
        low, high = EMBED_BACKOFF
        doubling = low * 2 ** min(self._embed_failures - 1, 10)
        server = exc.retry_after if exc.retry_after and exc.retry_after > 0 else None
        wait = min(high, server or doubling)
        self._embed_after = time.monotonic() + wait
        logger.warning(
            "knowledge: embedding API failed (%s); %d piece(s) keep keyword "
            "search, next try in %.0f s with %d piece(s) a request",
            exc,
            pieces,
            wait,
            self._embed_batch,
        )

    async def _forget_closed_orgs(self) -> None:
        # Uploads too: a closed workspace may hold files never made into a
        # document, or only its limits row.
        async with self._session_factory() as db:
            org_ids = list(
                (
                    await db.execute(
                        closed_org_ids(datetime.now(timezone.utc)).where(
                            OrgClosure.organization_id.in_(
                                select(FileUpload.organization_id).where(
                                    FileUpload.purpose == "knowledge_document"
                                )
                            )
                            | OrgClosure.organization_id.in_(
                                select(OrganizationKnowledge.organization_id)
                            )
                        )
                    )
                ).scalars()
            )
        for org_id in org_ids:
            await self._forget(org_id, "closed org")

    async def _forget_ended_plans(self) -> None:
        """Delete the knowledge base of workspaces whose paid plan ended
        (``access.ended_plan_knowledge_due``), as the cancel notices
        promise. Checked again under the workspace's lock by the delete."""
        now = datetime.now(timezone.utc)
        async with self._session_factory() as db:
            org_ids = list(
                (
                    await db.execute(
                        select(FileUpload.organization_id)
                        .distinct()
                        .where(
                            FileUpload.purpose == "knowledge_document",
                            ~plan_end_keeps(
                                FileUpload.id,
                                FileUpload.created_at,
                                FileUpload.organization_id,
                            ),
                            ended_plan_knowledge_due(FileUpload.organization_id, now),
                        )
                    )
                ).scalars()
            )
            overdue = list(
                (
                    await db.execute(
                        select(FileUpload.organization_id)
                        .distinct()
                        .where(
                            FileUpload.purpose == "knowledge_document",
                            ~plan_end_keeps(
                                FileUpload.id,
                                FileUpload.created_at,
                                FileUpload.organization_id,
                            ),
                            ended_plan_knowledge_due(
                                FileUpload.organization_id, now, overdue=True
                            ),
                        )
                    )
                ).scalars()
            )
        for org_id in overdue:
            if org_id not in self._overdue_reported:
                self._overdue_reported.add(org_id)
                logger.error(
                    "knowledge: ended plan %s still has knowledge files past "
                    "its delete window. Action: check why. If staff kept them on "
                    "purpose, leave them; otherwise run the knowledge delete "
                    "for it by hand",
                    org_id,
                )
        for org_id in org_ids:
            await self._forget(org_id, "ended plan", plan_ended=True)

    async def _forget(
        self, org_id: UUID, why: str, *, plan_ended: bool = False
    ) -> None:
        """Delete one workspace's knowledge base, logging the outcome. Never
        raises: a failure is retried on a later tick."""
        try:
            async with self._session_factory() as db:
                if plan_ended:
                    deleted = await delete_ended_plan_knowledge(
                        db, org_id, self._get_s3()
                    )
                else:
                    deleted = await delete_org_knowledge(db, org_id, self._get_s3())
            if deleted is None:
                logger.info("knowledge: %s %s is not due; kept", why, org_id)
                return
            logger.info(
                "knowledge: deleted %d document(s) of %s %s", deleted, why, org_id
            )
            self._reported.discard((why, org_id))
        except PlanEndDeleteFailed as exc:
            # Some files may be gone while the rows came back. The next tick
            # retries while the workspace is still due. Error level the
            # first time, a warning on later ticks.
            first = (why, org_id) not in self._reported
            self._reported.add((why, org_id))
            logger.log(
                logging.ERROR if first else logging.WARNING,
                "knowledge: %s %s: %s. Retrying; if it is no longer due "
                "(a new plan, or a week passed), check it and finish the "
                "knowledge delete by hand",
                why,
                org_id,
                exc,
            )
        except FolderSweepFailed as exc:
            # Rows are gone, so nothing here retries it. No traceback:
            # its cause may be a database error carrying parameters.
            logger.error(
                "knowledge: %s %s: %s. Action: run the knowledge delete for it "
                "by hand",
                why,
                org_id,
                exc,
            )
        except Exception as exc:
            code = getattr(getattr(exc, "orig", None), "sqlstate", None)
            if code == "55P03":
                logger.warning(
                    "knowledge: %s %s: a knowledge row is busy; retrying",
                    why,
                    org_id,
                )
                return
            # Error level the first time, a warning on later ticks; the
            # chain's shape only (types and where they were raised).
            first = (why, org_id) not in self._reported
            self._reported.add((why, org_id))
            log_failure(
                logger,
                f"knowledge: could not delete {why} {org_id}; retrying",
                exc,
                level=logging.ERROR if first else logging.WARNING,
            )

    async def _release_held(self) -> None:
        """Held files of workspaces whose knowledge base is on now go to the
        queue. The knowledge base turns on when its row is written (the
        billing site's plan sync, or staff), so this is where a plan starts
        the reading."""
        async with self._session_factory() as db:
            released = (
                await db.execute(
                    update(KnowledgeDocument)
                    .where(
                        KnowledgeDocument.status == "held",
                        KnowledgeDocument.organization_id.in_(
                            select(OrganizationKnowledge.organization_id)
                        ),
                    )
                    .values(
                        status="pending",
                        released_at=func.now(),
                        claimed_at=None,
                        error=None,
                        updated_at=func.now(),
                    )
                )
            ).rowcount
            await db.commit()
        if released:
            logger.info("knowledge: %d held document(s) released", released)

    async def _expire_held(self) -> None:
        """On Hail's cloud, delete held files added while off more than
        ``HELD_KEEP`` ago and never queued for reading, in workspaces that
        still have no knowledge base and no open plan. Checked again under
        the workspace's lock by the delete. Never raises."""
        if not quotes_enabled():
            return
        try:
            async with self._session_factory() as db:
                now = (await db.execute(select(func.now()))).scalar_one()
                org_ids = list(
                    (
                        await db.execute(
                            select(KnowledgeDocument.organization_id)
                            .distinct()
                            .where(
                                KnowledgeDocument.status == "held",
                                KnowledgeDocument.released_at.is_(None),
                                KnowledgeDocument.created_at < now - HELD_KEEP,
                                ~plan_end_pending(
                                    KnowledgeDocument.organization_id,
                                    KnowledgeDocument.created_at,
                                    now,
                                ),
                                KnowledgeDocument.organization_id.not_in(
                                    select(OrganizationKnowledge.organization_id)
                                ),
                            )
                        )
                    ).scalars()
                )
        except Exception as exc:
            log_failure(logger, "knowledge: could not list expired held files", exc)
            return
        for org_id in org_ids:
            try:
                async with self._session_factory() as db:
                    deleted = await delete_expired_held(db, org_id, self._get_s3(), now)
            except Exception as exc:
                log_failure(
                    logger,
                    f"knowledge: could not delete expired held files of {org_id}; "
                    "retrying",
                    exc,
                    level=logging.WARNING,
                )
                continue
            if deleted:
                logger.info(
                    "knowledge: deleted %d expired held document(s) of %s",
                    deleted,
                    org_id,
                )

    async def _fail_spent(self) -> None:
        """Rows that used every try (a crashed worker's lease) or waited past
        ``STALE_AFTER`` fail. The wait counts only for a file never read: a
        ready file put back in the queue to be read again (it has pieces)
        keeps its pieces searchable meanwhile, and only its tries limit it."""
        async with self._session_factory() as db:
            now = (await db.execute(select(func.now()))).scalar_one()
            for rule, error in (
                (KnowledgeDocument.attempts >= MAX_ATTEMPTS, _SPENT),
                (
                    (
                        func.coalesce(
                            KnowledgeDocument.released_at, KnowledgeDocument.created_at
                        )
                        < now - STALE_AFTER
                    )
                    & (KnowledgeDocument.piece_count == 0),
                    _SPENT,
                ),
            ):
                await db.execute(
                    update(KnowledgeDocument)
                    .where(_claimable(now), rule)
                    .values(
                        status="failed",
                        error=error,
                        claimed_at=None,
                        stored_bytes=_written_bytes(),
                        updated_at=func.now(),
                    )
                )
            await db.commit()

    async def _claim(self, *, pdfs: bool = True) -> tuple[UUID, int, bool] | None:
        """The next file to read, its try, and whether it is a PDF; the
        oldest first, but PDFs by workspace in turn: the one whose PDF was
        read longest ago, or never, goes first. ``pdfs`` False: leave the PDFs."""
        is_pdf = KnowledgeDocument.content_type == PDF
        turn = case(
            (~is_pdf, 0),
            *(
                (KnowledgeDocument.organization_id == org, n)
                for n, org in enumerate(self._pdf_turns, start=1)
            ),
            else_=0,
        )
        async with self._session_factory() as db:
            now = (await db.execute(select(func.now()))).scalar_one()
            row = (
                await db.execute(
                    select(
                        KnowledgeDocument.id,
                        KnowledgeDocument.attempts,
                        KnowledgeDocument.organization_id,
                        is_pdf.label("is_pdf"),
                    )
                    .where(
                        _claimable(now),
                        KnowledgeDocument.attempts < MAX_ATTEMPTS,
                        true() if pdfs else ~is_pdf,
                    )
                    .order_by(turn, KnowledgeDocument.created_at)
                    .limit(1)
                    .with_for_update(skip_locked=True)
                )
            ).one_or_none()
            if row is None:
                await db.rollback()
                if pdfs:
                    self._pdf_turns.clear()
                return None
            attempt = row.attempts + 1
            await db.execute(
                update(KnowledgeDocument)
                .where(KnowledgeDocument.id == row.id)
                .values(
                    status="processing",
                    attempts=attempt,
                    claimed_at=func.now(),
                    error=None,
                    stored_bytes=_written_bytes(),
                    updated_at=func.now(),
                )
            )
            await db.commit()
            if row.is_pdf:
                if row.organization_id in self._pdf_turns:
                    self._pdf_turns.remove(row.organization_id)
                self._pdf_turns.append(row.organization_id)
            return row.id, attempt, row.is_pdf

    async def _ingest(self, document_id: UUID, attempt: int) -> None:
        try:
            await self._ingest_claimed(document_id, attempt)
        except FileRefused as exc:
            if isinstance(exc, ReadTooSlow) and attempt < MAX_ATTEMPTS:
                # The server may be busy: the file goes again.
                logger.warning("knowledge: document %s read too slowly", document_id)
                await self._finish(document_id, attempt, "pending")
                return
            await self._finish(document_id, attempt, "failed", error=str(exc))
            logger.info("knowledge: document %s refused", document_id)
        except _Held:
            # The try does not count: the file was never read.
            await self._finish(document_id, attempt, "held", attempts=attempt - 1)
            logger.info("knowledge: document %s held; knowledge base off", document_id)
        except asyncio.CancelledError:
            raise
        except _Unavailable as exc:
            logger.warning(
                "knowledge: document %s waits: %s unavailable; will retry",
                document_id,
                exc,
            )
            await self._finish(document_id, attempt, "pending", attempts=attempt - 1)
        except Exception as exc:
            last = attempt >= MAX_ATTEMPTS
            logger.warning(
                "knowledge: document %s attempt %d failed (%s)%s",
                document_id,
                attempt,
                type(exc).__name__,
                "" if last else "; will retry",
            )
            if last:
                await self._finish(document_id, attempt, "failed", error=_SPENT)
            else:
                await self._finish(document_id, attempt, "pending")

    async def _finish(
        self,
        document_id: UUID,
        attempt: int,
        status: str,
        *,
        error: str | None = None,
        attempts: int | None = None,
    ) -> None:
        values: dict = {"status": status, "error": error, "updated_at": func.now()}
        if status == "held":
            # Back to held: it was in the queue, so the 30-day delete of
            # files added while off never takes it (a turn-off keeps files;
            # a plan's end deletes its own).
            values["released_at"] = func.coalesce(
                KnowledgeDocument.released_at, KnowledgeDocument.created_at
            )
        if attempts is not None:
            values["attempts"] = attempts
        async with self._session_factory() as db:
            await db.execute(
                update(KnowledgeDocument)
                .where(
                    KnowledgeDocument.id == document_id,
                    KnowledgeDocument.status == "processing",
                    KnowledgeDocument.attempts == attempt,
                )
                .values(**values)
            )
            await db.commit()

    async def _ingest_claimed(self, document_id: UUID, attempt: int) -> None:
        async with self._session_factory() as db:
            row = (
                await db.execute(
                    select(
                        KnowledgeDocument.organization_id,
                        KnowledgeDocument.name,
                        KnowledgeDocument.content_type,
                        KnowledgeDocument.created_at,
                        KnowledgeDocument.released_at,
                        KnowledgeDocument.piece_count,
                        FileUpload.s3_key,
                        FileUpload.size_bytes,
                    )
                    .join(FileUpload, FileUpload.id == KnowledgeDocument.file_upload_id)
                    .where(KnowledgeDocument.id == document_id)
                )
            ).one_or_none()
            if row is None:
                return
            org_id = row.organization_id
            limits = await knowledge_limits(db, org_id)
            # Only a file never read yet: a file read once (it has pieces)
            # and queued again keeps its place, as any other re-read does.
            if (
                limits is not None
                and row.released_at is not None
                and row.piece_count == 0
            ):
                await _check_released(db, document_id, row, limits)
        if limits is None:
            raise _Held

        async with AsyncExitStack() as folder:
            # Only the read and the cut need the memory: the write is long
            # too, and a whole-file tag search does not wait for it.
            with _storage_errors():
                async with large_file_slot(row.size_bytes):
                    decoded = await folder.enter_async_context(
                        read_stored_file(
                            self._get_s3(), row.s3_key, row.size_bytes, row.content_type
                        )
                    )
            if decoded.formulas_without_value:
                logger.warning(
                    "knowledge: document %s has %d formula cell(s) with no saved "
                    "value; they read as empty",
                    document_id,
                    decoded.formulas_without_value,
                )
            tables: dict[int, list[dict]] = {}
            if decoded.pages:
                # A PDF's tables, page by page, by a model. Out of the slot,
                # which a large file takes again for each cut of its pages:
                # the model's answers take minutes and hold up no other file.
                try:
                    tables = await pdf_pages.read_pages(
                        document_id,
                        org_id,
                        decoded.source,
                        decoded.pages,
                        self._session_factory,
                        stopping=self._stop.is_set,
                    )
                except pdf_pages.ReadStopped as exc:
                    raise _Unavailable("the stopping worker") from exc
            # Before the folder goes: the pieces are read from it.
            try:
                cut = await self._cut_and_store(
                    document_id, attempt, row, decoded, limits, tables
                )
            except FileRefused:
                if not tables:
                    raise
                # Markdown tables give more text than the PDF's own: a file
                # that fits only as plain text keeps that.
                cut = await self._cut_and_store(
                    document_id, attempt, row, decoded, limits, {}
                )
        if cut is not None:
            self._tag(document_id, org_id, cut.parts)

    async def _cut_and_store(
        self,
        document_id: UUID,
        attempt: int,
        row,
        decoded: DecodedFile,
        limits: OrganizationKnowledge,
        tables: dict[int, list[dict]],
    ) -> CutFile | None:
        """Cuts the text into pieces and stores them (``_store``; None when it
        did not). ``FileRefused`` when it gives none, or more than a limit
        allows."""
        with _storage_errors():
            async with large_file_slot(row.size_bytes):
                cut = await cut_file(
                    decoded,
                    name=row.name,
                    max_pieces=limits.max_pieces,
                    tables=tables,
                    tags="first" if tagger.tagging_configured() else None,
                )
        if not cut.count:
            raise FileRefused("the file has no text")
        if cut.count > limits.max_pieces:
            raise FileRefused(_too_many(limits))
        async with self._storing:
            stored = await self._store(document_id, attempt, row.organization_id, cut)
        return cut if stored else None

    def _tag(self, document_id: UUID, org_id: UUID, parts: list[str]) -> None:
        """Automatic tags for a file just made ready, in a task of their
        own (``TAG_TASKS`` at once), so the next file does not wait for a
        model call. A failure leaves the file ready with no automatic
        tags."""
        # Stopping: ``stop_tags`` already ran and would not cancel a task
        # started now. The backfill tags the file later.
        if not parts or self._stop.is_set():
            return
        if len(self._tag_tasks) >= MAX_PENDING_TAGS:
            # A large upload: no tags for this file now; the backfill tags
            # it later. Ingest never waits for tags.
            logger.info(
                "knowledge: document %s not tagged now (%d tag tasks waiting)",
                document_id,
                len(self._tag_tasks),
            )
            return
        task = asyncio.create_task(
            self._tag_parts(document_id, org_id, parts),
            name=f"knowledge-tags-{document_id}",
        )
        self._tag_tasks.add(task)
        task.add_done_callback(self._tag_tasks.discard)

    async def _tag_parts(
        self, document_id: UUID, org_id: UUID, parts: list[str]
    ) -> None:
        async with self._tag_slots:
            try:
                await tagger.tag_document_parts(
                    self._session_factory, org_id, document_id, parts
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning(
                    "knowledge: tags for document %s failed (%s)",
                    document_id,
                    type(exc).__name__,
                )

    async def _store(
        self,
        document_id: UUID,
        attempt: int,
        org_id: UUID,
        cut: CutFile,
    ) -> bool:
        """Writes the pieces and marks the document ready. False when the
        document was deleted or taken over by a newer claim meanwhile.

        Two transactions. The first, short, checks the caps under the
        workspace's knowledge lock and the global one, and takes the file's
        room (``stored_bytes``). The second writes the pieces, which takes
        long for a long file, with only the document's row locked: uploads
        and the plan sync wait on the workspace's lock. Search sees the
        pieces when it commits, all at once."""
        mine = (
            select(KnowledgeDocument)
            .where(
                KnowledgeDocument.id == document_id,
                KnowledgeDocument.status == "processing",
                KnowledgeDocument.attempts == attempt,
            )
            .with_for_update()
        )
        async with self._session_factory() as db:
            await knowledge_lock(db, org_id)
            doc = (await db.execute(mine)).scalar_one_or_none()
            if doc is None:
                # Deleted, or taken over by a newer claim, while it was read.
                await db.rollback()
                return False
            limits = await knowledge_limits(db, org_id)
            if limits is None:
                await db.rollback()
                raise _Held
            held = (
                await db.execute(
                    select(func.count())
                    .select_from(KnowledgePiece)
                    .where(
                        KnowledgePiece.organization_id == org_id,
                        KnowledgePiece.document_id != document_id,
                    )
                )
            ).scalar_one()
            if held + cut.count > limits.max_pieces:
                # Before the rollback, which empties ``limits``.
                refused = FileRefused(_too_many(limits, held))
                await db.rollback()
                raise refused
            # Live data only: the new pieces with their vectors (counted
            # whether or not an embedding API is set up yet), this
            # document's earlier pieces left out since they are replaced.
            # One global lock, so two workspaces never both take the last
            # room.
            await key_lock(db, "knowledge:global-cap")
            if await storage_full(
                db, adding=cut.stored_bytes, excluding_document=document_id
            ):
                await db.rollback()
                raise FileRefused(STORAGE_FULL)
            before = doc.stored_bytes
            doc.stored_bytes = cut.stored_bytes
            await db.commit()
        try:
            stored = await self._write_pieces(mine, document_id, org_id, cut)
        except BaseException:
            # Its earlier pieces, if any, are still there: so is their room.
            # Only while it is still being read: a stop can come after the
            # write was committed, and the new pieces then keep their room.
            async with self._session_factory() as db:
                await db.execute(
                    update(KnowledgeDocument)
                    .where(
                        KnowledgeDocument.id == document_id,
                        KnowledgeDocument.status == "processing",
                        KnowledgeDocument.attempts == attempt,
                    )
                    .values(stored_bytes=before)
                )
                await db.commit()
            raise
        if stored:
            logger.info(
                "knowledge: document %s ready, %d pieces", document_id, cut.count
            )
        return stored

    async def _write_pieces(
        self, mine: Select, document_id: UUID, org_id: UUID, cut: CutFile
    ) -> bool:
        async with self._session_factory() as db:
            doc = (await db.execute(mine)).scalar_one_or_none()
            if doc is None:
                await db.rollback()
                return False
            await db.execute(
                delete(KnowledgePiece).where(KnowledgePiece.document_id == document_id)
            )
            # A few at a time from the file, off the event loop: a long file
            # is never held whole.
            ids = {"document_id": document_id, "organization_id": org_id}
            # Never closed by hand: a stop can come while the thread still
            # reads, and closing it then hides the stop behind an error.
            batches = _piece_rows(cut.pieces_path, ids)
            while rows := await asyncio.to_thread(next, batches, None):
                await db.execute(_INSERT_PIECES, rows)
            doc.status = "ready"
            doc.piece_count = cut.count
            doc.error = None
            doc.claimed_at = None
            doc.updated_at = datetime.now(timezone.utc)
            await db.commit()
        return True


@contextmanager
def _storage_errors() -> Iterator[None]:
    """A failure of the bucket or the disk during a read, as what it means
    for the document."""
    try:
        yield
    except ValueError:
        raise FileRefused(_SPENT)
    except ClientError as exc:
        code = str(exc.response.get("Error", {}).get("Code", ""))
        if code in _GONE:
            raise FileRefused(_GONE_REASON) from exc
        if code in _DENIED:
            raise
        raise _Unavailable(f"bucket ({code or 'error'})") from exc
    except (BotoCoreError, OSError) as exc:
        if isinstance(exc, OSError) and exc.errno in _DISK_ERRORS:
            # This server's disk: the file waits, like for the bucket.
            logger.error("knowledge: the disk cannot take a file: %s", exc)
            raise _Unavailable("disk") from exc
        raise _Unavailable(f"bucket ({type(exc).__name__})") from exc


def sweep_folders() -> None:
    """Delete the folders of reads whose process was killed: older than any
    read may take."""
    for folder in Path(gettempdir()).glob(f"{_FOLDER}*"):
        try:
            # The file inside too: a slow download still writes to it.
            last = max(p.stat().st_mtime for p in (folder, *folder.iterdir()))
            if time.time() - last > LEASE.total_seconds():
                shutil.rmtree(folder, ignore_errors=True)
        except OSError:
            continue


@dataclass(frozen=True)
class DecodedFile:
    """A stored file's text, in a JSON file (``decode``) of its folder, which
    is deleted with it."""

    path: str
    formulas_without_value: int = 0
    # The stored file itself, in the same folder.
    source: str = ""
    # A PDF's pages with text.
    pages: tuple[int, ...] = ()
    # The stored file is large, so its reader holds ``large_file_slot``.
    large: bool = False


@dataclass(frozen=True)
class CutFile:
    """What ``cut`` made of a decoded file."""

    pieces_path: str
    count: int
    stored_bytes: int
    # The tag parts, or none when there are more than asked for.
    parts: list[str]
    part_count: int


@asynccontextmanager
async def read_stored_file(
    s3: S3MailClient, key: str, size: int, content_type: str
) -> AsyncIterator[DecodedFile]:
    """The text of a stored knowledge file. The file goes to disk and is read
    there, so its size costs no memory. ``ValueError`` when storage holds
    another size, ``FileRefused`` when it cannot be read. Used by the worker,
    the whole-file tag search and the tag backfill."""
    disk = shutil.disk_usage(gettempdir())
    large = size > LARGE_FILE_BYTES
    if disk.free < size + (min(_DISK_KEPT_FREE, disk.total // 20) if large else 0):
        raise OSError(errno.ENOSPC, "not enough disk space to read the file")
    with TemporaryDirectory(prefix=_FOLDER) as folder:
        path = f"{folder}/file"
        await s3.fetch_file(key, path, size=size)
        if not await asyncio.to_thread(file_matches_type, path, content_type):
            raise FileRefused(_DAMAGED)
        yield replace(await decode_file(content_type, path), large=large)


async def decode_file(content_type: str, path: str) -> DecodedFile:
    """The file's text, written next to it by a credential-free child process
    (``decode``). ``FileRefused`` with a reason for the customer when it
    cannot be read."""
    out = f"{path}.json"
    result = await _run_child("decode", content_type, path, out, file=path)
    return DecodedFile(
        out,
        source=path,
        formulas_without_value=result.get("formulas_without_value", 0),
        pages=tuple(result.get("pages", ())),
    )


async def cut_file(
    decoded: DecodedFile,
    *,
    name: str,
    max_pieces: int | None = None,
    tables: dict[int, list[dict]] | None = None,
    tags: str | None = None,
    max_parts: int = 1,
    wait_s: float | None = None,
) -> CutFile:
    """``cut`` in a child process: the pieces, when ``max_pieces`` is given,
    and the tag parts, when ``tags`` is. ``tables``: the blocks of a PDF's
    pages with tables, in place of the pages' own. A small file can hold a large text (a
    packed spreadsheet), cut with a large file's memory: it takes
    ``large_file_slot`` here (``TimeoutError`` past ``wait_s``)."""
    pieces = f"{decoded.path}.pieces"
    tables_path = f"{decoded.path}.tables" if tables else None
    if tables_path:
        await asyncio.to_thread(Path(tables_path).write_text, json.dumps(tables))
    job = Job(
        name=name,
        tables_path=tables_path,
        pieces_path=None if max_pieces is None else pieces,
        max_pieces=max_pieces,
        tags=tags,
        max_parts=max_parts,
    )
    # A large file's reader holds the slot already: taking it again would hang.
    text_bytes = 0 if decoded.large else os.path.getsize(decoded.path)
    async with large_file_slot(text_bytes, wait_s):
        try:
            result = await _run_child(
                "cut", decoded.path, file=decoded.path, stdin=job.dump()
            )
        except _ChildDied:
            if max_pieces is None:
                # Only the tag parts were asked for, and the text was read.
                raise PartsNotMade("the tag parts could not be made") from None
            raise
    if error := result.get("tags_error"):
        logger.warning("knowledge: tag parts not made (%s)", error)
        if max_pieces is None:
            if error == "MemoryError":
                raise PartsNotMade("the tag parts could not be made")
            raise RuntimeError(f"tag parts: {error}")
    return CutFile(
        pieces_path=pieces,
        count=result.get("pieces", 0),
        stored_bytes=result.get("bytes", 0),
        parts=result["parts"],
        part_count=result["part_count"],
    )


async def _run_child(module: str, *args: str, file: str, stdin: bytes = b"") -> dict:
    try:
        out = await run_isolated(
            f"hailhq.core.knowledge.{module}",
            *args,
            stdin=stdin,
            timeout_s=cpu_seconds(os.path.getsize(file)) + _CHILD_WAIT_SECONDS,
            max_output=_MAX_CHILD_OUTPUT,
        )
    except TimeoutError:
        raise ReadTooSlow("reading the file took too long") from None
    except ValueError:
        raise _ChildDied("the file could not be read") from None
    result = await asyncio.to_thread(json.loads, out)
    if "disk" in result:
        raise OSError(result["disk"], "the disk is full")
    if "error" in result:
        raise FileRefused(str(result["error"])[:300])
    return result


_INSERT_PIECES = text("""
    INSERT INTO knowledge_pieces
        (document_id, organization_id, ordinal, text, page, csv_row, terms)
    VALUES
        (:document_id, :organization_id, :ordinal, :text, :page, :csv_row,
         array_to_tsvector(CAST(:terms AS text[])))
    """)

# Only where the piece still lacks a vector of this model (another worker
# may have written it meanwhile); a deleted piece updates nothing.
_SET_EMBEDDING = text("""
    UPDATE knowledge_pieces
    SET embedding = CAST(:embedding AS halfvec), embedding_model = :model,
        embedding_refused = NULL, embedding_refused_at = NULL
    WHERE id = :id AND embedding_model IS DISTINCT FROM :model
    """)


def _piece_rows(path: str, ids: dict[str, UUID]) -> Generator[list[dict]]:
    """The pieces in the file ``cut`` wrote, ``_INSERT_BATCH`` at a time, each
    with ``ids``."""
    with open(path, encoding="utf-8") as file:
        numbered = enumerate(file)
        while batch := list(islice(numbered, _INSERT_BATCH)):
            yield [{**ids, "ordinal": i, **json.loads(line)} for i, line in batch]


async def _check_released(
    db: AsyncSession, document_id: UUID, row, limits: OrganizationKnowledge
) -> None:
    """A file added while the knowledge base was off was checked against
    the smallest plan's limits (``access.held_limits``); a workspace turned
    on with smaller ones (a staff or self-hosted row) keeps its files in
    the order they were added, as far as its limits go, and the rest are
    refused with the limit they pass (``FileRefused``)."""
    limit = file_limit(limits, row.content_type)
    if row.size_bytes > limit:
        raise FileRefused(
            f"the file is larger than the workspace's limit of "
            f"{limit // (1024 * 1024)} MB a file{ask_for_more(limits)}"
        )
    before = (
        await db.execute(
            select(
                func.count(), func.coalesce(func.sum(KnowledgeDocument.size_bytes), 0)
            )
            .select_from(KnowledgeDocument)
            .where(
                KnowledgeDocument.organization_id == row.organization_id,
                tuple_(KnowledgeDocument.created_at, KnowledgeDocument.id)
                <= tuple_(literal(row.created_at), literal(document_id)),
            )
        )
    ).one()
    count, total = int(before[0]), int(before[1])
    if count > limits.max_documents:
        raise FileRefused(documents_full_detail(limits))
    if limits.max_total_bytes is not None and total > limits.max_total_bytes:
        raise FileRefused(WORKSPACE_FULL)


def _too_many(limits: OrganizationKnowledge, held: int = 0) -> str:
    limit, more = limits.max_pieces, ask_for_more(limits)
    if held:
        return (
            f"the workspace holds {held} pieces and this file would pass its "
            f"limit of {limit}{more}"
        )
    return f"the file gives more than {limit} pieces, the workspace's limit" f"{more}"
