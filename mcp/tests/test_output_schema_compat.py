"""Published output schemas stay compatible with MCP clients connected earlier.

An MCP client checks each result against the tools/list it fetched when it
connected, and keeps that list for as long as the connection lives. Results
may gain or lose fields (no published schema requires or forbids one), but a
field's type and allowed values must stay as published: a client connected
before a change rejects a result that its old list does not allow.

``output_schema_shapes.json`` holds the published shape of every tool's
result: the types and allowed values of each field, without descriptions.
After a change, regenerate it from the repo root with
``uv run --package hailhq-mcp python mcp/tests/test_output_schema_compat.py``.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from hailhq.mcp.output_schemas import OUTPUT_SCHEMAS

_SHAPES = Path(__file__).with_name("output_schema_shapes.json")
# Text for people and models; a client's check never reads these.
_NOTES = {"title", "description", "default", "examples", "readOnly", "deprecated"}


def _shape(schema: Any, defs: dict[str, Any], seen: tuple[str, ...] = ()) -> Any:
    """``schema`` with ``$ref`` resolved and the notes removed."""
    if isinstance(schema, list):
        return [_shape(item, defs, seen) for item in schema]
    if not isinstance(schema, dict):
        return schema
    ref = schema.get("$ref")
    if ref is not None:
        name = ref.rsplit("/", 1)[-1]
        if name in seen:  # a recursive model: compare the reference itself
            return {"$ref": name}
        return _shape(defs[name], defs, (*seen, name))
    shaped = {}
    for key, value in schema.items():
        if key in _NOTES or key == "$defs":
            continue
        if key == "properties":
            shaped[key] = {n: _shape(v, defs, seen) for n, v in value.items()}
        elif key in {"enum", "const"}:
            shaped[key] = value
        else:
            shaped[key] = _shape(value, defs, seen)
    return shaped


def shapes() -> dict[str, Any]:
    return {
        name: _shape(schema, schema.get("$defs", {}))
        for name, schema in sorted(OUTPUT_SCHEMAS.items())
    }


def _breaks(old: Any, new: Any, path: str) -> list[str]:
    """Where a result valid under ``new`` can fail a client holding ``old``."""
    if not (isinstance(old, dict) and isinstance(new, dict)):
        return [] if old == new else [path]
    found = []
    old_props, new_props = old.get("properties", {}), new.get("properties", {})
    for name in old_props.keys() & new_props.keys():
        found += _breaks(old_props[name], new_props[name], f"{path}.{name}")
    for name in old.get("required", []):
        if name not in new_props:
            found.append(f"{path}.{name} (required by old clients)")
    for key in (old.keys() | new.keys()) - {"properties", "required"}:
        if key not in old:
            continue  # a new rule only narrows what results can be
        if key == "anyOf" and len(old.get(key, [])) == len(new.get(key, [])):
            for i, (o, n) in enumerate(zip(old[key], new[key])):
                found += _breaks(o, n, f"{path}.anyOf[{i}]")
        elif key in {"items", "additionalProperties"} and isinstance(
            old.get(key), dict
        ):
            found += _breaks(old[key], new.get(key, {}), f"{path}.{key}")
        elif old.get(key) != new.get(key):
            found.append(f"{path} ({key})")
    return found


def test_published_results_stay_compatible() -> None:
    old, new = json.loads(_SHAPES.read_text()), shapes()
    broken = {
        tool: problems
        for tool in old.keys() & new.keys()
        if (problems := _breaks(old[tool], new[tool], "$"))
    }
    assert not broken, (
        "These result fields changed type or allowed values. MCP clients "
        "connected before this release will reject such results until they "
        f"reconnect: {broken}. Keep the field as published, or add a new "
        "field instead. If the break is wanted, regenerate the snapshot "
        "(see this file's docstring)."
    )


def test_snapshot_is_current() -> None:
    assert json.loads(_SHAPES.read_text()) == shapes(), (
        "The published output schemas changed compatibly. Regenerate the "
        "snapshot (see this file's docstring)."
    )


if __name__ == "__main__":
    _SHAPES.write_text(json.dumps(shapes(), indent=1, sort_keys=True) + "\n")
