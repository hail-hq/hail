"""Tests for scripts/ops/check_ai_lines.py (the database changes are tested
in core/tests/test_ai_line_stored.py)."""

from __future__ import annotations

import importlib.util
import json
import sys
import uuid
from pathlib import Path

from hailhq.core.ai_line_check import LineResult, StoredLine

HERE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location(
    "check_ai_lines", HERE / "check_ai_lines.py"
)
cal = importlib.util.module_from_spec(spec)
sys.modules["check_ai_lines"] = cal
spec.loader.exec_module(cal)


def _stored(line: str) -> StoredLine:
    return StoredLine("agent", uuid.uuid4(), uuid.uuid4(), line)


def test_without_yes_nothing_is_written(monkeypatch, capsys):
    seen = []

    async def fake_run(apply):
        seen.append(apply)
        return ["0 unchecked lines"]

    monkeypatch.setattr(cal, "text_reader_configured", lambda: True)
    monkeypatch.setattr(cal, "run", fake_run)
    assert cal.main([]) == 0
    assert seen == [False]
    assert "Dry run: nothing changed" in capsys.readouterr().out
    assert cal.main(["--yes"]) == 0
    assert seen == [False, True]


def test_no_text_model_exits_2(monkeypatch, capsys):
    monkeypatch.setattr(cal, "text_reader_configured", lambda: False)
    assert cal.main(["--yes"]) == 2
    assert "no text model configured" in capsys.readouterr().err


def test_the_report_prints_each_cleared_line_in_full():
    hides = _stored("Hi, this is Sam's assistant.")
    lines = cal.report(
        [
            LineResult(hides, "cleared", reason="ai_line_hides_ai"),
            LineResult(_stored("Hi, I'm an AI."), "passed"),
            LineResult(_stored("Hi, I'm an AI."), "retry"),
        ]
    )
    assert lines[0] == f"cleared agent     {hides.key} (ai_line_hides_ai)"
    assert lines[3] == "3 unchecked lines: 1 passed, 1 cleared, 1 retry"
    assert json.loads(lines[4])["line"] == "Hi, this is Sam's assistant."
    assert len(lines) == 5
