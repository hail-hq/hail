"""Search words, ID spellings and chunking for the knowledge base."""

from __future__ import annotations

import os
import subprocess
import sys
import time
import uuid

import numpy as np
from hailhq.core.file_uploads import KNOWLEDGE_FILE_EXTENSIONS, KNOWLEDGE_FILE_TYPES
from hailhq.core.knowledge.embed import MAX_INPUT_CHARS
from hailhq.core.knowledge.index import MemoryIndex, Piece
from hailhq.core.knowledge.text import (
    MAX_PIECE_TOKENS,
    MAX_TABLE_PIECE_CHARS,
    ROWS_PER_PIECE,
    Block,
    _is_separator,
    chunk_blocks,
    chunk_tables,
    compact_id,
    estimate_tokens,
    name_terms,
    query_terms,
    terms,
)


def _words(text: str) -> int:
    return len(text.split())


def test_latin_words_lowercase_without_accents() -> None:
    assert terms("Garantía DÉCADE") == ["garantia", "decade"]


def test_a_mark_with_no_letter_gives_no_word() -> None:
    # Postgres refuses an empty lexeme, so one such mark failed the file.
    for mark in ("\u0303", "\u02dc", "\u00a8", "\u00b4", "\u0301\u0308"):
        assert terms(f"d {mark} no") == ["d", "no"], hex(ord(mark[0]))
        assert terms(mark) == [] and query_terms(mark) == []


def test_scripts_without_spaces_give_bigrams() -> None:
    assert terms("保修期") == ["保修", "修期"]
    assert terms("ภาษาไทย")[:2] == ["ภา", "าษ"]
    assert "保修" in query_terms("逆变器的保修期是多久")


def test_devanagari_keeps_its_vowel_signs() -> None:
    assert terms("वारंटी") == ["वारंटी"]


def test_id_spellings_meet_on_one_word() -> None:
    doc = set(terms("Use the battery NS-BAT-48V-100 only."))
    for spoken in (
        "NS BAT 48V 100",
        "ns bat 48 v 100",
        "nsbat48v100",
        "NS.BAT/48V_100",
        "NSBAT 48 V 100",
    ):
        assert "nsbat48v100" in set(terms(spoken)), spoken
    assert "nsbat48v100" in doc
    assert "nsbat48v100" in set(terms("NS BAT 48V 100"))
    assert "nsbat48v100" in set(terms("ns bat 48 v 100"))
    assert "e204" in set(terms("Error E-204 shows")) & set(terms("what is e 204"))
    assert compact_id("ns-bat 48V/100") == "nsbat48v100"


def test_query_terms_are_distinct_and_capped() -> None:
    words = query_terms(" ".join(f"w{i} w{i}" for i in range(100)))
    assert len(words) == len(set(words)) == 24


def test_chunks_start_new_piece_on_heading_and_keep_pages() -> None:
    para = " ".join(["word"] * 150)
    blocks = [
        Block("Intro", page=1, heading=True),
        Block(para, page=1),
        Block(para, page=2),
        Block("Battery", page=3, heading=True),
        Block("The battery stores energy.", page=3),
    ]
    chunks = chunk_blocks(blocks, _words)
    assert chunks[0].page == 1 and chunks[0].text.startswith("Intro")
    assert chunks[-1].text.startswith("Battery")
    assert chunks[-1].page == 3
    assert all(_words(c.text) <= 500 for c in chunks)


def test_long_text_is_cut_with_overlap() -> None:
    words = [f"w{i}" for i in range(1200)]
    chunks = chunk_blocks([Block(" ".join(words), page=5)], _words)
    assert len(chunks) >= 3
    assert all(_words(c.text) <= 500 for c in chunks)
    first, second = chunks[0].text.split(), chunks[1].text.split()
    # The second piece starts with the end of the first.
    assert second[0] in first and first.index(second[0]) > len(first) - 60
    assert {c.page for c in chunks} == {5}


def test_text_with_no_spaces_is_cut_too() -> None:
    chunks = chunk_blocks([Block("保" * 3000)], lambda t: len(t))
    assert chunks and all(len(c.text) <= 500 for c in chunks)


def test_chunking_stops_past_max_pieces() -> None:
    para = " ".join(["word"] * 450)
    chunks = chunk_blocks([Block(para) for _ in range(50)], _words, max_pieces=3)
    assert len(chunks) == 4


def test_piece_gets_its_section_heading() -> None:
    para = " ".join(["word"] * 300)
    chunks = chunk_blocks(
        [Block("Warranty", heading=True), Block(para), Block(para)], _words
    )
    assert len(chunks) >= 2
    assert all(c.text.startswith("Warranty") for c in chunks)


def test_dash_joins_stay_small() -> None:
    words = set(terms("state-of-the-art and/or e.g Wi-Fi"))
    assert "wifi" in words
    assert "stateoftheart" not in words and "andor" not in words and "eg" not in words


def test_a_longer_heading_after_a_flush_still_fits() -> None:
    blocks = [
        Block(" ".join(["intro"] * 50)),
        Block(" ".join(["head"] * 30), heading=True),
        Block(" ".join(["word"] * 3000)),
    ]
    chunks = chunk_blocks(blocks, _words)
    assert all(_words(c.text) <= 500 for c in chunks), [_words(c.text) for c in chunks]


def test_long_heading_is_cut_not_dropped() -> None:
    blocks = [Block("h" * 5 + " " + " ".join(["head"] * 200), heading=True)]
    blocks += [Block(" ".join(["word"] * 900))]
    chunks = chunk_blocks(blocks, _words)
    assert all(c.text.startswith("hhhhh head") for c in chunks)
    assert all(_words(c.text) <= 500 for c in chunks)


def test_small_limits_never_pass_max_tokens() -> None:
    blocks = [
        Block(" ".join(["intro"] * 60)),
        Block("Heading words here now", heading=True),
        Block(" ".join(["word"] * 400)),
    ]
    chunks = chunk_blocks(blocks, _words, target=80, max_tokens=100, overlap=70)
    assert chunks and all(_words(c.text) <= 100 for c in chunks)


def test_token_estimate_counts_dense_scripts_per_character() -> None:
    assert estimate_tokens("") == 0
    # English: about four characters a token, at least one a word.
    assert estimate_tokens("The inverter has a ten year warranty.") == 10
    # Japanese and Chinese: one per character, even inside a word that also
    # holds a mark of another script (the long vowel mark "ー", counted
    # with the word's other letters).
    assert estimate_tokens("インバーター") == 5
    assert estimate_tokens("价格？") == 3


def test_estimated_pieces_stay_under_the_model_limit() -> None:
    """Pieces cut with the estimate stay far under 2,048 tokens even when a
    script takes three times more tokens than estimated."""
    text = " ".join(["Gewährleistungsbedingungen"] * 2000)
    chunks = chunk_blocks([Block(text)], estimate_tokens)
    assert all(estimate_tokens(c.text) * 3 < 2048 for c in chunks)


def _table(n: int, name: str | None = "Serials") -> dict:
    return {
        "name": name,
        "header": ["Serial", "Model"],
        "rows": [{"r": i + 2, "c": [f"SNTEST{i:05d}", "NS-5000"]} for i in range(n)],
    }


def test_tables_are_cut_into_groups_of_rows_with_their_column_names() -> None:
    chunks = chunk_tables([_table(60)], estimate_tokens)
    assert [c.csv_row for c in chunks] == [2, 27, 52]
    for chunk in chunks:
        lines = chunk.text.split("\n")
        assert lines[:2] == ["Sheet: Serials", "Columns: Serial | Model"]
    assert len(chunks[0].text.split("\n")) == 2 + ROWS_PER_PIECE
    assert chunks[0].text.split("\n")[2] == "Row 2: SNTEST00000 | NS-5000"
    assert len(chunks[2].text.split("\n")) == 2 + 10


def test_a_table_with_no_name_and_unnamed_or_extra_columns() -> None:
    table = {
        "name": None,
        "header": ["Part", ""],
        "rows": [{"r": 2, "c": ["a", "b", "c"]}],
    }
    (chunk,) = chunk_tables([table], estimate_tokens)
    assert chunk.text == "Columns: Part | Column 2 | Column 3\nRow 2: a | b | c"


def test_table_pieces_stay_within_tokens_and_characters() -> None:
    wide = {
        "name": None,
        "header": ["Notes"],
        "rows": [{"r": i, "c": ["word " * 60]} for i in range(40)],
    }
    chunks = chunk_tables([wide], estimate_tokens)
    assert len(chunks) > 2
    for chunk in chunks:
        assert estimate_tokens(chunk.text) <= MAX_PIECE_TOKENS
        assert len(chunk.text) <= MAX_TABLE_PIECE_CHARS
    long_row = {
        "name": None,
        "header": ["Notes"],
        "rows": [{"r": 2, "c": ["x" * 5000]}],
    }
    (alone,) = chunk_tables([long_row], estimate_tokens)
    # Clipped to fit one piece, in characters and in tokens.
    assert 1000 < len(alone.text.split("\n")[1]) <= 2000
    assert len(alone.text) <= MAX_TABLE_PIECE_CHARS
    assert estimate_tokens(alone.text) <= MAX_PIECE_TOKENS


def test_table_chunking_stops_one_piece_past_the_limit() -> None:
    chunks = chunk_tables([_table(1000)], estimate_tokens, max_pieces=3)
    assert len(chunks) == 4


def test_a_serial_in_a_large_table_is_found_by_keyword() -> None:
    # 40,000 rows in pieces of 25: the piece holding one serial comes first.
    chunks = chunk_tables([_table(40_000)], estimate_tokens)
    assert len(chunks) == 1600
    pieces = [
        Piece(
            id=uuid.uuid4(),
            document_id=uuid.uuid4(),
            document_name="serials.csv",
            text=c.text,
            csv_row=c.csv_row,
        )
        for c in chunks
    ]
    index = MemoryIndex(pieces, np.zeros((len(pieces), 4), dtype=np.float32))
    wanted = _table(40_000)["rows"][31_337]["c"][0]
    hits = index.search(f"serial {wanted}", None, 3)
    assert hits and wanted in hits[0].piece.text


def test_a_long_row_is_clipped_so_its_piece_fits() -> None:
    table = {
        "name": "S" * 300,
        "header": [f"Column name number {i}" for i in range(100)],
        "rows": [{"r": 2, "c": ["x" * 5000]}],
    }
    chunks = chunk_tables([table], estimate_tokens)
    assert len(chunks) == 1
    assert len(chunks[0].text) <= MAX_TABLE_PIECE_CHARS
    assert estimate_tokens(chunks[0].text) <= MAX_PIECE_TOKENS


def test_a_wide_header_leaves_room_for_rows() -> None:
    table = {
        "name": "Serials",
        "header": ["列名" * 4 for _ in range(100)],
        "rows": [{"r": i + 2, "c": [f"SN{i}", "x"]} for i in range(60)],
    }
    chunks = chunk_tables([table], estimate_tokens)
    assert len(chunks) < 10
    prefix = "\n".join(chunks[0].text.split("\n")[:2])
    assert estimate_tokens(prefix) <= MAX_PIECE_TOKENS // 2
    assert prefix.endswith("more)")
    for chunk in chunks:
        assert estimate_tokens(chunk.text) <= MAX_PIECE_TOKENS
    assert any("SN59" in c.text for c in chunks)


def test_one_very_long_column_name_is_trimmed() -> None:
    table = {"name": None, "header": ["名" * 800], "rows": [{"r": 2, "c": ["SN1"]}]}
    (chunk,) = chunk_tables([table], estimate_tokens)
    assert estimate_tokens(chunk.text.split("\n")[0]) <= MAX_PIECE_TOKENS // 2
    assert estimate_tokens(chunk.text) <= MAX_PIECE_TOKENS
    assert "SN1" in chunk.text


def test_a_long_name_is_cut_and_short_names_stay() -> None:
    table = {
        "name": None,
        "header": ["名" * 800, "B", "C"],
        "rows": [{"r": 2, "c": ["SN1", "x", "y"]}],
    }
    (chunk,) = chunk_tables([table], estimate_tokens)
    columns = chunk.text.split("\n")[0]
    assert estimate_tokens(columns) <= MAX_PIECE_TOKENS // 2
    # The long name is cut, so the short names still fit.
    assert columns.endswith(" | B | C")


def test_many_columns_end_with_a_more_note_not_a_cut_name() -> None:
    names = [f"Warehouse_{i:02d}" for i in range(70)]
    table = {"name": None, "header": names, "rows": [{"r": 2, "c": ["x"] * 70}]}
    (chunk,) = chunk_tables([table], estimate_tokens)
    columns = chunk.text.split("\n")[0]
    assert len(columns) <= 800
    assert columns.endswith("more)")
    assert "Warehouse_00 | Warehouse_01" in columns


def test_a_long_first_name_before_many_columns_fits_with_a_note() -> None:
    table = {
        "name": "Serials",
        "header": ["名" * 800] + [f"C{i}" for i in range(300)],
        "rows": [{"r": 2, "c": ["SN1"]}],
    }
    columns = chunk_tables([table], estimate_tokens)[0].text.split("\n")[1]
    assert columns.endswith("more)")
    assert "…" in columns.split(" | ")[0]
    assert estimate_tokens("Sheet: Serials\n" + columns) <= MAX_PIECE_TOKENS // 2


def test_the_first_name_is_cut_to_fit_a_small_budget() -> None:
    table = {
        "name": "Serials",
        "header": ["名" * 800, "B"],
        "rows": [{"r": 2, "c": ["x"]}],
    }
    for chunk in chunk_tables([table], estimate_tokens, max_tokens=100):
        assert estimate_tokens(chunk.text) <= 100


def test_long_dense_names_get_a_shorter_cut_to_show_more() -> None:
    header = [
        "商品の詳細な説明と仕様に関する備考欄その" * 3 + str(i) for i in range(20)
    ]
    table = {"name": None, "header": header, "rows": [{"r": 2, "c": ["x"]}]}
    columns = chunk_tables([table], estimate_tokens)[0].text.split("\n")[0]
    assert columns.count(" | ") >= 6


SHEET = [
    Block("Battery", heading=True),
    Block(
        "| Parameter | All models |\n|---|---|\n| Battery type | Lithium |",
        table=True,
    ),
    Block("AC output", heading=True),
    Block(
        "| Parameter | NG-K6000-LV | NG-K8000-LV |\n|---|---|---|\n"
        "| Max. output current | 9.7 A | 12.9 A |",
        table=True,
    ),
    Block("AC output (back-up)", heading=True),
    Block(
        "| Parameter | NG-K6000-LV | NG-K8000-LV |\n|---|---|---|\n"
        "| Max. continuous current | 8.7 A | 11.6 A |",
        table=True,
    ),
    Block("Install it on a wall in the shade."),
]


def test_each_table_gets_its_own_piece_under_its_heading() -> None:
    """Small tables under different headings never share a piece: each
    piece starts with its own heading, so the grid figure is never read as
    a battery value. Text under the same heading joins the table's piece."""
    chunks = chunk_blocks(SHEET, estimate_tokens)
    texts = [c.text for c in chunks]
    assert texts[0].startswith("Battery\n| Parameter | All models |")
    assert texts[1] == (
        "AC output\n| Parameter | NG-K6000-LV | NG-K8000-LV |\n|---|---|---|\n"
        "| Max. output current | 9.7 A | 12.9 A |"
    )
    assert texts[2].startswith("AC output (back-up)\n| Parameter |")
    assert "12.9 A" not in texts[2] and "11.6 A" not in texts[1]
    assert texts[2].endswith("| 8.7 A | 11.6 A |\nInstall it on a wall in the shade.")
    assert len(texts) == 3


def test_a_long_table_repeats_its_heading_and_header_row() -> None:
    header = "| Parameter | NG-K6000-LV | NG-K8000-LV |\n|---|---|---|"
    rows = "\n".join(f"| Value {i} | {i}.1 A | {i}.2 A |" for i in range(300))
    blocks = [Block("Specs", heading=True), Block(f"{header}\n{rows}", table=True)]
    chunks = chunk_blocks(blocks, estimate_tokens)
    assert len(chunks) > 1
    for chunk in chunks:
        assert chunk.text.startswith(f"Specs\n{header}\n| Value ")
        assert estimate_tokens(chunk.text) <= MAX_PIECE_TOKENS
    # Every row is kept, once.
    found = [line for c in chunks for line in c.text.splitlines()[3:]]
    assert found == rows.splitlines()


def test_a_small_table_shares_a_piece_with_text_under_its_heading() -> None:
    blocks = [
        Block("Overview", heading=True),
        Block("The NG-K series are hybrid inverters."),
        Block("| Parameter | Value |\n|---|---|\n| Weight | 20 kg |", table=True),
    ]
    (only,) = (c.text for c in chunk_blocks(blocks, estimate_tokens))
    assert only == (
        "Overview\nThe NG-K series are hybrid inverters.\n"
        "| Parameter | Value |\n|---|---|\n| Weight | 20 kg |"
    )


def test_many_small_tables_under_one_heading_share_pieces_whole() -> None:
    """A form made of many small layout tables, with labels between them:
    the tables share pieces as their rows did before, so the file stays
    far under the piece limit, and no table is cut or repeated."""
    tables = [
        f"| Field {i} | Value {i} |\n|---|---|\n| Item {i} | {i} kg |"
        for i in range(400)
    ]
    blocks = [Block("Order form", heading=True)]
    for i, table in enumerate(tables):
        blocks += [Block(f"Section {i} of the form."), Block(table, table=True)]
    chunks = chunk_blocks(blocks, estimate_tokens)
    assert len(chunks) < len(tables) // 5
    text = "\n".join(c.text for c in chunks)
    for table in tables:
        assert text.count(table) == 1
    for chunk in chunks:
        assert chunk.text.startswith("Order form\n")
        assert estimate_tokens(chunk.text) <= MAX_PIECE_TOKENS


def test_a_short_separator_row_stays_with_the_header() -> None:
    header = "| Parameter | A |\n|:-|-:|"
    rows = "\n".join(f"| Value {i} | {i} A |" for i in range(300))
    blocks = [Block(f"{header}\n{rows}", table=True)]
    chunks = chunk_blocks(blocks, estimate_tokens)
    assert len(chunks) > 1
    for chunk in chunks:
        assert chunk.text.startswith(f"{header}\n| Value ")


def test_a_table_with_a_long_first_row_keeps_all_its_text() -> None:
    """A layout table whose first row holds whole paragraphs: its text is
    read as rows, never cut to fit a repeated header."""
    long = " ".join(f"word{i}" for i in range(1500))
    blocks = [Block("Terms", heading=True), Block(f"{long}\nlast | row", table=True)]
    chunks = chunk_blocks(blocks, estimate_tokens)
    joined = " ".join(c.text for c in chunks)
    assert "word1499" in joined and "last | row" in joined
    for chunk in chunks:
        assert chunk.text.startswith("Terms\n")
        assert estimate_tokens(chunk.text) <= MAX_PIECE_TOKENS


def test_a_table_that_starts_a_new_piece_takes_its_heading_along() -> None:
    """A small table too big for the piece it follows starts a new piece
    under its heading: the piece before never ends with that heading, and
    no piece is the heading alone."""
    lines = ["| Parameter | A |", "|---|---|"]
    lines += [f"| Value {i} | {i}.1 A |" for i in range(200)]
    while estimate_tokens("\n".join(lines)) + estimate_tokens("Specs") + 1 > (
        MAX_PIECE_TOKENS
    ):
        lines.pop()
    table = "\n".join(lines)
    for lead in ([], [Block("Install it on a wall in the shade.")]):
        blocks = [*lead, Block("Specs", heading=True), Block(table, table=True)]
        texts = [c.text for c in chunk_blocks(blocks, estimate_tokens)]
        assert texts[-1] == f"Specs\n{table}"
        assert all(not t.endswith("Specs") for t in texts)
        for text in texts:
            assert estimate_tokens(text) <= MAX_PIECE_TOKENS


def test_a_long_heading_is_never_lost_when_its_table_starts_a_piece() -> None:
    """A heading longer than the piece's heading line stays whole: moving it
    to the table's piece would keep only its cut start."""
    lines = ["| Parameter | A |", "|---|---|"]
    lines += [f"| Value {i} | {i}.1 A |" for i in range(200)]
    while estimate_tokens("\n".join(lines)) + 40 > MAX_PIECE_TOKENS:
        lines.pop()
    table = "\n".join(lines)
    long = "AC output values for every model in the range " * 3 + "when grid connected"
    short = "| Value 0 | 0.1 A |\n" + "\n".join(
        f"| Row {i} | {i} |" for i in range(400)
    )
    for body in (table, short):
        blocks = [Block(long, heading=True), Block(body, table=True)]
        joined = "\n".join(c.text for c in chunk_blocks(blocks, estimate_tokens))
        assert "when grid connected" in joined


def test_a_table_that_fits_only_without_its_heading_never_passes_the_limit() -> None:
    """The flush before a table brings its heading back in front of it: a
    table that fitted alone but not with the heading gets pieces of its own,
    each within the limit."""
    heading = "Grid output values"
    lines = ["| Parameter | NG-K8000-LV |", "|---|---|"]
    # Grow the table until it fits alone but not after its heading.
    floor = MAX_PIECE_TOKENS - estimate_tokens(heading) - 1
    for row in (f"| Value {i} | {i}.1 A |" for i in range(1000)):
        if estimate_tokens("\n".join([*lines, row])) > floor:
            break
        lines.append(row)
    while estimate_tokens("\n".join(lines)) <= floor:
        lines.append("| x |")
    table = "\n".join(lines)
    assert floor < estimate_tokens(table) <= MAX_PIECE_TOKENS
    blocks = [
        Block("Short intro."),
        Block(heading, heading=True),
        Block(table, table=True),
    ]
    for chunk in chunk_blocks(blocks, estimate_tokens):
        assert estimate_tokens(chunk.text) <= MAX_PIECE_TOKENS


def test_a_table_padded_to_line_up_keeps_its_header_in_every_piece() -> None:
    """Spaces and dashes that line up the columns in the file are left out:
    a wide separator row never costs the header its place, and a piece
    stays within what the embedding model reads."""
    data = [("Parameter", "Model A")] + [(f"Value {i}", f"{i}.1 A") for i in range(150)]
    lines = ["| " + " | ".join(c.ljust(150) for c in row) + " |" for row in data]
    lines.insert(1, f"|{'-' * 152}|{'-' * 152}|")
    blocks = [Block("Specs", heading=True), Block("\n".join(lines), table=True)]
    chunks = chunk_blocks(blocks, estimate_tokens)
    assert len(chunks) > 1
    for chunk in chunks:
        assert chunk.text.startswith(
            "Specs\n| Parameter | Model A |\n|---|---|\n| Value "
        )
        assert len(chunk.text) <= MAX_INPUT_CHARS


def test_a_table_never_joins_the_short_section_before_it() -> None:
    """A section of only text, too short to fill a piece, does not lead the
    next section's table, with or without text above that table."""
    table = "| Parameter | Model A |\n|---|---|\n| Current | 12.9 A |"
    for between in ([], [Block("Values per model:")]):
        blocks = [
            Block("Battery", heading=True),
            Block("Lithium, 48 V."),
            Block("AC output", heading=True),
            *between,
            Block(table, table=True),
        ]
        own = "\n".join(["AC output", *(b.text for b in between), table])
        texts = [c.text for c in chunk_blocks(blocks, estimate_tokens)]
        assert texts == ["Battery\nLithium, 48 V.", own]


def test_a_title_above_a_long_table_s_heading_leads_its_pieces() -> None:
    """A document title right above the table's heading is never a piece
    alone: both lead each of the table's pieces."""
    rows = "\n".join(f"| Value {i} | {i}.1 A |" for i in range(150))
    blocks = [
        Block("Model A data sheet", heading=True),
        Block("AC output", heading=True),
        Block(f"| Parameter | Model A |\n|---|---|\n{rows}", table=True),
    ]
    chunks = chunk_blocks(blocks, estimate_tokens)
    assert len(chunks) > 1
    for chunk in chunks:
        assert chunk.text.startswith("Model A data sheet\nAC output\n| Parameter |")
        assert estimate_tokens(chunk.text) <= MAX_PIECE_TOKENS


def test_a_title_or_empty_first_row_is_repeated_with_the_column_names() -> None:
    """A title merged over the whole table, or the empty header row a
    converter writes: every piece still holds the row with the models."""
    names = "Parameter | Model A | Model B"
    data = [f"Value {i} | {i}.1 A | {i}.2 A" for i in range(150)]
    for head in (
        ["Technical data | |", names],
        ["| | | |", "|---|---|---|", f"| {names} |"],
    ):
        block = Block("\n".join([*head, *data]), table=True)
        chunks = chunk_blocks([block], estimate_tokens)
        assert len(chunks) > 1
        lead = "\n".join(head)
        for chunk in chunks:
            assert chunk.text.startswith(f"{lead}\nValue ")
            assert estimate_tokens(chunk.text) <= MAX_PIECE_TOKENS
        found = [r for c in chunks for r in c.text.splitlines()[len(head) :]]
        assert found == data


def test_a_very_long_row_that_almost_separates_is_checked_fast() -> None:
    """The check for a separator row takes time in step with the row's
    length: a pattern over the whole row would take minutes here. Measured
    in CPU time, so a busy machine does not fail it."""
    cells = "| - " * 250_000
    start = time.process_time()
    assert _is_separator(cells + "|")
    assert not _is_separator(cells + "x")
    assert time.process_time() - start < 20


def test_name_terms_drop_the_extension_only() -> None:
    assert name_terms("Warranty QRV-X 2026.md") == list(
        dict.fromkeys(terms("Warranty QRV-X 2026"))
    )
    assert "md" not in name_terms("Warranty QRV-X 2026.md")
    # A dot inside the name, or digits after the last one, is no extension.
    assert name_terms("inverter (1k-1.5k)") == list(
        dict.fromkeys(terms("inverter (1k-1.5k)"))
    )
    for typed in ("Inverter QRV-X 1.5", "Inverter QRV-X 1.5kW", "Contract.Acme"):
        assert name_terms(typed) == list(dict.fromkeys(terms(typed)))
    for kind in ("pdf", "csv", "docx", "xlsx", "txt", "md", "PDF"):
        assert name_terms(f"Warranty QRV-X.{kind}") == name_terms("Warranty QRV-X")
    # A short tail that is a word, even one some hosts map to a file type.
    for typed in ("Inverter QRV.C", "Hail.ai", "Pump.h"):
        assert name_terms(typed) == list(dict.fromkeys(terms(typed)))


def test_a_name_of_marks_alone_gives_no_word() -> None:
    assert "" not in name_terms("\u0301\u0301.md")


def test_every_knowledge_file_type_names_its_extensions() -> None:
    assert set(KNOWLEDGE_FILE_EXTENSIONS) == set(KNOWLEDGE_FILE_TYPES)


def _named(*named: tuple[str, str]) -> MemoryIndex:
    """One document per file name, a piece per (name, text)."""
    docs: dict[str, uuid.UUID] = {}
    pieces = [
        Piece(
            id=uuid.uuid4(),
            document_id=docs.setdefault(n, uuid.uuid4()),
            document_name=n,
            text=t,
        )
        for n, t in named
    ]
    return MemoryIndex(pieces, np.zeros((len(pieces), 4), dtype=np.float32))


def test_a_piece_is_found_by_its_file_name_when_its_text_does_not_say_it() -> None:
    """A warranty's second page does not name its series again: the file
    name does, so the series' warranty ranks above another series' one."""
    body = "The warranty covers labour and parts for inverters returned to us."
    index = _named(
        ("Warranty inverter QRV-J.md", body), ("Warranty inverter QRV-X.md", body)
    )
    hits = index.search("how long is the warranty of the QRV-X inverter", None, 2)
    assert hits[0].piece.document_name == "Warranty inverter QRV-X.md"


def test_a_file_name_alone_finds_nothing() -> None:
    """The name adds to pieces the question's words already found, above
    the floor on their own: alone, or with one common word, it would rank
    every row of a long list the same."""
    rows = [("QRV-X spare parts.csv", f"Row {i}: price bolt M{i}") for i in range(30)]
    index = _named(*rows)
    assert index.search("QRV-X", None, 5) == []
    assert index.search("what is the QRV-X price", None, 5) == []


def test_a_long_list_keeps_its_name_rare() -> None:
    """The name's words count once per document: a list with many rows
    does not make them common, so another file named the same way keeps
    their weight."""
    rows = [("QRV-X spare parts.csv", f"Row {i}: part {i}") for i in range(60)]
    index = _named(*rows, ("Warranty QRV-X.md", "The warranty lasts ten years."))
    assert index._name_docs["qrvx"] == 2


def test_the_cut_child_loads_no_settings_or_clients() -> None:
    """``cut`` runs in a credential-free child: importing it must not load
    the settings (which read ``.env``), boto3 or SQLAlchemy."""
    code = (
        "import sys, hailhq.core.knowledge.cut\n"
        "print(sorted(m for m in ('hailhq.core.config', 'boto3', 'sqlalchemy')"
        " if m in sys.modules))"
    )
    out = subprocess.run(
        [sys.executable, "-c", code],
        env={"PATH": os.environ.get("PATH", ""), "PYTHONUTF8": "1"},
        capture_output=True,
        text=True,
        check=True,
    )
    assert out.stdout.strip() == "[]"
