"""Exact money values (2.14.0, FINAL): parsing amounts typed into forms and CSV imports.

Money columns are NUMERIC(14, 2) (migration 0017): two decimal places, at most 999,999,999,999.99.
A value with more places or above the limit is refused with a message, never rounded silently, so
what a person typed is what is stored. Values are Decimal in Python; never mix them with float.
"""
from __future__ import annotations

import re
from decimal import Decimal, InvalidOperation

MAX_MONEY = Decimal("999999999999.99")
PLACES = 2
_PLAIN = re.compile(r"[0-9]+(?:\.[0-9]+)?")  # how people write money: digits, at most one point


def parse_money(raw: object, label: str) -> tuple[Decimal | None, str | None]:
    """(amount, None), (None, None) for blank, or (None, a message naming ``label``)."""
    text = str(raw if raw is not None else "").strip().replace(",", "")
    if not text:
        return None, None
    try:
        value = Decimal(text)
    except InvalidOperation:
        return None, f"{label} must be a number, or blank."
    if not value.is_finite():  # Decimal accepts "Infinity" and "NaN"
        return None, f"{label} must be an ordinary number."
    if value < 0:
        return None, f"{label} must be zero or more."
    if not _PLAIN.fullmatch(text.lstrip("+")):  # "1e999" is a finite Decimal, but nobody means it
        return None, f"{label} must be an ordinary number."
    if value > MAX_MONEY:
        return None, f"{label} must be at most {MAX_MONEY:,}."
    exponent = value.as_tuple().exponent
    if isinstance(exponent, int) and -exponent > PLACES and value != value.quantize(Decimal(1).scaleb(-PLACES)):
        return None, f"{label} can have at most {PLACES} decimal places."
    return value.quantize(Decimal(1).scaleb(-PLACES)), None


def zero() -> Decimal:
    """A Decimal zero with two places, the start of a subtotal."""
    return Decimal("0.00")
