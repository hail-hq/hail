"""The public tool listing describes existing structured results."""

import pytest
from hailhq.mcp.output_schemas import _REVIEW_FROZEN
from jsonschema import Draft202012Validator


async def test_all_tools_publish_concrete_output_schemas(tools_by_name):
    for name, tool in tools_by_name.items():
        schema = tool.output_schema
        assert schema is not None, name
        assert schema["type"] == "object", name
        Draft202012Validator.check_schema(schema)
        validator = Draft202012Validator(schema)
        assert validator.is_valid({"error": "example failure"}), name


def _closing_rules(schema, path="$"):
    """Each ``required`` list or ``additionalProperties: false`` in ``schema``."""
    if isinstance(schema, list):
        for i, item in enumerate(schema):
            yield from _closing_rules(item, f"{path}[{i}]")
        return
    if not isinstance(schema, dict):
        return
    for key, value in schema.items():
        if key in {"properties", "$defs"}:
            for name, sub in value.items():
                yield from _closing_rules(sub, f"{path}.{key}.{name}")
        elif key == "required" or (key == "additionalProperties" and value is False):
            yield f"{path}.{key}"
        elif key not in {"default", "const", "enum", "examples"}:
            yield from _closing_rules(value, f"{path}.{key}")


async def test_success_results_require_no_field(tools_by_name):
    """MCP clients check results against the tools/list they fetched when
    they connected. A schema that requires a field, or refuses unknown ones,
    makes those clients reject results once a release removes or adds one."""
    for name, tool in tools_by_name.items():
        if name in _REVIEW_FROZEN:
            continue
        *successes, error = tool.output_schema["anyOf"]
        rules = list(_closing_rules(successes)) + list(
            _closing_rules(tool.output_schema.get("$defs", {}))
        )
        assert not rules, (name, rules)
        assert error["required"] == ["error"], name


@pytest.mark.parametrize(
    ("tool", "result", "invalid"),
    [
        ("list_calls", {"items": [], "next_cursor": None}, {"items": "many"}),
        ("get_email_raw", {"url": "https://example.test/file"}, {"url": 42}),
        (
            "release_number",
            {"released": True, "number_id": "n", "e164": "+14155550100"},
            {"number_id": 42},
        ),
        (
            "release_number",
            {"dismissed": True, "number_id": "n", "e164": "+14155550100"},
            {"e164": 42},
        ),
    ],
)
async def test_output_schema_covers_real_result_variants(
    tools_by_name, tool, result, invalid
):
    validator = Draft202012Validator(tools_by_name[tool].output_schema)
    assert validator.is_valid(result)
    assert not validator.is_valid({**result, **invalid})


async def test_create_contact_output_is_always_a_manual_contact(tools_by_name):
    schema = tools_by_name["create_contact"].output_schema
    validator = Draft202012Validator(schema)
    contact = {
        "id": "a6854b9f-c11c-43f1-8f65-13dde784fb2a",
        "kind": "manual",
        "name": "Test contact",
        "email": "contact@example.test",
        "phone_e164": None,
        "extension": None,
        "role": None,
    }
    assert validator.is_valid(contact)
    assert not validator.is_valid({**contact, "kind": "member"})
    assert not validator.is_valid({**contact, "role": "owner"})


async def test_number_output_shows_source(tools_by_name):
    for name in ("get_number", "route_number"):
        schema = tools_by_name[name].output_schema
        number = next(s for s in schema["anyOf"] if "e164" in s.get("properties", {}))
        assert number["properties"]["source"]["enum"] == ["purchased", "connected"]
        assert "sip_connection_id" in number["properties"]
