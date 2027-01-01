"""A decoded table's rows on disk, one JSON object a line.

``decode`` writes them and ``cut`` reads them, each in a child process with a
memory limit: a table of millions of rows is never held whole. The decoded
file holds where each table's rows are (``RowsFile.where``), and the rows of
all its tables are in one file next to it (``rows_path``).

No imports of Hail code: both children run with no credentials.
"""

from __future__ import annotations

import json
import os
from collections.abc import Iterator
from itertools import islice
from typing import BinaryIO

__all__ = ["RowsFile", "rows_path", "text_bytes"]


def rows_path(decoded_path: str) -> str:
    return f"{decoded_path}.rows"


def text_bytes(decoded_path: str) -> int:
    """The size of a decoded file with its rows."""
    try:
        rows = os.path.getsize(rows_path(decoded_path))
    except FileNotFoundError:
        rows = 0
    return os.path.getsize(decoded_path) + rows


class RowsFile:
    """One table's rows: appended in order, then read as often as needed."""

    def __init__(self, file: BinaryIO, start: int | None = None, count: int = 0):
        self._file = file
        self._start = file.tell() if start is None else start
        self._count = count

    def append(self, row: dict) -> None:
        self._file.write(json.dumps(row, ensure_ascii=False).encode() + b"\n")
        self._count += 1

    def where(self) -> dict:
        return {"start": self._start, "count": self._count}

    def __len__(self) -> int:
        return self._count

    def __iter__(self) -> Iterator[dict]:
        self._file.seek(self._start)
        return map(json.loads, islice(self._file, self._count))
