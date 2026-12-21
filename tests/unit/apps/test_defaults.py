"""Unit tests for column default values."""

from __future__ import annotations

import pytest

from octop.infra.apps.models import parse_schema_payload, validate_row
from octop.infra.errors import ErrorCode, OctopError


def _schema(*columns: dict[str, object]) -> object:
    return parse_schema_payload(list(columns))


def test_defaults_are_normalized_and_stored() -> None:
    schema = _schema(
        {"name": "title", "type": "string", "required": True},
        {"name": "qty", "type": "integer", "default": "2"},
        {"name": "amount", "type": "decimal", "scale": 2, "default": "1.50"},
        {"name": "paid", "type": "boolean", "default": "yes"},
        {"name": "status", "type": "enum", "values": ["new", "done"], "default": "new"},
    )
    columns = {col["name"]: col for col in schema.to_json() if isinstance(col, dict)}  # type: ignore[union-attr]
    del columns
    qty = schema.column("qty")
    amount = schema.column("amount")
    paid = schema.column("paid")
    status = schema.column("status")
    assert qty is not None and qty.default == "2"
    assert amount is not None and amount.default == "1.5"
    assert paid is not None and paid.default == "true"
    assert status is not None and status.default == "new"
    assert schema.to_dict()["columns"][1]["default"] == "2"  # type: ignore[index]


@pytest.mark.parametrize(
    "column",
    [
        {"name": "x", "type": "reference", "ref_table": "main", "default": "r1"},
        {"name": "x", "type": "entity_ref", "entity_type": "customer", "default": "e1"},
        {"name": "x", "type": "string", "pii": "phone", "default": "123"},
        {"name": "phone", "type": "string", "default": "123"},
        {"name": "x", "type": "decimal", "scale": 2, "default": "1.234"},
        {"name": "x", "type": "integer", "default": "abc"},
        {"name": "x", "type": "enum", "values": ["a"], "default": "b"},
        {"name": "x", "type": "string", "default": ""},
        {"name": "x", "type": "string", "default": "   "},
        {"name": "x", "type": "string", "default": 1},
    ],
)
def test_invalid_defaults_are_rejected(column: dict[str, object]) -> None:
    with pytest.raises(OctopError) as exc:
        parse_schema_payload([column])
    assert exc.value.code == ErrorCode.APP_SCHEMA_INVALID


def test_validate_row_applies_default_only_when_missing_or_none() -> None:
    schema = parse_schema_payload(
        [
            {"name": "title", "type": "string", "required": True},
            {"name": "status", "type": "string", "default": "new"},
        ]
    )
    assert validate_row(schema, {"title": "A"})["status"] == "new"
    assert validate_row(schema, {"title": "A", "status": None})["status"] == "new"
    # An explicit empty string clears the value instead of applying the default.
    assert validate_row(schema, {"title": "A", "status": ""})["status"] == ""
    # A default satisfies required=True without needing the caller to send it.
    required_schema = parse_schema_payload(
        [{"name": "status", "type": "string", "default": "new", "required": True}]
    )
    assert validate_row(required_schema, {})["status"] == "new"


def test_fields_without_default_still_become_empty() -> None:
    schema = parse_schema_payload([{"name": "title", "type": "string"}])
    assert validate_row(schema, {}) == {"title": ""}
