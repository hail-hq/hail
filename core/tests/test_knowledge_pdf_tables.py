"""Tables put together from a page's own text (``knowledge.pdf_tables``):
an answer that does not fit where the text is printed is refused."""

from __future__ import annotations

import pytest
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


@pytest.mark.parametrize("rows", [[], ["0|99"], ["0|x"], ["|"]])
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


def test_only_a_page_with_columns_may_hold_a_table() -> None:
    assert may_hold_a_table(pieces_of(PRINTED))
    assert not may_hold_a_table(pieces_of([[(100, "One.")], [(100, "Two.")]]))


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


def test_a_new_tables_names_are_not_taken_for_a_row() -> None:
    before = table_of(RIGHT)
    assert before.names is not None
    own = [[(100, "Parameter"), (200, "K20"), (300, "K25"), (400, "K30")]]
    table = table_of(["Parameter|K20|K25|K30"], own, header=0)
    assert not goes_on(table, before, before.names)
    named = [*own, [(100, "Height"), (200, "5 cm"), (300, "6 cm"), (400, "7 cm")]]
    table = table_of(["Parameter|K20|K25|K30", "Height|5 cm|6 cm|7 cm"], named)
    assert not goes_on(table, before, before.names)
