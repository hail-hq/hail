"""Tests for scripts/ops/flow_leg_probe.py: arguments and the report. No
calls are placed."""

from __future__ import annotations

import argparse
import asyncio
import importlib.util
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location(
    "flow_leg_probe", HERE / "flow_leg_probe.py"
)
probe = importlib.util.module_from_spec(spec)
sys.modules["flow_leg_probe"] = probe
spec.loader.exec_module(probe)

HAIL = "+15555550100"
PHONE_1 = "+15555550101"
PHONE_2 = "+447700900123"


def args(*extra: str) -> list[str]:
    return [
        "--carrier",
        "twilio",
        "--from",
        HAIL,
        "--phone",
        PHONE_1,
        "--phone",
        PHONE_2,
        *extra,
    ]


def test_parse_args_accepts_two_phones():
    parsed = probe.parse_args(args("--i-own-these-phones"))
    assert parsed.carrier == "twilio"
    assert parsed.from_number == HAIL
    assert parsed.phones == [PHONE_1, PHONE_2]


def test_parse_args_accepts_one_phone():
    one = ["--carrier", "twilio", "--from", HAIL, "--phone", PHONE_1]
    parsed = probe.parse_args(one + ["--i-own-these-phones"])
    assert parsed.phones == [PHONE_1]


def test_report_skip_does_not_fail():
    results = [
        probe.Result(name, True) for name in probe.CHECKS if name != "source_call_id"
    ] + [probe.Result("source_call_id", None, "needs 2 phones", skipped=True)]
    text, code = probe.report(results)
    assert code == 0
    assert "SKIP    source_call_id: needs 2 phones" in text.splitlines()


@pytest.mark.parametrize(
    "argv",
    [
        args(),  # no confirmation
        args("--i-own-these-phones")
        + ["--phone", "+15555550102", "--i-own-these-phones"],  # 3 phones
        [
            "--carrier",
            "twilio",
            "--from",
            HAIL,
            "--phone",
            PHONE_1,
            "--phone",
            PHONE_1,
            "--i-own-these-phones",
        ],
        [
            "--carrier",
            "twilio",
            "--from",
            PHONE_1,
            "--phone",
            PHONE_1,
            "--phone",
            PHONE_2,
            "--i-own-these-phones",
        ],
        ["--carrier", "twilio", "--from", "5555550100", "--phone", PHONE_1]
        + ["--phone", PHONE_2, "--i-own-these-phones"],
        ["--carrier", "acme", "--from", HAIL, "--phone", PHONE_1]
        + ["--phone", PHONE_2, "--i-own-these-phones"],
    ],
    ids=[
        "unconfirmed",
        "three-phones",
        "same-phone",
        "from-is-phone",
        "not-e164",
        "carrier",
    ],
)
def test_parse_args_refuses(argv):
    with pytest.raises(SystemExit) as exc:
        probe.parse_args(argv)
    assert exc.value.code == 2


def test_country_of():
    assert probe.country_of("+442079460123") == "gb"
    assert probe.country_of("+14155550100") == "us"
    assert probe.country_of("+80012345678") is None


def test_leg_identity_matches_forward_ring_names():
    assert probe.leg_identity("abc", 2) == "fwd-abc-2"


def test_tone_has_energy_and_beep_has_gaps():
    tone = probe.tone_samples(440, 0, 960)
    assert probe.rms(tone) > probe.TONE_RMS
    gap_start = probe.SAMPLE_RATE // 2
    assert probe.rms(probe.tone_samples(880, gap_start, 960, beep=True)) == 0
    assert probe.rms([]) == 0


def test_report_all_pass_exit_0():
    results = [probe.Result(name, True) for name in probe.CHECKS]
    text, code = probe.report(results)
    assert code == 0
    assert text.splitlines() == [f"PASS    {name}" for name in probe.CHECKS]


def test_report_fail_and_not_run_exit_1():
    results = [
        probe.Result("destination", True, "both dials accepted"),
        probe.Result("isolation", False, "a phone heard the caller"),
    ]
    text, code = probe.report(results)
    lines = text.splitlines()
    assert code == 1
    assert lines[0] == "PASS    destination: both dials accepted"
    assert lines[1] == "NOT RUN source_call_id"
    assert lines[2] == "FAIL    isolation: a phone heard the caller"
    assert len(lines) == len(probe.CHECKS)


def test_report_never_prints_numbers():
    results = [probe.Result(name, True) for name in probe.CHECKS]
    text, _ = probe.report(results)
    for number in (HAIL, PHONE_1, PHONE_2):
        assert number not in text


def test_ask_yes_repeats_until_clear():
    answers = iter(["maybe", "Y"])
    assert probe.ask_yes("ok?", read=lambda _: next(answers)) is True
    assert probe.ask_yes("ok?", read=lambda _: "n") is False


class FakeProbe:
    def __init__(self, error: Exception | None = None) -> None:
        self.error = error
        self.closed = False
        self.results = [probe.Result("destination", True)]

    async def run(self):
        if self.error:
            raise self.error
        self.results = [probe.Result(name, True) for name in probe.CHECKS]
        return self.results

    async def close(self):
        self.closed = True


def test_run_probe_exit_codes_and_room_closed(capsys):
    ns = argparse.Namespace()
    ok = FakeProbe()
    assert asyncio.run(probe.run_probe(ns, make=lambda _: ok)) == 0
    assert ok.closed

    stuck = FakeProbe(probe.ProbeError("fwd-x-1 was not answered in 45 s"))
    assert asyncio.run(probe.run_probe(ns, make=lambda _: stuck)) == 2
    assert stuck.closed
    out = capsys.readouterr()
    assert "not answered" in out.err
    assert "PASS    destination" in out.out
