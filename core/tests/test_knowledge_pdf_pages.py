"""PDF pages read by a model at upload (``knowledge.pdf_pages``): the number
check, the page cutter, and the worker with a fake model."""

from __future__ import annotations

import base64
import json
import uuid
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pypdfium2 as pdfium
import pytest
from hailhq.core.config import settings
from hailhq.core.isolated_process import run_isolated
from hailhq.core.knowledge import decode, pdf_pages
from hailhq.core.knowledge.decode import PAGES, split_pages
from hailhq.core.knowledge.ingest import KnowledgeIngestWorker
from hailhq.core.models import AgentSendLog, KnowledgeDocument, KnowledgePiece
from hailhq.core.providers.llm import document_reader
from sqlalchemy import func, select

from .test_knowledge_decode import make_pdf
from .test_knowledge_ingest import FakeEmbedder, FakeS3, add_document

PAGE = (
    "Inverter data AC output Parameter NG-K6000-LV NG-K8000-LV "
    "Rated power 6000 W 8000 W Max. output current 9,7 A 12,9 A"
)
TABLE = """# AC output
| Parameter | NG-K6000-LV | NG-K8000-LV |
|---|---|---|
| Rated power | 6000 W | 8000 W |
| Max. output current | 9,7 A | 12,9 A |"""
ANSWER = "Inverter data\n" + TABLE


def test_a_faithful_table_passes() -> None:
    assert pdf_pages.numbers_match(ANSWER, PAGE)


def test_a_made_up_number_fails() -> None:
    assert not pdf_pages.numbers_match(ANSWER.replace("12,9 A", "12,8 A"), PAGE)


def test_a_changed_format_fails() -> None:
    assert not pdf_pages.numbers_match(ANSWER.replace("12,9 A", "12.9 A"), PAGE)


def test_a_dropped_row_fails() -> None:
    dropped = "\n".join(
        line for line in ANSWER.splitlines() if not line.startswith("| Max.")
    )
    assert not pdf_pages.numbers_match(dropped, PAGE)


def test_a_figure_under_another_model_fails() -> None:
    swapped = ANSWER.replace("| 9,7 A | 12,9 A |", "| 12,9 A | 9,7 A |")
    assert not pdf_pages.numbers_match(swapped, PAGE)


def test_a_merged_cell_may_be_repeated() -> None:
    page = PAGE + " Rated voltage 400 / 230 V"
    answer = ANSWER + "\n| Rated voltage | 400 / 230 V | 400 / 230 V |"
    assert pdf_pages.numbers_match(answer, page)


def test_text_that_runs_down_the_columns_fails() -> None:
    page = "Parameter Rated power Max. output current NG-K6000-LV 6000 W 9,7 A NG-K8000-LV 8000 W 12,9 A"
    assert not pdf_pages.numbers_match(ANSWER.replace("Inverter data\n", ""), page)


def test_a_carried_header_is_not_checked() -> None:
    header = "| Parameter | NG-K6000-LV | NG-K8000-LV |"
    page = "Weight 24 kg 27 kg"
    answer = f"{header}\n|---|---|---|\n| Weight | 24 kg | 27 kg |"
    assert pdf_pages.numbers_match(answer, page, header)
    assert not pdf_pages.numbers_match(answer, page)


def test_a_dropped_sentence_fails() -> None:
    page = "Keep the unit dry. Install it indoors only."
    assert pdf_pages.words_match(page, page)
    assert not pdf_pages.words_match("Keep the unit dry.", page)


def test_a_reworded_line_fails() -> None:
    assert not pdf_pages.words_match(
        ANSWER.replace("Rated power", "Nominal power"), PAGE
    )


def test_a_faithful_table_passes_the_word_check() -> None:
    assert pdf_pages.words_match(ANSWER, PAGE)
    header = "| Parameter | NG-K6000-LV | NG-K8000-LV |"
    answer = f"{header}\n|---|---|---|\n| Weight | 24 kg | 27 kg |"
    assert pdf_pages.words_match(answer, "Weight 24 kg 27 kg", header)


def test_a_running_header_and_footer_keep_the_table_edges() -> None:
    table = {"t": "| a | b |\n|---|---|", "tb": True, "h": False}
    blocks = [
        {"t": "Data sheet", "h": False},
        table,
        {"t": "Page 2", "h": False},
    ]
    assert pdf_pages._tables(blocks) == (table, table)
    heading = {"t": "DC input", "h": True}
    assert pdf_pages._tables([heading, table]) == (None, table)


def page_count(data: bytes) -> int:
    with pdfium.PdfDocument(data) as pdf:
        return len(pdf)


def test_pages_are_cut_one_per_pdf() -> None:
    raw = make_pdf(["One page.", "Two page.", "Three page."])
    pages = split_pages(raw, [2, 0, 7])
    assert [page_count(p) for p in pages[:2]] == [1, 1]
    assert pages[2] is None


def test_a_large_page_is_not_cut(monkeypatch) -> None:
    monkeypatch.setattr(decode, "MAX_PAGE_BYTES", 10)
    assert split_pages(make_pdf(["One page."]), [0]) == [None]


async def test_pages_are_cut_in_a_child_process() -> None:
    raw = make_pdf(["One page.", "Two page."])
    out = await run_isolated(
        "hailhq.core.knowledge.decode",
        PAGES,
        "0,1",
        stdin=raw,
        timeout_s=30,
        max_output=1024 * 1024,
    )
    pages = [base64.b64decode(p) for p in json.loads(out)["pages"]]
    assert [page_count(p) for p in pages] == [1, 1]


class FakeReader:
    """``read_text`` with an answer per page and per header given."""

    def __init__(self, answers: dict) -> None:
        self.answers = answers
        self.calls: list[tuple[int, bool]] = []
        self.prompts: list[str] = []

    async def __call__(self, *, prompt, pdf, **kwargs):
        assert page_count(pdf) == 1
        self.prompts.append(prompt)
        # The note before the page's text layer: the page's words never
        # set the page number or the header row.
        note = prompt.split("\n\n", 1)[0]
        page = int(note.split("page ", 1)[1].split(".", 1)[0])
        carried = "header row" in note
        self.calls.append((page, carried))
        answer = self.answers.get((page, carried))
        return None if answer is None else {"markdown": answer}


@pytest.fixture()
def worker(session_factory) -> tuple[KnowledgeIngestWorker, FakeS3]:
    s3 = FakeS3()

    @asynccontextmanager
    async def scope():
        async with session_factory() as session:
            yield session

    fake = FakeEmbedder()
    return (
        KnowledgeIngestWorker(
            session_factory=scope, s3_factory=lambda: s3, embedder=lambda: fake
        ),
        s3,
    )


def use_reader(monkeypatch, answers: dict) -> FakeReader:
    reader = FakeReader(answers)
    monkeypatch.setattr(pdf_pages, "read_text", reader)
    monkeypatch.setattr(pdf_pages, "text_reader_configured", lambda: True)
    return reader


async def texts_of(session, doc_id: uuid.UUID) -> list[str]:
    session.expire_all()
    rows = await session.execute(
        select(KnowledgePiece.text)
        .where(KnowledgePiece.document_id == doc_id)
        .order_by(KnowledgePiece.ordinal)
    )
    return list(rows.scalars())


async def pages_counted(session, org: uuid.UUID) -> int:
    return (
        await session.execute(
            select(func.count()).where(
                AgentSendLog.organization_id == org,
                AgentSendLog.channel == pdf_pages.PAGE_CHANNEL,
            )
        )
    ).scalar_one()


async def test_a_read_page_keeps_its_table(async_session, worker, monkeypatch) -> None:
    run, s3 = worker
    reader = use_reader(monkeypatch, {(1, False): ANSWER})
    org = uuid.uuid4()
    doc_id = await add_document(
        async_session, s3, org, make_pdf([PAGE]), "application/pdf"
    )
    assert await run.tick() == 1
    doc = await async_session.get(KnowledgeDocument, doc_id)
    await async_session.refresh(doc)
    assert doc.status == "ready"
    texts = await texts_of(async_session, doc_id)
    assert any("| Max. output current | 9,7 A | 12,9 A |" in t for t in texts)
    assert reader.calls == [(1, False)]
    assert await pages_counted(async_session, org) == 1


async def test_the_page_text_goes_with_the_page(
    async_session, worker, monkeypatch
) -> None:
    """The model copies the page's text layer, so words drawn inside a
    picture (not in the text) stay out of its answer."""
    run, s3 = worker
    reader = use_reader(monkeypatch, {(1, False): ANSWER})
    org = uuid.uuid4()
    await add_document(async_session, s3, org, make_pdf([PAGE]), "application/pdf")
    assert await run.tick() == 1
    assert len(reader.prompts) == 1
    assert all(line in reader.prompts[0] for line in PAGE.splitlines())


async def test_a_page_with_too_much_text_is_not_sent(
    async_session, worker, monkeypatch
) -> None:
    run, s3 = worker
    reader = use_reader(monkeypatch, {(1, False): ANSWER})
    monkeypatch.setattr(pdf_pages, "MAX_PAGE_TEXT", len(PAGE) - 1)
    org = uuid.uuid4()
    doc_id = await add_document(
        async_session, s3, org, make_pdf([PAGE]), "application/pdf"
    )
    assert await run.tick() == 1
    assert await texts_of(async_session, doc_id) == [PAGE]
    assert reader.calls == []
    assert await pages_counted(async_session, org) == 0


async def test_a_page_that_fails_the_check_keeps_its_text(
    async_session, worker, monkeypatch
) -> None:
    run, s3 = worker
    use_reader(monkeypatch, {(1, False): ANSWER.replace("12,9", "12,8")})
    org = uuid.uuid4()
    doc_id = await add_document(
        async_session, s3, org, make_pdf([PAGE]), "application/pdf"
    )
    assert await run.tick() == 1
    texts = await texts_of(async_session, doc_id)
    assert texts == [PAGE]


async def test_without_a_model_nothing_is_sent(
    async_session, worker, monkeypatch
) -> None:
    run, s3 = worker
    reader = use_reader(monkeypatch, {(1, False): ANSWER})
    monkeypatch.setattr(pdf_pages, "text_reader_configured", lambda: False)
    org = uuid.uuid4()
    doc_id = await add_document(
        async_session, s3, org, make_pdf([PAGE]), "application/pdf"
    )
    assert await run.tick() == 1
    assert await texts_of(async_session, doc_id) == [PAGE]
    assert reader.calls == []
    assert await pages_counted(async_session, org) == 0


async def test_a_failed_call_still_counts(async_session, worker, monkeypatch) -> None:
    run, s3 = worker
    use_reader(monkeypatch, {})
    org = uuid.uuid4()
    doc_id = await add_document(
        async_session, s3, org, make_pdf([PAGE]), "application/pdf"
    )
    assert await run.tick() == 1
    assert await texts_of(async_session, doc_id) == [PAGE]
    # The call was sent: it counts.
    assert await pages_counted(async_session, org) == 1


async def test_the_day_count_stops_the_reads(
    async_session, worker, monkeypatch
) -> None:
    run, s3 = worker
    reader = use_reader(monkeypatch, {(1, False): ANSWER})
    monkeypatch.setattr(pdf_pages, "DAILY_PAGE_READS", 0)
    org = uuid.uuid4()
    doc_id = await add_document(
        async_session, s3, org, make_pdf([PAGE]), "application/pdf"
    )
    assert await run.tick() == 1
    assert await texts_of(async_session, doc_id) == [PAGE]
    assert reader.calls == []


async def test_a_table_on_the_next_page_keeps_its_column_names(
    async_session, worker, monkeypatch
) -> None:
    run, s3 = worker
    second = "Weight 24 kg 27 kg"
    header = "| Parameter | NG-K6000-LV | NG-K8000-LV |"
    reader = use_reader(
        monkeypatch,
        {
            (1, False): ANSWER,
            # Read alone, its first row looks like a header.
            (2, False): "| Weight | 24 kg | 27 kg |\n|---|---|---|",
            (2, True): f"{header}\n|---|---|---|\n| Weight | 24 kg | 27 kg |",
        },
    )
    org = uuid.uuid4()
    doc_id = await add_document(
        async_session, s3, org, make_pdf([PAGE, second]), "application/pdf"
    )
    assert await run.tick() == 1
    piece = next(t for t in await texts_of(async_session, doc_id) if "Weight" in t)
    lines = piece.splitlines()
    assert "| Weight | 24 kg | 27 kg |" in lines
    assert lines.index(header) < lines.index("| Weight | 24 kg | 27 kg |")
    assert sorted(reader.calls) == [(1, False), (2, False), (2, True)]
    assert await pages_counted(async_session, org) == 3


async def test_the_page_goes_before_the_prompt(monkeypatch) -> None:
    sent: dict = {}

    async def create(**kwargs):
        sent.update(kwargs)
        text = SimpleNamespace(type="text", text='{"markdown": "x"}')
        return SimpleNamespace(stop_reason="end_turn", content=[text])

    client = SimpleNamespace(messages=SimpleNamespace(create=create))
    monkeypatch.setattr(document_reader, "_get_client", lambda: client)
    monkeypatch.setattr(settings, "anthropic_backup_model", "claude-haiku-5-5")
    monkeypatch.setattr(settings, "anthropic_api_key", "key")
    page = make_pdf(["One page."])
    answer = await document_reader.read_text(
        prompt="This is page 1.", schema={}, timeout_s=5, pdf=page
    )
    assert answer == {"markdown": "x"}
    content = sent["messages"][0]["content"]
    assert content[0]["type"] == "document"
    assert base64.b64decode(content[0]["source"]["data"]) == page
    assert content[1] == {"type": "text", "text": "This is page 1."}


def test_a_cell_merged_down_the_column_passes() -> None:
    page = "Battery Voltage Capacity Pack A 48 V 5 kWh Pack B 10 kWh"
    answer = (
        "| Battery | Voltage | Capacity |\n|---|---|---|\n"
        "| Pack A | 48 V | 5 kWh |\n| Pack B | 48 V | 10 kWh |"
    )
    assert pdf_pages.numbers_match(answer, page)
    swapped = (
        "| Battery | Voltage | Capacity |\n|---|---|---|\n"
        "| Pack A | 48 V | 10 kWh |\n| Pack B | 48 V | 5 kWh |"
    )
    assert not pdf_pages.numbers_match(swapped, page)


async def test_a_stopping_worker_reads_no_more_pages(
    async_session, worker, monkeypatch
) -> None:
    run, s3 = worker
    reader = use_reader(monkeypatch, {(1, False): ANSWER})
    org = uuid.uuid4()
    doc_id = await add_document(
        async_session, s3, org, make_pdf([PAGE]), "application/pdf"
    )
    run._stop.set()
    await run._ingest(doc_id, 1)
    assert reader.calls == []
    assert await pages_counted(async_session, org) == 0
