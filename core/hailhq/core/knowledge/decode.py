"""Reads one knowledge file into paragraphs or CSV rows, in a child process.

Run by ``hailhq.core.knowledge.ingest`` through ``run_isolated``
(``core/hailhq/core/isolated_process.py``): ``python -m
hailhq.core.knowledge.decode <content_type> <path> <output path>``: a large
file is read from disk, never held in memory whole. The child has no
credentials, sets its own CPU and memory limits, and is killed when its time
is up. It writes JSON to the output path, which ``cut`` reads:

* prose: ``{"blocks": [{"t": text, "p": page or null, "h": heading}]}``;
  a table in prose (a Markdown table, a Word table) is one block with
  ``"tb": true`` and one line per row, its header row first
* tables (CSV, Excel): ``{"tables": [{"name": sheet name or null,
  "header": [column names], "rows": [{"r": row number, "c": [cells]}]}]}``

On stdout: ``{}``, ``{"formulas_without_value": count}``, or for a PDF
``{"pages": [the pages with text]}``. A file it cannot
read gives ``{"error": reason}`` there, a short reason the worker shows the
customer (exit status 0, so ``run_isolated`` passes it on); a crash or a kill
gives nothing. Every decoded size is capped (``MAX_TEXT_BYTES``), so a zip
bomb stops early. There is no cap on pages, rows or sheets: what a file may
hold is the plan's storage and the workspace's pieces, and these caps only
protect the server.

* PDF: pypdfium2 (PDFium), text only. A PDF with almost no text (a scan)
  is refused: there is no OCR in v1. The worker then has a model find
  each page's tables (``pdf_pages``), from one-page PDFs this module cuts
  and the page's pieces of text (``split_pages``, the ``pages`` mode).
* DOCX: the zip's ``word/document.xml``, read with a size cap, no DTDs or
  entities. Paragraph styles named Heading or Title are headings; a table
  is one table block, a row per line as "cell | cell" (empty cells kept,
  and a merged cell followed by an empty cell per column it covers, so
  every row has the header's columns).
* TXT and Markdown: UTF-8 (a BOM is fine). Markdown ``#`` lines are headings,
  and a run of lines starting with ``|`` is a table block.
* CSV: one table, the first row being the header.
* XLSX: one table per worksheet (openpyxl, read only, cached values, no
  formulas run), one per visible sheet (hidden sheets are left out), its
  first row with a value being the header. ``formulas_without_value``: about how
  many formula cells had no saved result (read as empty), when any; a
  rough count of the whole package, for the log only. Every part
  of the package, whatever its name, is unpacked with a size cap; an XML
  part must be UTF-8 and declare no DTD or entity, before openpyxl reads
  it. openpyxl also parses through defusedxml.

pypdfium2/PDFium are Apache-2.0/BSD and openpyxl is MIT (AGPL-compatible). Imports no Hail code
that touches credentials or the network.
"""

from __future__ import annotations

import base64
import contextlib
import csv
import datetime
import errno
import io
import json
import math
import os
import re
import sys
import time
import unicodedata
import zipfile
from xml.etree import ElementTree

import openpyxl
import pypdfium2 as pdfium
import pypdfium2.raw as pdfium_c
from hailhq.core.isolated_process import LARGE_FILE_BYTES

try:
    import resource
except ImportError:  # pragma: no cover - not on Linux/macOS
    resource = None

__all__ = [
    "DecodeError",
    "cpu_seconds",
    "decode",
    "limit_process",
    "memory_limit",
    "report_full_disk",
]

PDF = "application/pdf"
DOCX = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
# The most text one file may give, in UTF-8 bytes: more than a CSV of the
# largest size gives (each comma becomes " | ").
MAX_TEXT_BYTES = 64 * 1024 * 1024
MAX_DOCX_XML_BYTES = 256 * 1024 * 1024
# Each photo of a Word or Excel file is a part.
MAX_ZIP_ENTRIES = 50_000
# PDFium keeps what it read of each page until the document closes, so a large
# PDF is opened again after about this many bytes of it. A damaged one is slow
# to open (its whole index is rebuilt), so opening takes at most this much CPU
# time in all.
_BYTES_PER_OPEN = 50 * 1024**2
_OPEN_SECONDS = 15
# Every part of an Excel package together, unpacked.
MAX_XLSX_XML_BYTES = 512 * 1024 * 1024
MAX_CSV_COLUMNS = 100
MAX_CELL_CHARS = 300
MAX_CARD_CHARS = 2000
# A PDF needs at least this much text per page on average, or it is a scan.
MIN_PDF_CHARS_PER_PAGE = 20
# CPU time grows with the file's size, up to a cap (``cpu_seconds``).
_CPU_SECONDS = 60
_CPU_SECONDS_PER_MB = 6
_MAX_CPU_SECONDS = 240
_MEMORY_BYTES = 1024**3
# A large file (``LARGE_FILE_BYTES``) gets more room: the PDF reader keeps parts
# it has read, and a table of a million short rows takes many times its size.
# A small file never does: a small one that needs it is packed to unpack huge.
_LARGE_MEMORY_BYTES = 1536 * 1024**2

_W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"


# ``python -m hailhq.core.knowledge.decode pages <i,j,...>`` (pages from 0),
# the PDF on stdin: ``{"pages": [{"pdf": base64, "pieces": [...]} or null,
# ...]}``, one PDF per page (``split_pages``). At most ``MAX_SPLIT_PAGES``
# pages per run, each at most ``MAX_PAGE_BYTES`` (under the model
# provider's request limit).
PAGES = "pages"
MAX_SPLIT_PAGES = 8
MAX_PAGE_BYTES = 4 * 1024 * 1024
# A gap in a line wider than this part of the text's height starts a new
# piece of text (a space is about a quarter of it).
_PIECE_GAP = 0.4
# How PDFium gives one character, by its code, for the hyphen that breaks a
# word over two lines. Its text of a whole page has U+FFFE there.
_BREAK_HYPHEN = 2


class DecodeError(ValueError):
    """A file that cannot be read; the message is for the customer."""


class _Budget:
    def __init__(self) -> None:
        self.used = 0

    def take(self, text: str) -> str:
        self.used += len(text.encode("utf-8")) + 1
        if self.used > MAX_TEXT_BYTES:
            raise DecodeError(
                f"the file has more than {MAX_TEXT_BYTES // (1024 * 1024)} MB of text"
            )
        return text


def _text(raw: bytes) -> str:
    if b"\x00" in raw:
        raise DecodeError("the file is not text")
    try:
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise DecodeError("the file is not UTF-8 text") from None


def _paragraphs(text: str, page: int | None, budget: _Budget, *, markdown: bool):
    blocks = []
    lines: list[str] = []
    rows: list[str] = []

    def end() -> None:
        if lines:
            joined = " ".join(lines).strip()
            if joined:
                blocks.append({"t": budget.take(joined), "p": page, "h": False})
            lines.clear()
        if len(rows) == 1:
            # One "|" line is not a table: it stays text.
            lines.append(rows.pop())
            end()
        elif rows:
            table = budget.take("\n".join(rows))
            blocks.append({"t": table, "p": page, "h": False, "tb": True})
            rows.clear()

    for line in text.splitlines():
        stripped = line.strip()
        if markdown and stripped.startswith("|"):
            if lines:
                end()
            rows.append(stripped)
            continue
        if rows:
            end()
        if not stripped:
            end()
        elif markdown and stripped.startswith("#"):
            end()
            title = stripped.lstrip("#").strip()
            if title:
                blocks.append({"t": budget.take(title), "p": page, "h": True})
        else:
            lines.append(stripped)
    end()
    return blocks


def _open_pdf(raw: bytes | str) -> pdfium.PdfDocument:
    try:
        return pdfium.PdfDocument(raw)
    except Exception:
        raise DecodeError("the PDF could not be opened") from None


def _pages_per_open(pages: int, size: int, open_s: float) -> int:
    opens = min(size / _BYTES_PER_OPEN, _OPEN_SECONDS / max(open_s, 0.001))
    return max(1, math.ceil(pages / max(1, math.floor(opens))))


def _pdf(raw: bytes | str, budget: _Budget):
    before = time.process_time()
    pdf = _open_pdf(raw)
    try:
        pages = len(pdf)
        size = len(raw) if isinstance(raw, bytes) else os.path.getsize(raw)
        step = _pages_per_open(pages, size, time.process_time() - before)
        blocks = []
        chars = 0
        for index in range(pages):
            if index and index % step == 0:
                pdf.close()
                pdf = _open_pdf(raw)
            page = pdf[index]
            try:
                textpage = page.get_textpage()
                try:
                    text = textpage.get_text_range()
                finally:
                    textpage.close()
            finally:
                page.close()
            chars += len(text.strip())
            blocks.extend(_paragraphs(text, index + 1, budget, markdown=False))
    finally:
        pdf.close()
    if pages == 0 or chars < MIN_PDF_CHARS_PER_PAGE * pages:
        raise DecodeError(
            "the pages are pictures with no text in them, so there is nothing "
            "to search"
        )
    return blocks


def _docx(raw: bytes | str, budget: _Budget):
    try:
        archive = zipfile.ZipFile(io.BytesIO(raw) if isinstance(raw, bytes) else raw)
    except zipfile.BadZipFile:
        raise DecodeError("the DOCX file could not be opened") from None
    with archive:
        infos = archive.infolist()
        if len(infos) > MAX_ZIP_ENTRIES:
            raise DecodeError("the DOCX file has too many parts")
        try:
            info = archive.getinfo("word/document.xml")
        except KeyError:
            raise DecodeError("the file is not a Word document") from None
        if info.file_size > MAX_DOCX_XML_BYTES:
            raise DecodeError("the Word document is too large once unpacked")
        # The size in the header can lie: read at most the cap, whatever it says.
        with archive.open(info) as part:
            xml = part.read(MAX_DOCX_XML_BYTES + 1)
        if len(xml) > MAX_DOCX_XML_BYTES:
            raise DecodeError("the Word document is too large once unpacked")
    # Entities need a DOCTYPE (always upper case in XML): none is allowed.
    if b"<!DOCTYPE" in xml or b"<!ENTITY" in xml:
        raise DecodeError("the Word document has unsupported XML declarations")
    blocks: list[dict] = []
    try:
        for part in _docx_body(xml):
            blocks.extend(_docx_part(part, budget))
    except ElementTree.ParseError:
        raise DecodeError("the Word document could not be read") from None
    return blocks


def _docx_body(xml: bytes):
    """The body's children, one at a time, each dropped once read, and each
    table cell cut to its text: a long document's or table's whole tree would
    take many times its size in memory."""
    path = []
    for event, node in ElementTree.iterparse(io.BytesIO(xml), ("start", "end")):
        if event == "start":
            path.append(node)
            continue
        path.pop()
        if node.tag == f"{_W}tc":
            _docx_cell_to_text(node)
        if len(path) == 2 and path[1].tag == f"{_W}body":
            yield node
            path[1].clear()


def _docx_cell_to_text(cell) -> None:
    """Replace what a table cell holds with its text in one paragraph, which
    ``_docx_text`` reads the same. Its ``gridSpan`` stays (``_docx_row``)."""
    text = _docx_text(cell)
    merged = cell.find(f"{_W}tcPr/{_W}gridSpan") is not None
    cell[:] = [cell.find(f"{_W}tcPr")] if merged else []
    if text:
        paragraph = ElementTree.SubElement(cell, f"{_W}p")
        ElementTree.SubElement(paragraph, f"{_W}t").text = text


def _docx_part(part, budget: _Budget) -> list[dict]:
    blocks = []
    for kind, node in _docx_blocks([part]):
        if kind == "p":
            text = _docx_text(node).strip()
            if text:
                style = node.find(f"{_W}pPr/{_W}pStyle")
                name = (style.get(f"{_W}val") or "") if style is not None else ""
                heading = name.lower().startswith(("heading", "title"))
                blocks.append({"t": budget.take(text), "p": None, "h": heading})
        else:
            columns = _docx_columns(node)
            lines = []
            for row in _unwrapped(node, "tr"):
                cells = _docx_row(row, columns)
                if cells:
                    # Counted row by row: a file that declares a very
                    # wide table stops at the cap, not after it.
                    lines.append(budget.take(" | ".join(cells)))
            if lines:
                table = "\n".join(lines)
                blocks.append({"t": table, "p": None, "h": False, "tb": True})
    return blocks


# Elements that only wrap content: a content control and custom XML.
_WRAPPERS = (f"{_W}sdt", f"{_W}customXml")


def _docx_columns(table) -> int:
    """How many columns a table has: what its grid declares (``tblGrid``),
    or its longest row when the file has no grid or one that is too short."""
    grid = len(table.findall(f"{_W}tblGrid/{_W}gridCol"))
    rows = _unwrapped(table, "tr")
    return max(grid, *(sum(1 for _ in _unwrapped(row, "tc")) for row in rows), 0)


def _docx_row(row, columns: int) -> list[str]:
    """A table row's cells as text. A merged cell (``gridSpan``) is
    followed by an empty cell for each column it covers, so the next
    values stay under their own column names. A row that starts some
    columns in (``gridBefore``) starts with an empty cell for each. These
    empty cells never take a row past the table's ``columns``. A "|"
    inside a cell (typed, or a nested table's) is written "/", as in
    ``_cell``, so it never reads as a column break, and a line break inside
    a cell is a space, so a row stays on one line. A row with no text
    gives no cells."""
    read = [
        (cell, " ".join(_docx_text(cell).replace("|", "/").split()))
        for cell in _unwrapped(row, "tc")
    ]
    if not any(text for _, text in read):
        return []
    before = _grid_count(row.find(f"{_W}trPr/{_W}gridBefore"))
    cells = [""] * min(before, columns)
    for cell, text in read:
        cells.append(text)
        span = _grid_count(cell.find(f"{_W}tcPr/{_W}gridSpan"))
        cells.extend([""] * min(span - 1, columns - len(cells)))
    return cells


def _grid_count(node) -> int:
    """A ``gridSpan`` or ``gridBefore`` value; 0 when absent or not a
    number."""
    value = (node.get(f"{_W}val") or "") if node is not None else ""
    return int(value) if value.isdecimal() and value.isascii() else 0


def _unwrapped(node, tag: str):
    """``node``'s children named ``tag``, looking through content controls
    and custom XML, never into a nested table."""
    for child in node:
        if child.tag == f"{_W}{tag}":
            yield child
        elif child.tag in _WRAPPERS:
            inner = child.find(f"{_W}sdtContent")
            yield from _unwrapped(inner if inner is not None else child, tag)


def _docx_blocks(node):
    """The paragraphs and tables of a body or cell, in order, through
    wrappers: ("p", paragraph) or ("tbl", table)."""
    for child in node:
        if child.tag == f"{_W}p":
            yield "p", child
        elif child.tag == f"{_W}tbl":
            yield "tbl", child
        elif child.tag in _WRAPPERS:
            inner = child.find(f"{_W}sdtContent")
            yield from _docx_blocks(inner if inner is not None else child)


def _docx_text(node) -> str:
    """The text of a paragraph, or of a cell: its paragraphs and nested
    tables joined with spaces (a nested row as "cell | cell")."""
    if node.tag == f"{_W}p":
        return "".join(
            (t.text or "") if t.tag == f"{_W}t" else "\t" if t.tag == f"{_W}tab" else ""
            for t in node.iter()
        )
    parts = []
    for kind, child in _docx_blocks(node):
        if kind == "p":
            parts.append(_docx_text(child).strip())
        else:
            for row in _unwrapped(child, "tr"):
                cells = [_docx_text(c).strip() for c in _unwrapped(row, "tc")]
                parts.append(" | ".join(c for c in cells if c))
    return " ".join(p for p in parts if p)


def _cell(value) -> str:
    """One cell as text, whitespace collapsed and capped. A whole number
    stored as a float is written without ".0"; a date without a time is
    written as a date."""
    if value is None:
        return ""
    if isinstance(value, bool):
        text = "TRUE" if value else "FALSE"
    elif isinstance(value, float) and value.is_integer():
        text = str(int(value))
    elif isinstance(value, datetime.datetime):
        text = (
            value.date().isoformat()
            if value.time() == datetime.time()
            else value.isoformat()
        )
    elif isinstance(value, (datetime.date, datetime.time)):
        text = value.isoformat()
    else:
        text = str(value)
    # "|" separates cells in a table piece: one inside a value would read
    # as an extra column.
    return " ".join(text.replace("|", "/").split())[:MAX_CELL_CHARS]


def _table(name: str | None, lines, budget: _Budget) -> dict | None:
    """A table from ``lines`` ((row number, raw cells) pairs, in order): the
    first line with a value is the header, empty lines are left out, and a
    table with no data row under its header is None. A title line above the
    real header becomes the header: guessing past it could turn a data row
    into column names."""
    header: list[str] | None = None
    rows = []
    for number, raw in lines:
        cells = [_cell(v) for v in list(raw)[:MAX_CSV_COLUMNS]]
        while cells and not cells[-1]:
            cells.pop()
        if not cells:
            continue
        if header is None:
            header = cells
            budget.take(" | ".join(header))
            continue
        budget.take(" | ".join(cells))
        rows.append({"r": number, "c": cells})
    if header is None or not rows:
        return None
    return {"name": name, "header": header, "rows": rows}


def _csv(raw: bytes, budget: _Budget) -> list[dict]:
    text = _text(raw)
    sample = text[:8192]
    try:
        dialect = csv.Sniffer().sniff(sample, delimiters=",;\t|")
    except csv.Error:
        dialect = csv.excel
    reader = csv.reader(io.StringIO(text), dialect)
    try:
        table = _table(None, enumerate(reader, start=1), budget)
    except csv.Error:
        raise DecodeError("the CSV file could not be read") from None
    if table is None:
        raise DecodeError("the CSV file has no rows under its header")
    return [table]


# Byte order marks and NUL patterns of UTF-16 and UTF-32 text: an XML part
# in either could hide a DTD from a byte search, so such parts are refused.
_WIDE_STARTS = (
    b"\xff\xfe",
    b"\xfe\xff",
    b"<\x00",
    b"\x00<",
    b"\x00\x00\x00<",
    b"<\x00\x00\x00",
)
_UTF8_BOM = b"\xef\xbb\xbf"
_DECLARED_ENCODING = re.compile(
    rb"^<\?xml[^>]*encoding\s*=\s*[\"']([A-Za-z0-9._-]+)[\"']"
)


# A formula cell whose file holds no saved result: its <f> closes the cell
# with no <v> after it. openpyxl reads such a cell as empty.
_UNSAVED_FORMULA = re.compile(rb"(?:</f>|<f\b[^>]*/>)\s*(?:<v\s*/>|<v>\s*</v>)?\s*</c>")


def _xlsx_checked(raw: bytes) -> int:
    """Every part of the package, whatever its name, is unpacked with a cap
    on its real (not declared) size, in total too. A part that is XML must
    be UTF-8 (a wider encoding could hide a DTD from the byte search below)
    and declare no DTD or entity, before openpyxl parses anything. Other
    parts (images, binary settings) are never parsed as XML. Returns the
    number of formula cells with no saved result."""
    try:
        archive = zipfile.ZipFile(io.BytesIO(raw))
    except zipfile.BadZipFile:
        raise DecodeError("the Excel file could not be opened") from None
    total = 0
    unsaved = 0
    with archive:
        infos = archive.infolist()
        if len(infos) > MAX_ZIP_ENTRIES:
            raise DecodeError("the Excel file has too many parts")
        for info in infos:
            if info.is_dir():
                continue
            try:
                with archive.open(info) as part:
                    data = part.read(MAX_XLSX_XML_BYTES - total + 1)
            except (zipfile.BadZipFile, NotImplementedError, OSError, RuntimeError):
                raise DecodeError("the Excel file could not be opened") from None
            total += len(data)
            if total > MAX_XLSX_XML_BYTES:
                raise DecodeError("the Excel file is too large once unpacked")
            _xml_part_checked(data)
            if info.filename.startswith("xl/worksheets/"):
                unsaved += len(_UNSAVED_FORMULA.findall(data))
    return unsaved


def _xml_part_checked(data: bytes) -> None:
    head = data.lstrip(b" \t\r\n")
    if head.startswith(_WIDE_STARTS) or head.startswith(b"\x00\x00\xfe\xff"):
        raise DecodeError("the Excel file has a part in an unsupported text encoding")
    if head.startswith(_UTF8_BOM):
        head = head[len(_UTF8_BOM) :].lstrip(b" \t\r\n")
    if not head.startswith(b"<"):
        return  # not XML: openpyxl never parses it as XML
    declared = _DECLARED_ENCODING.match(head)
    if declared and declared.group(1).lower() not in (b"utf-8", b"utf8"):
        raise DecodeError("the Excel file has a part in an unsupported text encoding")
    if b"<!DOCTYPE" in data or b"<!ENTITY" in data:
        raise DecodeError("the Excel file has unsupported XML declarations")


def _xlsx(raw: bytes, budget: _Budget) -> tuple[list[dict], int]:
    """One table per visible worksheet. Hidden sheets are left out: people
    hide internal data (costs, notes) there. Formula cells with no saved
    result read as empty; their count is returned so the worker logs it."""
    unsaved = _xlsx_checked(raw)
    try:
        book = openpyxl.load_workbook(
            io.BytesIO(raw), read_only=True, data_only=True, keep_links=False
        )
    except Exception:
        raise DecodeError("the Excel file could not be read") from None
    tables = []
    try:
        for sheet in book.worksheets:
            if getattr(sheet, "sheet_state", "visible") != "visible":
                continue
            # Read-only mode stops at the size the sheet declares, which some
            # exporters write wrong: read every row and column there is.
            sheet.reset_dimensions()
            lines = (
                (number, row)
                for number, row in enumerate(sheet.iter_rows(values_only=True), start=1)
            )
            table = _table(
                " ".join(str(sheet.title).split())[:MAX_CELL_CHARS] or None,
                lines,
                budget,
            )
            if table is not None:
                tables.append(table)
    except DecodeError:
        raise
    except Exception:
        raise DecodeError("the Excel file could not be read") from None
    finally:
        book.close()
    if not tables:
        raise DecodeError("the Excel file has no rows under a header")
    return tables, unsaved


def decode(content_type: str, raw: bytes | str) -> dict:
    """The blocks or rows (see the module docstring) of a file, given as its
    bytes or its path. Raises
    ``DecodeError`` with a reason for the customer."""
    budget = _Budget()
    if content_type == PDF:
        blocks = _pdf(raw, budget)
    elif content_type == DOCX:
        blocks = _docx(raw, budget)
    elif isinstance(raw, str):
        # Small types only (``KNOWLEDGE_MAX_OTHER_BYTES``).
        with open(raw, "rb") as file:
            return decode(content_type, file.read())
    elif content_type in ("text/plain", "text/markdown"):
        blocks = _paragraphs(
            _text(raw), None, budget, markdown=content_type == "text/markdown"
        )
    elif content_type == "text/csv":
        return {"tables": _csv(raw, budget)}
    elif content_type == XLSX:
        tables, unsaved = _xlsx(raw, budget)
        out: dict = {"tables": tables}
        if unsaved:
            out["formulas_without_value"] = unsaved
        return out
    else:
        raise DecodeError("this file type cannot be read")
    if not blocks:
        raise DecodeError("the file has no text")
    return {"blocks": blocks}


def _visible(page) -> tuple[float, float, float, float]:
    """The visible part of the page as PDFium shows it: the crop box, cut to
    the media box (a file may give a larger one, or its corners swapped)."""

    def corners(box) -> tuple[float, float, float, float]:
        x0, y0, x1, y1 = box
        return min(x0, x1), min(y0, y1), max(x0, x1), max(y0, y1)

    crop, media = corners(page.get_cropbox()), corners(page.get_mediabox())
    return (
        max(crop[0], media[0]),
        max(crop[1], media[1]),
        min(crop[2], media[2]),
        min(crop[3], media[3]),
    )


def _turned(box, page) -> tuple[float, float, float, float]:
    """A character's box (left, bottom, right, top, in the PDF's own space)
    as left, top, right, bottom on the page as it is shown: from the top
    left corner of its visible part, turned when the page is."""
    x0, y0, x1, y1 = _visible(page)
    left, bottom, right, top = box
    left, right, top, bottom = left - x0, right - x0, y1 - top, y1 - bottom
    width, height = x1 - x0, y1 - y0
    for _ in range(page.get_rotation() // 90):
        left, top, right, bottom = height - bottom, left, height - top, right
        width, height = height, width
    return left, top, right, bottom


def _along(box, turn: int) -> tuple[float, float]:
    """Where ``box`` starts and ends in the direction its text runs:
    ``turn`` quarter turns to the right (1 is down the page, 3 is up)."""
    left, top, right, bottom = box
    return ((left, right), (top, bottom), (-right, -left), (-bottom, -top))[turn]


def _right_to_left(char: str) -> bool:
    return unicodedata.bidirectional(char) in ("R", "AL")


def page_pieces(page) -> list[list]:
    """The page's text as pieces, in PDFium's order: text printed together
    on one line, ended by a gap (the next column) or a new line. A line may
    be turned (column names written up the page) or run right to left. Each
    is ``[text, left, right, top, bottom]`` in points (``pdf_tables.Piece``).
    Text outside the visible page is left out."""
    width, height = page.get_size()
    textpage = page.get_textpage()
    # Each piece's text, its box (left, top, right, bottom) and its turn.
    pieces: list[tuple[str, tuple[float, float, float, float], int]] = []
    try:
        last = None
        space = False
        first_half = 0
        for index in range(textpage.count_chars()):
            code = pdfium_c.FPDFText_GetUnicode(textpage.raw, index)
            if 0xD800 <= code < 0xDC00:
                # The first half of a character past U+FFFF: PDFium gives
                # it as two.
                first_half = code
                continue
            if first_half and 0xDC00 <= code < 0xE000:
                code = 0x10000 + ((first_half - 0xD800) << 10) + (code - 0xDC00)
            first_half = 0
            char = chr(code) if code and not 0xD800 <= code < 0xE000 else " "
            if code == _BREAK_HYPHEN:
                char = "\ufffe"  # joined by ``pdf_tables.joined``
            if char.isspace():
                space = True
                continue
            box = _turned(textpage.get_charbox(index, loose=True), page)
            left, top, right, bottom = box
            if pieces and last == box:
                # The next letter of a ligature: PDFium gives them one box.
                text, *rest = pieces[-1]
                pieces[-1] = (text + char, *rest)
                continue
            last = box
            if not (
                0 <= (left + right) / 2 <= width and 0 <= (top + bottom) / 2 <= height
            ):
                space = True
                last = None
                continue
            angle = pdfium_c.FPDFText_GetCharAngle(textpage.raw, index)
            turn = (round(angle / (math.pi / 2)) + page.get_rotation() // 90) % 4
            if pieces and pieces[-1][2] == turn:
                text, held, _ = pieces[-1]
                start, end = _along(box, turn)
                held_start, held_end = _along(held, turn)
                # The line's own height: its box across the way it runs.
                low, high = _along(box, (turn + 1) % 2)
                held_low, held_high = _along(held, (turn + 1) % 2)
                size = max(high - low, 1.0)
                same_line = (
                    low < (held_low + held_high) / 2 < high
                    or held_low < (low + high) / 2 < held_high
                )
                gaps = [start - held_end]
                if _right_to_left(char) or _right_to_left(text[-1]):
                    gaps.append(held_start - end)
                if same_line and any(
                    -size / 2 <= gap <= _PIECE_GAP * size for gap in gaps
                ):
                    box = (
                        min(held[0], left),
                        min(held[1], top),
                        max(held[2], right),
                        max(held[3], bottom),
                    )
                    pieces[-1] = (f"{text} {char}" if space else text + char, box, turn)
                    space = False
                    continue
            pieces.append((char, box, turn))
            space = False
    finally:
        textpage.close()
    return [
        [text, *(round(v, 1) for v in (left, right, top, bottom))]
        for text, (left, top, right, bottom), _ in pieces
    ]


def split_pages(raw: bytes | str, indexes: list[int]) -> list[dict | None]:
    """Each page of ``indexes`` (from 0) of a PDF, given as its bytes or its
    path, as a PDF of its own (``pdf``) with
    its text (``pieces``, ``page_pieces``), for the page reader
    (``knowledge.pdf_pages``). None for a page past the end or over
    ``MAX_PAGE_BYTES`` (large pictures: it keeps its plain text)."""
    pdf = _open_pdf(raw)
    out: list[dict | None] = []
    with pdf:
        for index in indexes[:MAX_SPLIT_PAGES]:
            if not 0 <= index < len(pdf):
                out.append(None)
                continue
            single = pdfium.PdfDocument.new()
            try:
                single.import_pages(pdf, [index])
                buffer = io.BytesIO()
                single.save(buffer)
            finally:
                single.close()
            data = buffer.getvalue()
            if len(data) > MAX_PAGE_BYTES:
                out.append(None)
                continue
            page = pdf[index]
            try:
                out.append({"pdf": data, "pieces": page_pieces(page)})
            finally:
                page.close()
    return out


def _main_pages(indexes: str, path: str) -> None:
    try:
        pages = split_pages(path, [int(i) for i in indexes.split(",") if i])
    except (DecodeError, ValueError) as exc:
        sys.stdout.write(json.dumps({"error": str(exc)}))
        return
    encoded = [
        None if p is None else {**p, "pdf": base64.b64encode(p["pdf"]).decode()}
        for p in pages
    ]
    sys.stdout.write(json.dumps({"pages": encoded}))


def memory_limit(size: int) -> int:
    """The memory a file of ``size`` bytes may be read in."""
    return _LARGE_MEMORY_BYTES if size > LARGE_FILE_BYTES else _MEMORY_BYTES


def cpu_seconds(size: int) -> int:
    """The CPU time a file of ``size`` bytes may take."""
    return min(_CPU_SECONDS + _CPU_SECONDS_PER_MB * (size // 1024**2), _MAX_CPU_SECONDS)


def limit_process(path: str) -> None:
    """Limits this child for the file at ``path``, and lets the process that
    started it go first (live calls go before both: the voicebot's
    ``cpu_shares`` in docker-compose.yml)."""
    size = os.path.getsize(path)
    try:
        os.nice(10)
        if resource is not None:
            cpu = cpu_seconds(size)
            resource.setrlimit(resource.RLIMIT_CPU, (cpu, cpu))
            if sys.platform == "linux":
                memory = memory_limit(size)
                resource.setrlimit(resource.RLIMIT_AS, (memory, memory))
    except (ValueError, OSError):
        pass


@contextlib.contextmanager
def report_full_disk():
    """A disk that takes no more is this server's, not the file's: said on
    stdout, so the file waits."""
    try:
        yield
    except OSError as exc:
        if exc.errno not in (errno.ENOSPC, errno.EDQUOT):
            raise
        sys.stdout.write(json.dumps({"disk": exc.errno}))


def main() -> None:
    content_type, path, out = sys.argv[1:4]
    limit_process(path)
    if content_type == PAGES:
        # ``out`` is the pages' numbers here.
        _main_pages(out, path)
        return
    try:
        result = decode(content_type, path)
    except DecodeError as exc:
        sys.stdout.write(json.dumps({"error": str(exc)}))
        return
    unsaved = result.pop("formulas_without_value", 0)
    summary: dict = {"formulas_without_value": unsaved} if unsaved else {}
    if content_type == PDF:
        summary["pages"] = sorted({b["p"] for b in result["blocks"]})
    with report_full_disk():
        with open(out, "w", encoding="utf-8") as file:
            json.dump(result, file, ensure_ascii=False)
        sys.stdout.write(json.dumps(summary))


if __name__ == "__main__":
    main()
