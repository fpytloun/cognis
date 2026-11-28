"""Bounded schemas and validated JSON for attachment analysis."""

from __future__ import annotations

import json
from itertools import islice
from typing import Any

from jsonschema import Draft202012Validator, SchemaError

MAX_SCHEMA_BYTES = 16_384
MAX_RESULT_BYTES = 16_384
MAX_SCHEMA_DEPTH = 8
MAX_SCHEMA_PROPERTIES = 64
_KEYWORDS = {
    "type",
    "properties",
    "required",
    "enum",
    "items",
    "minimum",
    "maximum",
    "maxLength",
    "nullable",
    "description",
}
_TYPES = {"object", "array", "string", "number", "integer", "boolean", "null"}


def analysis_schema(value: Any) -> dict[str, Any]:
    """Validate the supported subset and normalize nullable to JSON Schema."""
    if not isinstance(value, dict):
        raise ValueError("output_schema must be a JSON Schema object.")
    try:
        encoded = json.dumps(value, allow_nan=False).encode()
    except (ValueError, TypeError, RecursionError) as exc:
        raise ValueError("output_schema must contain finite JSON values.") from exc
    if len(encoded) > MAX_SCHEMA_BYTES:
        raise ValueError(f"output_schema exceeds {MAX_SCHEMA_BYTES} bytes.")
    property_count = 0

    def visit(node: Any, depth: int) -> dict[str, Any]:
        nonlocal property_count
        if depth > MAX_SCHEMA_DEPTH:
            raise ValueError(f"output_schema exceeds depth {MAX_SCHEMA_DEPTH}.")
        if not isinstance(node, dict):
            raise ValueError("Every schema node must be an object.")
        if unknown := node.keys() - _KEYWORDS:
            raise ValueError(f"Unsupported output_schema keywords: {', '.join(sorted(unknown))}.")
        result = dict(node)
        types = node.get("type")
        if not (
            isinstance(types, str)
            and types in _TYPES
            or isinstance(types, list)
            and types
            and all(isinstance(t, str) and t in _TYPES for t in types)
        ):
            raise ValueError("Each output_schema node needs a supported type.")
        if "nullable" in node:
            nullable = result.pop("nullable")
            if not isinstance(nullable, bool):
                raise ValueError("nullable must be a boolean.")
            if nullable:
                result["type"] = list(
                    dict.fromkeys(([types] if isinstance(types, str) else types) + ["null"])
                )
        if "properties" in node:
            properties = node["properties"]
            if not isinstance(properties, dict):
                raise ValueError("properties must be an object.")
            property_count += len(properties)
            if property_count > MAX_SCHEMA_PROPERTIES:
                raise ValueError(f"output_schema exceeds {MAX_SCHEMA_PROPERTIES} total properties.")
            result["properties"] = {
                key: visit(child, depth + 1) for key, child in properties.items()
            }
        if "items" in node:
            result["items"] = visit(node["items"], depth + 1)
        return result

    schema = visit(value, 1)
    if schema["type"] != "object":
        raise ValueError("output_schema root type must be object.")
    try:
        Draft202012Validator.check_schema(schema)
    except SchemaError as exc:
        raise ValueError(f"Invalid output_schema: {exc.message}") from exc
    return schema


def validated_analysis(text: str, schema: dict[str, Any]) -> dict[str, Any]:
    """Parse one complete JSON object and validate it without coercion."""
    if len(text.encode()) > MAX_RESULT_BYTES:
        raise ValueError(f"Analysis JSON exceeds {MAX_RESULT_BYTES} bytes.")

    def reject_constant(value: str) -> Any:
        raise ValueError(f"Non-finite JSON number: {value}")

    try:
        value = json.loads(text, parse_constant=reject_constant)
    except (ValueError, RecursionError) as exc:
        raise ValueError("Analysis must be one complete JSON object, without Markdown.") from exc
    if not isinstance(value, dict):
        raise ValueError("Analysis root must be a JSON object.")
    try:
        json.dumps(value, allow_nan=False)
    except (ValueError, RecursionError) as exc:
        raise ValueError("Analysis must contain finite JSON values.") from exc
    errors = list(islice(Draft202012Validator(schema).iter_errors(value), 8))
    if errors:
        # Do not echo model values or source document content in errors.
        details = [
            f"{'/'.join(str(p) for p in error.absolute_path) or '$'}: failed {error.validator}"
            for error in errors[:8]
        ]
        raise ValueError("; ".join(details))
    return value
