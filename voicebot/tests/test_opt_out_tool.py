"""opt_out_of_calls is on every call Hail places that can save it, whatever
the tools list says, and the caller cannot talk over it."""

from __future__ import annotations

import uuid

from hailhq.core.agent_tools import opt_out_of_calls
from hailhq.core.agent_tools.spec import ToolContext
from hailhq.core.config import settings
from hailhq.core.welcome_calls import WELCOME_CALL_META
from hailhq.voicebot.tools import _make_handler, build_agent_tools

NAME = opt_out_of_calls.NAME


async def _names(metadata: dict) -> list[str]:
    tools, api = await build_agent_tools(
        metadata, call_id=uuid.uuid4(), hangup=None, send_dtmf=None
    )
    try:
        return [t.info.name for t in tools]
    finally:
        if api is not None:
            await api.aclose()


async def test_on_every_call_hail_places_whatever_the_tools_list(monkeypatch):
    monkeypatch.setattr(settings, "hail_internal_secret", "test-secret")
    org = str(uuid.uuid4())
    out = {"organization_id": org, "direction": "outbound"}
    assert NAME in await _names({**out, "tools": []})
    assert NAME in await _names({**out, "tools": ["end_call"]})


async def test_not_on_calls_hail_answers(monkeypatch):
    """Their caller ID can be faked."""
    monkeypatch.setattr(settings, "hail_internal_secret", "test-secret")
    meta = {"organization_id": str(uuid.uuid4()), "direction": "inbound"}
    assert NAME not in await _names(meta)


async def test_not_on_the_welcome_call(monkeypatch):
    monkeypatch.setattr(settings, "hail_internal_secret", "test-secret")
    meta = {
        "organization_id": str(uuid.uuid4()),
        "tools": [],
        WELCOME_CALL_META: str(uuid.uuid4()),
    }
    assert NAME not in await _names(meta)


async def test_left_out_without_the_api(monkeypatch):
    """Nothing could save the request: the prompt then promises nothing."""
    monkeypatch.setattr(settings, "hail_internal_secret", "")
    assert NAME not in await _names({"organization_id": str(uuid.uuid4())})


class _Context:
    def __init__(self):
        self.interruptions_allowed = True
        self.waited = False

    def disallow_interruptions(self):
        self.interruptions_allowed = False

    async def wait_for_playout(self):
        self.waited = True


class _Api:
    def __init__(self):
        self.posts: list[str] = []

    async def post(self, path, payload):
        self.posts.append(path)
        return {"ok": True}


async def test_saves_at_once_and_holds_off_interruptions():
    api = _Api()
    ctx = ToolContext(
        call_id=uuid.uuid4(),
        organization_id=uuid.uuid4(),
        api=api,  # type: ignore[arg-type]
        hangup=None,
        send_dtmf=None,
    )
    run = _Context()
    result = await _make_handler(opt_out_of_calls.SPEC, ctx)({}, run)
    assert result == opt_out_of_calls.SAVED
    assert api.posts == ["/internal/agent/opt-out"]
    assert run.interruptions_allowed is False
    # It does not wait for the agent's line to finish first.
    assert run.waited is False
