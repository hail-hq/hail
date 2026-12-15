"""The test fixtures run only on a local database."""

from __future__ import annotations

import pytest
from hailhq.core.testing.fixtures import _local_only


@pytest.mark.parametrize(
    "url",
    [
        "postgresql+psycopg://hail:hail@localhost:5432/hail",
        "postgresql+psycopg://postgres@127.0.0.1:55432/hail_test",
        "postgresql+psycopg://postgres@[::1]:5432/hail_test",
        "postgresql+psycopg:///hail_test",
        "postgresql+psycopg://postgres@LOCALHOST/hail_test",
        "postgresql+psycopg:///hail_test?host=/tmp",
    ],
)
def test_a_local_database_is_used(url: str, monkeypatch) -> None:
    for name in ("PGHOST", "PGHOSTADDR", "PGSERVICE"):
        monkeypatch.delenv(name, raising=False)
    assert _local_only(url) == url


@pytest.mark.parametrize(
    "url",
    [
        "postgresql+psycopg://app:secret@db.example.com:6543/postgres",
        "postgresql+psycopg://app:secret@/postgres?host=db.example.com",
        "postgresql+psycopg://app:secret@localhost/postgres?hostaddr=db.example.com",
        "postgresql+psycopg://app:secret@/postgres?host=localhost,db.example.com",
        "postgresql+psycopg://app:secret@/postgres?host=localhost&host=db.example.com",
    ],
)
def test_a_remote_database_stops_the_run(url: str, monkeypatch) -> None:
    for name in ("PGHOST", "PGHOSTADDR", "PGSERVICE"):
        monkeypatch.delenv(name, raising=False)
    with pytest.raises(pytest.exit.Exception) as stopped:
        _local_only(url)
    assert "db.example.com" in str(stopped.value)
    assert "secret" not in str(stopped.value)


def test_pghost_fills_a_url_with_no_host(monkeypatch) -> None:
    monkeypatch.delenv("PGHOSTADDR", raising=False)
    monkeypatch.delenv("PGSERVICE", raising=False)
    monkeypatch.setenv("PGHOST", "db.example.com")
    with pytest.raises(pytest.exit.Exception):
        _local_only("postgresql+psycopg:///hail_test")


def test_a_local_pghostaddr_does_not_hide_a_remote_host(monkeypatch) -> None:
    # asyncpg ignores PGHOSTADDR and would connect to the remote host.
    monkeypatch.delenv("PGSERVICE", raising=False)
    monkeypatch.delenv("PGHOST", raising=False)
    monkeypatch.setenv("PGHOSTADDR", "127.0.0.1")
    with pytest.raises(pytest.exit.Exception):
        _local_only("postgresql+psycopg://postgres@db.example.com/hail_test")


def test_pghostaddr_overrides_a_local_host(monkeypatch) -> None:
    monkeypatch.delenv("PGSERVICE", raising=False)
    monkeypatch.setenv("PGHOSTADDR", "203.0.113.7")
    with pytest.raises(pytest.exit.Exception):
        _local_only("postgresql+psycopg://postgres@localhost/hail_test")


@pytest.mark.parametrize("via_env", [False, True])
def test_a_connection_service_stops_the_run(via_env: bool, monkeypatch) -> None:
    monkeypatch.delenv("PGHOSTADDR", raising=False)
    url = "postgresql+psycopg://postgres@localhost/hail_test"
    if via_env:
        monkeypatch.setenv("PGSERVICE", "deploy")
    else:
        monkeypatch.delenv("PGSERVICE", raising=False)
        url += "?service=deploy"
    with pytest.raises(pytest.exit.Exception):
        _local_only(url)
