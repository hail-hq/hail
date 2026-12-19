"""The arguments of an HTTP tool whose ``body_mode`` is ``arguments``.

An API not written for Hail gets them as they are, so a wrong one costs a failed
request in the middle of a call. Hail takes work off the model instead:

* a property whose ``enum`` has one choice is a fixed value: the model never
  sees it and Hail fills it in;
* a property the schema does not declare is left out (strict APIs refuse a
  request with an unknown field);
* a missing or wrong value is named back to the model, and nothing is sent.
"""

from __future__ import annotations

import json
import math
from typing import Any

from yarl import URL

_MISSING = object()

_TYPE_WORDS = {
    "string": "text",
    "number": "a number",
    "integer": "a whole number",
    "boolean": "true or false",
    "array": "a list",
    "object": "an object",
}


def _has_type(value: Any, kind: str) -> bool:
    if kind == "string":
        return isinstance(value, str)
    if kind == "boolean":
        return isinstance(value, bool)
    if kind == "array":
        return isinstance(value, list)
    if kind == "object":
        return isinstance(value, dict)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    if kind == "integer":
        return isinstance(value, int) or value.is_integer()
    # isfinite raises on a whole number too long for a float.
    return isinstance(value, int) or math.isfinite(value)


def _choice(text: str, kind: str) -> Any:
    """An ``enum`` entry as the value to send. A saved schema lists its
    choices as text (the form every model provider takes), so a number or a
    boolean becomes one here: the other API refuses ``"30"`` for 30."""
    if kind not in ("number", "integer", "boolean"):
        return text
    try:
        value = json.loads(text)
    except (ValueError, RecursionError):
        return text
    if not _has_type(value, kind):
        return text
    return int(value) if kind == "integer" else value


def _fixed(schema: dict[str, Any]) -> Any:
    """The one value ``schema`` allows, or ``_MISSING`` when the model picks.
    An object is fixed when every property in it is."""
    enum = schema.get("enum")
    if enum and len(enum) == 1:
        return _choice(enum[0], schema["type"])
    props = schema.get("properties")
    if schema.get("type") == "object" and props:
        values = {name: _fixed(sub) for name, sub in props.items()}
        if not any(v is _MISSING for v in values.values()):
            return values
    return _MISSING


def model_parameters(schema: dict[str, Any]) -> dict[str, Any]:
    """``schema`` as the model sees it: without the fixed values."""
    out = dict(schema)
    if "items" in schema:
        out["items"] = model_parameters(schema["items"])
    props = schema.get("properties")
    if props:
        shown = {
            name: model_parameters(sub)
            for name, sub in props.items()
            if _fixed(sub) is _MISSING
        }
        out["properties"] = shown
        if "required" in schema:
            out["required"] = [r for r in schema["required"] or [] if r in shown]
    return out


def fit_arguments(
    schema: dict[str, Any], args: dict[str, Any], *, query: bool
) -> tuple[dict[str, Any], list[str]]:
    """``(arguments to send, problems)``. ``query`` is for a query string,
    which has no way to say "empty": a blank text there counts as left out.
    Nothing undeclared goes in one, also when the schema declares nothing: it
    could repeat, and so change, a value the saved url sets."""
    problems: list[str] = []
    if query and schema.get("properties") is None:
        return {}, problems
    return _fit_object(schema, args, "", problems, query), problems


def _blank(value: Any) -> bool:
    return isinstance(value, str) and not value.strip()


def _fit_object(
    schema: dict[str, Any],
    value: dict[str, Any],
    path: str,
    problems: list[str],
    query: bool,
) -> dict[str, Any]:
    props = schema.get("properties")
    if props is None:
        return value  # free-form: the customer declared no fields
    required = schema.get("required") or []
    out: dict[str, Any] = {}
    for name, sub in props.items():
        where = f"{path}{name}"
        fixed = _fixed(sub)
        if fixed is not _MISSING:
            out[name] = fixed
            continue
        given = value.get(name)
        if query and isinstance(given, list):
            # An empty list puts nothing in a query string either.
            given = [item for item in given if not _blank(item)] or None
        # No parameter type allows null, so a null is a value left out.
        if given is None or (query and _blank(given)):
            if name in required:
                problems.append(f"{where} is missing")
            continue
        out[name] = _fit(sub, given, where, problems, query)
    return out


def _bound_problem(schema: dict[str, Any], value: Any, kind: str) -> str | None:
    """The limit ``value`` breaks. The other API does not know the limits
    the customer set here, so Hail holds them."""
    if kind in ("number", "integer"):
        size, low, high, unit = value, "minimum", "maximum", ""
    elif kind == "string":
        size, low, high, unit = len(value), "minLength", "maxLength", " characters"
    elif kind == "array":
        size, low, high, unit = len(value), "minItems", "maxItems", " items"
    else:
        return None
    if (least := schema.get(low)) is not None and size < least:
        return f"must be at least {least}{unit}"
    if (most := schema.get(high)) is not None and size > most:
        return f"must be at most {most}{unit}"
    return None


def _fit(
    schema: dict[str, Any], value: Any, path: str, problems: list[str], query: bool
) -> Any:
    kind = schema["type"]
    enum = schema.get("enum")
    if enum and isinstance(value, str) and value in enum:
        value = _choice(value, kind)
    if not _has_type(value, kind):
        problems.append(f"{path} must be {_TYPE_WORDS[kind]}")
        return value
    if kind == "integer":
        value = int(value)  # 5.0 is whole, but a query would say "5.0"
    if enum and value not in [_choice(e, kind) for e in enum]:
        problems.append(f"{path} must be one of: {', '.join(enum)}")
    elif bound := _bound_problem(schema, value, kind):
        problems.append(f"{path} {bound}")
    elif kind == "object":
        return _fit_object(schema, value, f"{path}.", problems, query)
    elif kind == "array" and "items" in schema:
        return [
            _fit(schema["items"], item, f"{path}[{i}]", problems, query)
            for i, item in enumerate(value)
        ]
    elif kind == "array" and query and not all(_is_plain(item) for item in value):
        problems.append(f"{path} must be a list of text, numbers or true/false")
    return value


def _is_plain(value: Any) -> bool:
    """A value a query string can carry."""
    return any(_has_type(value, kind) for kind in ("string", "number", "boolean"))


def enum_problem(schema: dict[str, Any], path: str = "parameters") -> str | None:
    """The ``enum`` entry in ``schema`` that is not of its ``type``, or None.
    Hail could only send it in the wrong type. Checked when the tool is
    saved."""
    kind = schema["type"]
    for text in schema.get("enum") or []:
        if not _has_type(_choice(text, kind), kind):
            return f"{path}.enum: {text!r} is not {_TYPE_WORDS[kind]}"
    if "items" in schema:
        return enum_problem(schema["items"], f"{path}.items")
    for name, sub in (schema.get("properties") or {}).items():
        if problem := enum_problem(sub, f"{path}.properties.{name}"):
            return problem
    return None


def query_problem(schema: dict[str, Any], url: str) -> str | None:
    """Why ``schema`` cannot be sent as the query string of ``url``, or
    None. Checked when the tool is saved."""
    taken = set(URL(url).query)
    for name, sub in (schema.get("properties") or {}).items():
        if name in taken:
            return f"{name} is already in the url's query string: keep it in one place"
        item = (sub.get("items") or {}) if sub["type"] == "array" else sub
        if item.get("type") in ("object", "array"):
            return (
                f"{name} cannot go in a query string: a GET tool takes text, "
                "numbers, booleans and lists of them"
            )
    return None


def _query_text(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    # A lone surrogate (broken text from the model) has no UTF-8 form.
    return str(value).encode("utf-8", "replace").decode()


def with_query(url: str, args: dict[str, Any]) -> URL:
    """``url`` with ``args`` added to its query string. A list repeats its
    name: ``tag=a&tag=b``."""
    pairs = [
        (name, _query_text(item))
        for name, value in args.items()
        for item in (value if isinstance(value, list) else [value])
    ]
    return URL(url).extend_query(pairs)


__all__ = [
    "enum_problem",
    "fit_arguments",
    "model_parameters",
    "query_problem",
    "with_query",
]
