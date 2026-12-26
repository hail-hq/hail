"""The prod API trusts proxy headers only while its port stays local."""

from __future__ import annotations

from pathlib import Path

import yaml

_COMPOSE = Path(__file__).resolve().parents[2] / "docker-compose.prod.yml"


class _Loader(yaml.SafeLoader):
    """Reads compose's !reset and !override tags as plain values."""


_Loader.add_constructor("!reset", lambda loader, node: None)
_Loader.add_constructor(
    "!override",
    lambda loader, node: (
        loader.construct_sequence(node)
        if isinstance(node, yaml.SequenceNode)
        else loader.construct_mapping(node)
    ),
)


def _api() -> dict:
    return yaml.load(_COMPOSE.read_text(), Loader=_Loader)["services"]["api"]


def test_api_trusts_caddys_forwarded_header() -> None:
    assert _api()["environment"]["FORWARDED_ALLOW_IPS"] == "*"


def test_api_port_is_bound_to_localhost_only() -> None:
    """Trusting the header is safe only when Caddy is the one way in."""
    ports = _api()["ports"]
    assert ports, "the api must publish its port for the host check"
    assert all(str(p).startswith("127.0.0.1:") for p in ports)


def test_caddy_holds_requests_while_a_service_restarts() -> None:
    """Every release restarts the services: a caller waits, and gets no 502."""
    caddyfile = (_COMPOSE.parent / "Caddyfile").read_text()
    assert (
        "lb_try_duration"
        in caddyfile.split("(hold_while_restarting) {")[1].split("}")[0]
    )
    for service in ("api:8080", "mcp:8081"):
        block = caddyfile.split(f"reverse_proxy {service} {{")[1].split("}")[0]
        assert "import hold_while_restarting" in block
