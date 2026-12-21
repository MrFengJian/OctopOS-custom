"""Unit tests for the bounded MiniApp query DSL."""

from __future__ import annotations

import pytest

from octop.infra.apps.models import parse_schema_payload
from octop.infra.apps.query import (
    filter_tree_matches,
    parse_aggregate_query_spec,
    parse_query_spec,
    pushdown_filter,
    pushdown_sort,
    sort_rows,
    validate_filter,
    validate_sort,
)
from octop.infra.errors import ErrorCode, OctopError

SCHEMA = parse_schema_payload(
    [
        {"name": "title", "type": "string"},
        {"name": "status", "type": "enum", "values": ["new", "done"]},
        {"name": "qty", "type": "integer"},
        {"name": "amount", "type": "decimal", "scale": 2},
        {"name": "rate", "type": "number"},
        {"name": "paid", "type": "boolean"},
        {"name": "due", "type": "date"},
        {"name": "created", "type": "datetime"},
        {"name": "phone", "type": "string", "pii": "phone"},
    ]
)


def _code(exc: pytest.ExceptionInfo[OctopError]) -> ErrorCode:
    return exc.value.code


def _leaf(col: str, op: str, value: object = None, **extra: object) -> dict[str, object]:
    node: dict[str, object] = {"column": col, "op": op, **extra}
    if op not in {"is_empty", "not_empty"}:
        node["value"] = value
    return node


@pytest.mark.parametrize(
    "raw",
    [
        {"op": "and", "conditions": []},
        {"op": "and", "conditions": [{"column": "title", "op": "eq", "value": "a", "x": 1}]},
        {"op": "and", "conditions": [{"column": "title", "op": "and"}]},
        {"op": "nope", "column": "title", "value": "a"},
        {"column": "missing", "op": "eq", "value": "a"},
        _leaf("title", "gt", "a"),
        _leaf("qty", "contains", "1"),
        _leaf("qty", "eq", "abc"),
        _leaf("qty", "eq", 1.5),
        _leaf("amount", "eq", 1.5),
        _leaf("amount", "eq", "NaN"),
        _leaf("paid", "eq", "true"),
        _leaf("due", "eq", "2024/01/01"),
        _leaf("created", "eq", "not-a-date"),
        _leaf("title", "in", []),
        _leaf("title", "in", [f"v{i}" for i in range(51)]),
        _leaf("title", "eq"),
        {"column": "title", "op": "is_empty", "value": ""},
    ],
)
def test_filter_rejects_invalid_shapes_and_types(raw: object) -> None:
    with pytest.raises(OctopError) as exc:
        validate_filter(SCHEMA, raw, pii_visible=True)
    assert _code(exc) == ErrorCode.APP_QUERY_INVALID


def test_filter_budget_depth_and_leaf_count() -> None:
    leaf = _leaf("title", "eq", "a")
    depth_ok = {
        "op": "and",
        "conditions": [{"op": "or", "conditions": [leaf]}],
    }
    assert validate_filter(SCHEMA, depth_ok, pii_visible=True) is not None
    too_deep = {
        "op": "and",
        "conditions": [{"op": "or", "conditions": [{"op": "and", "conditions": [leaf]}]}],
    }
    with pytest.raises(OctopError) as exc:
        validate_filter(SCHEMA, too_deep, pii_visible=True)
    assert _code(exc) == ErrorCode.APP_QUERY_INVALID

    too_many = {"op": "and", "conditions": [leaf] * 9}
    with pytest.raises(OctopError) as exc:
        validate_filter(SCHEMA, too_many, pii_visible=True)
    assert _code(exc) == ErrorCode.APP_QUERY_INVALID


def test_pii_filter_and_sort_rules() -> None:
    with pytest.raises(OctopError) as exc:
        validate_filter(SCHEMA, _leaf("phone", "eq", "123"), pii_visible=False)
    assert _code(exc) == ErrorCode.APP_FORBIDDEN
    assert validate_filter(SCHEMA, _leaf("phone", "eq", "123"), pii_visible=True) is not None
    with pytest.raises(OctopError) as exc:
        validate_sort(SCHEMA, [{"column": "phone"}], pii_visible=False)
    assert _code(exc) == ErrorCode.APP_FORBIDDEN
    assert validate_sort(SCHEMA, [{"column": "phone"}], pii_visible=True)


def test_query_spec_limits_fields_and_sort() -> None:
    spec = parse_query_spec(
        SCHEMA,
        table="main",
        pii_visible=False,
        fields=["amount", "title", "phone"],
        sort=[{"column": "amount", "direction": "desc"}],
        limit=10,
        offset=2,
    )
    assert spec.fields == ("amount", "title", "phone")
    assert spec.limit == 10 and spec.offset == 2
    assert spec.sort[0].column.name == "amount" and spec.sort[0].descending

    for kwargs in (
        {"fields": []},
        {"fields": ["title", "title"]},
        {"fields": ["nope"]},
        {"fields": ["row_id"]},
        {"sort": [{"column": "title"}, {"column": "qty"}, {"column": "status"}, {"column": "due"}]},
        {"sort": [{"column": "title", "direction": "sideways"}]},
        {"sort": [{"column": "title", "extra": 1}]},
        {"limit": 0},
        {"limit": 501},
        {"limit": True},
        {"offset": -1},
    ):
        with pytest.raises(OctopError) as exc:
            parse_query_spec(SCHEMA, table="main", pii_visible=True, **kwargs)
        assert _code(exc) == ErrorCode.APP_QUERY_INVALID


def test_filter_evaluation_type_semantics() -> None:
    row = {
        "title": "  Alpha  ",
        "status": "new",
        "qty": "10",
        "amount": "0.30",
        "rate": "1.5",
        "paid": "true",
        "due": "2024-02-01",
        "created": "2024-02-01T10:00:00+02:00",
        "phone": "13800138000",
    }
    cases: list[tuple[dict[str, object], bool]] = [
        (_leaf("title", "eq", "alpha"), True),
        (_leaf("title", "contains", "LP"), True),
        (_leaf("title", "in", ["beta", "ALPHA"]), True),
        (_leaf("title", "ne", "beta"), True),
        (_leaf("qty", "gt", 9), True),
        (_leaf("qty", "eq", 10), True),
        (_leaf("amount", "eq", "0.3"), True),
        (_leaf("amount", "gt", "0.2999"), True),
        (_leaf("paid", "eq", True), True),
        (_leaf("due", "gte", "2024-02-01"), True),
        (_leaf("due", "lt", "2024-02-01"), False),
        # 10:00+02:00 is 08:00 UTC, equal to the naive UTC query value.
        (_leaf("created", "eq", "2024-02-01T08:00:00"), True),
        (_leaf("created", "gt", "2024-02-01T08:00:00Z"), False),
        (_leaf("phone", "is_empty"), False),
        (_leaf("phone", "not_empty"), True),
    ]
    for raw, expected in cases:
        node = validate_filter(SCHEMA, raw, pii_visible=True)
        assert filter_tree_matches(node, row) is expected, raw

    empty_row = {"title": "", "qty": "", "amount": "", "paid": "", "due": "", "created": ""}
    assert filter_tree_matches(
        validate_filter(SCHEMA, _leaf("qty", "is_empty"), pii_visible=True), empty_row
    )
    assert not filter_tree_matches(
        validate_filter(SCHEMA, _leaf("qty", "ne", 1), pii_visible=True), empty_row
    )
    assert filter_tree_matches(
        validate_filter(SCHEMA, _leaf("title", "ne", "x"), pii_visible=True), empty_row
    )
    assert filter_tree_matches(
        validate_filter(SCHEMA, _leaf("title", "is_empty"), pii_visible=True), empty_row
    )

    combined = {
        "op": "and",
        "conditions": [
            _leaf("qty", "gte", 5),
            {"op": "or", "conditions": [_leaf("status", "eq", "done"), _leaf("paid", "eq", True)]},
        ],
    }
    assert filter_tree_matches(validate_filter(SCHEMA, combined, pii_visible=True), row)


def test_sort_rows_is_exact_and_stable() -> None:
    rows = [
        {"title": "b", "amount": "10.5", "qty": "10", "due": "2024-01-02"},
        {"title": "a", "amount": "10.4", "qty": "9", "due": "2024-01-01"},
        {"title": "c", "amount": "9.999999999999999999", "qty": "", "due": ""},
        {"title": "a", "amount": "10.5", "qty": "100", "due": "2024-01-03"},
    ]
    specs = validate_sort(
        SCHEMA,
        [{"column": "amount", "direction": "desc"}, {"column": "title"}],
        pii_visible=True,
    )
    ordered = sort_rows(rows, specs)
    assert [item["amount"] for item in ordered[:3]] == [
        "10.5",
        "10.5",
        "10.4",
    ]
    # Stable title tie-breaker on equal amount.
    assert [item["title"] for item in ordered[:2]] == ["a", "b"]
    # Blank numeric cells sort last.
    assert ordered[-1]["amount"] == "9.999999999999999999"

    qty_specs = validate_sort(SCHEMA, [{"column": "qty", "direction": "desc"}], pii_visible=True)
    qty_ordered = sort_rows(rows, qty_specs)
    assert [item["qty"] for item in qty_ordered] == ["100", "10", "9", ""]


def test_pushdown_eligibility_ascii_and_exact_fallbacks() -> None:
    ascii_tree = {
        "op": "and",
        "conditions": [
            _leaf("title", "contains", "Al%_"),
            _leaf("paid", "eq", True),
            _leaf("due", "gte", "2024-01-01"),
        ],
    }
    node = validate_filter(SCHEMA, ascii_tree, pii_visible=True)
    assert pushdown_filter(node) is not None
    assert (
        pushdown_filter(validate_filter(SCHEMA, _leaf("title", "eq", "中文"), pii_visible=True))
        is None
    )
    assert (
        pushdown_filter(validate_filter(SCHEMA, _leaf("amount", "eq", "0.3"), pii_visible=True))
        is None
    )
    assert pushdown_filter(validate_filter(SCHEMA, _leaf("qty", "eq", 1), pii_visible=True)) is None
    assert (
        pushdown_filter(
            validate_filter(SCHEMA, _leaf("created", "eq", "2024-01-01"), pii_visible=True)
        )
        is None
    )

    assert pushdown_sort(validate_sort(SCHEMA, [{"column": "title"}], pii_visible=True)) is not None
    assert pushdown_sort(validate_sort(SCHEMA, [{"column": "amount"}], pii_visible=True)) is None
    assert pushdown_sort(validate_sort(SCHEMA, [{"column": "qty"}], pii_visible=True)) is None
    assert pushdown_sort(validate_sort(SCHEMA, [{"column": "due"}], pii_visible=True)) is not None


def test_aggregate_query_spec_validation() -> None:
    spec = parse_aggregate_query_spec(
        SCHEMA,
        table="main",
        pii_visible=False,
        filter=_leaf("status", "eq", "new"),
        group_by="status",
        metric="amount",
        agg="sum",
        limit=20,
    )
    assert spec.group_by == "status" and spec.metric == "amount" and spec.limit == 20

    with pytest.raises(OctopError) as exc:
        parse_aggregate_query_spec(
            SCHEMA, table="main", pii_visible=False, metric="phone", agg="sum"
        )
    assert _code(exc) == ErrorCode.APP_FORBIDDEN
    assert (
        parse_aggregate_query_spec(
            SCHEMA, table="main", pii_visible=True, metric="phone", agg="count"
        ).metric
        is None
    )
    for kwargs in (
        {"metric": "title", "agg": "sum"},
        {"metric": "amount", "agg": "median"},
        {"agg": "sum"},
        {"group_by": "missing"},
        {"limit": 201},
    ):
        with pytest.raises(OctopError) as exc:
            parse_aggregate_query_spec(SCHEMA, table="main", pii_visible=True, **kwargs)
        assert _code(exc) == ErrorCode.APP_QUERY_INVALID
