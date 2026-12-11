"""Tests for scripts/ops/sync_voice_genders.py."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location(
    "sync_voice_genders", HERE / "sync_voice_genders.py"
)
svg = importlib.util.module_from_spec(spec)
sys.modules["sync_voice_genders"] = svg
spec.loader.exec_module(svg)


def test_rows_become_sorted_lower_case_genders():
    rows = [
        {"id": "Zephyr", "gender": "FEMALE"},
        {"id": "achird", "gender": "male"},
        {"id": "no-gender", "gender": ""},
        {"id": "odd", "gender": "unknown"},
        {"gender": "male"},
    ]
    assert svg.genders_from_rows(rows) == {"achird": "male", "zephyr": "female"}


def test_merge_replaces_one_provider_and_keeps_the_others():
    current = {"gemini": {"a": "male"}, "other": {"b": "female"}}
    merged = svg.merge(current, "gemini", {"c": "female"}, picks={})
    assert merged == {"gemini": {"c": "female"}, "other": {"b": "female"}}


def test_a_list_far_shorter_than_the_file_is_refused():
    current = {"gemini": {str(i): "male" for i in range(10)}}
    with pytest.raises(svg.VoicesShrunk):
        svg.merge(current, "gemini", {"1": "male"})


_PICKS = {"gemini": {"male": ("Charon",), "female": ("Kore",)}}


@pytest.mark.parametrize(
    "genders",
    [
        {"kore": "female", "other": "male"},
        {"kore": "female", "charon": "female"},
    ],
    ids=["missing", "relabeled"],
)
def test_a_list_that_drops_or_relabels_a_backup_pick_is_refused(genders):
    current = {"gemini": {"charon": "male", "kore": "female"}}
    with pytest.raises(svg.BackupPickChanged):
        svg.merge(current, "gemini", genders, picks=_PICKS)


def test_the_sync_checks_the_real_backup_picks(tmp_path, monkeypatch):
    target = tmp_path / "genders.json"
    target.write_text(svg.render({"gemini": {"a": "male"}}))
    before = target.read_bytes()

    async def fake_fetch(provider, key):
        # Every pick is gone: the file must not change.
        return [{"id": "a", "gender": "male"}]

    monkeypatch.setattr(svg, "GENDERS_FILE", target)
    monkeypatch.setattr(svg, "_fetch_preset_voices", fake_fetch)
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "test-project")
    assert svg.main([]) == 1
    assert target.read_bytes() == before


def test_the_sync_keeps_every_accent_voice():
    from hailhq.core.approved_voices import ACCENTS

    kept = svg.kept_voices()["gemini"]
    accent_voices = [v for a in ACCENTS for v in a.voices]
    assert accent_voices
    for voice in accent_voices:
        assert voice.voice_id in kept[voice.gender]
    # Charon and the other backup picks stay checked too.
    assert "Charon" in kept["male"]
    current = json.loads(svg.GENDERS_FILE.read_text())
    dropped = dict(current["gemini"])
    dropped.pop(accent_voices[0].voice_id.casefold())
    with pytest.raises(svg.BackupPickChanged, match="ACCENTS"):
        svg.merge(current, "gemini", dropped)


@pytest.mark.parametrize(
    ("line", "value"),
    [
        ('export SYNC_TEST_KEY="value"', "value"),
        ("SYNC_TEST_KEY=value # a comment", "value"),
        ('SYNC_TEST_KEY="va#lue" # a comment', "va#lue"),
        ("SYNC_TEST_KEY='va # lue'", "va # lue"),
        ("SYNC_TEST_KEY=va#lue", "va#lue"),
    ],
)
def test_an_env_file_line_is_read_like_a_shell_reads_it(
    tmp_path, monkeypatch, line, value
):
    env = tmp_path / ".env"
    env.write_text(f"# a comment line\n{line}\n")
    monkeypatch.delenv("SYNC_TEST_KEY", raising=False)
    try:
        svg.load_env_file(env)
        assert svg.os.environ["SYNC_TEST_KEY"] == value
    finally:
        svg.os.environ.pop("SYNC_TEST_KEY", None)


def test_an_unchanged_list_writes_the_same_bytes(tmp_path, monkeypatch):
    target = tmp_path / "genders.json"
    target.write_text(svg.render({"gemini": {"a": "male", "b": "female"}}))
    before = target.read_bytes()

    async def fake_fetch(provider, key):
        return [{"id": "b", "gender": "female"}, {"id": "a", "gender": "male"}]

    monkeypatch.setattr(svg, "GENDERS_FILE", target)
    monkeypatch.setattr(svg, "_fetch_preset_voices", fake_fetch)
    monkeypatch.setattr(svg, "kept_voices", dict)
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "test-project")
    assert svg.main([]) == 0
    # No timestamp: a week with no change opens no pull request.
    assert target.read_bytes() == before


def test_a_missing_key_changes_nothing(tmp_path, monkeypatch):
    target = tmp_path / "genders.json"
    target.write_text("{}\n")
    monkeypatch.setattr(svg, "GENDERS_FILE", target)
    monkeypatch.delenv("GOOGLE_CLOUD_PROJECT", raising=False)
    assert svg.main([]) == 1
    assert json.loads(target.read_text()) == {}


def test_the_committed_file_is_what_the_script_writes():
    path = svg.GENDERS_FILE
    data = json.loads(path.read_text())
    assert path.read_text() == svg.render(
        {
            p: svg.genders_from_rows([{"id": k, "gender": v} for k, v in g.items()])
            for p, g in data.items()
        }
    )
