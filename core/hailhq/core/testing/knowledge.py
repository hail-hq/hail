"""Test helpers for the knowledge base: a fake embedder, a sample
document and a document row. The hosted embedding API is never called in
tests."""

from __future__ import annotations

import hashlib
import uuid
from io import BytesIO
from zipfile import ZIP_DEFLATED, ZipFile

import numpy as np
from hailhq.core.knowledge.embed import DIMS, EmbeddingUnavailable
from hailhq.core.knowledge.text import terms
from hailhq.core.models import FileUpload, KnowledgeDocument, KnowledgePiece
from sqlalchemy.ext.asyncio import AsyncSession


async def add_document_row(
    session: AsyncSession, organization_id: uuid.UUID, status: str = "ready"
) -> KnowledgeDocument:
    """A knowledge document row (and its upload) in ``status``, flushed.
    A ``ready`` one gets a piece to answer from."""
    upload = FileUpload(
        id=uuid.uuid4(),
        organization_id=organization_id,
        purpose="knowledge_document",
        filename="faq.md",
        content_type="text/markdown",
        s3_key=f"knowledge/{organization_id}/{uuid.uuid4()}",
        size_bytes=1,
    )
    session.add(upload)
    await session.flush()
    doc = KnowledgeDocument(
        organization_id=organization_id,
        file_upload_id=upload.id,
        name="faq.md",
        content_type="text/markdown",
        size_bytes=1,
        status=status,
    )
    session.add(doc)
    await session.flush()
    if status == "ready":
        session.add(
            KnowledgePiece(
                document_id=doc.id,
                organization_id=organization_id,
                ordinal=0,
                text="Opening hours: nine to five.",
                terms="opening hours",
            )
        )
        await session.flush()
    return doc


class FakeEmbedder:
    """Bag of words hashed into ``DIMS`` buckets: texts sharing words point
    the same way. Same interface as ``embed.Embedder``. ``fail`` makes
    every request raise ``EmbeddingUnavailable``; a request with a text
    holding ``refuse`` is refused like an HTTP 400; ``calls`` counts
    requests."""

    def __init__(self, model: str = "fake-embedding") -> None:
        self.model = model
        self.fail = False
        self.refuse: str | None = None
        self.calls = 0

    def one(self, text: str) -> np.ndarray:
        vector = np.zeros(DIMS, dtype=np.float32)
        for word in terms(text):
            bucket = int.from_bytes(hashlib.sha256(word.encode()).digest()[:4], "big")
            vector[bucket % DIMS] += 1.0
        norm = np.linalg.norm(vector)
        return vector / norm if norm else vector

    def _check(self) -> None:
        self.calls += 1
        if self.fail:
            raise EmbeddingUnavailable("HTTP 503")

    async def embed_query(self, text: str, *, timeout: float = 0) -> np.ndarray:
        self._check()
        return self.one(text)

    async def embed(self, texts: list[str], *, timeout: float = 0) -> np.ndarray:
        self._check()
        if self.refuse is not None and any(self.refuse in t for t in texts):
            raise EmbeddingUnavailable("HTTP 400", refused=True)
        if not texts:
            return np.zeros((0, DIMS), dtype=np.float32)
        return np.stack([self.one(t) for t in texts])


# An invented product manual (no real company or product).
NORTHGATE_MANUAL = """# Northgate Solar NS-5000 hybrid inverter

## Installation
Mount the NS-5000 on a vertical wall away from direct sunlight. Keep 30 cm
of free space on every side for cooling. Use the wall bracket NS-WB-02.

## Error codes
E-204 means the grid voltage is out of range. Check the AC breaker and wait
five minutes; the inverter reconnects by itself. E-310 means the battery
temperature is too high.

## Battery
The NS-BAT-48V-100 battery stores 4.8 kWh. Charge it fully before first use.

## Warranty
The inverter has a ten year warranty from the date of purchase. Register
the serial number within 90 days.
"""


def make_test_zip(parts: dict[str, str]) -> bytes:
    buffer = BytesIO()
    with ZipFile(buffer, "w", ZIP_DEFLATED) as archive:
        for name, contents in parts.items():
            archive.writestr(name, contents)
    return buffer.getvalue()


def make_knowledge_xlsx(*, manifest_prefix: str = "") -> bytes:
    """An XLSX package with one empty worksheet."""
    package = "http://schemas.openxmlformats.org/package/2006"
    office = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
    sheet = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
    mime = "application/vnd.openxmlformats-officedocument.spreadsheetml"
    return make_test_zip(
        {
            "[Content_Types].xml": (
                f'{manifest_prefix}<Types xmlns="{package}/content-types">'
                '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
                f'<Override PartName="/xl/workbook.xml" ContentType="{mime}.sheet.main+xml"/>'
                f'<Override PartName="/xl/worksheets/sheet1.xml" ContentType="{mime}.worksheet+xml"/>'
                "</Types>"
            ),
            "_rels/.rels": (
                f'<Relationships xmlns="{package}/relationships">'
                f'<Relationship Id="rId1" Type="{office}/officeDocument" Target="xl/workbook.xml"/>'
                "</Relationships>"
            ),
            "xl/workbook.xml": (
                f'<workbook xmlns="{sheet}" xmlns:r="{office}">'
                '<sheets><sheet name="Parts" sheetId="1" r:id="rId1"/></sheets>'
                "</workbook>"
            ),
            "xl/_rels/workbook.xml.rels": (
                f'<Relationships xmlns="{package}/relationships">'
                f'<Relationship Id="rId1" Type="{office}/worksheet" Target="worksheets/sheet1.xml"/>'
                "</Relationships>"
            ),
            "xl/worksheets/sheet1.xml": (
                f'<worksheet xmlns="{sheet}"><sheetData/></worksheet>'
            ),
        }
    )
