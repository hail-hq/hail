"""Customer HTTP tools: the agent calls the customer's API mid-conversation.

Each saved tool (``agent_http_tools``) becomes one ToolSpec bound to the
conversation. Hail calls the tool's URL with its method and gives the answer
back to the model as text. ``body_mode`` says what the request carries:

* ``envelope``: Hail's JSON object (``request_body``), for an API written
  for Hail;
* ``arguments``: the model's arguments alone, for any other API. They are
  the JSON body, or the query string of a GET, and are checked against the
  tool's parameters first (``http_arguments``).

Every request is signed like a webhook (``X-Hail-Signature:
t=<unix>,v1=<hex>`` over ``f"{t}.{payload}"``,
``hailhq.core.webhooks.sign_payload``) with the agent's tool secret. The
payload of an envelope is the body, which names its tool. Bare arguments name
nothing, and an API not written for Hail may receive them, so their payload starts with
the method and the full URL: a signature made for one URL is no use at
another (``signed_payload``).

SSRF: the host must resolve to public addresses only. The check runs inside
the connection's resolver, so the address Hail checks is the address it
connects to (no DNS-rebinding window). An IP-literal host skips the resolver
in aiohttp, so it is checked first. Redirects are not followed.

``execute`` never raises: a timeout, refusal, or error comes back as one
short sentence for the model, so a broken customer API never ends a call.
"""

from __future__ import annotations

import asyncio
import json
import logging
import socket
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Literal

import aiohttp
from aiohttp.abc import AbstractResolver, ResolveResult
from aiohttp.helpers import is_ip_address
from aiohttp.resolver import DefaultResolver
from cryptography.fernet import InvalidToken
from hailhq.core.agent_tools.http_arguments import (
    fit_arguments,
    model_parameters,
    with_query,
)
from hailhq.core.agent_tools.spec import Refusal, ToolContext, ToolSpec
from hailhq.core.db import key_lock, session_scope
from hailhq.core.models import Agent, AgentHttpTool, AgentSendLog
from hailhq.core.provider_config import provider_cipher
from hailhq.core.schemas import HttpToolBodyMode, HttpToolMethod
from hailhq.core.secret_cipher import SecretKeyMissing
from hailhq.core.url_guard import ip_is_public
from hailhq.core.webhooks import sign_payload
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession
from yarl import URL

logger = logging.getLogger("hailhq.core.agent_tools")

# Bytes read from the customer's answer, and characters the model gets.
READ_CAP_BYTES = 64 * 1024
MODEL_CAP_CHARS = 4000
ERROR_BODY_CHARS = 300
USER_AGENT = "Hail-Agent-Tool/1"

# Refusals only when the customer's server did nothing: the request never
# reached it, or it turned the request down (a 4xx status). Once the
# request is on its way the server may have acted, so a timeout, a broken
# answer, a redirect (a 303 after a POST often means done) or a 5xx status
# after that is a plain answer.
BLOCKED = Refusal("That tool's address is not allowed, so it was not called.")
UNREACHABLE = Refusal("That tool could not be reached.")
UNREAD = "That tool was called, but its answer could not be read."
NO_CONTENT = "Done. The tool returned no content."
RAN_BEFORE = (
    "That tool was not called: an earlier attempt at this reply already ran it, "
    "and its answer was lost. If this tool only looks things up, say that you "
    "could not look it up right now. If it books, sends or changes something, "
    "that is probably done: check it with another tool if you have one. If not, "
    "say that it may already be done and that you cannot confirm it. Do not say "
    "that it failed, and do not promise that someone will check it."
)
# The note of a run is a row in the agent send log, under its own channel.
RUN_CHANNEL = "http_tool"
# Longer than any reply is retried. It keeps the lookup small.
RUN_WINDOW = timedelta(days=7)
CUT_NOTE = (
    "[This answer was too long: only the first part is below, and the rest is "
    "missing. Do not say that something is missing or unavailable because it "
    "is not below. If this tool only looks things up, call it again and ask "
    "for less to see the rest, for example fewer days. If it books, sends or "
    "changes something, that is already done: do not call it again for the "
    "rest.]"
)


@dataclass(frozen=True)
class Conversation:
    """What the request says it is about. ``id`` is the call, the inbound
    text, or the inbound email the agent is answering."""

    channel: Literal["call", "sms", "email"]
    id: uuid.UUID
    agent_id: uuid.UUID
    organization_id: uuid.UUID


@dataclass(frozen=True)
class HttpTool:
    name: str
    description: str
    url: str
    parameters: dict[str, Any]
    headers: dict[str, str]
    timeout_seconds: int
    wait_message: str | None
    secret: str
    method: HttpToolMethod = "POST"
    body_mode: HttpToolBodyMode = "envelope"


class BlockedAddressError(OSError):
    """The host resolves to a private, loopback, or link-local address."""


def _is_public(ip: str) -> bool:
    """``ip_is_public``, but an address ipaddress cannot read counts as not
    public (fail closed), as in ``url_guard.assert_public_host``."""
    try:
        return ip_is_public(ip)
    except ValueError:
        logger.warning("http tool: unreadable address %r counts as not public", ip)
        return False


class PublicOnlyResolver(AbstractResolver):
    """Resolves like aiohttp's default, then refuses a host when any of its
    addresses is not public."""

    def __init__(self) -> None:
        self._inner = DefaultResolver()

    async def resolve(
        self, host: str, port: int = 0, family: socket.AddressFamily = socket.AF_INET
    ) -> list[ResolveResult]:
        infos = await self._inner.resolve(host, port, family)
        for info in infos:
            if not _is_public(info["host"]):
                raise BlockedAddressError(
                    f"{host} resolves to non-public address {info['host']}"
                )
        return infos

    async def close(self) -> None:
        await self._inner.close()


def _ip_literal_blocked(url: str) -> bool:
    """True for a host aiohttp treats as an IP address (it then skips the
    resolver) that is not public. Short and decimal IPv4 forms (``127.1``,
    ``2130706433``) count: the OS reads them as addresses too."""
    host = URL(url).raw_host or ""
    if not is_ip_address(host):
        return False  # a name: PublicOnlyResolver checks it at connect time
    try:
        infos = socket.getaddrinfo(host, None, flags=socket.AI_NUMERICHOST)
    except OSError:
        return True
    return any(not _is_public(info[4][0]) for info in infos)


def _clip(text: str, cap: int) -> str:
    return text if len(text) <= cap else text[:cap] + " [truncated]"


def _clip_answer(text: str, *, read_all: bool) -> str:
    """The answer, cut to what the model gets. A cut says so first: a list
    that just ends reads as complete, and the agent tells the caller that
    what was cut off does not exist. JSON ends at a comma, so a half value
    (a time missing its last digits) is not read as a whole one, unless that
    would drop most of the answer (one long text)."""
    if read_all and len(text) <= MODEL_CAP_CHARS:
        return text
    kept = text[:MODEL_CAP_CHARS]
    if text[:1] in ("{", "["):
        comma = kept.rfind(",")
        if comma > MODEL_CAP_CHARS // 2:
            kept = kept[:comma]
    return f"{CUT_NOTE}\n{kept}"


def _answer_text(raw: bytes, content_type: str) -> str:
    text = raw.decode("utf-8", errors="replace").strip()
    if "json" in content_type.lower():
        try:
            text = json.dumps(
                json.loads(text), separators=(",", ":"), ensure_ascii=False
            )
        except ValueError:
            pass
    return text


def request_body(
    tool: HttpTool, conv: Conversation, args: dict[str, Any]
) -> tuple[str, bytes]:
    """``(request id, body)``. The id is new for every request."""
    request_id = str(uuid.uuid4())
    payload = {
        "id": request_id,
        "type": "tool.call",
        "created_at": datetime.now(timezone.utc).isoformat(),
        "tool": tool.name,
        "arguments": args,
        "agent_id": str(conv.agent_id),
        "organization_id": str(conv.organization_id),
        "channel": conv.channel,
        "call_id": str(conv.id) if conv.channel == "call" else None,
        "sms_id": str(conv.id) if conv.channel == "sms" else None,
        "email_id": str(conv.id) if conv.channel == "email" else None,
    }
    return request_id, json.dumps(payload, separators=(",", ":")).encode()


def signed_payload(tool: HttpTool, url: URL, body: bytes | None) -> bytes:
    """What ``X-Hail-Signature`` signs, after the timestamp."""
    if tool.body_mode == "envelope":
        return body or b""
    # The url as the server receives it: a url without a path is asked for "/".
    target = f"{url.origin()}{url.raw_path_qs}"
    return f"{tool.method} {target}\n".encode() + (body or b"")


def _not_called(problems: list[str]) -> Refusal:
    return Refusal(
        f"That tool was not called: {'; '.join(problems)}. Use what you already "
        "know from your instructions and this conversation, ask only for what "
        "you do not have, then call the tool again."
    )


def _turned_down(status: int | None) -> bool:
    """A 4xx: the server turned the request down, so it did nothing."""
    return status is not None and 400 <= status < 500


async def call_http_tool(
    tool: HttpTool, conv: Conversation, args: dict[str, Any]
) -> str:
    """Send one signed request and return text for the model. Never raises."""
    try:
        blocked = _ip_literal_blocked(tool.url)
    except Exception as exc:
        logger.warning(
            "http tool %s url check failed: %s", tool.name, type(exc).__name__
        )
        return UNREACHABLE
    if blocked:
        logger.warning("http tool %s refused: non-public address", tool.name)
        return BLOCKED
    url = URL(tool.url)
    body: bytes | None
    if tool.body_mode == "envelope":
        request_id, body = request_body(tool, conv, args)
    else:
        request_id = str(uuid.uuid4())
        get = tool.method == "GET"
        args, problems = fit_arguments(tool.parameters, args, query=get)
        if problems:
            logger.info("http tool %s not called: wrong arguments", tool.name)
            return _not_called(problems)
        if get:
            url, body = with_query(tool.url, args), None
        else:
            body = json.dumps(args, separators=(",", ":")).encode()
    headers = {
        **tool.headers,
        "User-Agent": USER_AGENT,
        "X-Hail-Signature": sign_payload(signed_payload(tool, url, body), tool.secret),
        "X-Hail-Tool": tool.name,
        "X-Hail-Request": request_id,
    }
    if body is not None:
        headers["Content-Type"] = "application/json"
    started = time.monotonic()
    status: int | None = None
    # Set as aiohttp writes the request body (headers alone are only
    # buffered), or the headers of a request without one: from then on the
    # customer's server may act on it.
    sent = False

    async def _on_sent(*_args: Any) -> None:
        nonlocal sent
        sent = True

    trace = aiohttp.TraceConfig()
    if body is None:
        trace.on_request_headers_sent.append(_on_sent)
    else:
        trace.on_request_chunk_sent.append(_on_sent)
    try:
        async with asyncio.timeout(tool.timeout_seconds):
            connector = aiohttp.TCPConnector(resolver=PublicOnlyResolver())
            async with (
                aiohttp.ClientSession(
                    connector=connector, trace_configs=[trace]
                ) as session,
                session.request(
                    tool.method,
                    url,
                    data=body,
                    headers=headers,
                    allow_redirects=False,
                ) as resp,
            ):
                status = resp.status
                content_type = resp.headers.get("Content-Type", "")
                chunks: list[bytes] = []
                size = 0
                async for chunk in resp.content.iter_chunked(8192):
                    chunks.append(chunk)
                    size += len(chunk)
                    if size >= READ_CAP_BYTES:
                        break
        raw = b"".join(chunks)[:READ_CAP_BYTES]
        read_all = size < READ_CAP_BYTES
    except TimeoutError:
        logger.info("http tool %s timed out after %ss", tool.name, tool.timeout_seconds)
        if _turned_down(status):
            return Refusal(f"That tool failed with HTTP {status}.")
        late = f"That tool did not answer within {tool.timeout_seconds} seconds."
        return late if sent or status is not None else Refusal(late)
    except aiohttp.ClientConnectorError as exc:
        if isinstance(exc.os_error, BlockedAddressError):
            logger.warning("http tool %s refused: %s", tool.name, exc.os_error)
            return BLOCKED
        logger.info("http tool %s unreachable: %s", tool.name, type(exc).__name__)
        return UNREACHABLE
    except BlockedAddressError as exc:
        logger.warning("http tool %s refused: %s", tool.name, exc)
        return BLOCKED
    except Exception as exc:
        logger.info("http tool %s failed: %s", tool.name, type(exc).__name__)
        if _turned_down(status):
            return Refusal(f"That tool failed with HTTP {status}.")
        return UNREAD if sent or status is not None else UNREACHABLE
    logger.info(
        "http tool %s answered %s in %.0f ms",
        tool.name,
        status,
        (time.monotonic() - started) * 1000,
    )
    text = _answer_text(raw, content_type)
    if not 200 <= status < 300:
        detail = f": {_clip(text, ERROR_BODY_CHARS)}" if text else "."
        failed = f"That tool failed with HTTP {status}{detail}"
        return Refusal(failed) if _turned_down(status) else failed
    if not text:
        return NO_CONTENT
    return _clip_answer(text, read_all=read_all)


async def _always(_org: uuid.UUID, _session: AsyncSession) -> bool:
    return True


def _runs_once(tool: HttpTool, conv: Conversation) -> bool:
    """A change in an API not written for Hail, for a text or an email. Their reply is
    written again after an error, and bare arguments do not name the text or
    email, so the other API cannot see that a booking is a repeat. An envelope
    names it; a call is never run again."""
    return (
        tool.body_mode == "arguments"
        and tool.method != "GET"
        and conv.channel != "call"
    )


def _run_key(tool: HttpTool, conv: Conversation) -> str:
    return f"{conv.channel}:{conv.id}:{tool.name}"


async def _note_run(
    tool: HttpTool, conv: Conversation, own: set[uuid.UUID]
) -> uuid.UUID | None:
    """The id of the saved note, or None when another attempt at this reply
    already ran the tool. ``own`` holds this attempt's notes. Checked at the
    call, not when the tools are loaded: a slow attempt can still be running
    when the next one starts. Saved before the request: a worker that stops in
    the middle of one leaves the note behind."""
    key = _run_key(tool, conv)
    async with session_scope() as session:
        await key_lock(session, f"{RUN_CHANNEL}:{key}")
        noted = await session.execute(
            select(AgentSendLog.id).where(
                AgentSendLog.organization_id == conv.organization_id,
                AgentSendLog.channel == RUN_CHANNEL,
                AgentSendLog.created_at > datetime.now(timezone.utc) - RUN_WINDOW,
                AgentSendLog.recipient == key,
            )
        )
        if set(noted.scalars()) - own:
            return None
        row = AgentSendLog(
            organization_id=conv.organization_id, channel=RUN_CHANNEL, recipient=key
        )
        session.add(row)
        await session.flush()
        run_id = row.id
        await session.commit()
    own.add(run_id)
    return run_id


async def _forget_run(run_id: uuid.UUID) -> None:
    async with session_scope() as session:
        await session.execute(delete(AgentSendLog).where(AgentSendLog.id == run_id))
        await session.commit()


async def _call_once(
    tool: HttpTool, conv: Conversation, args: dict[str, Any], own: set[uuid.UUID]
) -> str:
    """``call_http_tool``, noted for a later attempt at the same reply. A
    request that was refused or never sent changed nothing, so it leaves no
    note."""
    try:
        run_id = await _note_run(tool, conv, own)
    except Exception:
        # Without the note a retry could book twice, so nothing is sent.
        logger.exception("http tool %s not called: run not saved", tool.name)
        return UNREACHABLE
    if run_id is None:
        logger.info("http tool %s not called: ran before", tool.name)
        return RAN_BEFORE
    answer = await call_http_tool(tool, conv, args)
    if isinstance(answer, Refusal) or answer in (BLOCKED, UNREACHABLE):
        try:
            await _forget_run(run_id)
        except Exception:
            logger.warning("http tool %s: run note not removed", tool.name)
    return answer


def tool_spec(tool: HttpTool, conv: Conversation) -> ToolSpec:
    own_runs: set[uuid.UUID] = set()  # one spec serves one attempt at a reply

    async def execute(_ctx: ToolContext, args: dict[str, Any]) -> str:
        if _runs_once(tool, conv):
            return await _call_once(tool, conv, args, own_runs)
        return await call_http_tool(tool, conv, args)

    return ToolSpec(
        name=tool.name,
        # Some model APIs (Bedrock) refuse an empty description: the name is
        # all the model has then.
        description=tool.description.strip() or tool.name,
        parameters=(
            model_parameters(tool.parameters)
            if tool.body_mode == "arguments"
            else tool.parameters
        ),
        risk_tier="customer_api",
        reads_only=tool.method == "GET",
        is_available=_always,
        execute=execute,
        wait_message=tool.wait_message,
    )


async def load_runtime_http_tools(
    session: AsyncSession, *, agent_id: uuid.UUID, organization_id: uuid.UUID
) -> list[HttpTool]:
    """The agent's saved tools with headers and secret decrypted. An agent of
    another organization has none. Undecryptable rows are left out."""
    rows = (
        await session.execute(
            select(AgentHttpTool, Agent.http_tool_secret_encrypted)
            .join(Agent, Agent.id == AgentHttpTool.agent_id)
            .where(
                AgentHttpTool.agent_id == agent_id,
                Agent.organization_id == organization_id,
            )
            .order_by(AgentHttpTool.position)
        )
    ).all()
    if not rows:
        return []
    try:
        cipher = provider_cipher()
        secret_enc = rows[0][1]
        if secret_enc is None:
            logger.warning("agent %s has http tools but no secret", agent_id)
            return []
        secret = cipher.decrypt(secret_enc)
    except (SecretKeyMissing, InvalidToken):
        logger.warning("agent %s http tool secret cannot be read", agent_id)
        return []
    tools: list[HttpTool] = []
    for row, _ in rows:
        try:
            headers = (
                json.loads(cipher.decrypt(row.headers_encrypted))
                if row.headers_encrypted
                else {}
            )
        except (InvalidToken, ValueError):
            logger.warning(
                "agent %s http tool %s headers unreadable", agent_id, row.name
            )
            continue
        tools.append(
            HttpTool(
                name=row.name,
                description=row.description,
                url=row.url,
                parameters=row.parameters,
                headers=headers,
                timeout_seconds=row.timeout_seconds,
                wait_message=row.wait_message,
                secret=secret,
                method=row.method,
                body_mode=row.body_mode,
            )
        )
    return tools


async def http_tool_specs(session: AsyncSession, conv: Conversation) -> list[ToolSpec]:
    tools = await load_runtime_http_tools(
        session, agent_id=conv.agent_id, organization_id=conv.organization_id
    )
    return [tool_spec(t, conv) for t in tools]


async def load_http_tool_specs(conv: Conversation) -> list[ToolSpec]:
    """``http_tool_specs`` on its own short session. Never raises: a failure
    loses only the HTTP tools, never the conversation's other tools."""
    try:
        async with session_scope() as session:
            return await http_tool_specs(session, conv)
    except Exception:
        logger.exception("%s %s: http tools failed to load", conv.channel, conv.id)
        return []


__all__ = [
    "BLOCKED",
    "UNREACHABLE",
    "Conversation",
    "HttpTool",
    "PublicOnlyResolver",
    "call_http_tool",
    "http_tool_specs",
    "load_http_tool_specs",
    "load_runtime_http_tools",
    "request_body",
    "signed_payload",
    "tool_spec",
]
