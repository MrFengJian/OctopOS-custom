"""Bounded declarative query DSL for MiniApp rows.

Pages, Agent tools, the assistant and AI tasks share this validation and
evaluation layer. Filters are small trees of typed leaf predicates; sorting is
a short list of columns; everything is executed with bound SQL parameters or
in Python with exact semantics (never raw SQL fragments).
"""

from __future__ import annotations

import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Any, Literal

from octop.infra.apps.charts import CHART_AGGS, NUMERIC_TYPES
from octop.infra.apps.models import Column, Schema
from octop.infra.apps.numbers import parse_decimal
from octop.infra.errors import ErrorCode, OctopError

MAX_FILTER_DEPTH = 2
MAX_FILTER_LEAVES = 8
MAX_IN_VALUES = 50
MAX_SORT_COLUMNS = 3
MAX_FIELDS = 50
DEFAULT_QUERY_LIMIT = 200
MAX_QUERY_LIMIT = 500
DEFAULT_AGGREGATE_LIMIT = 50
MAX_AGGREGATE_LIMIT = 200

TEXT_TYPES = frozenset({"string", "text", "enum", "reference", "entity_ref"})
NUMERIC_TYPES_ALL = frozenset({"integer", "number", "decimal"})
DATE_TYPES = frozenset({"date", "datetime"})
BOOLEAN_TYPES = frozenset({"boolean"})

LEAF_OPS = frozenset(
    {
        "eq",
        "ne",
        "gt",
        "gte",
        "lt",
        "lte",
        "in",
        "contains",
        "is_empty",
        "not_empty",
    }
)
COMPARISON_OPS = frozenset({"eq", "ne", "gt", "gte", "lt", "lte"})
EMPTY_OPS = frozenset({"is_empty", "not_empty"})

_TYPE_OPS: dict[str, frozenset[str]] = {
    **{
        name: frozenset({"eq", "ne", "in", "contains", "is_empty", "not_empty"})
        for name in TEXT_TYPES
    },
    **{
        name: frozenset({"eq", "ne", "gt", "gte", "lt", "lte", "in", "is_empty", "not_empty"})
        for name in NUMERIC_TYPES_ALL
    },
    **{name: frozenset({"eq", "ne", "is_empty", "not_empty"}) for name in BOOLEAN_TYPES},
    **{
        name: frozenset({"eq", "ne", "gt", "gte", "lt", "lte", "in", "is_empty", "not_empty"})
        for name in DATE_TYPES
    },
}

_INTEGER_RE = re.compile(r"^[+-]?\d+$")
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_TRUE_VALUES = frozenset({"true", "1", "yes", "y", "on"})
_FALSE_VALUES = frozenset({"false", "0", "no", "n", "off"})


@dataclass(frozen=True)
class FilterLeaf:
    column: Column
    op: str
    value: Any = None
    values: tuple[Any, ...] = ()


@dataclass(frozen=True)
class FilterGroup:
    op: Literal["and", "or"]
    children: tuple[FilterNode, ...]


FilterNode = FilterLeaf | FilterGroup


@dataclass(frozen=True)
class SortSpec:
    column: Column
    descending: bool


@dataclass(frozen=True)
class QuerySpec:
    table: str
    filter: FilterNode | None
    sort: tuple[SortSpec, ...]
    fields: tuple[str, ...] | None
    limit: int
    offset: int


@dataclass(frozen=True)
class AggregateQuerySpec:
    table: str
    filter: FilterNode | None
    group_by: str | None
    metric: str | None
    agg: str
    limit: int


def _invalid(message: str, **details: object) -> OctopError:
    return OctopError(
        ErrorCode.APP_QUERY_INVALID,
        message,
        details={**details},
    )


def _forbidden(message: str, **details: object) -> OctopError:
    return OctopError(ErrorCode.APP_FORBIDDEN, message, details={**details})


def _parse_query_datetime(text: str) -> datetime:
    raw = text.strip()
    if not raw:
        raise ValueError("empty datetime")
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError(f"invalid datetime: {text!r}") from exc
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _parse_query_date(text: str) -> date:
    raw = text.strip()
    if not _DATE_RE.fullmatch(raw):
        raise ValueError(f"invalid date: {text!r}")
    return date.fromisoformat(raw)


def _parse_cell_bool(raw: object) -> bool | None:
    if isinstance(raw, bool):
        return raw
    if raw is None:
        return None
    text = str(raw).strip().lower()
    if text in _TRUE_VALUES:
        return True
    if text in _FALSE_VALUES:
        return False
    return None


def _parse_typed_value(col: Column, raw: object, op: str) -> Any:
    col_type = col.type
    if col_type in TEXT_TYPES:
        if not isinstance(raw, str):
            raise _invalid(
                f"column {col.name!r} expects a string filter value",
                column=col.name,
                op=op,
            )
        return raw.strip()
    if col_type == "boolean":
        if not isinstance(raw, bool):
            raise _invalid(
                f"column {col.name!r} expects a boolean filter value",
                column=col.name,
                op=op,
            )
        return raw
    if col_type == "integer":
        if isinstance(raw, bool):
            raise _invalid(f"column {col.name!r} expects an integer value", column=col.name)
        text = str(raw).strip() if isinstance(raw, (int, str)) else ""
        if isinstance(raw, float) or not _INTEGER_RE.fullmatch(text):
            raise _invalid(
                f"column {col.name!r} expects an integer filter value",
                column=col.name,
                op=op,
            )
        try:
            return parse_decimal(text)
        except ValueError as exc:
            raise _invalid(
                f"column {col.name!r} has an invalid integer value: {exc}",
                column=col.name,
                op=op,
            ) from None
    if col_type == "number":
        if isinstance(raw, bool) or not isinstance(raw, (int, float, str)):
            raise _invalid(
                f"column {col.name!r} expects a numeric filter value",
                column=col.name,
                op=op,
            )
        try:
            number = float(raw)
        except (TypeError, ValueError):
            raise _invalid(
                f"column {col.name!r} expects a numeric filter value",
                column=col.name,
                op=op,
            ) from None
        if not math.isfinite(number):
            raise _invalid(
                f"column {col.name!r} expects a finite number",
                column=col.name,
                op=op,
            )
        return number
    if col_type == "decimal":
        if not isinstance(raw, (str, int)) or isinstance(raw, bool):
            raise _invalid(
                f"column {col.name!r} expects a decimal filter value as a string or integer",
                column=col.name,
                op=op,
            )
        try:
            return parse_decimal(str(raw))
        except ValueError as exc:
            raise _invalid(
                f"column {col.name!r} has an invalid decimal value: {exc}",
                column=col.name,
                op=op,
            ) from None
    if col_type == "date":
        if not isinstance(raw, str):
            raise _invalid(
                f"column {col.name!r} expects a YYYY-MM-DD date string",
                column=col.name,
                op=op,
            )
        try:
            return _parse_query_date(raw)
        except ValueError as exc:
            raise _invalid(str(exc), column=col.name, op=op) from None
    if col_type == "datetime":
        if not isinstance(raw, str):
            raise _invalid(
                f"column {col.name!r} expects an ISO-8601 datetime string",
                column=col.name,
                op=op,
            )
        try:
            return _parse_query_datetime(raw)
        except ValueError as exc:
            raise _invalid(str(exc), column=col.name, op=op) from None
    raise _invalid(f"column {col.name!r} has unsupported type {col.type!r}", column=col.name)


def _validate_filter_node(
    schema: Schema,
    raw: object,
    *,
    pii_visible: bool,
    depth: int,
    counter: list[int],
) -> FilterNode:
    if depth > MAX_FILTER_DEPTH:
        raise _invalid(f"filter nesting exceeds maximum depth {MAX_FILTER_DEPTH}")
    if not isinstance(raw, Mapping):
        raise _invalid("filter node must be an object")
    op = raw.get("op")
    if not isinstance(op, str) or not op:
        raise _invalid("filter node requires a string op")
    if op in {"and", "or"}:
        extra = set(raw) - {"op", "conditions"}
        if extra:
            raise _invalid("filter group has unknown fields: " + ", ".join(sorted(map(str, extra))))
        conditions = raw.get("conditions")
        if not isinstance(conditions, list) or not conditions:
            raise _invalid("filter group conditions must be a non-empty list")
        if len(conditions) > MAX_FILTER_LEAVES:
            raise _invalid(f"filter supports at most {MAX_FILTER_LEAVES} leaf conditions")
        children = tuple(
            _validate_filter_node(
                schema,
                child,
                pii_visible=pii_visible,
                depth=depth + 1,
                counter=counter,
            )
            for child in conditions
        )
        group_op: Literal["and", "or"] = "and" if op == "and" else "or"
        return FilterGroup(op=group_op, children=children)

    if op not in LEAF_OPS:
        raise _invalid(f"unsupported filter operator: {op!r}", op=op)
    extra = set(raw) - {"column", "op", "value"}
    if extra:
        raise _invalid("filter condition has unknown fields: " + ", ".join(sorted(map(str, extra))))
    column_name = raw.get("column")
    if not isinstance(column_name, str) or not column_name.strip():
        raise _invalid("filter condition requires a column name")
    column = schema.column(column_name.strip())
    if column is None:
        raise _invalid(f"unknown filter column: {column_name!r}", column=column_name)
    if column.pii and not pii_visible:
        raise _forbidden(f"cannot filter on a sensitive column: {column.name!r}")
    allowed = _TYPE_OPS.get(column.type, frozenset())
    if op not in allowed:
        raise _invalid(
            f"operator {op!r} is not allowed for {column.type} column {column.name!r}",
            column=column.name,
            op=op,
        )
    counter[0] += 1
    if counter[0] > MAX_FILTER_LEAVES:
        raise _invalid(f"filter supports at most {MAX_FILTER_LEAVES} leaf conditions")
    if op in EMPTY_OPS:
        if "value" in raw:
            raise _invalid(
                f"operator {op!r} must not include a value",
                column=column.name,
                op=op,
            )
        return FilterLeaf(column=column, op=op)
    if "value" not in raw:
        raise _invalid(
            f"operator {op!r} requires a value",
            column=column.name,
            op=op,
        )
    value = raw.get("value")
    if op == "in":
        if not isinstance(value, list) or not (1 <= len(value) <= MAX_IN_VALUES):
            raise _invalid(
                f"in requires a list of 1..{MAX_IN_VALUES} values",
                column=column.name,
            )
        parsed_values = tuple(_parse_typed_value(column, item, op) for item in value)
        return FilterLeaf(column=column, op=op, values=parsed_values)
    parsed = _parse_typed_value(column, value, op)
    if op == "contains" and not isinstance(parsed, str):
        raise _invalid("contains requires a text value", column=column.name)
    return FilterLeaf(column=column, op=op, value=parsed)


def validate_filter(schema: Schema, raw: object, *, pii_visible: bool) -> FilterNode | None:
    if raw is None:
        return None
    counter = [0]
    return _validate_filter_node(schema, raw, pii_visible=pii_visible, depth=0, counter=counter)


def validate_sort(schema: Schema, raw: object, *, pii_visible: bool) -> tuple[SortSpec, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise _invalid("sort must be a list of {column, direction} objects")
    if len(raw) > MAX_SORT_COLUMNS:
        raise _invalid(f"at most {MAX_SORT_COLUMNS} sort columns are supported")
    specs: list[SortSpec] = []
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, Mapping):
            raise _invalid("each sort item must be an object")
        extra = set(item) - {"column", "direction"}
        if extra:
            raise _invalid("sort item has unknown fields: " + ", ".join(sorted(map(str, extra))))
        column_name = item.get("column")
        if not isinstance(column_name, str) or not column_name.strip():
            raise _invalid("sort item requires a column name")
        column_name = column_name.strip()
        column = schema.column(column_name)
        if column is None:
            raise _invalid(f"unknown sort column: {column_name!r}", column=column_name)
        if column.pii and not pii_visible:
            raise _forbidden(f"cannot sort by a sensitive column: {column_name!r}")
        if column_name in seen:
            raise _invalid(f"duplicate sort column: {column_name!r}", column=column_name)
        seen.add(column_name)
        direction = str(item.get("direction", "asc")).strip().lower()
        if direction not in {"asc", "desc"}:
            raise _invalid(
                f"sort direction must be 'asc' or 'desc', got {direction!r}",
                column=column_name,
            )
        specs.append(SortSpec(column=column, descending=direction == "desc"))
    return tuple(specs)


def validate_fields(schema: Schema, raw: object) -> tuple[str, ...] | None:
    if raw is None:
        return None
    if not isinstance(raw, list) or not raw:
        raise _invalid("fields must be a non-empty list of column names")
    if len(raw) > MAX_FIELDS:
        raise _invalid(f"fields supports at most {MAX_FIELDS} column names")
    fields: list[str] = []
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, str) or not item.strip():
            raise _invalid("fields entries must be non-empty column names")
        name = item.strip()
        if schema.column(name) is None:
            raise _invalid(f"unknown field column: {name!r}", column=name)
        if name in seen:
            raise _invalid(f"duplicate field column: {name!r}", column=name)
        seen.add(name)
        fields.append(name)
    return tuple(fields)


def validate_limit(raw: object, *, default: int, maximum: int) -> int:
    if raw is None:
        return default
    if isinstance(raw, bool) or not isinstance(raw, int):
        raise _invalid("limit must be an integer")
    if raw < 1 or raw > maximum:
        raise _invalid(f"limit must be between 1 and {maximum}")
    return raw


def validate_offset(raw: object) -> int:
    if raw is None:
        return 0
    if isinstance(raw, bool) or not isinstance(raw, int):
        raise _invalid("offset must be an integer")
    if raw < 0:
        raise _invalid("offset must be >= 0")
    return raw


def parse_query_spec(
    schema: Schema,
    *,
    table: str,
    pii_visible: bool,
    filter: object = None,
    sort: object = None,
    fields: object = None,
    limit: object = None,
    offset: object = None,
) -> QuerySpec:
    return QuerySpec(
        table=table,
        filter=validate_filter(schema, filter, pii_visible=pii_visible),
        sort=validate_sort(schema, sort, pii_visible=pii_visible),
        fields=validate_fields(schema, fields),
        limit=validate_limit(limit, default=DEFAULT_QUERY_LIMIT, maximum=MAX_QUERY_LIMIT),
        offset=validate_offset(offset),
    )


def parse_aggregate_query_spec(
    schema: Schema,
    *,
    table: str,
    pii_visible: bool,
    filter: object = None,
    group_by: object = None,
    metric: object = None,
    agg: object = "count",
    limit: object = None,
) -> AggregateQuerySpec:
    clean_agg = str(agg or "count").strip().lower()
    if clean_agg not in CHART_AGGS:
        raise _invalid(f"unsupported aggregation: {agg!r}")
    group_name: str | None = None
    if group_by not in (None, ""):
        if not isinstance(group_by, str):
            raise _invalid("group_by must be a column name")
        group_name = group_by.strip()
        group_column = schema.column(group_name)
        if group_column is None:
            raise _invalid(f"unknown group column: {group_name!r}", column=group_name)
        if group_column.pii and not pii_visible:
            raise _forbidden(f"cannot group by a sensitive column: {group_name!r}")
    metric_name: str | None = None
    if clean_agg != "count":
        if not isinstance(metric, str) or not metric.strip():
            raise _invalid(f"metric is required for {clean_agg}")
        metric_name = metric.strip()
        metric_column = schema.column(metric_name)
        if metric_column is None:
            raise _invalid(f"unknown metric column: {metric_name!r}", column=metric_name)
        if metric_column.pii and not pii_visible:
            raise _forbidden(f"cannot aggregate a sensitive column: {metric_name!r}")
        if metric_column.type not in NUMERIC_TYPES:
            raise _invalid(
                f"metric column {metric_name!r} is not numeric ({metric_column.type})",
                column=metric_name,
            )
    return AggregateQuerySpec(
        table=table,
        filter=validate_filter(schema, filter, pii_visible=pii_visible),
        group_by=group_name,
        metric=metric_name,
        agg=clean_agg,
        limit=validate_limit(limit, default=DEFAULT_AGGREGATE_LIMIT, maximum=MAX_AGGREGATE_LIMIT),
    )


def _cell_text(raw: object) -> str:
    if raw is None:
        return ""
    return str(raw)


def _is_empty_cell(raw: object) -> bool:
    return raw is None or str(raw) == ""


def _cell_for_type(col: Column, raw: object) -> tuple[bool, Any]:
    """Return ``(valid, parsed)`` for one stored cell; empty/invalid -> False."""
    text = _cell_text(raw).strip()
    if not text:
        return False, None
    if col.type in TEXT_TYPES:
        return True, text
    if col.type == "boolean":
        parsed_bool = _parse_cell_bool(raw)
        return (parsed_bool is not None), parsed_bool
    if col.type == "integer":
        try:
            return True, parse_decimal(text)
        except ValueError:
            return False, None
    if col.type == "number":
        try:
            number = float(text)
        except ValueError:
            return False, None
        return (math.isfinite(number), number)
    if col.type == "decimal":
        try:
            return True, parse_decimal(text)
        except ValueError:
            return False, None
    if col.type == "date":
        try:
            return True, _parse_query_date(text)
        except ValueError:
            return False, None
    if col.type == "datetime":
        try:
            return True, _parse_query_datetime(text)
        except ValueError:
            return False, None
    return False, None


def _compare_ordered(op: str, left: Any, right: Any) -> bool:
    if op == "eq":
        return bool(left == right)
    if op == "ne":
        return bool(left != right)
    if op == "gt":
        return bool(left > right)
    if op == "gte":
        return bool(left >= right)
    if op == "lt":
        return bool(left < right)
    if op == "lte":
        return bool(left <= right)
    return False


def _text_equal(cell: str, expected: str) -> bool:
    return cell.strip().casefold() == expected.strip().casefold()


def filter_matches(node: FilterNode, values: Mapping[str, object]) -> bool:
    if isinstance(node, FilterGroup):
        if node.op == "and":
            return all(filter_matches(child, values) for child in node.children)
        return any(filter_matches(child, values) for child in node.children)
    col = node.column
    raw = values.get(col.name)
    if node.op == "is_empty":
        return _is_empty_cell(raw)
    if node.op == "not_empty":
        return not _is_empty_cell(raw)
    if col.type in TEXT_TYPES:
        text = _cell_text(raw)
        if node.op == "contains":
            return str(node.value).casefold() in text.strip().casefold()
        if node.op == "in":
            return any(_text_equal(text, str(item)) for item in node.values)
        return _compare_ordered(
            node.op, text.strip().casefold(), str(node.value).strip().casefold()
        )
    valid, cell = _cell_for_type(col, raw)
    if not valid:
        return False
    if node.op == "in":
        return any(_compare_ordered("eq", cell, item) for item in node.values)
    return _compare_ordered(node.op, cell, node.value)


def filter_tree_matches(node: FilterNode | None, values: Mapping[str, object]) -> bool:
    if node is None:
        return True
    return filter_matches(node, values)


def sort_key_for(col: Column, raw: object) -> tuple[int, Any, str]:
    if col.type in TEXT_TYPES:
        return (0, _cell_text(raw).strip().casefold(), "")
    valid, cell = _cell_for_type(col, raw)
    if not valid:
        return (1, 0, _cell_text(raw).strip().casefold())
    if col.type == "boolean":
        return (0, 1 if cell else 0, "")
    if col.type in {"integer", "decimal"}:
        return (0, cell, "")
    if col.type == "number":
        return (0, float(cell), "")
    if col.type == "date":
        return (0, cell, "")
    if col.type == "datetime":
        return (0, cell, "")
    return (1, 0, _cell_text(raw).strip().casefold())


def _compare_sort_keys(
    left: tuple[int, Any, str],
    right: tuple[int, Any, str],
    *,
    descending: bool,
) -> int:
    left_blank, left_value, left_text = left
    right_blank, right_value, right_text = right
    if left_blank != right_blank:
        # Empty/invalid cells always sort after valid values.
        return -1 if left_blank < right_blank else 1
    if left_blank:
        if left_text == right_text:
            return 0
        result = -1 if left_text < right_text else 1
    else:
        if left_value == right_value:
            return 0
        result = -1 if left_value < right_value else 1
    return -result if descending else result


def sort_order(rows: Sequence[Mapping[str, object]], specs: Sequence[SortSpec]) -> list[int]:
    """Order indexes of *rows* by *specs* (stable on ties)."""
    from functools import cmp_to_key  # noqa: PLC0415

    def compare(left_index: int, right_index: int) -> int:
        left = rows[left_index]
        right = rows[right_index]
        for spec in specs:
            name = spec.column.name
            result = _compare_sort_keys(
                sort_key_for(spec.column, left.get(name, "")),
                sort_key_for(spec.column, right.get(name, "")),
                descending=spec.descending,
            )
            if result:
                return result
        return 0

    return sorted(range(len(rows)), key=cmp_to_key(compare))


def sort_rows(rows: list[dict[str, str]], specs: Sequence[SortSpec]) -> list[dict[str, str]]:
    """Stable multi-column sort using exact typed keys."""
    order = sort_order(rows, specs)
    return [rows[index] for index in order]


def _leaf_is_ascii_text(leaf: FilterLeaf) -> bool:
    if leaf.op in {"is_empty", "not_empty"}:
        return True
    if leaf.op == "in":
        return all(isinstance(item, str) and item.isascii() for item in leaf.values)
    if isinstance(leaf.value, str):
        return leaf.value.isascii()
    return True


def _leaf_pushdown_mode(col: Column) -> str | None:
    if col.type in TEXT_TYPES:
        return "text"
    if col.type == "boolean":
        return "bool"
    if col.type == "date":
        return "date"
    return None


def pushdown_filter(node: FilterNode | None) -> Mapping[str, object] | None:
    """Serialize *node* for repo SQL pushdown, or None when not provably equal."""
    if node is None:
        return None
    return _pushdown_node(node)


def _pushdown_node(node: FilterNode) -> Mapping[str, object] | None:
    if isinstance(node, FilterGroup):
        children: list[Mapping[str, object]] = []
        for child in node.children:
            compiled = _pushdown_node(child)
            if compiled is None:
                return None
            children.append(compiled)
        return {"kind": "group", "op": node.op, "children": children}
    mode = _leaf_pushdown_mode(node.column)
    if mode is None:
        return None
    if mode == "text" and not _leaf_is_ascii_text(node):
        return None
    if node.op in {"gt", "gte", "lt", "lte"} and mode == "bool":
        return None
    payload: dict[str, object] = {
        "kind": "leaf",
        "mode": mode,
        "column": node.column.name,
        "op": node.op,
    }
    if node.op == "in":
        if mode == "text":
            payload["values"] = [str(item) for item in node.values]
        elif mode == "bool":
            payload["values"] = ["true" if item else "false" for item in node.values]
        else:
            payload["values"] = [item.isoformat() for item in node.values]
    elif node.op not in EMPTY_OPS:
        if mode == "text":
            payload["value"] = str(node.value)
        elif mode == "bool":
            payload["value"] = "true" if node.value else "false"
        else:
            payload["value"] = node.value.isoformat()
    return payload


def pushdown_sort(specs: Sequence[SortSpec]) -> list[tuple[str, str, str]] | None:
    """Return ``(column, direction, mode)`` entries, or None if not pushable."""
    entries: list[tuple[str, str, str]] = []
    for spec in specs:
        col = spec.column
        if col.type in TEXT_TYPES:
            mode = "text"
        elif col.type == "date":
            mode = "date"
        elif col.type == "boolean":
            mode = "bool"
        else:
            return None
        entries.append((col.name, "desc" if spec.descending else "asc", mode))
    return entries


__all__ = [
    "AggregateQuerySpec",
    "COMPARISON_OPS",
    "DEFAULT_AGGREGATE_LIMIT",
    "DEFAULT_QUERY_LIMIT",
    "EMPTY_OPS",
    "FilterGroup",
    "FilterLeaf",
    "FilterNode",
    "LEAF_OPS",
    "MAX_AGGREGATE_LIMIT",
    "MAX_FIELDS",
    "MAX_FILTER_DEPTH",
    "MAX_FILTER_LEAVES",
    "MAX_IN_VALUES",
    "MAX_QUERY_LIMIT",
    "MAX_SORT_COLUMNS",
    "QuerySpec",
    "SortSpec",
    "filter_matches",
    "filter_tree_matches",
    "parse_aggregate_query_spec",
    "parse_query_spec",
    "pushdown_filter",
    "pushdown_sort",
    "sort_key_for",
    "sort_order",
    "sort_rows",
    "validate_fields",
    "validate_filter",
    "validate_sort",
]
