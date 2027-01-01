"""Cuts a decoded file into pieces, in a child process.

Run by ``hailhq.core.knowledge.ingest`` through ``run_isolated``: ``python -m
hailhq.core.knowledge.cut <decoded file>``, the file ``decode`` wrote. A long
file takes much memory and time to cut, and live calls run beside the
worker, so the worker never holds its text: it gets the pieces from a file, a
few at a time. The child has no credentials and lower priority than calls.

What to make is JSON on stdin (``Job``). On stdout:

* ``pieces``: how many were written to ``pieces_path``, one JSON object a
  line (``text``, ``page``, ``csv_row``, ``terms``), and ``bytes``: what they
  count toward the storage cap (``text.piece_bytes``). It stops at
  ``max_pieces + 1``: the caller then refuses the file.
* ``parts``: what the tagging model reads (``tag_parts``), and
  ``part_count``. More than ``max_parts`` gives the count alone. Tags are an
  extra beside the pieces: parts that fail are left out, with the
  exception's name in ``tags_error``.
"""

from __future__ import annotations

import contextlib
import json
import sys
from collections.abc import Iterator
from dataclasses import asdict, dataclass

from hailhq.core.knowledge.decode import limit_process, report_full_disk
from hailhq.core.knowledge.rows import RowsFile, rows_path, text_bytes
from hailhq.core.knowledge.tag_parts import tag_parts
from hailhq.core.knowledge.text import (
    Block,
    Chunk,
    chunk_blocks,
    chunk_tables,
    estimate_tokens,
    piece_bytes,
    terms,
)

__all__ = ["Job", "cut", "read_decoded"]


@dataclass(frozen=True)
class Job:
    name: str = ""
    # Where the pieces go; none are made without it.
    pieces_path: str | None = None
    max_pieces: int | None = None
    # "first": the start of the file; "full": every part of it.
    tags: str | None = None
    max_parts: int = 1

    def dump(self) -> bytes:
        return json.dumps(asdict(self)).encode()


@contextlib.contextmanager
def read_decoded(path: str) -> Iterator[dict]:
    """What ``decode`` wrote: the blocks, or the tables with their rows read
    from disk each time they are gone through."""
    with open(path, encoding="utf-8") as file:
        decoded = json.load(file)
    with open(rows_path(path), "rb") as rows:
        for table in decoded.get("tables", []):
            table["rows"] = RowsFile(rows, **table["rows"])
        yield decoded


def _chunks(decoded: dict, max_pieces: int | None) -> list[Chunk]:
    if "tables" in decoded:
        return chunk_tables(decoded["tables"], estimate_tokens, max_pieces=max_pieces)
    blocks = (
        Block(
            text=b["t"],
            page=b.get("p"),
            heading=bool(b.get("h")),
            table=bool(b.get("tb")),
        )
        for b in decoded.get("blocks", [])
    )
    return chunk_blocks(blocks, estimate_tokens, max_pieces=max_pieces)


def cut(decoded: dict, job: Job) -> dict:
    parts: list[str] = []
    failed: dict = {}
    if job.tags:
        try:
            parts = tag_parts(job.name, decoded, full=job.tags == "full")
        except Exception as exc:
            failed = {"tags_error": type(exc).__name__}
    out = {
        **failed,
        "part_count": len(parts),
        "parts": parts if len(parts) <= job.max_parts else [],
    }
    if job.pieces_path is None:
        return out
    chunks = _chunks(decoded, job.max_pieces)
    decoded.clear()
    size = 0
    if job.max_pieces is None or len(chunks) <= job.max_pieces:
        with open(job.pieces_path, "w", encoding="utf-8") as file:
            for chunk in chunks:
                words = list(dict.fromkeys(terms(chunk.text))) or ["_"]
                size += piece_bytes(chunk.text, words)
                row = {
                    "text": chunk.text,
                    "page": chunk.page,
                    "csv_row": chunk.csv_row,
                    "terms": words,
                }
                file.write(json.dumps(row, ensure_ascii=False) + "\n")
    return {**out, "pieces": len(chunks), "bytes": size}


def main() -> None:
    path = sys.argv[1]
    limit_process(text_bytes(path))
    job = Job(**json.loads(sys.stdin.buffer.read()))
    with report_full_disk():
        with read_decoded(path) as decoded:
            result = cut(decoded, job)
        sys.stdout.write(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
