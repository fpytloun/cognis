"""JSON Schema validation helpers with external reference loading disabled."""

from __future__ import annotations

from typing import Any

from jsonschema import Draft202012Validator
from jsonschema.protocols import Validator
from jsonschema.validators import validator_for
from referencing import Registry


def offline_draft202012_validator(schema: dict[str, Any]) -> Draft202012Validator:
    """Build a validator that resolves local refs but never fetches URLs."""

    return Draft202012Validator(schema, registry=Registry())


def offline_declared_dialect_validator(schema: dict[str, Any]) -> Validator:
    """Build an offline validator for the schema's declared ``$schema`` dialect.

    Third-party schemas (MCP output schemas) often declare draft-07, whose
    ``items`` and ``$ref`` rules differ from 2020-12. Without a declaration the
    default is 2020-12.
    """

    validator_class = validator_for(schema, default=Draft202012Validator)
    return validator_class(schema, registry=Registry())
