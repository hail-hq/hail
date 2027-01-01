"""The knowledge file decoder, in process and through run_isolated."""

from __future__ import annotations

import datetime
import errno
import io
import json
import re
import sys
import tracemalloc
import zipfile

import openpyxl
import pytest
from hailhq.core.isolated_process import run_isolated
from hailhq.core.knowledge import decode as decode_module
from hailhq.core.knowledge import ingest as ingest_module
from hailhq.core.knowledge import tag_parts as tag_parts_module
from hailhq.core.knowledge.cut import Job, cut, read_decoded
from hailhq.core.knowledge.decode import (
    DOCX,
    XLSX,
    DecodeError,
    cpu_seconds,
    decode,
    memory_limit,
)


def make_pdf(pages: list[str]) -> bytes:
    """A small PDF with one line of Helvetica text per page."""
    objects: list[bytes] = []
    kids = " ".join(f"{3 + 2 * i} 0 R" for i in range(len(pages)))
    objects.append(b"<< /Type /Catalog /Pages 2 0 R >>")
    objects.append(f"<< /Type /Pages /Kids [{kids}] /Count {len(pages)} >>".encode())
    font = 3 + 2 * len(pages)
    for i, line in enumerate(pages):
        content = f"BT /F1 12 Tf 72 720 Td ({line}) Tj ET".encode()
        objects.append(
            f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            f"/Resources << /Font << /F1 {font} 0 R >> >> "
            f"/Contents {4 + 2 * i} 0 R >>".encode()
        )
        objects.append(
            b"<< /Length %d >>\nstream\n" % len(content) + content + b"\nendstream"
        )
    objects.append(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")
    out = io.BytesIO()
    out.write(b"%PDF-1.4\n")
    offsets = []
    for n, body in enumerate(objects, start=1):
        offsets.append(out.tell())
        out.write(b"%d 0 obj\n" % n + body + b"\nendobj\n")
    xref = out.tell()
    out.write(b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1))
    for off in offsets:
        out.write(b"%010d 00000 n \n" % off)
    out.write(
        b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n"
        % (len(objects) + 1, xref)
    )
    return out.getvalue()


def make_docx(body_xml: str, *, extra: dict[str, bytes] | None = None) -> bytes:
    ns = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
    xml = f'<w:document xmlns:w="{ns}"><w:body>{body_xml}</w:body></w:document>'
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as archive:
        archive.writestr("word/document.xml", xml)
        for name, data in (extra or {}).items():
            archive.writestr(name, data)
    return buf.getvalue()


def test_pdf_pages_keep_their_numbers() -> None:
    raw = make_pdf(
        [
            "Mount the NS-5000 inverter on a vertical wall away from the sun.",
            "Error E-204 means the grid voltage is out of range for now.",
        ]
    )
    blocks = decode("application/pdf", raw)["blocks"]
    assert [b["p"] for b in blocks] == [1, 2]
    assert "E-204" in blocks[1]["t"]


def test_pdf_without_text_is_refused() -> None:
    with pytest.raises(DecodeError, match="no text"):
        decode("application/pdf", make_pdf(["", ""]))


def test_docx_headings_paragraphs_and_tables() -> None:
    raw = make_docx(
        '<w:p><w:pPr><w:pStyle w:val="Heading1"/></w:pPr><w:r><w:t>Warranty</w:t></w:r></w:p>'
        "<w:p><w:r><w:t>Ten years from purchase.</w:t></w:r></w:p>"
        "<w:tbl><w:tr><w:tc><w:p><w:r><w:t>NS-WB-02</w:t></w:r></w:p></w:tc>"
        "<w:tc><w:p><w:r><w:t>Wall bracket</w:t></w:r></w:p></w:tc></w:tr></w:tbl>"
    )
    blocks = decode(DOCX, raw)["blocks"]
    assert blocks[0] == {"t": "Warranty", "p": None, "h": True}
    assert blocks[1]["t"] == "Ten years from purchase."
    assert blocks[2] == {
        "t": "NS-WB-02 | Wall bracket",
        "p": None,
        "h": False,
        "tb": True,
    }


def test_docx_table_is_one_block_with_empty_cells_kept() -> None:
    cell = "<w:tc><w:p><w:r><w:t>{}</w:t></w:r></w:p></w:tc>"
    empty = "<w:tc><w:p/></w:tc>"
    raw = make_docx(
        "<w:tbl><w:tr>"
        + cell.format("Model")
        + cell.format("Weight")
        + cell.format("Price")
        + "</w:tr><w:tr>"
        + cell.format("NS-WB-02")
        + empty
        + cell.format("40")
        + "</w:tr></w:tbl>"
    )
    (block,) = decode(DOCX, raw)["blocks"]
    assert block["tb"] is True
    # The empty cell stays, so 40 stays under Price.
    assert block["t"] == "Model | Weight | Price\nNS-WB-02 |  | 40"


def test_docx_merged_cell_keeps_later_values_under_their_column() -> None:
    cell = "<w:tc><w:p><w:r><w:t>{}</w:t></w:r></w:p></w:tc>"
    merged = (
        '<w:tc><w:tcPr><w:gridSpan w:val="2"/></w:tcPr>'
        "<w:p><w:r><w:t>Battery</w:t></w:r></w:p></w:tc>"
    )
    raw = make_docx(
        "<w:tbl><w:tr>"
        + cell.format("Parameter")
        + cell.format("A")
        + cell.format("B")
        + "</w:tr><w:tr>"
        + merged
        + cell.format("12 V")
        + "</w:tr></w:tbl>"
    )
    (block,) = decode(DOCX, raw)["blocks"]
    assert block["t"] == "Parameter | A | B\nBattery |  | 12 V"


def test_markdown_table_is_one_block() -> None:
    raw = (
        b"# AC output\n\nValues per model:\n| Parameter | A | B |\n|---|---|---|\n"
        b"| Current | 9.7 A | 12.9 A |\nAfter the table.\n"
    )
    assert decode("text/markdown", raw)["blocks"] == [
        {"t": "AC output", "p": None, "h": True},
        {"t": "Values per model:", "p": None, "h": False},
        {
            "t": "| Parameter | A | B |\n|---|---|---|\n| Current | 9.7 A | 12.9 A |",
            "p": None,
            "h": False,
            "tb": True,
        },
        {"t": "After the table.", "p": None, "h": False},
    ]


def test_docx_with_doctype_is_refused() -> None:
    xml = (
        '<?xml version="1.0"?><!DOCTYPE d [<!ENTITY a "aaaa">]>'
        '<w:document xmlns:w="x"><w:body/></w:document>'
    )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as archive:
        archive.writestr("word/document.xml", xml)
    with pytest.raises(DecodeError, match="XML declarations"):
        decode(DOCX, buf.getvalue())


def test_docx_bomb_stops_at_the_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    from hailhq.core.knowledge import decode as module

    monkeypatch.setattr(module, "MAX_DOCX_XML_BYTES", 1000)
    raw = make_docx("<w:p><w:r><w:t>" + "a" * 50_000 + "</w:t></w:r></w:p>")
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(
            "word/document.xml",
            zipfile.ZipFile(io.BytesIO(raw)).read("word/document.xml"),
        )
    with pytest.raises(DecodeError, match="too large"):
        decode(DOCX, buf.getvalue())


def test_not_a_docx() -> None:
    with pytest.raises(DecodeError):
        decode(DOCX, b"PK\x03\x04 not really a zip")


def test_markdown_headings() -> None:
    blocks = decode("text/markdown", b"# Battery\n\nCharge it\nfully.\n")["blocks"]
    assert blocks == [
        {"t": "Battery", "p": None, "h": True},
        {"t": "Charge it fully.", "p": None, "h": False},
    ]


def test_text_must_be_utf8() -> None:
    with pytest.raises(DecodeError):
        decode("text/plain", b"caf\xe9")
    with pytest.raises(DecodeError):
        decode("text/plain", b"a\x00b")


def test_csv_becomes_one_table() -> None:
    raw = "Part;Name;Price\nNS-BAT-48V-100;Battery;1200\n;;\nNS-WB-02;Wall bracket;\n"
    assert decode("text/csv", raw.encode()) == {
        "tables": [
            {
                "name": None,
                "header": ["Part", "Name", "Price"],
                "rows": [
                    {"r": 2, "c": ["NS-BAT-48V-100", "Battery", "1200"]},
                    {"r": 4, "c": ["NS-WB-02", "Wall bracket"]},
                ],
            }
        ]
    }


def test_csv_with_no_rows_under_its_header_fails() -> None:
    with pytest.raises(DecodeError, match="no rows under its header"):
        decode("text/csv", b"Part,Name\n,\n\n")


def _workbook(sheets: dict[str, list[list]]) -> bytes:
    book = openpyxl.Workbook()
    book.remove(book.active)
    for title, rows in sheets.items():
        sheet = book.create_sheet(title)
        for row in rows:
            sheet.append(row)
    out = io.BytesIO()
    book.save(out)
    return out.getvalue()


def test_xlsx_reads_every_sheet_as_a_table() -> None:
    raw = _workbook(
        {
            "Serials": [
                [None, None],
                ["Serial", "Model"],
                ["SNTEST00017", "NS-5000"],
                [None, None],
                # Excel dates have no time zone.
                [1234.0, datetime.datetime(2026, 3, 1)],  # noqa: DTZ001
            ],
            "Empty": [["Only a header"]],
            "Prices": [["Part", "Price", "In stock"], ["NS-WB-02", 19.5, True]],
        }
    )
    assert decode(XLSX, raw) == {
        "tables": [
            {
                "name": "Serials",
                "header": ["Serial", "Model"],
                "rows": [
                    {"r": 3, "c": ["SNTEST00017", "NS-5000"]},
                    {"r": 5, "c": ["1234", "2026-03-01"]},
                ],
            },
            {
                "name": "Prices",
                "header": ["Part", "Price", "In stock"],
                "rows": [{"r": 2, "c": ["NS-WB-02", "19.5", "TRUE"]}],
            },
        ]
    }


def test_a_workbook_may_have_any_number_of_sheets() -> None:
    raw = _workbook({f"S{i}": [["h"], [str(i)]] for i in range(60)})
    assert len(decode(XLSX, raw)["tables"]) == 60


def test_a_long_pdf_is_read_to_its_last_page() -> None:
    raw = make_pdf([f"Page {i} of the service manual" for i in range(2_500)])
    assert decode("application/pdf", raw)["blocks"][-1]["p"] == 2_500


def test_xlsx_with_a_dtd_is_refused_before_parsing() -> None:
    raw = io.BytesIO()
    with zipfile.ZipFile(raw, "w") as archive:
        archive.writestr(
            "xl/workbook.xml",
            '<?xml version="1.0"?><!DOCTYPE x [<!ENTITY a "aaaa">]><workbook/>',
        )
    with pytest.raises(DecodeError, match="unsupported XML declarations"):
        decode(XLSX, raw.getvalue())


def _rewrite(raw: bytes, part: str, change) -> bytes:
    out = io.BytesIO()
    with (
        zipfile.ZipFile(io.BytesIO(raw)) as source,
        zipfile.ZipFile(out, "w") as archive,
    ):
        for item in source.infolist():
            data = source.read(item)
            archive.writestr(item, change(data) if item.filename == part else data)
    return out.getvalue()


@pytest.mark.parametrize("ref", [b"A1:A3", b"A1"])
def test_xlsx_reads_past_a_wrong_sheet_size(ref) -> None:
    raw = _workbook(
        {"S": [["Serial", "Model"]] + [[f"SN{i}", f"M{i}"] for i in range(5)]}
    )
    raw = _rewrite(
        raw,
        "xl/worksheets/sheet1.xml",
        lambda d: re.sub(
            rb'<dimension ref="[^"]*"', b'<dimension ref="' + ref + b'"', d
        ),
    )
    table = decode(XLSX, raw)["tables"][0]
    assert table["header"] == ["Serial", "Model"]
    assert [r["c"] for r in table["rows"]] == [[f"SN{i}", f"M{i}"] for i in range(5)]


def test_xlsx_leaves_hidden_sheets_out() -> None:
    book = openpyxl.Workbook()
    book.active.title = "Prices"
    book.active.append(["Part", "Price"])
    book.active.append(["P-1", 10])
    hidden = book.create_sheet("Cost")
    hidden.append(["Part", "Cost"])
    hidden.append(["P-1", 4])
    hidden.sheet_state = "hidden"
    out = io.BytesIO()
    book.save(out)
    tables = decode(XLSX, out.getvalue())["tables"]
    assert [t["name"] for t in tables] == ["Prices"]


def test_no_data_row_is_dropped_under_a_narrow_header() -> None:
    table = decode("text/csv", b"Serial,\nSN1,ok\nSN2,late\n")["tables"][0]
    assert table["header"] == ["Serial"]
    assert [r["c"] for r in table["rows"]] == [["SN1", "ok"], ["SN2", "late"]]
    table = decode("text/csv", b"Serial\nSN1\nSN2\nSN3,returned\n")["tables"][0]
    assert [r["c"][0] for r in table["rows"]] == ["SN1", "SN2", "SN3"]


def test_one_column_table_keeps_its_first_row_as_header() -> None:
    table = decode("text/csv", b"Serial\nSN1\nSN2\n")["tables"][0]
    assert table["header"] == ["Serial"]
    assert [r["c"] for r in table["rows"]] == [["SN1"], ["SN2"]]


def test_formulas_with_no_saved_value_are_counted() -> None:
    raw = _workbook({"S": [["Part", "Price"], ["P-1", "=1+1"], ["P-2", "=2+2"]]})
    out = decode(XLSX, raw)
    # openpyxl saves formulas without a result: both read as empty.
    assert out["formulas_without_value"] == 2
    assert out["tables"][0]["rows"][0]["c"] == ["P-1"]


def _with_part(name: str, data: bytes) -> bytes:
    raw = io.BytesIO()
    with (
        zipfile.ZipFile(io.BytesIO(_workbook({"A": [["h"], ["1"]]}))) as source,
        zipfile.ZipFile(raw, "w") as archive,
    ):
        for item in source.infolist():
            archive.writestr(item, source.read(item))
        archive.writestr(name, data)
    return raw.getvalue()


@pytest.mark.parametrize(
    ("name", "data", "reason"),
    [
        pytest.param(
            "xl/custom/part.bin",
            b'<?xml version="1.0"?><!DOCTYPE x [<!ENTITY a "aaaa">]><x/>',
            "unsupported XML declarations",
            id="entity-in-a-part-not-named-xml",
        ),
        pytest.param(
            "xl/worksheets/sheet9.xml",
            '<?xml version="1.0" encoding="UTF-16"?><!DOCTYPE x><x/>'.encode("utf-16"),
            "unsupported text encoding",
            id="utf-16-part",
        ),
        pytest.param(
            "xl/worksheets/sheet9.xml",
            '<?xml version="1.0" encoding="UTF-32"?><x/>'.encode("utf-32-le"),
            "unsupported text encoding",
            id="utf-32-part-without-bom",
        ),
        pytest.param(
            "xl/styles2.xml",
            b'<?xml version="1.0" encoding="ISO-8859-1"?><x/>',
            "unsupported text encoding",
            id="declared-latin-1",
        ),
    ],
)
def test_xlsx_parts_are_checked_whatever_their_name(name, data, reason) -> None:
    with pytest.raises(DecodeError, match=reason):
        decode(XLSX, _with_part(name, data))


def test_xlsx_binary_parts_are_left_alone() -> None:
    raw = _with_part("xl/media/image1.png", b"\x89PNG\r\n\x1a\n\x00\x00<!DOCTYPE")
    assert decode(XLSX, raw)["tables"][0]["rows"] == [{"r": 2, "c": ["1"]}]


def test_openpyxl_parses_through_defusedxml() -> None:
    from openpyxl import xml

    assert xml.DEFUSEDXML


def test_xlsx_unpacked_size_is_capped(monkeypatch: pytest.MonkeyPatch) -> None:
    from hailhq.core.knowledge import decode as module

    monkeypatch.setattr(module, "MAX_XLSX_XML_BYTES", 1000)
    raw = _workbook({"A": [["h"], *[[f"row {i}"] for i in range(200)]]})
    with pytest.raises(DecodeError, match="too large once unpacked"):
        decode(XLSX, raw)


def test_broken_xlsx_is_refused() -> None:
    with pytest.raises(DecodeError, match="could not be opened"):
        decode(XLSX, b"PK\x03\x04 not really a zip")


def test_text_size_is_capped(monkeypatch: pytest.MonkeyPatch) -> None:
    from hailhq.core.knowledge import decode as module

    monkeypatch.setattr(module, "MAX_TEXT_BYTES", 100)
    with pytest.raises(DecodeError, match="MB of text"):
        decode("text/plain", ("word " * 100).encode())


async def test_child_process_reads_and_reports_errors(tmp_path) -> None:
    async def read(content_type: str, data: bytes) -> dict:
        path = tmp_path / "file"
        path.write_bytes(data)
        out = tmp_path / "out"
        said = await run_isolated(
            "hailhq.core.knowledge.decode",
            content_type,
            str(path),
            str(out),
            stdin=b"",
            timeout_s=30,
            max_output=1024 * 1024,
        )
        if report := json.loads(said):
            return report
        with read_decoded(str(out)) as decoded:
            for table in decoded.get("tables", []):
                table["rows"] = list(table["rows"])
            return decoded

    assert (await read("text/plain", b"Hello there."))["blocks"][0]["t"] == (
        "Hello there."
    )
    assert await read("image/png", b"x") == {"error": "this file type cannot be read"}
    word = make_docx("<w:p><w:r><w:t>Hello there.</w:t></w:r></w:p>")
    assert (await read(DOCX, word))["blocks"][0]["t"] == "Hello there."
    sheet = _workbook({"Sheet": [["Serial"], ["SNTEST00017"]]})
    assert (await read(XLSX, sheet))["tables"][0]["rows"] == [
        {"r": 2, "c": ["SNTEST00017"]}
    ]


def test_docx_reads_through_content_controls_and_nested_tables() -> None:
    sdt = "<w:sdt><w:sdtContent>{}</w:sdtContent></w:sdt>"
    cell = "<w:tc><w:p><w:r><w:t>{}</w:t></w:r></w:p></w:tc>"
    nested = (
        "<w:tc><w:tbl><w:tr>"
        + cell.format("E-204")
        + cell.format("Grid voltage")
        + "</w:tr></w:tbl></w:tc>"
    )
    raw = make_docx(
        sdt.format("<w:p><w:r><w:t>Cover page text</w:t></w:r></w:p>")
        + "<w:tbl>"
        + sdt.format(
            "<w:tr>" + cell.format("NS-WB-02") + cell.format("Bracket") + "</w:tr>"
        )
        + "<w:tr>"
        + cell.format("Codes")
        + nested
        + "</w:tr>"
        + "</w:tbl>"
    )
    texts = [b["t"] for b in decode(DOCX, raw)["blocks"]]
    assert texts == [
        "Cover page text",
        "NS-WB-02 | Bracket\nCodes | E-204 / Grid voltage",
    ]


def test_a_pipe_inside_a_cell_is_not_a_column_break() -> None:
    table = decode("text/csv", b'"Size | Weight",SKU\n"10 | 2",A1\n')["tables"][0]
    assert table["header"] == ["Size / Weight", "SKU"]
    assert table["rows"][0]["c"] == ["10 / 2", "A1"]


def test_one_pipe_line_is_text_not_a_table() -> None:
    blocks = decode("text/markdown", b"Keep it dry.\n| note: indoors only\n")["blocks"]
    assert blocks == [
        {"t": "Keep it dry.", "p": None, "h": False},
        {"t": "| note: indoors only", "p": None, "h": False},
    ]


def test_docx_row_starting_columns_in_keeps_values_under_their_column() -> None:
    cell = "<w:tc><w:p><w:r><w:t>{}</w:t></w:r></w:p></w:tc>"
    raw = make_docx(
        "<w:tbl><w:tr>"
        + cell.format("Parameter")
        + cell.format("A")
        + cell.format("B")
        + '</w:tr><w:tr><w:trPr><w:gridBefore w:val="2"/></w:trPr>'
        + cell.format("12 V")
        + "</w:tr></w:tbl>"
    )
    (block,) = decode(DOCX, raw)["blocks"]
    assert block["t"] == "Parameter | A | B\n |  | 12 V"


def test_a_pipe_inside_a_word_cell_is_not_a_column_break() -> None:
    cell = "<w:tc><w:p><w:r><w:t>{}</w:t></w:r></w:p></w:tc>"
    nested = (
        "<w:tc><w:tbl><w:tr>"
        + cell.format("IP65")
        + cell.format("IP67")
        + "</w:tr></w:tbl><w:p/></w:tc>"
    )
    raw = make_docx(
        "<w:tbl><w:tr>"
        + cell.format("Model")
        + cell.format("Rating")
        + cell.format("Price")
        + "</w:tr><w:tr>"
        + cell.format("NS-WB-02")
        + nested
        + cell.format("40")
        + "</w:tr><w:tr>"
        + cell.format("NS-WB-03")
        + cell.format("IP65 | IP67")
        + cell.format("45")
        + "</w:tr></w:tbl>"
    )
    (block,) = decode(DOCX, raw)["blocks"]
    assert block["t"] == (
        "Model | Rating | Price\nNS-WB-02 | IP65 / IP67 | 40\n"
        "NS-WB-03 | IP65 / IP67 | 45"
    )


def test_an_odd_grid_span_is_read_as_one_cell() -> None:
    cell = "<w:tc><w:p><w:r><w:t>{}</w:t></w:r></w:p></w:tc>"
    odd = '<w:tc><w:tcPr><w:gridSpan w:val="²"/></w:tcPr><w:p><w:r><w:t>B</w:t></w:r></w:p></w:tc>'
    raw = make_docx(
        "<w:tbl><w:tr>" + cell.format("A") + cell.format("B") + "</w:tr>"
        "<w:tr>" + cell.format("1") + odd + "</w:tr></w:tbl>"
    )
    (block,) = decode(DOCX, raw)["blocks"]
    assert block["t"].splitlines()[1] == "1 | B"


def test_a_line_break_inside_a_word_cell_keeps_the_row_on_one_line() -> None:
    cell = "<w:tc><w:p><w:r><w:t>{}</w:t></w:r></w:p></w:tc>"
    raw = make_docx(
        "<w:tbl><w:tr>" + cell.format("Model\ncode") + cell.format("Price") + "</w:tr>"
        "<w:tr>" + cell.format("NS-WB-02") + cell.format("40") + "</w:tr></w:tbl>"
    )
    (block,) = decode(DOCX, raw)["blocks"]
    assert block["t"] == "Model code | Price\nNS-WB-02 | 40"


def test_a_merged_cell_never_passes_the_table_s_own_columns() -> None:
    """A span wider than the table's grid stops at its last column, and a
    grid wider than any row's cells is kept."""
    cell = "<w:tc>{}<w:p><w:r><w:t>{}</w:t></w:r></w:p></w:tc>"
    span = '<w:tcPr><w:gridSpan w:val="{}"/></w:tcPr>'
    grid = "<w:tblGrid>" + "<w:gridCol/>" * 4 + "</w:tblGrid>"
    raw = make_docx(
        f"<w:tbl>{grid}<w:tr>"
        + cell.format(span.format(2), "Model")
        + cell.format(span.format(2), "Price")
        + "</w:tr><w:tr>"
        + cell.format("", "NS-WB-02")
        + cell.format(span.format(999999999), "40")
        + "</w:tr></w:tbl>"
    )
    (block,) = decode(DOCX, raw)["blocks"]
    assert block["t"] == "Model |  | Price | \nNS-WB-02 | 40 |  | "


def test_a_long_word_table_keeps_only_its_cells_text_in_memory() -> None:
    cell = (
        '<w:tc><w:tcPr><w:tcW w:w="2000"/></w:tcPr><w:p><w:pPr><w:spacing/></w:pPr>'
        "<w:r><w:rPr><w:b/></w:rPr><w:t>NS-</w:t></w:r><w:r><w:t>WB-02</w:t></w:r>"
        "</w:p></w:tc>"
    )
    raw = make_docx(f"<w:tbl>{f'<w:tr>{cell}{cell}</w:tr>' * 3}</w:tbl>")
    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        xml = archive.read("word/document.xml")
    (table,) = (len(list(part.iter())) for part in decode_module._docx_body(xml))
    # The table, its rows, and per cell: the cell, a paragraph and its text.
    assert table == 1 + 3 + 6 * 3
    (block,) = decode(DOCX, raw)["blocks"]
    assert block["t"] == "\n".join(["NS-WB-02 | NS-WB-02"] * 3)


def test_a_very_wide_word_table_stops_at_the_text_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each row is counted as it is read, so a short file that declares
    many columns is refused early."""
    from hailhq.core.knowledge import decode as module

    monkeypatch.setattr(module, "MAX_TEXT_BYTES", 10_000)
    wide = (
        '<w:tr><w:tc><w:tcPr><w:gridSpan w:val="1000"/></w:tcPr>'
        "<w:p><w:r><w:t>A</w:t></w:r></w:p></w:tc></w:tr>"
    )
    grid = "<w:tblGrid>" + "<w:gridCol/>" * 1000 + "</w:tblGrid>"
    raw = make_docx(f"<w:tbl>{grid}{wide * 50}</w:tbl>")
    with pytest.raises(DecodeError, match="of text"):
        decode(DOCX, raw)


def test_only_a_large_file_is_read_with_more_memory() -> None:
    assert memory_limit(500_000) == memory_limit(10 * 1024**2) == 1024**3
    assert memory_limit(20 * 1024**2) > 1024**3


def test_a_larger_file_gets_more_time_up_to_a_cap() -> None:
    mb = 1024**2
    assert cpu_seconds(1000) < cpu_seconds(10 * mb) < cpu_seconds(100 * mb)
    assert cpu_seconds(100 * mb) == cpu_seconds(1024 * mb)
    # Both children at their limit, and the waits, fit in the claim's lease.
    longest = 2 * (cpu_seconds(1024 * mb) + ingest_module._CHILD_WAIT_SECONDS)
    assert longest < 0.75 * ingest_module.LEASE.total_seconds()


def test_a_word_file_may_hold_thousands_of_photos() -> None:
    files = {f"word/media/image{i}.jpg": b"x" for i in range(3000)}
    raw = make_docx("<w:p><w:r><w:t>Hello there.</w:t></w:r></w:p>")
    out = io.BytesIO(raw)
    with zipfile.ZipFile(out, "a") as archive:
        for name, data in files.items():
            archive.writestr(name, data)
    assert decode(DOCX, out.getvalue())["blocks"][0]["t"] == "Hello there."


def test_a_large_pdf_is_opened_again_but_never_too_often() -> None:
    mb = 1024**2
    # Small: one open. Large: about one open for 50 MB.
    assert decode_module._pages_per_open(2000, 10 * mb, 0.01) == 2000
    assert decode_module._pages_per_open(2000, 1000 * mb, 0.01) == 100
    # Slow to open: 15 seconds of opening in all, at least one open.
    assert decode_module._pages_per_open(2000, 1000 * mb, 5.0) == 667
    assert decode_module._pages_per_open(2000, 1000 * mb, 40.0) == 2000


def test_a_long_table_is_read_and_cut_a_row_at_a_time(tmp_path, monkeypatch) -> None:
    """Memory does not grow with the rows: each goes to disk once read."""
    monkeypatch.setattr(tag_parts_module, "MAX_VALUES", 1_000)
    out = tmp_path / "out"
    monkeypatch.setattr(decode_module, "limit_process", lambda size: None)
    job = Job(pieces_path=str(tmp_path / "pieces"), max_pieces=100_000, tags="first")

    def peaks(rows: int) -> tuple[int, int]:
        raw = tmp_path / "file"
        raw.write_text("Serial,Kind\n" + "".join(f"{i},k\n" for i in range(rows)))
        monkeypatch.setattr(sys, "argv", ["decode", "text/csv", str(raw), str(out)])
        tracemalloc.start()
        try:
            decode_module.main()
            read = tracemalloc.get_traced_memory()[1]
            tracemalloc.reset_peak()
            with read_decoded(str(out)) as decoded:
                assert cut(decoded, job)["pieces"] == rows / 25
            return read, tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()

    (read, made), (read_more, made_more) = peaks(1_000), peaks(11_000)
    # The text itself and the pieces grow, far less than the rows would: a
    # row in memory takes some 300 bytes.
    assert (read_more - read) / 10_000 < 60
    assert (made_more - made) / 10_000 < 60


def test_a_disk_filled_by_a_sheet_s_rows_is_not_a_damaged_file() -> None:
    class Full:
        def append(self, row) -> None:
            raise OSError(errno.ENOSPC, "no space left")

    raw = _workbook({"Sheet": [["Serial"], ["SNTEST00017"]]})
    with pytest.raises(OSError) as full:
        decode(XLSX, raw, Full)
    assert full.value.errno == errno.ENOSPC


@pytest.mark.skipif(sys.platform != "linux", reason="Linux sets the memory limit")
async def test_millions_of_rows_are_read_within_the_real_limits(tmp_path) -> None:
    """In the real children, with a small file's memory: 4 million rows."""
    path = tmp_path / "file"
    path.write_text("Count\n" + "1\n" * 4_000_000)
    decoded = await ingest_module.decode_file("text/csv", str(path))
    made = await ingest_module.cut_file(
        decoded, name="counts.csv", max_pieces=10, tags="first"
    )
    assert made.count == 11
    assert "1 (4000000)" in made.parts[0]
