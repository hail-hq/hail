"""Tables put together from a page's own text (``knowledge.pdf_tables``):
an answer that does not fit where the text is printed is refused."""

from __future__ import annotations

from dataclasses import replace

import pytest
from hailhq.core.knowledge.pdf_pages import _checked
from hailhq.core.knowledge.pdf_tables import (
    Piece,
    Table,
    goes_on,
    may_hold_a_table,
    read_table,
)

# The middle of each column, and the text printed in each row. A value over
# two columns stands between them.
COLUMNS = [100.0, 200.0, 300.0, 400.0]
PRINTED = [
    [(100, "Parameter"), (200, "K6"), (300, "K8"), (400, "K10")],
    [(100, "Rated power"), (200, "6000 W"), (300, "8000 W"), (400, "10000 W")],
    [(100, "Charging current"), (250, "190 A"), (400, "240 A")],
    [(100, "Fan"), (300, "Yes")],
    [(100, "Weight"), (200, "24 kg"), (300, "27 kg"), (400, "29 kg")],
]
RIGHT = [
    "Parameter|K6|K8|K10",
    "Rated power|6000 W|8000 W|10000 W",
    "Charging current|190 A|190 A|240 A",
    "Fan||Yes|",
    "Weight|24 kg|27 kg|29 kg",
]


def pieces_of(printed: list[list[tuple[float, str]]]) -> list[Piece]:
    return [
        Piece(text, x - 2 * len(text), x + 2 * len(text), 20.0 * y, 20.0 * y + 10)
        for y, row in enumerate(printed)
        for x, text in row
    ]


def answer_of(
    rows: list[str], pieces: list[Piece], header: int = 1, title: str = ""
) -> dict:
    """The model's answer for ``rows`` written with the texts."""
    number = {p.text: i for i, p in enumerate(pieces)}

    def cell(texts: str) -> str:
        return ",".join(str(number[t]) for t in texts.split("+") if t)

    return {
        "title": [number[title]] if title else [],
        "columns": [""] * len(rows[0].split("|")),
        "header_rows": header,
        "rows": ["|".join(cell(c) for c in row.split("|")) for row in rows],
    }


def table_of(rows: list[str], printed=PRINTED, header: int = 1) -> Table:
    pieces = pieces_of(printed)
    return read_table(answer_of(rows, pieces, header), pieces)


def changed(row: int, text: str) -> list[str]:
    return [text if n == row else r for n, r in enumerate(RIGHT)]


def test_a_right_table_is_the_pages_own_text() -> None:
    assert table_of(RIGHT).markdown().splitlines() == [
        "| Parameter | K6 | K8 | K10 |",
        "| --- | --- | --- | --- |",
        "| Rated power | 6000 W | 8000 W | 10000 W |",
        "| Charging current | 190 A | 190 A | 240 A |",
        "| Fan |  | Yes |  |",
        "| Weight | 24 kg | 27 kg | 29 kg |",
    ]


@pytest.mark.parametrize(
    "rows",
    [
        pytest.param(changed(1, "Rated power|8000 W|6000 W|10000 W"), id="values"),
        pytest.param(changed(0, "Parameter|K8|K6|K10"), id="column names"),
        pytest.param(
            [
                RIGHT[0],
                RIGHT[1].replace("Rated power", "Weight"),
                *RIGHT[2:4],
                RIGHT[4].replace("Weight", "Rated power"),
            ],
            id="labels",
        ),
        pytest.param([RIGHT[0], RIGHT[4], *RIGHT[2:4], RIGHT[1]], id="rows"),
        pytest.param(changed(3, "Fan|||"), id="a value left out"),
        pytest.param(changed(4, "Weight|24 kg|24 kg|29 kg"), id="a value twice"),
    ],
)
def test_a_table_with_swapped_or_lost_text_is_refused(rows: list[str]) -> None:
    with pytest.raises(ValueError):
        table_of(rows)


@pytest.mark.parametrize(
    "row",
    [
        "Charging current|190 A|190 A|190 A|240 A",  # a cell too many
        "Charging current|190 A|240 A",  # a cell too few
        "Charging current|190 A|240 A|240 A",  # the wrong one is merged
    ],
)
def test_the_reach_of_a_merged_cell_comes_from_the_page(row: str) -> None:
    assert table_of(changed(2, row)) == table_of(RIGHT)


@pytest.mark.parametrize("row", ["Fan|Yes||", "Fan|||Yes", "Fan|Yes|Yes|"])
def test_a_value_beside_an_empty_cell_never_changes_column(row: str) -> None:
    """Put right from where it is printed, or refused."""
    try:
        table = table_of(changed(3, row))
    except ValueError:
        return
    assert table.rows[2] == ["Fan", "", "Yes", ""]


def test_a_label_merged_down_its_rows() -> None:
    printed = [
        [(100, "Mode"), (200, "Item"), (300, "Value")],
        [(200, "Power"), (300, "5 kW")],
        [(200, "Flow"), (300, "9 l")],
        [(100, "Cooling"), (200, "Noise"), (300, "44 dB")],
    ]
    pieces = pieces_of(printed)
    heating = Piece("Heating", 86, 114, 30, 40)  # between its two rows
    pieces.append(heating)
    rows = [
        "Mode|Item|Value",
        "Heating|Power|5 kW",
        "Heating|Flow|9 l",
        "Cooling|Noise|44 dB",
    ]
    table = read_table(answer_of(rows, pieces), pieces)
    assert [r[0] for r in table.rows] == ["Heating", "Heating", "Cooling"]
    rows[2] = "|Flow|9 l"
    with pytest.raises(ValueError, match="Heating"):
        read_table(answer_of(rows, pieces), pieces)


def test_a_sections_name_is_written_once() -> None:
    printed = [PRINTED[0], [(100, "AC output")], PRINTED[1]]
    rows = [RIGHT[0], "|".join(["AC output"] * 4), RIGHT[1]]
    assert table_of(rows, printed).rows[0] == ["AC output", "", "", ""]


def test_a_value_alone_in_its_row_is_no_sections_name() -> None:
    printed = [*PRINTED[:3], [(300, "Yes")], PRINTED[4]]
    table = table_of(changed(3, "||Yes|"), printed)
    assert table.rows[2] == ["", "", "Yes", ""]
    with pytest.raises(ValueError, match="Yes"):
        table_of(changed(3, "Yes|||"), printed)


@pytest.mark.parametrize("x", [100, 250])
def test_a_sections_name_may_be_given_once(x: float) -> None:
    """Printed at the left, or in the middle of the table."""
    printed = [PRINTED[0], [(x, "AC output")], PRINTED[1]]
    table = table_of([RIGHT[0], "AC output|||", RIGHT[1]], printed)
    assert table.rows[0] == ["AC output", "", "", ""]


def test_labels_and_values_need_no_column_names() -> None:
    printed = [[(100, "Weight"), (200, "24 kg")], [(100, "Height"), (200, "50 cm")]]
    table = table_of(["Weight|24 kg", "Height|50 cm"], printed, header=0)
    assert table.names is None
    assert table.markdown().startswith("|  |  |\n| --- | --- |\n| Weight | 24 kg |")


def test_a_column_break_in_a_text_does_not_split_its_cell() -> None:
    pieces = [Piece("a|b", 10, 20, 0, 10), Piece("5 kg", 50, 60, 0, 10)]
    given = {"title": [], "columns": ["", ""], "header_rows": 0, "rows": ["0|1"]}
    assert read_table(given, pieces).rows == [["a/b", "5 kg"]]


def test_a_word_broken_over_two_lines_is_joined() -> None:
    pieces = [
        Piece("instal\ufffe", 10, 40, 0, 10),
        Piece("lation", 10, 40, 10, 20),
        Piece("5 kg", 60, 80, 5, 15),
    ]
    given = {"title": [], "columns": ["", ""], "header_rows": 0, "rows": ["0,1|2"]}
    assert read_table(given, pieces).rows == [["installation", "5 kg"]]


@pytest.mark.parametrize("rows", [[], ["0|99"], ["0|x"], ["|"], ["0,0|1"]])
def test_an_answer_that_is_no_table_is_refused(rows: list[str]) -> None:
    given = {"title": [], "columns": [], "header_rows": 0, "rows": rows}
    with pytest.raises(ValueError):
        read_table(given, pieces_of(PRINTED))


@pytest.mark.parametrize("rows", [["|" * 500], ["0|1"] * 5000])
def test_a_table_too_large_is_refused(rows: list[str]) -> None:
    given = {"title": [], "columns": [], "header_rows": 0, "rows": rows}
    with pytest.raises(ValueError, match="too large"):
        read_table(given, pieces_of(PRINTED))


def test_a_long_text_in_many_merged_cells_is_refused() -> None:
    pieces = [Piece("x" * 20_000, 0, 500, 0, 10)]
    row = "|".join(["0"] * 50)
    given = {"title": [], "columns": [], "header_rows": 0, "rows": [row]}
    with pytest.raises(ValueError, match="too large"):
        read_table(given, pieces)


def test_a_cells_pieces_are_given_in_reading_order() -> None:
    printed = [[(100, "Temp"), (200, "-10"), (214, "to"), (226, "50")]]
    pieces = pieces_of(printed)
    right = answer_of(["Temp|-10+to+50"], pieces, header=0)
    assert read_table(right, pieces).rows == [["Temp", "-10 to 50"]]
    with pytest.raises(ValueError, match="reading order"):
        read_table(answer_of(["Temp|50+to+-10"], pieces, header=0), pieces)


def test_a_title_holds_each_piece_once() -> None:
    pieces = [
        Piece("Sizes", 0, 50, 0, 10),
        Piece("Weight", 0, 50, 20, 30),
        Piece("5 kg", 100, 120, 20, 30),
    ]
    given = {"title": [0] * 9, "columns": [], "header_rows": 0, "rows": ["1|2"]}
    assert read_table(given, pieces).title == "Sizes"


def test_a_cells_lines_are_given_top_to_bottom() -> None:
    pieces = [
        Piece("Range", 0, 50, 5, 15),
        Piece("-10 to", 100, 130, 0, 10),
        Piece("50", 100, 110, 10, 20),
    ]
    given = {"title": [], "columns": [], "header_rows": 0, "rows": ["0|1,2"]}
    assert read_table(given, pieces).rows == [["Range", "-10 to 50"]]
    with pytest.raises(ValueError, match="reading order"):
        read_table(given | {"rows": ["0|2,1"]}, pieces)


def test_two_columns_are_not_put_in_one() -> None:
    rows = [r.replace("K6|K8", "K6+K8") for r in RIGHT]
    rows[1] = "Rated power|6000 W+8000 W|10000 W"
    rows[2] = "Charging current|190 A|240 A"
    rows[3] = "Fan|Yes|"
    rows[4] = "Weight|24 kg+27 kg|29 kg"
    with pytest.raises(ValueError, match="more than one column"):
        table_of(rows)


@pytest.mark.parametrize("lost", [0, 3])
def test_a_table_without_its_first_or_last_column_is_refused(lost: int) -> None:
    pieces = pieces_of(PRINTED)
    rows = []
    for row in RIGHT:
        cells = row.split("|")
        del cells[lost]
        rows.append("|".join(cells))
    read, reasons = _checked({"tables": [answer_of(rows, pieces)]}, pieces)
    assert read.tables == []
    assert "beside the table's rows but left out" in reasons[0]


def test_a_paragraph_beside_a_table_does_not_refuse_it() -> None:
    pieces = pieces_of(PRINTED)
    given = answer_of(RIGHT, pieces)
    pieces += [
        Piece(f"line {n} of a paragraph", 600, 800, 13.0 * n, 13.0 * n + 10)
        for n in range(7)
    ]
    read, reasons = _checked({"tables": [given]}, pieces)
    assert len(read.tables) == 1 and not reasons


@pytest.mark.parametrize("row", ["Fan||Yes|29 kg", "Fan||Yes|240 A", "Fan|24 kg|Yes|"])
def test_a_value_is_never_taken_from_the_row_beside(row: str) -> None:
    """Put right from where it is printed, or refused."""
    try:
        table = table_of(changed(3, row))
    except ValueError:
        return
    assert table == table_of(RIGHT)


def test_a_value_at_the_edge_of_one_column_stays_in_it() -> None:
    """Left-aligned columns: 765 mm starts where Height starts, and nothing
    shows that it is Depth's too."""

    def row(top: float, *texts: str) -> list[Piece]:
        return [
            Piece(t, 100.0 * n, 100.0 * n + 5 * len(t), top, top + 10)
            for n, t in enumerate(texts)
            if t
        ]

    pieces = [
        *row(0, "Model", "Height", "Depth"),
        *row(20, "K6", "765 mm"),
        *row(40, "K8", "965 mm", "450 mm"),
        *row(60, "K10", "1565 mm", "460 mm"),
    ]
    rows = ["Model|Height|Depth", "K6|765 mm|765 mm"]
    rows += ["K8|965 mm|450 mm", "K10|1565 mm|460 mm"]
    table = read_table(answer_of(rows, pieces), pieces)
    assert table.rows[0] == ["K6", "765 mm", ""]


def test_a_group_name_printed_at_its_first_row_stands_for_the_group() -> None:
    printed = [
        [(100, "Mode"), (200, "Item"), (300, "Value")],
        [(100, "Heating"), (200, "Power"), (300, "5 kW")],
        [(200, "Flow"), (300, "9 l")],
        [(100, "Cooling"), (200, "Noise"), (300, "44 dB")],
    ]
    rows = [
        "Mode|Item|Value",
        "Heating|Power|5 kW",
        "Heating|Flow|9 l",
        "Cooling|Noise|44 dB",
    ]
    names = [r[0] for r in table_of(rows, printed).rows]
    assert names == ["Heating", "Heating", "Cooling"]


@pytest.mark.parametrize("lines, pitch", [(2, 14.0), (3, 20.0)])
def test_a_merged_text_printed_into_the_next_row_stays_merged(lines, pitch) -> None:
    """Printed from the top of its three rows, over more than the first."""
    printed = [("Model", "Power", "Note")]
    printed += [(f"K{n}", f"{n}5 kW", "") for n in range(3)] + [("K3", "35 kW", "None")]
    pieces = [
        Piece(t, 100.0 * x, 100.0 * x + 5 * len(t), pitch * y, pitch * y + 10)
        for y, row in enumerate(printed)
        for x, t in enumerate(row)
        if t
    ]
    note = [f"note {n}" for n in range(lines)]
    pieces += [
        Piece(t, 200, 230, pitch + 12 * n, pitch + 12 * n + 10)
        for n, t in enumerate(note)
    ]
    rows = ["Model|Power|Note"]
    rows += [f"K{n}|{n}5 kW|{'+'.join(note)}" for n in range(3)] + ["K3|35 kW|None"]
    table = read_table(answer_of(rows, pieces), pieces)
    assert [r[2] for r in table.rows] == [" ".join(note)] * 3 + ["None"]


def test_a_note_beside_a_table_does_not_refuse_it() -> None:
    printed = [*PRINTED[:1], [*PRINTED[1], (600, "Keep it dry.")], *PRINTED[2:]]
    pieces = pieces_of(printed)
    read, reasons = _checked({"tables": [answer_of(RIGHT, pieces)]}, pieces)
    assert len(read.tables) == 1 and not reasons


def two_titled_tables(first: str, second: str) -> tuple[list[str], bool]:
    """The titles kept when the model gives these, and if one was dropped."""
    pieces = pieces_of(
        [
            [(100, "K6 data")],
            [(100, "Power"), (200, "6 kW")],
            [(100, "Weight"), (200, "24 kg")],
            [(100, "K8 data")],
            [(100, "Load"), (200, "8 kW")],
            [(100, "Mass"), (200, "27 kg")],
        ]
    )
    tables = [
        answer_of(["Power|6 kW", "Weight|24 kg"], pieces, 0, first),
        answer_of(["Load|8 kW", "Mass|27 kg"], pieces, 0, second),
    ]
    read, reasons = _checked({"tables": tables}, pieces)
    assert not reasons
    return [t.title for t in read.tables], read.refused


def test_a_table_never_gets_another_tables_title() -> None:
    assert two_titled_tables("K6 data", "K8 data") == (["K6 data", "K8 data"], False)
    assert two_titled_tables("K8 data", "K6 data") == (["", ""], True)


@pytest.mark.parametrize(
    ("title", "before", "carried"),
    [
        ("", "K6 data", True),
        ("K6 data", "K6 data", True),
        ("K6 data (continued)", "K6 data", True),
        ("K8 data", "K6 data", False),
        ("K60", "K6", False),
        ("K6 data K9", "K6 data", False),
        ("K8 data", "", False),
    ],
)
def test_names_go_on_only_under_the_same_title(
    title: str, before: str, carried: bool
) -> None:
    first = replace(table_of(RIGHT), title=before)
    assert first.names is not None
    more = [[(100, "Height"), (200, "5 cm"), (300, "6 cm"), (400, "7 cm")]]
    table = table_of(["Height|5 cm|6 cm|7 cm"], more, header=0)
    assert goes_on(replace(table, title=title), first, first.names) is carried


def test_only_a_page_with_columns_may_hold_a_table() -> None:
    assert may_hold_a_table(pieces_of(PRINTED))
    assert not may_hold_a_table(pieces_of([[(100, "One.")], [(100, "Two.")]]))


def test_a_turned_text_beside_a_table_does_not_hide_it() -> None:
    beside = Piece("Technical data", 10, 20, -200, 210)
    assert may_hold_a_table([beside, *pieces_of(PRINTED)])


def test_a_table_goes_on_only_under_the_same_columns() -> None:
    before = table_of(RIGHT)
    names = before.names
    assert names is not None
    more = [[(100, "Height"), (200, "50 cm"), (300, "60 cm"), (400, "70 cm")]]
    row = ["Height|50 cm|60 cm|70 cm"]
    assert goes_on(table_of(row, more, header=0), before, names)
    moved = [[(100, "Height"), (150, "50 cm"), (250, "60 cm"), (350, "70 cm")]]
    assert not goes_on(table_of(row, moved, header=0), before, names)
    fewer = [[(100, "Height"), (200, "50 cm"), (300, "60 cm")]]
    assert not goes_on(table_of(["Height|50 cm|60 cm"], fewer, header=0), before, names)


def test_a_moved_column_beside_an_unknown_first_one_ends_the_table() -> None:
    before = replace(table_of(RIGHT), columns=[None, 200.0, 300.0, 400.0])
    assert before.names is not None
    table = replace(before, names=None, rows=[["Height", "5", "6", "7"]])
    assert goes_on(table, before, before.names)
    moved = replace(table, columns=[None, 260.0, 300.0, 400.0])
    assert not goes_on(moved, before, before.names)


def test_tables_side_by_side_share_the_title_over_both() -> None:
    printed = [
        [(100, "A"), (200, "1 kg"), (300, "B"), (400, "2 kg")],
        [(100, "C"), (200, "3 kg"), (300, "D"), (400, "4 kg")],
    ]
    pieces = [*pieces_of(printed), Piece("Sizes", 90, 410, -20, -10)]
    tables = [
        answer_of(["A|1 kg", "C|3 kg"], pieces, 0, "Sizes"),
        answer_of(["B|2 kg", "D|4 kg"], pieces, 0, "Sizes"),
    ]
    read, reasons = _checked({"tables": tables}, pieces)
    assert not reasons
    assert [t.title for t in read.tables] == ["Sizes", "Sizes"]
    assert not read.tables[0].pieces & read.tables[1].pieces


def test_a_new_tables_names_are_not_taken_for_a_row() -> None:
    before = table_of(RIGHT)
    assert before.names is not None
    own = [[(100, "Parameter"), (200, "K20"), (300, "K25"), (400, "K30")]]
    table = table_of(["Parameter|K20|K25|K30"], own, header=0)
    assert not goes_on(table, before, before.names)
    named = [*own, [(100, "Height"), (200, "5 cm"), (300, "6 cm"), (400, "7 cm")]]
    table = table_of(["Parameter|K20|K25|K30", "Height|5 cm|6 cm|7 cm"], named)
    assert not goes_on(table, before, before.names)
