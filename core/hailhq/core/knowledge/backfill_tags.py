"""Tag the knowledge files that were read before automatic tags existed.

Goes through ``ready`` documents with no tag row at all, in workspaces with
the knowledge base on. For each it fetches and decodes the file and runs
only the tagging step (``tagger.tag_document``): it does not rewrite pieces,
so no new embeddings. Types a person set are skipped by the write. Safe to
run again: a file where Hail found nothing is tried again. Each file counts
toward its workspace's daily tagging count.

On the VM, from the deploy directory (where ``docker-compose.prod.yml`` is)::

    docker compose -f docker-compose.yml -f docker-compose.prod.yml \\
      run --rm api python -m hailhq.core.knowledge.backfill_tags

``--dry-run`` lists how many files it would tag, per workspace, and stops.
Prints ids and counts only.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from collections import Counter

from hailhq.core.config import settings
from hailhq.core.db import session_scope
from hailhq.core.knowledge.ingest import decode_file
from hailhq.core.knowledge.tagger import tag_document, tagging_configured
from hailhq.core.models import (
    FileUpload,
    KnowledgeDocument,
    KnowledgeDocumentTag,
    OrganizationKnowledge,
)
from hailhq.core.s3_mail import S3MailClient
from sqlalchemy import select

__all__ = ["backfill", "untagged_documents"]


def untagged_documents():
    """Ready documents with no tag row, in workspaces with the knowledge
    base on, oldest first."""
    has_tags = (
        select(KnowledgeDocumentTag.id)
        .where(
            KnowledgeDocumentTag.organization_id == KnowledgeDocument.organization_id,
            KnowledgeDocumentTag.document_id == KnowledgeDocument.id,
        )
        .exists()
    )
    return (
        select(
            KnowledgeDocument.id,
            KnowledgeDocument.organization_id,
            KnowledgeDocument.name,
            KnowledgeDocument.content_type,
            FileUpload.s3_key,
            FileUpload.size_bytes,
        )
        .join(FileUpload, FileUpload.id == KnowledgeDocument.file_upload_id)
        .where(
            KnowledgeDocument.status == "ready",
            KnowledgeDocument.organization_id.in_(
                select(OrganizationKnowledge.organization_id)
            ),
            ~has_tags,
        )
        .order_by(KnowledgeDocument.created_at, KnowledgeDocument.id)
    )


async def backfill(store: S3MailClient, *, dry_run: bool = False) -> Counter:
    """Tag every untagged document; returns counts by outcome."""
    async with session_scope() as db:
        rows = (await db.execute(untagged_documents())).all()
    outcome: Counter = Counter()
    if dry_run:
        for org, count in Counter(r.organization_id for r in rows).items():
            print(f"workspace {org}: {count} file(s) to tag")
        outcome["to_tag"] = len(rows)
        return outcome
    for row in rows:
        try:
            data = await store.fetch_raw(row.s3_key, max_bytes=row.size_bytes)
            decoded = await decode_file(row.content_type, data)
            del data
            written = await tag_document(
                session_scope, row.organization_id, row.id, row.name, decoded
            )
        except Exception as exc:
            print(f"document {row.id}: not tagged ({type(exc).__name__})")
            outcome["failed"] += 1
            continue
        if written is None:
            print(f"document {row.id}: not tagged (model or daily count)")
            outcome["skipped"] += 1
        else:
            print(
                f"document {row.id}: {written.get('brand', 0)} brand(s), "
                f"{written.get('serial_id', 0)} serial ID(s)"
            )
            outcome["tagged"] += 1
    return outcome


def main() -> None:
    parser = argparse.ArgumentParser(
        prog="python -m hailhq.core.knowledge.backfill_tags"
    )
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    if not settings.hail_mail_bucket:
        sys.exit("HAIL_MAIL_BUCKET is not set: the files cannot be read")
    if not args.dry_run and not tagging_configured():
        sys.exit("ANTHROPIC_BACKUP_MODEL or its key is not set: nothing can be tagged")
    store = S3MailClient(bucket=settings.hail_mail_bucket)
    outcome = asyncio.run(backfill(store, dry_run=args.dry_run))
    print(
        ", ".join(f"{k}: {v}" for k, v in sorted(outcome.items())) or "nothing to tag"
    )


if __name__ == "__main__":
    main()
