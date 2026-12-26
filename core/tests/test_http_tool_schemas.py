"""HttpToolIn and the http_tools lists on AgentCreate / AgentUpdate."""

from __future__ import annotations

import pytest
from hailhq.core.agent_tools import hail_help, transfer_call
from hailhq.core.agent_tools.registry import call_tools, integration_tools
from hailhq.core.schemas import (
    RESERVED_TOOL_NAMES,
    AgentCreate,
    AgentUpdate,
    HttpToolIn,
)
from pydantic import ValidationError


def _tool(**over):
    base = {
        "name": "lookup_order",
        "description": "Find an order by its number.",
        "url": "https://api.example.com/orders",
        "parameters": {
            "type": "object",
            "properties": {
                "order_number": {"type": "string", "description": "The number."}
            },
            "required": ["order_number"],
        },
    }
    base.update(over)
    return base


def test_reserved_names_cover_every_built_in_tool() -> None:
    # call_tools() adds the tools every call keeps that no list names.
    names = {s.name for s in (*call_tools(), *integration_tools())}
    names |= {hail_help.SPEC.name, transfer_call.CANCEL_SPEC.name}
    assert names <= RESERVED_TOOL_NAMES


def test_description_is_optional_and_trimmed() -> None:
    base = _tool()
    del base["description"]
    assert HttpToolIn.model_validate(base).description == ""
    assert HttpToolIn.model_validate(_tool(description="   ")).description == ""
    assert (
        HttpToolIn.model_validate(_tool(description=" Find. ")).description == "Find."
    )


def test_defaults() -> None:
    tool = HttpToolIn.model_validate(_tool())
    assert tool.timeout_seconds == 5
    assert tool.headers is None
    assert tool.wait_message is None


def test_parameters_default_is_an_empty_object() -> None:
    raw = _tool()
    del raw["parameters"]
    assert HttpToolIn.model_validate(raw).parameters == {
        "type": "object",
        "properties": {},
    }


@pytest.mark.parametrize(
    "over",
    [
        {"name": "1abc"},
        {"name": "has space"},
        {"name": "end_call"},
        {"name": "hail_settings_help"},
        {"name": "x" * 65},
        {"url": "http://api.example.com/orders"},
        {"url": "https:///no-host"},
        {"url": "https://user:pw@api.example.com/"},
        {"url": "https://api.example.com/#frag"},
        {"timeout_seconds": 0},
        {"timeout_seconds": 11},
        {"wait_message": "x" * 201},
        {"parameters": {"type": "string"}},
        {"parameters": {"type": "object", "properties": {"a": {"type": "date"}}}},
        {"parameters": {"type": "object", "properties": {"a": {"$ref": "#/x"}}}},
        {
            "parameters": {
                "type": "object",
                "properties": {"bad name": {"type": "string"}},
            }
        },
        {"parameters": {"type": "object", "properties": {}, "required": ["missing"]}},
        {"headers": {"X-Hail-Signature": "forged"}},
        {"headers": {"Host": "evil"}},
        {"headers": {"Content-Type": "text/plain"}},
        {"headers": {"user-agent": "acme"}},
        {"headers": {"Bad Name": "x"}},
        {"headers": {"Authorization": "a\r\nInjected: yes"}},
        {"headers": {f"H{i}": "v" for i in range(11)}},
        {"unknown": True},
        {"parameters": {"type": "object", "additionalProperties": False}},
        {
            "parameters": {
                "type": "object",
                "properties": {"a": {"type": ["string", "null"]}},
            }
        },
        {
            "parameters": {
                "type": "object",
                "properties": {"a": {"type": "string", "pattern": "x"}},
            }
        },
        {
            "parameters": {
                "type": "object",
                "properties": {"a": {"type": "integer", "enum": [1, 2]}},
            }
        },
        {
            "parameters": {
                "type": "object",
                "properties": {"a": {"type": "integer", "minimum": "1"}},
            }
        },
        {
            "parameters": {
                "type": "object",
                "properties": {"a": {"type": "string", "maxLength": -1}},
            }
        },
        {
            "parameters": {
                "type": "object",
                "properties": {"a": {"type": "string", "description": 5}},
            }
        },
        {
            "parameters": {
                "type": "object",
                "properties": {"a": {"type": "string", "items": {"type": "string"}}},
            }
        },
    ],
)
def test_refuses_bad_input(over) -> None:
    with pytest.raises(ValidationError):
        HttpToolIn.model_validate(_tool(**over))


def test_parameters_too_deep() -> None:
    node = {"type": "string"}
    for _ in range(5):
        node = {"type": "object", "properties": {"n": node}}
    with pytest.raises(ValidationError, match="deeper"):
        HttpToolIn.model_validate(_tool(parameters=node))


def test_accepts_nested_arrays_enums_and_headers() -> None:
    tool = HttpToolIn.model_validate(
        _tool(
            parameters={
                "type": "object",
                "properties": {
                    "items": {
                        "type": "array",
                        "items": {"type": "string", "enum": ["a", "b"]},
                    },
                    "size": {"type": "integer", "minimum": 1, "maximum": 99},
                },
            },
            headers={"Authorization": "Bearer sk_live_example"},
            wait_message="  One moment.  ",
        )
    )
    assert tool.headers == {"Authorization": "Bearer sk_live_example"}
    assert tool.wait_message == "One moment."


def test_agent_create_caps_and_unique_names() -> None:
    base = {"name": "Desk", "system_prompt": "Help."}
    AgentCreate.model_validate(base | {"http_tools": [_tool()]})
    with pytest.raises(ValidationError, match="two tools named"):
        AgentCreate.model_validate(base | {"http_tools": [_tool(), _tool()]})
    many = [_tool(name=f"tool_{i}") for i in range(11)]
    with pytest.raises(ValidationError):
        AgentCreate.model_validate(base | {"http_tools": many})


def test_agent_update_keeps_none_and_checks_names() -> None:
    assert AgentUpdate.model_validate({}).http_tools is None
    assert AgentUpdate.model_validate({"http_tools": []}).http_tools == []
    with pytest.raises(ValidationError, match="two tools named"):
        AgentUpdate.model_validate({"http_tools": [_tool(), _tool()]})


def test_uppercase_scheme_is_stored_lowercase() -> None:
    tool = HttpToolIn.model_validate(_tool(url="HTTPS://api.example.com/Orders"))
    assert tool.url == "https://api.example.com/Orders"


@pytest.mark.parametrize("method", ["POST", "PUT", "PATCH"])
def test_body_mode_defaults_to_the_envelope(method) -> None:
    assert HttpToolIn.model_validate(_tool()).method == "POST"
    for over in ({}, {"body_mode": None}, {"body_mode": "envelope"}):
        tool = HttpToolIn.model_validate(_tool(method=method, **over))
        assert tool.body_mode == "envelope"
    tool = HttpToolIn.model_validate(_tool(method=method, body_mode="arguments"))
    assert tool.body_mode == "arguments"


def test_a_get_sends_arguments() -> None:
    for over in ({}, {"body_mode": None}, {"body_mode": "arguments"}):
        tool = HttpToolIn.model_validate(_tool(method="GET", **over))
        assert tool.body_mode == "arguments"
    with pytest.raises(ValidationError) as exc:
        HttpToolIn.model_validate(_tool(method="GET", body_mode="envelope"))
    (error,) = exc.value.errors()
    assert error["loc"] == ("body_mode",)
    assert "a GET request has no body" in error["msg"]


@pytest.mark.parametrize("method", ["DELETE", "HEAD", "get", ""])
def test_other_methods_are_refused(method) -> None:
    with pytest.raises(ValidationError):
        HttpToolIn.model_validate(_tool(method=method))


@pytest.mark.parametrize(
    "prop, match",
    [
        ({"type": "object", "properties": {}}, "cannot go in a query string"),
        ({"type": "array", "items": {"type": "object"}}, "cannot go in a query"),
        (
            {"type": "array", "items": {"type": "array", "items": {"type": "string"}}},
            "cannot go in a query string",
        ),
    ],
)
def test_a_get_takes_only_flat_parameters(prop, match) -> None:
    params = {"type": "object", "properties": {"x": prop}}
    with pytest.raises(ValidationError, match=match):
        HttpToolIn.model_validate(_tool(method="GET", parameters=params))
    # The same parameters fit in a body.
    HttpToolIn.model_validate(_tool(body_mode="arguments", parameters=params))


def test_a_get_parameter_may_not_repeat_a_name_of_the_url() -> None:
    url = "https://api.example.com/orders?order_number=1"
    with pytest.raises(ValidationError, match="already in the url's query string"):
        HttpToolIn.model_validate(_tool(method="GET", url=url))
    HttpToolIn.model_validate(_tool(url=url))


def test_a_get_with_a_bad_url_reports_the_url() -> None:
    with pytest.raises(ValidationError) as exc:
        HttpToolIn.model_validate(_tool(method="GET", url="http://api.example.com"))
    assert [e["loc"] for e in exc.value.errors()] == [("url",)]


@pytest.mark.parametrize(
    "prop",
    [
        {"type": "integer", "enum": ["thirty"]},
        {"type": "array", "enum": ["a"]},
        {"type": "array", "items": {"type": "boolean", "enum": ["yes"]}},
        {"type": "object", "properties": {"y": {"type": "number", "enum": ["x"]}}},
    ],
)
def test_bare_arguments_need_choices_of_the_declared_type(prop) -> None:
    params = {"type": "object", "properties": {"x": prop}}
    with pytest.raises(ValidationError, match=r"parameters\.properties\.x.*enum"):
        HttpToolIn.model_validate(_tool(body_mode="arguments", parameters=params))
    # An envelope goes to an API written for Hail: saved as before.
    HttpToolIn.model_validate(_tool(parameters=params))
