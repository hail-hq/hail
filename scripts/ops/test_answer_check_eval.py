"""Tests for scripts/ops/answer_check_eval.py: the scoring, the phones file
and the arguments. No calls are placed."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import re
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location(
    "answer_check_eval", HERE / "answer_check_eval.py"
)
ev = importlib.util.module_from_spec(spec)
sys.modules["answer_check_eval"] = ev
spec.loader.exec_module(ev)

HAIL = "+15555550100"
PERSON_PHONE = "+15555550101"
MAILBOX_PHONE = "+447700900123"
Row = ev.Row


def test_score_counts_and_rates():
    rows = [
        Row("person", "person", 1.0),
        Row("person", "person", 3.0),
        Row("person", "no_verdict", 6.0),
        Row("person", "machine", 2.0),
        Row("person", "not_answered", None),
        Row("mailbox", "machine", 2.5),
        Row("mailbox", "machine", 3.5),
        Row("mailbox", "person", 1.5),
        Row("mailbox", "no_verdict", 6.0),
    ]
    scores = ev.score(rows)
    person, mailbox = scores["person"], scores["mailbox"]
    assert (person.calls, person.right, person.no_verdict, person.not_answered) == (
        4,
        2,
        1,
        1,
    )
    # A person with no verdict still connects (the silence check).
    assert person.rate == 0.75
    # The median leaves out no_verdict calls: 1.0, 2.0, 3.0.
    assert person.median_seconds == 2.0
    assert (mailbox.calls, mailbox.right, mailbox.no_verdict) == (4, 2, 1)
    # A mailbox with no verdict is connected: not caught.
    assert mailbox.rate == 0.5
    assert mailbox.median_seconds == 2.5


def test_score_empty_class():
    scores = ev.score([Row("person", "person", 1.0)])
    assert scores["mailbox"].calls == 0
    assert scores["mailbox"].rate is None
    assert scores["mailbox"].median_seconds is None


def _rows(person_ok: int, person_bad: int, box_ok: int, box_bad: int):
    return (
        [Row("person", "person", 1.0)] * person_ok
        + [Row("person", "machine", 1.0)] * person_bad
        + [Row("mailbox", "machine", 1.0)] * box_ok
        + [Row("mailbox", "person", 1.0)] * box_bad
    )


def test_bar_met_at_the_thresholds():
    # 50 people, 1 dropped: 98%. 40 mailboxes, 2 missed: 95%.
    assert ev.bar_met(ev.score(_rows(49, 1, 38, 2))) is True


@pytest.mark.parametrize(
    "rows",
    [
        _rows(48, 2, 38, 2),  # 96% of people connected
        _rows(50, 0, 37, 3),  # 92.5% of mailboxes caught
        _rows(39, 0, 40, 0),  # too few people
        _rows(40, 0, 39, 0),  # too few mailboxes
    ],
)
def test_bar_not_met(rows):
    assert ev.bar_met(ev.score(rows)) is False


def test_render_has_no_phone_numbers():
    text = ev.render(ev.score(_rows(49, 1, 38, 2)))
    assert "bar" in text and "MET" in text and "NOT MET" not in text
    assert re.search(r"\+\d{7,}", text) is None
    assert "person: 50 calls, 49 right" in text


def test_load_phones_repeats_calls():
    text = json.dumps(
        [
            {"phone": PERSON_PHONE, "expect": "person", "calls": 2},
            {"phone": MAILBOX_PHONE, "expect": "mailbox"},
        ]
    )
    assert ev.load_phones(text) == [
        (PERSON_PHONE, "person"),
        (PERSON_PHONE, "person"),
        (MAILBOX_PHONE, "mailbox"),
    ]


@pytest.mark.parametrize(
    "entries",
    [
        "not json",
        json.dumps([]),
        json.dumps({"phone": PERSON_PHONE}),
        json.dumps([{"phone": "5550101", "expect": "person"}]),
        json.dumps([{"phone": PERSON_PHONE, "expect": "robot"}]),
        json.dumps([{"phone": PERSON_PHONE, "expect": "person", "calls": 0}]),
        json.dumps([{"phone": PERSON_PHONE, "expect": "person", "calls": "5"}]),
    ],
)
def test_load_phones_refuses_bad_files(entries):
    with pytest.raises(ev.PhonesError) as exc:
        ev.load_phones(entries)
    # The message never repeats a phone number.
    assert PERSON_PHONE not in str(exc.value)


def _argv(*extra: str) -> list[str]:
    return ["phones.json", "out.json", "--carrier", "twilio", "--from", HAIL, *extra]


def test_parse_args_needs_confirmation(capsys):
    with pytest.raises(SystemExit):
        ev.parse_args(_argv())
    assert "--i-own-these-phones" in capsys.readouterr().err


def test_parse_args_ok():
    args = ev.parse_args(_argv("--i-own-these-phones", "--language", "de"))
    assert args.carrier == "twilio" and args.language == "de"


def test_parse_args_refuses_bad_from():
    with pytest.raises(SystemExit):
        ev.parse_args(
            [
                "p.json",
                "o.json",
                "--carrier",
                "twilio",
                "--from",
                "555",
                "--i-own-these-phones",
            ]
        )


def test_run_measures_every_call_in_order(capsys):
    seen = []

    async def measure(phone, expect, _args):
        seen.append((phone, expect))
        return Row(expect, "person" if expect == "person" else "machine", 1.0)

    calls = [(PERSON_PHONE, "person"), (MAILBOX_PHONE, "mailbox")]
    rows = asyncio.run(ev.run(calls, None, measure))
    assert seen == calls
    assert [r.verdict for r in rows] == ["person", "machine"]
    out = capsys.readouterr().out
    assert PERSON_PHONE not in out and MAILBOX_PHONE not in out
