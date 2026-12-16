"""Arguments sent to an API as they are: checks, fixed values, query strings."""

from __future__ import annotations

import pytest
from hailhq.core.agent_tools.http_arguments import (
    fit_arguments,
    model_parameters,
    with_query,
)


def _schema(required=(), **props):
    return {"type": "object", "properties": props, "required": list(required)}


TEXT = {"type": "string"}


@pytest.mark.parametrize(
    "kind, good, bad, words",
    [
        ("string", "a", 1, "text"),
        ("number", 1.5, "1.5", "a number"),
        ("number", 1, True, "a number"),
        ("number", 1, float("inf"), "a number"),
        ("integer", 2.0, 2.5, "a whole number"),
        ("integer", 2, float("inf"), "a whole number"),
        ("boolean", False, "false", "true or false"),
        ("array", [], "a", "a list"),
        ("object", {}, "{}", "an object"),
    ],
)
def test_types(kind, good, bad, words) -> None:
    schema = _schema(x={"type": kind})
    assert fit_arguments(schema, {"x": good}, query=False) == ({"x": good}, [])
    assert fit_arguments(schema, {"x": bad}, query=False)[1] == [f"x must be {words}"]


def test_a_choice_outside_the_enum_lists_the_choices() -> None:
    schema = _schema(size={"type": "string", "enum": ["s", "m"]})
    _, problems = fit_arguments(schema, {"size": "xl"}, query=False)
    assert problems == ["size must be one of: s, m"]


def test_list_items_are_checked_and_filled_in() -> None:
    item = _schema(["sku"], sku=TEXT, unit={"type": "string", "enum": ["box"]})
    schema = _schema(items={"type": "array", "items": item})
    out, problems = fit_arguments(schema, {"items": [{"sku": "A"}, {}]}, query=False)
    assert out["items"][0] == {"sku": "A", "unit": "box"}
    assert problems == ["items[1].sku is missing"]
    shown = model_parameters(schema)["properties"]["items"]["items"]
    assert list(shown["properties"]) == ["sku"]


def test_a_blank_text_is_left_out_of_a_query_but_kept_in_a_body() -> None:
    schema = _schema(["q"], q=TEXT, note=TEXT)
    args = {"q": " ", "note": ""}
    assert fit_arguments(schema, args, query=True) == ({}, ["q is missing"])
    # A PATCH clears a field with an empty text.
    assert fit_arguments(schema, args, query=False) == (args, [])


def test_an_object_of_fixed_values_is_fixed() -> None:
    source = _schema(app={"type": "string", "enum": ["phone"]})
    schema = _schema(["source"], source=source, q=TEXT)
    assert list(model_parameters(schema)["properties"]) == ["q"]
    assert model_parameters(schema)["required"] == []
    assert fit_arguments(schema, {}, query=False)[0] == {"source": {"app": "phone"}}


def test_an_object_without_declared_fields_is_free_form() -> None:
    schema = _schema(extra={"type": "object"})
    args = {"extra": {"anything": [1]}}
    assert fit_arguments(schema, args, query=False) == (args, [])


def test_null_required_and_properties_count_as_left_out() -> None:
    schema = {"type": "object", "properties": {"q": TEXT}, "required": None}
    assert fit_arguments(schema, {}, query=False) == ({}, [])
    assert model_parameters(schema)["required"] == []
    free = {"type": "object", "properties": None}
    assert fit_arguments(free, {"a": 1}, query=False) == ({"a": 1}, [])


def test_broken_text_never_raises() -> None:
    assert with_query("https://api.example.com/x", {"q": "a\ud800"}).query["q"] == "a?"


@pytest.mark.parametrize(
    "prop, good, bad, words",
    [
        ({"type": "number", "minimum": 0}, 0, -0.5, "at least 0"),
        ({"type": "integer", "maximum": 10}, 10, 11, "at most 10"),
        ({"type": "string", "minLength": 2}, "ab", "a", "at least 2 characters"),
        ({"type": "string", "maxLength": 2}, "ab", "abc", "at most 2 characters"),
        ({"type": "array", "minItems": 1}, [1], [], "at least 1 items"),
        ({"type": "array", "maxItems": 1}, [1], [1, 2], "at most 1 items"),
    ],
)
def test_limits(prop, good, bad, words) -> None:
    schema = _schema(x=prop)
    assert fit_arguments(schema, {"x": good}, query=False) == ({"x": good}, [])
    assert fit_arguments(schema, {"x": bad}, query=False)[1] == [f"x must be {words}"]


def test_a_query_takes_nothing_from_a_schema_without_properties() -> None:
    assert fit_arguments({"type": "object"}, {"a": 1}, query=True) == ({}, [])
