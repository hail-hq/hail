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
  "header": [column names], "rows": rows}]}``, each row being ``{"r": row
  number, "c": [cells]}``. They go to a file of their own as they are read
  (``rows``), so a table of any length takes little memory, and "rows" says
  where they are in it

On stdout: ``{}``, or ``{"formulas_without_value": count}``. A file it cannot
read gives ``{"error": reason}`` there, a short reason the worker shows the
customer (exit status 0, so ``run_isolated`` passes it on); a crash or a kill
gives nothing. Every decoded size is capped (``MAX_TEXT_BYTES``), so a zip
bomb stops early. There is no cap on pages, rows or sheets: what a file may
hold is the plan's storage and the workspace's pieces, and these caps only
protect the server.

* PDF: pypdfium2 (PDFium), text only. A PDF with almost no text (a scan)
  is refused: there is no OCR in v1.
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
import zipfile
from collections.abc import Callable
from xml.etree import ElementTree

import openpyxl
import pypdfium2 as pdfium
from hailhq.core.isolated_process import LARGE_FILE_BYTES
from hailhq.core.knowledge.rows import RowsFile, rows_path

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
# it has read, and a long text takes many times its size.
# A small file never does: a small one that needs it is packed to unpack huge.
_LARGE_MEMORY_BYTES = 1536 * 1024**2

_FULL_DISK = (errno.ENOSPC, errno.EDQUOT)

_W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"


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


def _table(name: str | None, lines, budget: _Budget, new_rows: Callable) -> dict | None:
    """A table from ``lines`` ((row number, raw cells) pairs, in order): the
    first line with a value is the header, empty lines are left out, and a
    table with no data row under its header is None. A title line above the
    real header becomes the header: guessing past it could turn a data row
    into column names. The rows go to what ``new_rows`` gives."""
    header: list[str] | None = None
    rows = new_rows()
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


def _csv(raw: bytes, budget: _Budget, new_rows: Callable) -> list[dict]:
    text = _text(raw)
    sample = text[:8192]
    try:
        dialect = csv.Sniffer().sniff(sample, delimiters=",;\t|")
    except csv.Error:
        dialect = csv.excel
    reader = csv.reader(io.StringIO(text), dialect)
    try:
        table = _table(None, enumerate(reader, start=1), budget, new_rows)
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


def _xlsx(raw: bytes, budget: _Budget, new_rows: Callable) -> tuple[list[dict], int]:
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
                new_rows,
            )
            if table is not None:
                tables.append(table)
    except DecodeError:
        raise
    except Exception as exc:
        if isinstance(exc, OSError) and exc.errno in _FULL_DISK:
            raise  # the rows' file, not this one (``report_full_disk``)
        raise DecodeError("the Excel file could not be read") from None
    finally:
        book.close()
    if not tables:
        raise DecodeError("the Excel file has no rows under a header")
    return tables, unsaved


def decode(content_type: str, raw: bytes | str, new_rows: Callable = list) -> dict:
    """The blocks or rows (see the module docstring) of a file, given as its
    bytes or its path. ``new_rows`` makes what a table's rows are added to.
    Raises ``DecodeError`` with a reason for the customer."""
    budget = _Budget()
    if content_type == "application/pdf":
        blocks = _pdf(raw, budget)
    elif content_type == DOCX:
        blocks = _docx(raw, budget)
    elif isinstance(raw, str):
        # Small types only (``KNOWLEDGE_MAX_OTHER_BYTES``).
        with open(raw, "rb") as file:
            return decode(content_type, file.read(), new_rows)
    elif content_type in ("text/plain", "text/markdown"):
        blocks = _paragraphs(
            _text(raw), None, budget, markdown=content_type == "text/markdown"
        )
    elif content_type == "text/csv":
        return {"tables": _csv(raw, budget, new_rows)}
    elif content_type == XLSX:
        tables, unsaved = _xlsx(raw, budget, new_rows)
        out: dict = {"tables": tables}
        if unsaved:
            out["formulas_without_value"] = unsaved
        return out
    else:
        raise DecodeError("this file type cannot be read")
    if not blocks:
        raise DecodeError("the file has no text")
    return {"blocks": blocks}


def memory_limit(size: int) -> int:
    """The memory a file of ``size`` bytes may be read in."""
    return _LARGE_MEMORY_BYTES if size > LARGE_FILE_BYTES else _MEMORY_BYTES


def cpu_seconds(size: int) -> int:
    """The CPU time a file of ``size`` bytes may take."""
    return min(_CPU_SECONDS + _CPU_SECONDS_PER_MB * (size // 1024**2), _MAX_CPU_SECONDS)


def limit_process(size: int) -> None:
    """Limits this child for a file of ``size`` bytes, and lets the process that
    started it go first (live calls go before both: the voicebot's
    ``cpu_shares`` in docker-compose.yml)."""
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
        if exc.errno not in _FULL_DISK:
            raise
        sys.stdout.write(json.dumps({"disk": exc.errno}))


def main() -> None:
    content_type, path, out = sys.argv[1:4]
    limit_process(os.path.getsize(path))
    with report_full_disk():
        try:
            with open(rows_path(out), "wb") as rows:
                result = decode(content_type, path, lambda: RowsFile(rows))
        except DecodeError as exc:
            sys.stdout.write(json.dumps({"error": str(exc)}))
            return
        unsaved = result.pop("formulas_without_value", 0)
        for table in result.get("tables", []):
            table["rows"] = table["rows"].where()
        with open(out, "w", encoding="utf-8") as file:
            json.dump(result, file, ensure_ascii=False)
        sys.stdout.write(
            json.dumps({"formulas_without_value": unsaved} if unsaved else {})
        )


if __name__ == "__main__":
    main()
