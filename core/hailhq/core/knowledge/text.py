"""Search words and pieces for the knowledge base, in every language.

``terms`` is the one tokenizer both keyword searches use: the in-call BM25
(``index``) and the SQL search (``search``), from the words stored in
``knowledge_pieces.terms``. So the two never disagree.

* Scripts written without spaces (Chinese, Japanese, Thai, Lao, Khmer,
  Myanmar) give overlapping character pairs ("bigrams"): a word of any
  length is found by its pairs, with no dictionary.
* Other scripts give their words, lowercased (``casefold``). Latin words
  also lose their accents, so "garantia" finds "garantía".
* IDs and serial numbers: speech-to-text writes "NS-BAT-48V-100" as
  "NS BAT 48V 100" or "nsbat 48 v 100". A run of short parts with a digit
  among them, apart by spaces, dashes, dots, slashes or underscores, also
  gives its parts joined and lowercased (``compact_id``), so every spelling
  meets the same word. Two or three parts with no digit are joined only
  across dashes ("Wi-Fi" gives "wifi"); joining "e.g" or "and/or" would only
  add noise.

``chunk_blocks`` cuts prose into pieces of about 300 to 500 tokens on
headings and paragraphs, with about 50 tokens of overlap, keeping the page
each piece starts on. A table in prose is never read under another
section: a table that fits in one piece is kept whole and shares a piece
only with text under its own heading; a longer one gets pieces of its own,
each with its heading and the table's header row, then as many rows as
fit. So a figure is always read under its section and its column names.
Tokens are
estimated (``estimate_tokens``), not
counted with the hosted model's tokenizer; a piece stays far under the
model's input limit (2,048 tokens for gemini-embedding-001) in every
script.
"""

from __future__ import annotations

import unicodedata
from collections import deque
from collections.abc import Callable, Iterable
from dataclasses import dataclass

import regex

__all__ = [
    "KNOWLEDGE_FILE_EXTENSIONS",
    "MAX_PIECE_TOKENS",
    "OVERLAP_TOKENS",
    "PIECE_ROW_BYTES",
    "PIECE_VECTOR_BYTES",
    "ROWS_PER_PIECE",
    "TARGET_PIECE_TOKENS",
    "Block",
    "Chunk",
    "chunk_blocks",
    "chunk_tables",
    "compact_id",
    "estimate_tokens",
    "piece_bytes",
    "query_terms",
    "terms",
]

TARGET_PIECE_TOKENS = 400
MAX_PIECE_TOKENS = 500
OVERLAP_TOKENS = 50
# A heading starts a new piece once the current one has this many tokens.
_MIN_TOKENS_BEFORE_HEADING = 200
# A heading repeated in front of a piece is cut to this many characters.
_HEADING_CHARS = 120
# Longer words are cut: Postgres refuses a lexeme over 2047 bytes, and no
# question names such a word anyway.
_MAX_WORD_CHARS = 100

_NO_SPACE = r"\p{Han}\p{Hiragana}\p{Katakana}\p{Thai}\p{Lao}\p{Khmer}\p{Myanmar}"
_TOKEN = regex.compile(rf"(?P<run>[{_NO_SPACE}]+)|(?P<word>[\p{{L}}\p{{N}}\p{{M}}]+)")
_LATIN = regex.compile(r"[\p{Latin}\p{N}\p{M}]+")
# For ``estimate_tokens``: words (any letters, digits and marks), any
# other mark, and the no-space-script characters inside a word.
_ESTIMATE = regex.compile(r"(?P<word>[\p{L}\p{N}\p{M}]+)|\S")
_NO_SPACE_CHAR = regex.compile(rf"[{_NO_SPACE}]")
# Characters per token assumed for a word: about 4 in English. Some
# scripts take two or three times more tokens, which still keeps a piece of
# ``MAX_PIECE_TOKENS`` far under the model's 2,048.
_CHARS_PER_TOKEN = 4
# The parts of an ID: letters and digits, apart by at most one of these.
_ID_PART = regex.compile(r"[\p{L}\p{N}]+")
_ID_SEPARATORS = frozenset(" -./_")
_ID_PART_MAX = 10
_ID_PARTS_MAX = 6
_ID_MAX = 32
# Words with no digit are joined only across dashes, at most this many.
_DASH_JOIN_PARTS = 3
# A query keeps at most this many distinct words (the SQL search runs one
# lookup per word).
MAX_QUERY_TERMS = 24


def _fold(word: str) -> str:
    if _LATIN.fullmatch(word):
        word = "".join(
            c
            for c in unicodedata.normalize("NFD", word)
            if not unicodedata.combining(c)
        )
    return word


def estimate_tokens(text: str) -> int:
    """About how many model tokens ``text`` takes: one per character in
    scripts written without spaces (Chinese, Japanese, Thai), one per 4
    characters of a word elsewhere (at least one), one per other mark."""
    count = 0
    for match in _ESTIMATE.finditer(text):
        word = match.group("word")
        if word is None:
            count += 1
            continue
        # Each no-space character, plus the rest by length (at least 1).
        dense = len(_NO_SPACE_CHAR.findall(word))
        rest = len(word) - dense
        count += dense + (-(-rest // _CHARS_PER_TOKEN) if rest or not dense else 0)
    return count


def compact_id(text: str) -> str:
    """``text`` lowercased with spaces, dashes, dots, slashes and underscores
    removed: "NS-BAT 48V/100" is "nsbat48v100". The search words hold this
    form for runs with a digit (see the module docstring)."""
    return "".join(_ID_PART.findall(unicodedata.normalize("NFKC", text).casefold()))


def _id_terms(text: str) -> Iterable[str]:
    parts = list(_ID_PART.finditer(text))
    group: list[str] = []
    # gaps[i] is the separator before group[i + 1].
    gaps: list[str] = []
    for i, part in enumerate(parts):
        word = part.group()
        if len(word) > _ID_PART_MAX:
            yield from _id_runs(group, gaps)
            group, gaps = [], []
            continue
        if group:
            gap = text[parts[i - 1].end() : part.start()]
            if len(gap) != 1 or gap not in _ID_SEPARATORS:
                yield from _id_runs(group, gaps)
                group, gaps = [], []
            else:
                gaps.append(gap)
        group.append(word)
    yield from _id_runs(group, gaps)


def _id_runs(group: list[str], gaps: list[str]) -> Iterable[str]:
    """Every run of 2 to 6 neighbouring parts, joined, that has a digit, or
    of 2 to 3 parts joined by dashes only ("Wi-Fi" gives "wifi", so "wifi"
    finds it)."""
    for start in range(len(group)):
        for end in range(start + 2, min(len(group), start + _ID_PARTS_MAX) + 1):
            joined = "".join(group[start:end])
            if len(joined) > _ID_MAX:
                break
            if any(c.isdigit() for c in joined) or (
                end - start <= _DASH_JOIN_PARTS
                and all(g == "-" for g in gaps[start : end - 1])
            ):
                yield joined


def terms(text: str) -> list[str]:
    """The search words of ``text``, in order, repeats kept (BM25 counts
    them). Every word is letters, digits and marks only."""
    text = unicodedata.normalize("NFKC", text).casefold()
    out: list[str] = []
    for match in _TOKEN.finditer(text):
        run = match.group("run")
        if run is not None:
            if len(run) == 1:
                out.append(run)
            else:
                out.extend(run[i : i + 2] for i in range(len(run) - 1))
        else:
            # A mark on its own (a PDF can write an accent apart from its
            # letter) folds to nothing, and Postgres refuses an empty lexeme.
            word = _fold(match.group("word"))[:_MAX_WORD_CHARS]
            if word:
                out.append(word)
    out.extend(_id_terms(text))
    return out


# The file name extensions of each knowledge type, without the dot: a
# name's search words leave these out (``name_terms``). Kept here, not in
# ``file_uploads``: ``cut`` imports this module in a credential-free child
# process, which must not load the settings, boto3 or SQLAlchemy.
KNOWLEDGE_FILE_EXTENSIONS: dict[str, tuple[str, ...]] = {
    "application/pdf": ("pdf",),
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": (
        "docx",
    ),
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": ("xlsx",),
    "text/plain": ("txt",),
    "text/markdown": ("md", "markdown"),
    "text/csv": ("csv",),
}
_EXTENSIONS = frozenset(e for ext in KNOWLEDGE_FILE_EXTENSIONS.values() for e in ext)


def name_terms(document_name: str) -> list[str]:
    """The distinct search words of a file's name, without its extension.
    A file name often says what every piece of the file is about (a model,
    a series, "warranty") when a piece's own text does not: a warranty's
    second page never names its series again. Searches count them once per
    document (``MemoryIndex``, ``search_pieces``), not in every piece: a
    10,000-row list would otherwise make its name's words common. Only the
    extension of a file type the knowledge base reads is dropped
    (``KNOWLEDGE_FILE_EXTENSIONS``), the same on every host: a typed name
    ("Inverter QRV-X 1.5kW", "Inverter QRV.C") keeps every word."""
    stem, dot, extension = document_name.rpartition(".")
    is_extension = bool(dot and stem) and extension.casefold() in _EXTENSIONS
    name = stem if is_extension else document_name
    return list(dict.fromkeys(terms(name)))


def query_terms(text: str) -> list[str]:
    """The distinct search words of a question, at most ``MAX_QUERY_TERMS``,
    in order of first use."""
    return list(dict.fromkeys(terms(text)))[:MAX_QUERY_TERMS]


@dataclass(frozen=True)
class Block:
    """A paragraph (or heading) of a decoded document."""

    text: str
    page: int | None = None
    heading: bool = False
    # A table in prose: one row per line, its header row first.
    table: bool = False


@dataclass(frozen=True)
class Chunk:
    """One piece to store: its text and where it starts."""

    text: str
    page: int | None = None
    csv_row: int | None = None


_SENTENCE_END = regex.compile(r"(?<=[.!?;:。！？；])\s+|(?<=[。！？])")


def _split_long(text: str, max_tokens: int, count: Callable[[str], int]) -> list[str]:
    """``text`` in parts of at most ``max_tokens``: by sentences, then by
    words, then by characters (scripts with no spaces)."""
    if count(text) <= max_tokens:
        return [text]
    parts: list[str] = []
    for sentence in (s for s in _SENTENCE_END.split(text) if s and s.strip()):
        if count(sentence) <= max_tokens:
            parts.append(sentence)
            continue
        words = sentence.split()
        if len(words) > 1:
            # Word counts add up (the tokenizers split on spaces first), so
            # each word is counted once: linear in the sentence's length.
            current: list[str] = []
            size = 0
            for word in words:
                cost = count(word)
                if cost > max_tokens:
                    if current:
                        parts.append(" ".join(current))
                        current, size = [], 0
                    parts.extend(_split_long(word, max_tokens, count))
                    continue
                if current and size + cost > max_tokens:
                    parts.append(" ".join(current))
                    current, size = [], 0
                current.append(word)
                size += cost
            if current:
                parts.append(" ".join(current))
            continue
        # One very long word or a run with no spaces: halve it.
        if len(sentence) < 2:
            parts.append(sentence)
            continue
        mid = len(sentence) // 2
        parts.extend(_split_long(sentence[:mid], max_tokens, count))
        parts.extend(_split_long(sentence[mid:], max_tokens, count))
    return parts


def _head(text: str, max_tokens: int, count: Callable[[str], int]) -> str:
    """The start of ``text`` with at most ``max_tokens``."""
    low, high = 0, len(text)
    while low < high:
        mid = (low + high + 1) // 2
        if count(text[:mid]) <= max_tokens:
            low = mid
        else:
            high = mid - 1
    return text[:low].strip()


def _tail(text: str, max_tokens: int, count: Callable[[str], int]) -> str:
    """The end of ``text`` with at most ``max_tokens``, starting on a word
    where there are spaces."""
    if count(text) <= max_tokens:
        return text
    low, high = 0, len(text)
    while low < high:
        mid = (low + high) // 2
        if count(text[mid:]) <= max_tokens:
            high = mid
        else:
            low = mid + 1
    tail = text[low:]
    space = tail.find(" ")
    if 0 <= space < len(tail) // 2:
        tail = tail[space + 1 :]
    return tail


def chunk_blocks(
    blocks: Iterable[Block],
    count_tokens: Callable[[str], int],
    *,
    max_pieces: int | None = None,
    target: int = TARGET_PIECE_TOKENS,
    max_tokens: int = MAX_PIECE_TOKENS,
    overlap: int = OVERLAP_TOKENS,
) -> list[Chunk]:
    """Cut paragraphs into pieces of about ``target`` tokens, at most
    ``max_tokens``. A heading starts a new piece once the current one is
    long enough; a piece that does not start with its heading gets the
    last heading first, so it reads on its own. Each new piece repeats about
    ``overlap`` tokens of the end of the one before. A table block
    (``Block.table``) is never cut across pieces when it fits in one: it
    joins the current piece whole (many small layout tables under one
    heading share pieces, as their rows did before tables were kept
    apart), no overlap repeats its last rows, and the next heading starts
    a new piece. A longer table gets pieces of its own (``_table_chunks``).
    Stops after ``max_pieces + 1`` pieces (the caller then refuses the
    file)."""
    chunks: list[Chunk] = []
    current: list[tuple[str, int | None]] = []
    tokens = 0
    # How many entries of ``current`` are the overlap carried from the piece
    # before (0 or 1): a piece of only that is never stored.
    carried = 0
    heading: str | None = None
    current_heading: str | None = None
    # Tokens the heading adds in front of a piece: counted in its budget, so
    # the stored piece (heading included) stays within ``max_tokens``.
    heading_cost = 0
    # ``current`` holds a whole table; its last entry is one.
    holds_table = last_table = False

    def set_heading(value: str | None) -> None:
        nonlocal current_heading, heading_cost
        if value and count_tokens(value) + 1 > max_tokens // 5:
            # A long heading is cut to a fifth of a piece, by tokens.
            value = _head(value, max_tokens // 5 - 1, count_tokens)
        cost = count_tokens(value) + 1 if value else 0
        current_heading, heading_cost = value or None, cost

    def flush(*, keep_overlap: bool) -> None:
        nonlocal current, tokens, carried, holds_table, last_table, section
        body = "\n".join(t for t, _ in current).strip()
        if body:
            page = next((p for _, p in current if p is not None), None)
            text = body
            if current_heading and not body.startswith(current_heading):
                text = f"{current_heading}\n{body}"
            chunks.append(Chunk(text=text, page=page))
        # A table's last rows are not repeated: without its header they
        # read as figures of the text that follows.
        keep = keep_overlap and not last_table
        carry = _tail(current[-1][0], overlap, count_tokens) if keep else ""
        last_page = current[-1][1] if current else None
        current = [(carry, last_page)] if carry else []
        carried = len(current)
        section = 0
        tokens = count_tokens(carry) if carry else 0
        holds_table = last_table = False
        set_heading(heading)

    # The last block was a heading: its line ends ``current``.
    after_heading = False
    # Where the latest run of headings starts in ``current`` (a document
    # title and a section heading in a row are one run).
    section = 0

    for block in blocks:
        if block.table:
            rows = _table_rows(block.text)
            if not rows:
                continue
            if section > carried:
                # The piece began under another heading: that text is stored
                # by itself, and the table stays with its own section.
                own = current[section:]
                current = current[:section]
                flush(keep_overlap=False)
                if max_pieces is not None and len(chunks) > max_pieces:
                    return chunks
                current, section = own, 0
                tokens = sum(count_tokens(t) for t, _ in current)
                set_heading(own[0][0][:_HEADING_CHARS])
            table = "\n".join(rows)
            size = count_tokens(table)
            if tokens + size + heading_cost > max_tokens:
                lead = None
                if after_heading:
                    # Only the table's headings are held: they lead its
                    # pieces, never a piece of their own. Headings too long
                    # to repeat stay where they are, so none of their text
                    # is lost.
                    start = max(section, carried)
                    joined = "\n".join(t for t, _ in current[start:])
                    if count_tokens(joined) + 1 <= max_tokens // 5:
                        lead, current = joined, current[:start]
                if len(current) > carried:
                    flush(keep_overlap=False)
                    if max_pieces is not None and len(chunks) > max_pieces:
                        return chunks
                # An overlap is dropped rather than led into a table.
                current, carried, tokens, section = [], 0, 0, 0
                holds_table = last_table = False
                set_heading(heading)
                if lead is not None or size + heading_cost > max_tokens:
                    chunks.extend(
                        _table_chunks(
                            rows,
                            lead or current_heading,
                            block.page,
                            count_tokens,
                            max_tokens,
                        )
                    )
                    after_heading = False
                    if max_pieces is not None and len(chunks) > max_pieces:
                        return chunks
                    continue
            # Fits in one piece: kept whole, with its section's text.
            current.append((table, block.page))
            tokens += size
            holds_table = last_table = True
            after_heading = False
            if tokens + heading_cost >= target:
                flush(keep_overlap=False)
                if max_pieces is not None and len(chunks) > max_pieces:
                    return chunks
            continue
        text = " ".join(block.text.split()) if not block.heading else block.text.strip()
        if not text:
            continue
        if block.heading:
            # A table is never read under the next section's heading.
            long_enough = tokens >= _MIN_TOKENS_BEFORE_HEADING or holds_table
            if long_enough and len(current) > carried:
                flush(keep_overlap=False)
            heading = text[:_HEADING_CHARS]
            if len(current) <= carried:
                current, carried, tokens = [], 0, 0
                set_heading(heading)
            if not after_heading:
                section = len(current)
        after_heading = block.heading
        budget = max_tokens - overlap - heading_cost
        parts = deque(_split_long(text, max(budget, 1), count_tokens))
        while parts:
            part = parts.popleft()
            size = count_tokens(part)
            if len(current) > carried and tokens + size + heading_cost > max_tokens:
                flush(keep_overlap=True)
                if max_pieces is not None and len(chunks) > max_pieces:
                    return chunks
            room = max_tokens - tokens - heading_cost
            if size > room and carried and len(current) <= carried:
                # Only the overlap is held and the part does not fit with
                # it: drop the overlap rather than pass the limit.
                current, carried, tokens = [], 0, 0
                room = max_tokens - heading_cost
            if size > room:
                # A flush brought a longer heading: cut the part to fit.
                cut = _split_long(part, max(room, 1), count_tokens)
                if len(cut) > 1:
                    parts.extendleft(reversed(cut))
                    continue
            current.append((part, block.page))
            tokens += size
            last_table = False
            if tokens + heading_cost >= target and not block.heading:
                flush(keep_overlap=True)
                if max_pieces is not None and len(chunks) > max_pieces:
                    return chunks
    if len(current) > carried:
        flush(keep_overlap=False)
    return chunks


_SEPARATOR_CELL = regex.compile(r":?-+:?")
_LONG_DASHES = regex.compile(r"-{4,}")


def _is_separator(row: str) -> bool:
    """A Markdown separator row ("|---|:-:|"). Checked cell by cell: one
    pattern over the whole row takes quadratic time on a very long row."""
    cells = row.strip().removeprefix("|").removesuffix("|").split("|")
    return all(_SEPARATOR_CELL.fullmatch(cell.strip()) for cell in cells)


def _table_rows(text: str) -> list[str]:
    """A table block's rows, without the spaces and dashes that only line
    up its columns in the source file: they would make a piece longer than
    the embedding input, and a wide separator row would leave no room to
    repeat the header."""
    rows = [r for line in text.splitlines() if (r := " ".join(line.split()))]
    if len(rows) > 1 and _is_separator(rows[1]):
        rows[1] = _LONG_DASHES.sub("---", rows[1])
    return rows


def _filled(row: str) -> int:
    """How many cells of a table row hold text."""
    return sum(1 for cell in row.split("|") if cell.strip())


def _table_chunks(
    rows: list[str],
    heading: str | None,
    page: int | None,
    count_tokens: Callable[[str], int],
    max_tokens: int,
) -> list[Chunk]:
    """The pieces of one table in prose: each is ``heading``, the header
    row (with a Markdown separator row under it), then the next rows that
    fit in ``max_tokens``. A row too long for a piece alone is cut, each
    part still under the header. A first row with a title only, or empty,
    is repeated with the row under it. A header row too long to repeat (a
    layout table holding whole paragraphs) is read as a row like the
    others, under ``heading`` only, so none of its text is lost."""
    whole = "\n".join([heading, *rows] if heading else rows)
    if count_tokens(whole) <= max_tokens:
        return [Chunk(text=whole, page=page)]
    top = 2 if len(rows) > 1 and _is_separator(rows[1]) else 1
    if _filled(rows[0]) < 2 and len(rows) > top and _filled(rows[top]) > 1:
        # A title over the whole table, or an empty header row: the column
        # names are in the next row, repeated with it.
        top += 1
    head = rows[:top]
    body = rows[len(head) :]
    lead = "\n".join(([heading] if heading else []) + head)
    if count_tokens(lead) + 1 > max_tokens // 2:
        lead, body = heading or "", rows
    lead_cost = count_tokens(lead) + 1 if lead else 0
    room = max(max_tokens - lead_cost, 1)
    if not body:
        return [Chunk(text=lead, page=page)]
    chunks: list[Chunk] = []
    current: list[str] = []
    size = 0
    for row in body:
        for part in _split_long(row, room, count_tokens):
            cost = count_tokens(part) + 1
            if current and size + cost > room:
                chunks.append(
                    Chunk(text="\n".join([lead, *current]).strip(), page=page)
                )
                current, size = [], 0
            current.append(part)
            size += cost
    if current:
        chunks.append(Chunk(text="\n".join([lead, *current]).strip(), page=page))
    return chunks


# Data rows in one table piece at most: a piece reads as a small table
# (its column names, then its rows), and a value like a serial number is
# one rare search word in it.
ROWS_PER_PIECE = 25
# Characters of one table piece at most, under the embedding input cap
# (``embed.MAX_INPUT_CHARS``): the column names line, then the rows.
MAX_TABLE_PIECE_CHARS = 2800
_MAX_COLUMNS_LINE = 800
_MAX_ROW_LINE = 2000


def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


# Characters of one column name at most in a table piece's columns line,
# and the shorter cut tried when long names (dense scripts) leave room for
# only a few.
_MAX_COLUMN_NAME = 60
_SHORT_COLUMN_NAME = 24


def _columns_line(
    lead: list[str],
    names: list[str],
    count_tokens: Callable[[str], int],
    max_tokens: int,
) -> str:
    """The "Columns:" line: each name cut to ``_MAX_COLUMN_NAME`` characters
    (or a shorter cut when that shows more names), then whole names in order
    while the line (with ``lead``) stays within ``_MAX_COLUMNS_LINE``
    characters and ``max_tokens``. Names left out are counted at the end
    ("(+N more)"). The first name is always shown, cut further if it alone
    does not fit."""

    def build(cap: int) -> str:
        cut = [_clip(n, cap) for n in names]

        def line(shown: int) -> str:
            more = f" | (+{len(cut) - shown} more)" if shown < len(cut) else ""
            return "Columns: " + " | ".join(cut[:shown]) + more

        def fits(text: str) -> bool:
            return len(text) <= _MAX_COLUMNS_LINE and (
                count_tokens("\n".join([*lead, text])) <= max_tokens
            )

        shown = 1
        while shown < len(cut) and fits(line(shown + 1)):
            shown += 1
        text = line(shown)
        first = cut[0]
        while not fits(text) and len(first) > 4:
            first = _clip(first, max(4, len(first) * 3 // 4))
            cut[0] = first
            text = line(shown)
        return text

    full = build(_MAX_COLUMN_NAME)
    short = build(_SHORT_COLUMN_NAME)
    return short if short.count(" | ") > full.count(" | ") else full


def chunk_tables(
    tables: Iterable[dict],
    count_tokens: Callable[[str], int],
    *,
    max_pieces: int | None = None,
    rows_per_piece: int | None = None,
    max_tokens: int = MAX_PIECE_TOKENS,
) -> list[Chunk]:
    """Cut decoded tables (``decode``: name, header, rows of cells) into
    pieces of up to ``rows_per_piece`` rows, each starting with the sheet
    name (when there is one) and the column names, so a piece reads on its
    own. A piece also stays within ``max_tokens`` and
    ``MAX_TABLE_PIECE_CHARS``; a row too long for a piece with the prefix
    is a piece alone, clipped so the piece still fits both caps. ``csv_row``
    is where the piece starts: its first row's number in the file or sheet.
    Stops after ``max_pieces + 1`` pieces (the caller then refuses the
    file)."""
    rows_per_piece = rows_per_piece or ROWS_PER_PIECE
    chunks: list[Chunk] = []
    for table in tables:
        rows = table.get("rows") or []
        header = list(table.get("header") or [])
        width = max(len(header), max((len(r["c"]) for r in rows), default=0))
        names = [
            (header[i] if i < len(header) and header[i] else f"Column {i + 1}")
            for i in range(width)
        ]
        lead = []
        if table.get("name"):
            lead.append(f"Sheet: {table['name']}")
        columns = _columns_line(lead, names, count_tokens, max_tokens // 2)
        prefix = "\n".join([*lead, columns])
        prefix_tokens = count_tokens(prefix)
        lines: list[str] = []
        first_row: int | None = None
        tokens = prefix_tokens
        chars = len(prefix)
        # A row alone with the prefix must still fit one piece, in
        # characters and in tokens: a longer row is clipped to that room.
        room = min(_MAX_ROW_LINE, MAX_TABLE_PIECE_CHARS - len(prefix) - 1)
        for row in rows:
            line = _clip(f"Row {row['r']}: " + " | ".join(row["c"]), room)
            line_tokens = count_tokens(line)
            budget_tokens = max(1, max_tokens - prefix_tokens)
            if line_tokens > budget_tokens:
                # One scaled cut, then a short safety loop.
                line = _clip(line, max(40, len(line) * budget_tokens // line_tokens))
                line_tokens = count_tokens(line)
                while line_tokens > budget_tokens and len(line) > 40:
                    line = _clip(line, max(40, len(line) * 3 // 4))
                    line_tokens = count_tokens(line)
            if lines and (
                len(lines) >= rows_per_piece
                or tokens + line_tokens > max_tokens
                or chars + 1 + len(line) > MAX_TABLE_PIECE_CHARS
            ):
                chunks.append(
                    Chunk(text="\n".join([prefix, *lines]), csv_row=first_row)
                )
                if max_pieces is not None and len(chunks) > max_pieces:
                    return chunks
                lines, tokens, chars = [], prefix_tokens, len(prefix)
            if not lines:
                first_row = int(row["r"])
            lines.append(line)
            tokens += line_tokens
            chars += 1 + len(line)
        if lines:
            chunks.append(Chunk(text="\n".join([prefix, *lines]), csv_row=first_row))
            if max_pieces is not None and len(chunks) > max_pieces:
                return chunks
    return chunks


# What one piece's vector counts toward ``access.GLOBAL_MAX_BYTES``: about
# 3 KB of halfvec(1536) and about as much for its entry in the HNSW index.
PIECE_VECTOR_BYTES = 6 * 1024
# A piece row's header, ids, locators and its btree and GIN index entries.
PIECE_ROW_BYTES = 256


def piece_bytes(text_: str, terms: list[str]) -> int:
    """What one piece counts toward ``access.GLOBAL_MAX_BYTES``: its text
    and search words, its vector (written or not) and its row overhead."""
    words = sum(len(t.encode()) + 4 for t in terms)
    return len(text_.encode()) + words + PIECE_VECTOR_BYTES + PIECE_ROW_BYTES
