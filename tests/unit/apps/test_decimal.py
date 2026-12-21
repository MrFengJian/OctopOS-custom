"""Unit tests for exact decimal columns and helpers."""

from __future__ import annotations

import pytest

from octop.infra.apps.models import MAX_CELL_LEN, parse_schema_payload, validate_row
from octop.infra.apps.numbers import (
    canonical_decimal,
    exact_avg_string,
    exact_sum,
    normalize_decimal,
    parse_decimal,
)
from octop.infra.errors import ErrorCode, OctopError

DECIMAL_SCHEMA = parse_schema_payload(
    [
        {"name": "title", "type": "string"},
        {"name": "amount", "type": "decimal", "scale": 2},
        {"name": "ratio", "type": "decimal"},
    ]
)


def _assert_code(exc: pytest.ExceptionInfo[OctopError], code: ErrorCode) -> None:
    assert exc.value.code == code


def test_parse_decimal_column_scale_and_to_dict() -> None:
    schema = parse_schema_payload([{"name": "amount", "type": "decimal", "scale": 2}])
    column = schema.column("amount")
    assert column is not None
    assert column.type == "decimal"
    assert column.scale == 2
    assert column.to_dict()["scale"] == 2
    assert "scale" not in parse_schema_payload([{"name": "x"}]).columns[0].to_dict()


@pytest.mark.parametrize(
    "payload",
    [
        [{"name": "x", "type": "string", "scale": 2}],
        [{"name": "x", "type": "decimal", "scale": -1}],
        [{"name": "x", "type": "decimal", "scale": 19}],
        [{"name": "x", "type": "decimal", "scale": "2"}],
        [{"name": "x", "type": "decimal", "scale": True}],
    ],
)
def test_reject_invalid_decimal_scale(payload: object) -> None:
    with pytest.raises(OctopError) as exc:
        parse_schema_payload(payload)
    _assert_code(exc, ErrorCode.APP_SCHEMA_INVALID)


def test_validate_decimal_normalizes_exact_values() -> None:
    row = validate_row(
        DECIMAL_SCHEMA,
        {"title": "a", "amount": "001.500", "ratio": "1e-3"},
    )
    assert row["amount"] == "1.5"
    assert row["ratio"] == "0.001"

    row = validate_row(
        DECIMAL_SCHEMA,
        {"title": "a", "amount": "-0", "ratio": "12345678901234567890"},
    )
    assert row["amount"] == "0"
    assert row["ratio"] == "12345678901234567890"


@pytest.mark.parametrize(
    "value",
    ["1.234", "NaN", "Infinity", "-Infinity", "1e999999", "1_000", ""],
)
def test_validate_decimal_rejects_invalid_or_over_scale_values(value: str) -> None:
    if value == "":
        # Empty is allowed as an unset cell (required=false).
        assert validate_row(DECIMAL_SCHEMA, {"title": "a", "amount": ""})["amount"] == ""
        return
    with pytest.raises(OctopError) as exc:
        validate_row(DECIMAL_SCHEMA, {"title": "a", "amount": value})
    _assert_code(exc, ErrorCode.APP_ROW_INVALID)


def test_normalize_decimal_rejects_expansion_over_cell_limit() -> None:
    with pytest.raises(ValueError):
        normalize_decimal("1e10000", max_len=MAX_CELL_LEN)
    with pytest.raises(ValueError):
        normalize_decimal("0." + "1" * (MAX_CELL_LEN + 1), max_len=MAX_CELL_LEN)


def test_exact_decimal_arithmetic_and_average_rounding() -> None:
    values = [parse_decimal("0.1"), parse_decimal("0.2")]
    assert canonical_decimal(exact_sum(values)) == "0.3"
    assert exact_avg_string(values, 6) == "0.150000"

    big = ["12345678901234567890", "1"]
    parsed = [parse_decimal(item) for item in big]
    assert canonical_decimal(exact_sum(parsed)) == "12345678901234567891"
    assert exact_avg_string(parsed, 6) == "6172839450617283945.500000"

    # Half-up rounding (not banker's rounding).
    assert exact_avg_string([parse_decimal("1"), parse_decimal("2")], 0) == "2"
    assert exact_avg_string([parse_decimal("1"), parse_decimal("2")], 1) == "1.5"
    assert exact_avg_string([parse_decimal("-1"), parse_decimal("0")], 2) == "-0.50"
