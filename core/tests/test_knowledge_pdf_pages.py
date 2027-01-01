"""Tables in PDF pages, found by a model at upload (``knowledge.pdf_pages``):
the page cutter, and the worker with a fake model."""

from __future__ import annotations

import asyncio
import base64
import io
import json
import uuid
from contextlib import asynccontextmanager
from dataclasses import replace
from types import SimpleNamespace

import pypdfium2 as pdfium
import pytest
from hailhq.core import isolated_process
from hailhq.core.config import settings
from hailhq.core.isolated_process import run_isolated
from hailhq.core.knowledge import decode, ingest, pdf_pages
from hailhq.core.knowledge.cut import with_tables
from hailhq.core.knowledge.decode import PAGES, split_pages
from hailhq.core.knowledge.ingest import KnowledgeIngestWorker
from hailhq.core.knowledge.pdf_tables import Piece, joined
from hailhq.core.models import (
    AgentSendLog,
    KnowledgeDocument,
    KnowledgePiece,
    OrganizationKnowledge,
)
from hailhq.core.providers.llm import document_reader
from sqlalchemy import func, select

from .test_knowledge_decode import make_pdf
from .test_knowledge_ingest import FakeEmbedder, FakeS3, add_document

X = (72, 220, 340, 460)


def placed(cells: list[tuple[float, float, str]]) -> str:
    """A ``make_pdf`` line that prints each (x, y, text) at its place, from
    the page's bottom left corner."""
    line, x, y = "", 72.0, 720.0
    for to_x, to_y, text in cells:
        line += f") Tj {to_x - x} {to_y - y} Td ({text}"
        x, y = to_x, to_y
    return line


def grid(rows: list[str], y: float = 700) -> list[tuple[float, float, str]]:
    return [
        (X[n], y - 20 * i, text)
        for i, row in enumerate(rows)
        for n, text in enumerate(row.split("|"))
        if text
    ]


ROWS = [
    "Parameter|K6000|K8000",
    "Rated power|6000 W|8000 W",
    "Max. current|9,7 A|12,9 A",
]
PAGE = placed([(72, 740, "Inverter data"), *grid(ROWS), (72, 600, "Keep it dry.")])
PLAIN = (
    "Inverter data Parameter K6000 K8000 Rated power 6000 W 8000 W "
    "Max. current 9,7 A 12,9 A Keep it dry."
)
SWAPPED = [ROWS[0], ROWS[1], "Max. current|12,9 A|9,7 A"]
MORE = ["Weight|24 kg|27 kg", "Height|50 cm|60 cm"]
HEAD = "| Parameter | K6000 | K8000 |"


async def test_one_bad_page_does_not_cost_its_batch(monkeypatch) -> None:
    async def isolated(module, mode, path, indexes, **kwargs):
        wanted = indexes.split(",")
        if "2" in wanted:
            raise ValueError("the file could not be decoded")
        return json.dumps(
            {
                "pages": [
                    {"pdf": base64.b64encode(i.encode()).decode(), "pieces": []}
                    for i in wanted
                ]
            }
        ).encode()

    monkeypatch.setattr(pdf_pages, "run_isolated", isolated)
    deadline = asyncio.get_running_loop().time() + 60
    reader = pdf_pages._Reader(__file__, deadline, None)
    cut = await reader.split([1, 2, 3, 4])
    assert {n: page.pdf for n, page in cut.items()} == {1: b"0", 2: b"1", 4: b"3"}


def page_count(data: bytes) -> int:
    with pdfium.PdfDocument(data) as pdf:
        return len(pdf)


def test_pages_are_cut_one_per_pdf() -> None:
    raw = make_pdf(["One page.", "Two page.", "Three page."])
    pages = split_pages(raw, [2, 0, 7])
    assert [page_count(p["pdf"]) for p in pages[:2]] == [1, 1]
    assert pages[2] is None


def test_a_large_page_is_not_cut(monkeypatch) -> None:
    monkeypatch.setattr(decode, "MAX_PAGE_BYTES", 10)
    assert split_pages(make_pdf(["One page."]), [0]) == [None]


def pieces(raw: bytes) -> list[list]:
    page = split_pages(raw, [0])[0]
    assert page is not None
    return page["pieces"]


def test_a_gap_in_a_line_starts_a_new_piece() -> None:
    found = pieces(make_pdf([PAGE]))
    assert [p[0] for p in found][:4] == ["Inverter data", *ROWS[0].split("|")]
    text, left, _, top, bottom = found[2]
    assert text == "K6000"
    assert left == pytest.approx(220, abs=2)
    # From the page's top: the line is printed 700 points above its bottom.
    assert top < 792 - 700 < bottom


def edited(raw: bytes, change) -> bytes:
    with pdfium.PdfDocument(raw) as pdf:
        change(pdf[0])
        out = io.BytesIO()
        pdf.save(out)
    return out.getvalue()


def test_a_turned_page_is_read_as_it_is_shown() -> None:
    """Text written up the page, on a page shown turned to the right."""
    line = "".join(
        f") Tj 0 1 -1 0 {down} {across} Tm ({text}"
        for down, across, text in [(100, 72, "Weight"), (100, 220, "24 kg")]
    )
    raw = edited(make_pdf([line]), lambda page: page.set_rotation(90))
    found = pieces(raw)
    assert [p[0] for p in found] == ["Weight", "24 kg"]
    assert [p[1] for p in found] == pytest.approx([72, 220], abs=2)
    assert all(top < 100 < bottom for _, _, _, top, bottom in found)


@pytest.mark.parametrize("matrix", ["0 1 -1 0", "0 -1 1 0", "-1 0 0 -1"])
def test_a_turned_line_is_one_piece(matrix: str) -> None:
    """Column names written up or down the page, or upside down."""
    raw = make_pdf([f") Tj {matrix} 200 400 Tm (Model K6000"])
    assert [p[0] for p in pieces(raw)] == ["Model K6000"]


def test_a_word_broken_over_two_lines_is_joined() -> None:
    raw = make_pdf([placed([(72, 700, "Read the instal-"), (72, 688, "lation guide")])])
    found = [Piece(*p) for p in pieces(raw)]
    assert joined(found) == "Read the installation guide"


def test_a_character_past_the_first_plane_is_kept() -> None:
    """PDFium gives such a character (a rare Han one here) as two halves."""
    cmap = (
        b"/CIDInit /ProcSet findresource begin 12 dict begin begincmap "
        b"/CMapName /X def 1 begincodespacerange <00> <FF> endcodespacerange "
        b"1 beginbfchar <5A> <D842DFB7> endbfchar endcmap end end"
    )
    stream = b"7 0 obj\n<< /Length %d >>\nstream\n%s\nendstream\nendobj\n" % (
        len(cmap),
        cmap,
    )
    raw = make_pdf(["Name Z here"])
    raw = raw.replace(b"/Helvetica >>", b"/Helvetica /ToUnicode 7 0 R >>")
    raw = raw.replace(b"xref\n", stream + b"xref\n", 1)
    assert joined([Piece(*p) for p in pieces(raw)]) == "Name \U00020bb7 here"


@pytest.mark.parametrize("code", ["0041DFB7", "D842DFB7DFB7"])
def test_half_a_character_does_not_cost_the_page(code: str) -> None:
    """A broken font table gives a second half with no first one."""
    cmap = (
        "/CIDInit /ProcSet findresource begin 12 dict begin begincmap "
        "/CMapName /X def 1 begincodespacerange <00> <FF> endcodespacerange "
        f"1 beginbfchar <5A> <{code}> endbfchar endcmap end end"
    ).encode()
    stream = b"7 0 obj\n<< /Length %d >>\nstream\n%s\nendstream\nendobj\n" % (
        len(cmap),
        cmap,
    )
    raw = make_pdf(["Name Z here"])
    raw = raw.replace(b"/Helvetica >>", b"/Helvetica /ToUnicode 7 0 R >>")
    raw = raw.replace(b"xref\n", stream + b"xref\n", 1)
    text = joined([Piece(*p) for p in pieces(raw)])
    assert text.startswith("Name ") and text.endswith(" here")


def test_a_line_that_runs_right_to_left_is_one_piece() -> None:
    """Each letter is printed left of the one before; the next column is
    further left."""
    printed = [("\u05d4", 300), ("\u05e1", 294), ("\u05e4", 288), ("\u05e7", 200)]
    boxes = [(x, 700, x + 6, 712) for _, x in printed]

    class TextPage:
        raw = None

        def count_chars(self) -> int:
            return len(printed)

        def get_charbox(self, index: int, loose: bool):
            return boxes[index]

        def close(self) -> None:
            pass

    page = SimpleNamespace(
        get_size=lambda: (612, 792),
        get_cropbox=lambda: (0, 0, 612, 792),
        get_mediabox=lambda: (0, 0, 612, 792),
        get_rotation=lambda: 0,
        get_textpage=TextPage,
    )
    pdfium_c = SimpleNamespace(
        FPDFText_GetUnicode=lambda _, index: ord(printed[index][0]),
        FPDFText_GetCharAngle=lambda _, index: 0.0,
    )
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(decode, "pdfium_c", pdfium_c)
        found = decode.page_pieces(page)
    assert [p[0] for p in found] == ["\u05d4\u05e1\u05e4", "\u05e7"]
    assert found[0][1:3] == [288, 306]


def test_text_outside_the_visible_page_is_left_out() -> None:
    raw = edited(make_pdf([PAGE]), lambda page: page.set_cropbox(0, 650, 612, 792))
    found = pieces(raw)
    assert "Keep it dry." not in [p[0] for p in found]
    assert found[0][3] < 792 - 740 < found[0][4]


@pytest.mark.parametrize("box", [(-200, -200, 812, 992), (612, 792, 0, 0)])
def test_an_odd_crop_box_moves_and_loses_no_text(box) -> None:
    """Larger than the page, or with its corners swapped."""
    raw = make_pdf([placed(grid(["Parameter|K6000|K8000|K9000"]))])
    assert pieces(edited(raw, lambda page: page.set_cropbox(*box))) == pieces(raw)


def test_a_page_with_tables_takes_the_place_of_its_text() -> None:
    def block(page: int, text: str) -> dict:
        return {"t": text, "p": page, "h": False}

    table = {**block(2, "| a | b |"), "tb": True}
    blocks = [block(1, "a"), block(2, "b"), block(2, "c"), block(4, "d"), block(4, "e")]
    assert with_tables(blocks, {2: [table]}) == [
        blocks[0],
        table,
        {**blocks[3], "cut": True},
        blocks[4],
    ]


def test_the_lease_holds_the_longest_read_of_a_pdf() -> None:
    """Its decode, its pages, and two cuts (with its tables, then without)."""
    child = decode.cpu_seconds(10**12) + ingest._CHILD_WAIT_SECONDS
    assert ingest.LEASE.total_seconds() > 3 * child + pdf_pages.READ_SECONDS


async def test_pages_are_cut_in_a_child_process(tmp_path) -> None:
    path = tmp_path / "file"
    path.write_bytes(make_pdf(["One page.", "Two page."]))
    out = await run_isolated(
        "hailhq.core.knowledge.decode",
        PAGES,
        str(path),
        "0,1",
        stdin=b"",
        timeout_s=30,
        max_output=1024 * 1024,
    )
    pages = [base64.b64decode(p["pdf"]) for p in json.loads(out)["pages"]]
    assert [page_count(p) for p in pages] == [1, 1]


def answer(*tables: list[str], header: int = 1):
    """The model's answer with these tables, written with the page's texts."""

    def of(prompt: str) -> dict:
        listed = prompt.split("<pieces>\n")[1].split("\n</pieces>")[0]
        number = {}
        for line in listed.splitlines():
            place, text = line.split("]: ", 1)
            number[text] = place.split(" ", 1)[0]
        return {
            "tables": [
                {
                    "title": [],
                    "columns": [""] * len(rows[0].split("|")),
                    "header_rows": header,
                    "rows": [
                        "|".join(number.get(t, "") for t in row.split("|"))
                        for row in rows
                    ],
                }
                for rows in tables
            ]
        }

    return of


class FakeReader:
    """``read_text`` with the answers for each page, in turn. A page is
    known by a text on it."""

    def __init__(self, answers: dict[str, list]) -> None:
        self.answers = {text: list(given) for text, given in answers.items()}
        self.prompts: list[str] = []

    async def __call__(self, *, prompt, pdf, failures, **kwargs):
        assert page_count(pdf) == 1
        self.prompts.append(prompt)
        text = next(t for t in self.answers if t in prompt)
        given = self.answers[text].pop(0) if self.answers[text] else None
        if given is None:
            failures.append("error")
            return None
        return given(prompt)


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


def use_reader(monkeypatch, answers: dict[str, list]) -> FakeReader:
    reader = FakeReader(answers)
    monkeypatch.setattr(pdf_pages, "read_text", reader)
    monkeypatch.setattr(pdf_pages, "text_reader_configured", lambda model: True)
    monkeypatch.setattr(pdf_pages, "RETRY_WAIT", 0.0)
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


async def ingested(session, worker, pages: list[str]) -> tuple[uuid.UUID, list[str]]:
    """The workspace and the stored pieces of a PDF read by the worker."""
    run, s3 = worker
    org = uuid.uuid4()
    doc_id = await add_document(session, s3, org, make_pdf(pages), "application/pdf")
    assert await run.tick() == 1
    doc = await session.get(KnowledgeDocument, doc_id)
    await session.refresh(doc)
    assert doc.status == "ready"
    return org, await texts_of(session, doc_id)


async def test_a_read_page_keeps_its_table(async_session, worker, monkeypatch) -> None:
    reader = use_reader(monkeypatch, {"K6000": [answer(ROWS)]})
    org, texts = await ingested(async_session, worker, [PAGE])
    stored = "\n".join(texts)
    assert f"{HEAD}\n" in stored
    assert "| Max. current | 9,7 A | 12,9 A |" in stored
    # The text around the table stays, in its place.
    assert stored.index("Inverter data") < stored.index(HEAD)
    assert stored.index("12,9 A") < stored.index("Keep it dry.")
    assert len(reader.prompts) == 1
    assert await pages_counted(async_session, org) == 1


async def test_a_refused_table_is_asked_for_again_with_the_reasons(
    async_session, worker, monkeypatch
) -> None:
    reader = use_reader(monkeypatch, {"K6000": [answer(SWAPPED), answer(ROWS)]})
    org, texts = await ingested(async_session, worker, [PAGE])
    assert any("| Max. current | 9,7 A | 12,9 A |" in t for t in texts)
    assert '"12,9 A" is not printed left of' in reader.prompts[1]
    assert await pages_counted(async_session, org) == 2


async def test_a_table_refused_twice_keeps_its_text(
    async_session, worker, monkeypatch
) -> None:
    reader = use_reader(monkeypatch, {"K6000": [answer(SWAPPED), answer(SWAPPED)]})
    _, texts = await ingested(async_session, worker, [PAGE])
    assert texts == [PLAIN]
    assert len(reader.prompts) == 2


async def test_one_refused_table_does_not_cost_the_others(
    async_session, worker, monkeypatch
) -> None:
    page = placed([*grid(ROWS), *grid(MORE, y=500)])
    wrong = answer(SWAPPED, MORE)
    use_reader(monkeypatch, {"K6000": [wrong, wrong]})
    _, texts = await ingested(async_session, worker, [page])
    stored = "\n".join(texts)
    assert "| Height | 50 cm | 60 cm |" in stored
    assert "Max. current 9,7 A 12,9 A" in stored


async def test_a_page_without_columns_is_not_sent(
    async_session, worker, monkeypatch
) -> None:
    reader = use_reader(monkeypatch, {})
    text = "Keep the unit dry and away from children."
    org, texts = await ingested(async_session, worker, [text])
    assert texts == [text]
    assert reader.prompts == []
    assert await pages_counted(async_session, org) == 0


@pytest.mark.parametrize("limit", ["MAX_PIECES", "MAX_PAGE_TEXT"])
async def test_a_page_with_too_much_text_is_not_sent(
    async_session, worker, monkeypatch, limit: str
) -> None:
    reader = use_reader(monkeypatch, {"K6000": [answer(ROWS)]})
    monkeypatch.setattr(pdf_pages, limit, 5)
    _, texts = await ingested(async_session, worker, [PAGE])
    assert texts == [PLAIN]
    assert reader.prompts == []


async def test_tables_over_the_piece_limit_keep_the_plain_text(
    async_session, worker, monkeypatch
) -> None:
    use_reader(monkeypatch, {"K6000": [answer(ROWS)]})
    cut = ingest.cut_file

    async def cut_file(decoded, *, max_pieces: int, tables: dict, **kwargs):
        made = await cut(decoded, max_pieces=max_pieces, tables=tables, **kwargs)
        return replace(made, count=max_pieces + 1) if tables else made

    monkeypatch.setattr(ingest, "cut_file", cut_file)
    _, texts = await ingested(async_session, worker, [PAGE])
    assert texts == [PLAIN]


async def test_without_a_model_nothing_is_sent(
    async_session, worker, monkeypatch
) -> None:
    reader = use_reader(monkeypatch, {"K6000": [answer(ROWS)]})
    monkeypatch.setattr(pdf_pages, "text_reader_configured", lambda model: False)
    org, texts = await ingested(async_session, worker, [PAGE])
    assert texts == [PLAIN]
    assert reader.prompts == []
    assert await pages_counted(async_session, org) == 0


async def test_a_failed_call_is_sent_once_more(
    async_session, worker, monkeypatch
) -> None:
    use_reader(monkeypatch, {"K6000": [None, answer(ROWS)]})
    org, texts = await ingested(async_session, worker, [PAGE])
    assert any("| Rated power | 6000 W | 8000 W |" in t for t in texts)
    # Each call sent counts, the failed one too.
    assert await pages_counted(async_session, org) == 2


async def test_two_failed_calls_keep_the_plain_text(
    async_session, worker, monkeypatch
) -> None:
    reader = use_reader(monkeypatch, {"K6000": []})
    _, texts = await ingested(async_session, worker, [PAGE])
    assert texts == [PLAIN]
    assert len(reader.prompts) == 2


async def test_a_database_error_keeps_the_pages_read(
    async_session, worker, monkeypatch
) -> None:
    """One of the two reads cannot be counted, so it is not sent."""
    use_reader(monkeypatch, {"K6000": [answer(ROWS)], "24 kg": [answer(MORE)]})
    reserve = pdf_pages.tagger.reserve_tag_calls
    reads = 0

    async def failing(*args, **kwargs):
        nonlocal reads
        # The tagger's own calls go through here too, with a model set.
        reads += kwargs.get("channel") == pdf_pages.PAGE_CHANNEL
        if reads == 2:
            raise OSError("connection lost")
        return await reserve(*args, **kwargs)

    monkeypatch.setattr(pdf_pages.tagger, "reserve_tag_calls", failing)
    pages = [PAGE, placed(grid(MORE))]
    _, texts = await ingested(async_session, worker, pages)
    assert reads == 2
    assert "| --- |" in "\n".join(texts)


async def test_the_day_count_stops_the_reads(
    async_session, worker, monkeypatch
) -> None:
    """Room for one call: the refused answer is not asked for again."""
    reader = use_reader(monkeypatch, {"K6000": [answer(SWAPPED), answer(ROWS)]})
    monkeypatch.setattr(pdf_pages, "DAILY_PAGE_READS", 1)
    _, texts = await ingested(async_session, worker, [PAGE])
    assert texts == [PLAIN]
    assert len(reader.prompts) == 1


async def test_a_table_on_the_next_page_keeps_its_column_names(
    async_session, worker, monkeypatch
) -> None:
    third = ["Depth|20 cm|21 cm", "Noise|40 dB|42 dB"]
    use_reader(
        monkeypatch,
        {
            "K6000": [answer(ROWS)],
            "24 kg": [answer(MORE, header=0)],
            "20 cm": [answer(third, header=0)],
        },
    )
    # The same header and footer on each page do not stand between them.
    pages = [
        placed([(72, 760, "Data sheet"), *grid(rows), (72, 40, f"Page {n}")])
        for n, rows in enumerate((ROWS, MORE, third), start=1)
    ]
    _, texts = await ingested(async_session, worker, pages)
    for row in ("| Weight | 24 kg | 27 kg |", "| Noise | 40 dB | 42 dB |"):
        lines = next(t for t in texts if row in t).splitlines()
        assert lines.index(HEAD) < lines.index(row)


async def test_a_page_with_no_text_between_ends_the_table(
    async_session, worker, monkeypatch
) -> None:
    use_reader(
        monkeypatch,
        {"K6000": [answer(ROWS)], "24 kg": [answer(MORE, header=0)]},
    )
    _, texts = await ingested(async_session, worker, [PAGE, "", placed(grid(MORE))])
    before = "\n".join(texts).split("| Weight | 24 kg | 27 kg |")[0]
    assert before.count(HEAD) == 1


async def test_text_between_two_tables_ends_the_old_names(
    async_session, worker, monkeypatch
) -> None:
    """PAGE prints a sentence after its table: a new part starts there."""
    use_reader(
        monkeypatch,
        {"K6000": [answer(ROWS)], "24 kg": [answer(MORE, header=0)]},
    )
    _, texts = await ingested(async_session, worker, [PAGE, placed(grid(MORE))])
    assert "\n".join(texts).count(HEAD) == 1


async def test_another_table_on_the_next_page_gets_no_old_names(
    async_session, worker, monkeypatch
) -> None:
    second = ["Weight|24 kg", "Height|50 cm"]
    use_reader(
        monkeypatch,
        {"K6000": [answer(ROWS)], "24 kg": [answer(second, header=0)]},
    )
    _, texts = await ingested(async_session, worker, [PAGE, placed(grid(second))])
    piece = next(t for t in texts if "| Weight | 24 kg |" in t)
    assert "K6000" not in piece.split("| Weight |")[0].splitlines()[-2]


async def test_a_refused_table_hands_on_no_column_names(
    async_session, worker, monkeypatch
) -> None:
    """Page 1's last table was refused: page 2 may go on from that one."""
    first = placed([*grid(ROWS), *grid(["Mode|Low|High", "Fan|3 W|5 W"], y=500)])
    wrong = answer(ROWS, ["Mode|High|Low", "Fan|3 W|5 W"])
    use_reader(
        monkeypatch,
        {"K6000": [wrong, wrong], "24 kg": [answer(MORE, header=0)]},
    )
    _, texts = await ingested(async_session, worker, [first, placed(grid(MORE))])
    before = "\n".join(texts).split("| Weight | 24 kg | 27 kg |")[0]
    assert before.count(HEAD) == 1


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
    given = await document_reader.read_text(
        prompt="This is page 1.",
        schema={},
        timeout_s=5,
        pdf=page,
        model="claude-sonnet-5-5",
    )
    assert given == {"markdown": "x"}
    assert "sonnet" in sent["model"]
    content = sent["messages"][0]["content"]
    assert content[0]["type"] == "document"
    assert base64.b64decode(content[0]["source"]["data"]) == page
    assert content[1] == {"type": "text", "text": "This is page 1."}


async def test_a_stopping_worker_puts_the_file_back(
    async_session, worker, monkeypatch
) -> None:
    run, s3 = worker
    reader = use_reader(monkeypatch, {"K6000": [answer(ROWS)]})
    org = uuid.uuid4()
    doc_id = await add_document(
        async_session, s3, org, make_pdf([PAGE]), "application/pdf"
    )
    claimed = await run._claim()
    assert claimed == (doc_id, 1, True)
    run._stop.set()
    await run._ingest(doc_id, 1)
    assert reader.prompts == []
    assert await pages_counted(async_session, org) == 0
    doc = await async_session.get(KnowledgeDocument, doc_id)
    await async_session.refresh(doc)
    assert (doc.status, doc.attempts) == ("pending", 0)


def hanging(monkeypatch) -> tuple[asyncio.Event, asyncio.Event]:
    """A model that answers only once the second event is set."""
    asked, go = asyncio.Event(), asyncio.Event()

    async def slow(**kwargs):
        asked.set()
        await go.wait()

    use_reader(monkeypatch, {})
    monkeypatch.setattr(pdf_pages, "read_text", slow)
    return asked, go


async def test_a_worker_that_stops_during_a_read_puts_the_file_back(
    async_session, worker, monkeypatch
) -> None:
    """The model never answers. The next worker reads the file again, and no
    try is used up."""
    run, s3 = worker
    asked, _ = hanging(monkeypatch)
    doc_id = await add_document(
        async_session, s3, uuid.uuid4(), make_pdf([PAGE]), "application/pdf"
    )
    task = asyncio.create_task(run.tick())
    await asyncio.wait_for(asked.wait(), timeout=30)
    await run.stop()
    await asyncio.wait_for(task, timeout=5)
    doc = await async_session.get(KnowledgeDocument, doc_id)
    await async_session.refresh(doc)
    assert (doc.status, doc.attempts) == ("pending", 0)


async def test_a_long_pdf_holds_up_no_other_file(
    async_session, worker, monkeypatch
) -> None:
    run, s3 = worker
    asked, go = hanging(monkeypatch)
    await add_document(
        async_session, s3, uuid.uuid4(), make_pdf([PAGE]), "application/pdf"
    )
    task = asyncio.create_task(run.tick())
    await asyncio.wait_for(asked.wait(), timeout=30)
    run._poll_interval = 0.05
    note = await add_document(
        async_session, s3, uuid.uuid4(), b"Open on Sunday.", "text/plain"
    )
    for _ in range(200):
        if await texts_of(async_session, note):
            break
        await asyncio.sleep(0.05)
    assert not task.done()
    assert await texts_of(async_session, note) == ["Open on Sunday."]
    go.set()
    assert await asyncio.wait_for(task, timeout=30) == 2


async def test_a_long_pdf_holds_up_no_held_file(
    async_session, worker, monkeypatch
) -> None:
    run, s3 = worker
    asked, go = hanging(monkeypatch)
    await add_document(
        async_session, s3, uuid.uuid4(), make_pdf([PAGE]), "application/pdf"
    )
    task = asyncio.create_task(run.tick())
    await asyncio.wait_for(asked.wait(), timeout=30)
    # Held until now; its workspace has a knowledge base during the read.
    note = await add_document(
        async_session, s3, uuid.uuid4(), b"Open on Sunday.", "text/plain"
    )
    doc = await async_session.get(KnowledgeDocument, note)
    doc.status = "held"
    await async_session.commit()
    run._poll_interval = 0.05
    for _ in range(200):
        if await texts_of(async_session, note):
            break
        await asyncio.sleep(0.05)
    assert not task.done()
    assert await texts_of(async_session, note) == ["Open on Sunday."]
    go.set()
    assert await asyncio.wait_for(task, timeout=30) == 2


async def test_a_large_pdf_takes_the_large_file_slot_only_to_be_cut(
    async_session, worker, monkeypatch
) -> None:
    """Its pages are cut one large file at a time; while the model answers,
    another large file may be read."""
    run, s3 = worker
    asked, go = hanging(monkeypatch)
    monkeypatch.setattr(isolated_process, "LARGE_FILE_BYTES", 10)
    monkeypatch.setattr(ingest, "LARGE_FILE_BYTES", 10)
    cuts = []

    async def cut(*args, **kwargs):
        with pytest.raises(TimeoutError):
            async with isolated_process.large_file_slot(11, 0.01):
                pass
        cuts.append(args[1])
        return await run_isolated(*args, **kwargs)

    monkeypatch.setattr(pdf_pages, "run_isolated", cut)
    await add_document(
        async_session, s3, uuid.uuid4(), make_pdf([PAGE]), "application/pdf"
    )
    task = asyncio.create_task(run.tick())
    await asyncio.wait_for(asked.wait(), timeout=30)
    async with isolated_process.large_file_slot(11, 1):
        pass
    go.set()
    assert await asyncio.wait_for(task, timeout=30) == 1
    assert cuts == [PAGES]


async def test_a_pdf_and_another_file_share_the_piece_limit(
    async_session, worker, monkeypatch
) -> None:
    """Both are cut before either is stored, and there is room for one."""
    run, s3 = worker
    org = uuid.uuid4()
    both = asyncio.Barrier(2)
    cut, write = ingest.cut_file, run._write_pieces

    async def cut_file(*args, **kwargs):
        made = await cut(*args, **kwargs)
        await asyncio.wait_for(both.wait(), timeout=30)
        return made

    async def slow_write(*args):
        await asyncio.sleep(0.3)
        return await write(*args)

    monkeypatch.setattr(ingest, "cut_file", cut_file)
    monkeypatch.setattr(run, "_write_pieces", slow_write)
    ids = [
        await add_document(
            async_session,
            s3,
            org,
            make_pdf(["Open on Sunday from nine to five."]),
            "application/pdf",
        ),
        await add_document(async_session, s3, org, b"Closed on Monday.", "text/plain"),
    ]
    (await async_session.get(OrganizationKnowledge, org)).max_pieces = 1
    await async_session.commit()
    assert await asyncio.wait_for(run.tick(), timeout=60) == 2
    async_session.expire_all()
    docs = [await async_session.get(KnowledgeDocument, n) for n in ids]
    assert sorted(doc.status for doc in docs) == ["failed", "ready"]
    refused = next(doc for doc in docs if doc.status == "failed")
    assert "the workspace holds 1 pieces" in refused.error


async def test_workspaces_take_turns_with_their_pdfs(async_session, worker) -> None:
    run, s3 = worker
    busy, other = uuid.uuid4(), uuid.uuid4()
    ids = [
        await add_document(
            async_session, s3, org, make_pdf(["One page."]), "application/pdf"
        )
        for org in (busy, busy, other)
    ]
    order = [claimed[0] for _ in ids if (claimed := await run._claim())]
    assert order == [ids[0], ids[2], ids[1]]


async def test_two_busy_workspaces_hold_up_no_third_one(async_session, worker) -> None:
    run, s3 = worker
    a, b, c = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    ids = [
        await add_document(
            async_session, s3, org, make_pdf(["One page."]), "application/pdf"
        )
        for org in (a, a, a, b, b, b, c)
    ]
    order = [claimed[0] for _ in ids if (claimed := await run._claim())]
    assert order == [ids[n] for n in (0, 3, 6, 1, 4, 2, 5)]
