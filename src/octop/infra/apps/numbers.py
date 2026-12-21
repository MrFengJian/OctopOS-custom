"""Exact decimal helpers for MiniApp values and aggregates.

Values stay canonical decimal strings in ``values_json``. Arithmetic is done
with :class:`decimal.Decimal` / exact integer arithmetic so it never depends
on the default 28-digit Decimal context.
"""

from __future__ import annotations

import math
import re
from collections.abc import Sequence
from decimal import Decimal, InvalidOperation

_DECIMAL_RE = re.compile(r"^[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?$")
# Guard against pathological exponent strings before Decimal parses them.
_EXPONENT_RE = re.compile(r"[eE]([+-]?\d+)$")


def parse_decimal(text: str) -> Decimal:
    """Parse a finite decimal string strictly; raises ``ValueError``."""
    raw = text.strip()
    if not raw or len(raw) > 30_000 or not _DECIMAL_RE.fullmatch(raw):
        raise ValueError(f"invalid decimal: {text!r}")
    match = _EXPONENT_RE.search(raw)
    if match is not None and len(match.group(1).lstrip("+-")) > 12:
        raise ValueError(f"invalid decimal exponent: {text!r}")
    try:
        value = Decimal(raw)
    except (InvalidOperation, ValueError) as exc:
        raise ValueError(f"invalid decimal: {text!r}") from exc
    if not value.is_finite():
        raise ValueError(f"invalid decimal: {text!r}")
    return value


def _normalized_digits(value: Decimal) -> tuple[bool, tuple[int, ...], int]:
    """Sign, significant digits without leading/trailing zeros, and exponent."""
    tup = value.as_tuple()
    exponent = int(tup.exponent)
    digits = list(tup.digits)
    while len(digits) > 1 and digits[0] == 0:
        digits.pop(0)
    if not digits or all(digit == 0 for digit in digits):
        return False, (0,), 0
    while len(digits) > 1 and digits[-1] == 0:
        digits.pop()
        exponent += 1
    return bool(tup.sign), tuple(digits), exponent


def _format_digits(sign: bool, digits: tuple[int, ...], exponent: int) -> str:
    text = "".join(str(digit) for digit in digits)
    if exponent >= 0:
        body = text + ("0" * exponent)
    else:
        places = -exponent
        if len(text) > places:
            body = f"{text[:-places]}.{text[-places:]}"
        else:
            body = f"0.{'0' * (places - len(text))}{text}"
    return f"-{body}" if sign else body


def canonical_decimal(value: Decimal) -> str:
    """Canonical plain-decimal string (no exponent, no trailing zeros, no -0)."""
    sign, digits, exponent = _normalized_digits(value)
    return _format_digits(sign, digits, exponent)


def normalize_decimal(
    text: str,
    scale: int | None = None,
    *,
    max_len: int | None = None,
) -> str:
    """Validate/normalize one decimal cell; raises ``ValueError`` on failure."""
    value = parse_decimal(text)
    sign, digits, exponent = _normalized_digits(value)
    if digits == (0,):
        return "0"
    if scale is not None and exponent < 0 and -exponent > scale:
        raise ValueError("decimal has more fractional digits than allowed scale")
    estimated = _formatted_length(sign, digits, exponent)
    if max_len is not None and estimated > max_len:
        raise ValueError("decimal is too long")
    return _format_digits(sign, digits, exponent)


def _formatted_length(sign: bool, digits: tuple[int, ...], exponent: int) -> int:
    sign_len = 1 if sign else 0
    if exponent >= 0:
        return sign_len + len(digits) + exponent
    places = -exponent
    if len(digits) > places:
        return sign_len + len(digits) + 1
    return sign_len + 2 + places


def _int_to_digits(value: int) -> tuple[int, ...]:
    """Digits of a non-negative integer without triggering int-str limits."""
    if value == 0:
        return (0,)
    chunks: list[int] = []
    while value:
        value, remainder = divmod(value, 1_000_000_000)
        chunks.append(remainder)
    digits: list[int] = []
    for index, chunk in enumerate(reversed(chunks)):
        text = str(chunk) if index == 0 else f"{chunk:09d}"
        digits.extend(int(char) for char in text)
    return tuple(digits)


def _from_scaled_int(value: int, exponent: int) -> Decimal:
    if value == 0:
        return Decimal(0)
    sign = 1 if value < 0 else 0
    return Decimal((sign, _int_to_digits(abs(value)), exponent))


def _exact_sum_parts(values: Sequence[Decimal]) -> tuple[int, int]:
    """Return ``(coefficient, exponent)`` such that sum = coeff * 10**exponent."""
    exponents: list[int] = []
    tuples = []
    for item in values:
        tup = item.as_tuple()
        exponents.append(int(tup.exponent))
        tuples.append(tup)
    min_exp = min(exponents)
    total = 0
    for tup in tuples:
        coefficient = 0
        for digit in tup.digits:
            coefficient = coefficient * 10 + digit
        if tup.sign:
            coefficient = -coefficient
        total += coefficient * (10 ** (int(tup.exponent) - min_exp))
    return total, min_exp


def exact_sum(values: Sequence[Decimal]) -> Decimal:
    total, exponent = _exact_sum_parts(values)
    return _from_scaled_int(total, exponent)


def exact_avg_string(values: Sequence[Decimal], out_scale: int) -> str:
    """Average rounded half-up to exactly *out_scale* fractional digits."""
    if not values:
        raise ValueError("avg requires at least one value")
    total, min_exp = _exact_sum_parts(values)
    shifted = min_exp + out_scale
    if shifted >= 0:
        numerator = total * (10**shifted)
        denominator = len(values)
    else:
        numerator = total
        denominator = len(values) * (10 ** (-shifted))
    quotient, remainder = divmod(abs(numerator), denominator)
    if remainder * 2 >= denominator:
        quotient += 1
    sign = "-" if numerator < 0 and quotient != 0 else ""
    if out_scale == 0:
        return f"{sign}{''.join(str(d) for d in _int_to_digits(quotient))}"
    divisor = 10**out_scale
    integer_part, fractional_part = divmod(quotient, divisor)
    integer_text = "".join(str(d) for d in _int_to_digits(integer_part))
    return f"{sign}{integer_text}.{fractional_part:0{out_scale}d}"


def decimal_to_float(value: Decimal | str) -> float | None:
    """Finite float approximation for display, or None when it overflows."""
    try:
        parsed = value if isinstance(value, Decimal) else parse_decimal(value)
        number = float(parsed)
    except (ValueError, OverflowError, InvalidOperation):
        return None
    return number if math.isfinite(number) else None


__all__ = [
    "canonical_decimal",
    "decimal_to_float",
    "exact_avg_string",
    "exact_sum",
    "normalize_decimal",
    "parse_decimal",
]
