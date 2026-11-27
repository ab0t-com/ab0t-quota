"""Exact money: amounts are decimals, never binary floats (0.7.0).

One rule for every amount the library handles, the same rule as the Go library
(``billing.Money``) and the billing service:

  * an amount is an exact decimal with at most **6 fractional digits** (micro-units,
    ``0.000001``);
  * rounding happens in exactly ONE kind of place: where a cost is COMPUTED
    (rate × time, the hold estimate). The mode is **ROUND_UP** to 6 places — away from
    zero, so a genuine remainder beyond the 6th place adds at most ONE micro-unit (billing's
    rule; an exact result is never changed);
  * no amount is ever stored in, computed with, or sent as a binary ``float``. Request
    bodies carry money as JSON **strings**; parsed answers are ``Decimal``.

Why: ``0.1 + 0.2`` is ``0.30000000000000004`` in binary floating point, and a double
cannot hold every micro-dollar above ~$10^8. A money ledger must reconcile exactly.

Public helpers (pure; no dependencies beyond the standard library):

  ``parse_money(value)``        strict: exact, at most 6 fractional digits, |x| < 2^53 micro-units
  ``exact_money(value)``        the same check, keeping the value's own scale ("0.10" stays "0.10")
  ``to_money(value)``           the boundary converter used by every client method: Decimal /
                                str / int pass through exactly; a float still works but is
                                converted via its shortest text (``str(f)``) with ONE
                                DeprecationWarning per process — never ``Decimal(float)``
  ``format_money(value)``       canonical text: ``"0.3"``, ``"-1.666667"``, ``"5"``
  ``money_from_micros(n)`` / ``money_to_micros(value)``
  ``cost_for(rate, duration)``  hourly ``rate`` × ``duration``, ROUND_UP to 6 places,
                                computed in integers (exact)
  ``round_money(value)``        ROUND_UP to 6 places (only when it has more)
"""

from __future__ import annotations

import logging
import re
import threading
import warnings
from datetime import timedelta
from decimal import ROUND_UP, Decimal, InvalidOperation, localcontext
from typing import Any, Union

logger = logging.getLogger("ab0t_quota.money")

#: Fractional digits of every amount (micro-units).
MONEY_PLACES = 6
#: The smallest amount: one micro-unit.
MONEY_QUANTUM = Decimal("0.000001")
#: The one rounding mode, used only where a cost is computed: ROUND_UP (away from zero) —
#: the billing service's rule, so a cost the library computes equals the one billing computes.
MONEY_ROUNDING = ROUND_UP
#: Largest |amount| in micro-units (2^53 - 1, i.e. $9,007,199,254.740991) — the range the
#: billing service computes exactly. Same bound as the Go library's ``billing.MaxMoneyMicros``.
MAX_MONEY_MICROS = 2 ** 53 - 1

_MICROS_PER_UNIT = 10 ** MONEY_PLACES
_SECONDS_PER_HOUR = 3600
# Optional sign, then digits with an optional fraction, or a bare fraction. No exponent,
# no separators, no NaN / Infinity. Surrounding whitespace is ignored.
_MONEY_TEXT = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)\Z")  # ASCII digits only (as Go)

MoneyInput = Union[Decimal, str, int]


class MoneyError(ValueError):
    """An amount that is not an exact money value. ``kind`` is one of ``"syntax"``,
    ``"precision"`` (more than 6 fractional digits), ``"range"`` or ``"type"``."""

    def __init__(self, kind: str, message: str):
        self.kind = kind
        super().__init__(message)


# ----------------------------------------------------------------------------- float deprecation
_float_warned = False
_float_lock = threading.Lock()


def _warn_float_once(name: str) -> None:
    global _float_warned
    with _float_lock:
        if _float_warned:
            return
        _float_warned = True
    message = (
        f"ab0t_quota: a float was passed as money ({name}). Floats are deprecated for money: "
        "pass a Decimal or a string (e.g. Decimal(\"12.50\") or \"12.50\"). The float was "
        "converted through its shortest text form; binary noise such as 0.1 + 0.2 = "
        "0.30000000000000004 is kept and billing may refuse it. (Warned once per process.)")
    warnings.warn(message, DeprecationWarning, stacklevel=4)
    logger.warning(message)


def _reset_float_warning_for_tests() -> None:
    """Re-arm the once-per-process float warning (tests only)."""
    global _float_warned
    with _float_lock:
        _float_warned = False


def _float_text(value: float, name: str) -> Decimal:
    # str(float) is the shortest text that round-trips the float; Decimal(float) would instead
    # expand the binary fraction (Decimal(0.1) == 0.1000000000000000055511151231257827...).
    if value != value or value in (float("inf"), float("-inf")):
        raise MoneyError("syntax", f"{name} must be a finite amount, got {value!r}")
    return Decimal(str(value))


# ----------------------------------------------------------------------------- conversion
#: A representation window far outside any money amount (|amount| < 1e10). A value beyond it is
#: refused by to_money BEFORE anything formats or scales it: Decimal("1e999999999") is a valid
#: Decimal, and writing it out (or scaling it to micro-units) would allocate ~1 GB / never finish.
_MAX_ADJUSTED = 30      # |value| >= 1e31 → "range"
_MIN_EXPONENT = -100    # a nonzero value with digits past the 100th decimal place → "precision"


def _within_window(d: Decimal, name: str) -> Decimal:
    exponent = d.as_tuple().exponent
    if d == 0:
        # a zero is a zero: an absurd exponent ("0E+999999999") collapses to a plain 0
        return Decimal(0) if (exponent < _MIN_EXPONENT or exponent > _MAX_ADJUSTED) else d
    if d.adjusted() > _MAX_ADJUSTED:
        raise MoneyError("range", f"{name} is out of range: |amount| must be far below 1e{_MAX_ADJUSTED + 1}")
    if exponent < _MIN_EXPONENT:
        raise MoneyError("precision", f"{name} has more than {-_MIN_EXPONENT} decimal places "
                                      f"(money is exact to 0.000001)")
    return d


def to_money(value: Any, *, name: str = "amount") -> Decimal:
    """The boundary converter: an exact ``Decimal`` for a money argument.

    ``Decimal`` / ``str`` / ``int`` are taken exactly as given (no rounding, no precision
    limit — billing is the authority on what it accepts). A ``float`` still works but is
    DEPRECATED: it is converted via ``str(value)`` (never ``Decimal(value)``) and the first
    one in the process emits a ``DeprecationWarning``. ``bool`` and anything else is refused.
    A value no money amount can be (|x| ≥ 1e31, or nonzero digits past the 100th decimal
    place) is refused at once (``range`` / ``precision``); a zero with such an exponent is 0.
    Raises ``MoneyError`` (a ``ValueError``)."""
    if isinstance(value, bool):
        raise MoneyError("type", f"{name} must be a Decimal, str or int amount, got a bool")
    if isinstance(value, Decimal):
        if not value.is_finite():
            raise MoneyError("syntax", f"{name} must be a finite amount, got {value!r}")
        return _within_window(value, name)
    if isinstance(value, int):
        return _within_window(Decimal(value), name)
    if isinstance(value, float):
        _warn_float_once(name)
        return _within_window(_float_text(value, name), name)
    if isinstance(value, str):
        try:
            out = Decimal(value.strip())
        except (InvalidOperation, ValueError):
            raise MoneyError("syntax", f"{name} must be a decimal amount, got {value!r}")
        if not out.is_finite():
            raise MoneyError("syntax", f"{name} must be a finite amount, got {value!r}")
        return _within_window(out, name)
    raise MoneyError("type", f"{name} must be a Decimal, str or int amount, got {type(value).__name__}")


def _plain_text(d: Decimal) -> str:
    """Fixed-point text of a finite Decimal: never an exponent ("1E+3" → "1000", "1E-7" →
    "0.0000001"), scale kept ("0.10" stays "0.10"), never a negative zero ("-0.00" → "0.00")."""
    if d == 0 and d.is_signed():
        d = d.copy_abs()
    return format(d, "f")


def money_text(value: Any, *, name: str = "amount") -> str:
    """``to_money(value)`` as the JSON string the library sends (scale preserved:
    ``Decimal("0.10")`` → ``"0.10"``). 0.7.0 (edge cases): always fixed-point — never an
    exponent (``Decimal("1E+3")`` → ``"1000"``, float ``1e-07`` → ``"0.0000001"``) and never
    ``-0`` (the canonical grammar both libraries and billing parse)."""
    return _plain_text(to_money(value, name=name))


def money_text_lenient(value: Any, *, name: str = "amount") -> str:
    """The text for a money field of a lifecycle EVENT: a float is converted via ``str()``
    (deprecation warning once); anything else is sent as ``str(value)`` exactly as before 0.7.0 —
    an event that settles a hold is never refused locally (billing judges the value).
    0.7.0 (edge cases): a float or a finite ``Decimal`` inside the money window is written
    fixed-point (no exponent, no ``-0``) — the same VALUE; anything else is still ``str(value)``."""
    if isinstance(value, float) and not isinstance(value, bool):
        _warn_float_once(name)
        d = _float_text(value, name)
        try:
            return _plain_text(_within_window(d, name))
        except MoneyError:
            return str(d)
    if isinstance(value, Decimal) and value.is_finite():
        try:
            return _plain_text(_within_window(value, name))
        except MoneyError:
            return str(value)
    return str(value)


def _micros_of(d: Decimal, name: str) -> int:
    """Exact micro-units of a finite Decimal; MoneyError when it has a nonzero digit beyond
    the 6th fractional place or is out of range."""
    sign, digits, exponent = d.as_tuple()
    shift = exponent + MONEY_PLACES
    shown = f": {d}" if len(digits) <= 40 else ""
    # Edge guards (2026-11-26): judged on the DIGIT TUPLE — never a 10**shift integer, never int() of
    # a huge digit string ("0." + a million zeros + "1" passes the text grammar; int() of more than
    # 4300 digits raises ValueError on Python 3.11+, which escaped as a non-MoneyError).
    if not any(digits):
        return 0
    if shift >= 0:
        if len(digits) + shift > 17:                     # >= 1e17 micro-units > MAX_MONEY_MICROS
            raise MoneyError("range", f"{name} is out of range{shown} (|amount| must be at most "
                                      f"{format_money(money_from_micros(MAX_MONEY_MICROS))})")
        micros = int("".join(map(str, digits))) * (10 ** shift)
    else:
        cut = len(digits) + shift                        # digits before the 6th decimal place
        if cut <= 0 or any(digits[cut:]):                # a nonzero digit beyond the 6th place
            raise MoneyError("precision", f"{name} has more than {MONEY_PLACES} decimal places{shown} "
                                          f"(money is exact to 0.000001)")
        head = digits[:cut]
        if len(head) > 17:
            raise MoneyError("range", f"{name} is out of range{shown} (|amount| must be at most "
                                      f"{format_money(money_from_micros(MAX_MONEY_MICROS))})")
        micros = int("".join(map(str, head)))
    if micros > MAX_MONEY_MICROS:
        raise MoneyError("range", f"{name} is out of range{shown} (|amount| must be at most "
                                  f"{format_money(money_from_micros(MAX_MONEY_MICROS))})")
    return -micros if sign else micros


def parse_money(value: Any, *, name: str = "amount") -> Decimal:
    """Strict money: exact, at most 6 fractional digits (trailing zeros beyond are fine),
    |value| at most ``MAX_MONEY_MICROS`` micro-units. Text must look like ``-12.345678``
    (no exponent, no separators). A float is accepted as ``to_money`` accepts it (deprecated).
    Returns the canonical Decimal (``parse_money("0.10") == Decimal("0.1")``)."""
    if isinstance(value, str):
        text = value.strip()
        if not _MONEY_TEXT.match(text):
            raise MoneyError("syntax", f"{name} must be a decimal amount like 12.345678, got {value!r}")
        d = Decimal(text)
    else:
        d = to_money(value, name=name)
    return money_from_micros(_micros_of(d, name))


def exact_money(value: Any, *, name: str = "amount") -> Decimal:
    """``to_money(value)`` that must ALSO be exact to 6 decimal places and in range — but keeps the
    value's own scale (``exact_money("0.10") == Decimal("0.10")``, sent as ``"0.10"``). Used where
    the library itself sends a price it was given (the meter). Raises MoneyError."""
    d = to_money(value, name=name)
    _micros_of(d, name)
    return d


def money_to_micros(value: Any, *, name: str = "amount") -> int:
    """``parse_money(value)`` as an integer number of micro-units."""
    return _micros_of(parse_money(value, name=name), name)


def money_from_micros(micros: int) -> Decimal:
    """The amount of ``micros`` micro-units (exact). Raises MoneyError out of range."""
    if isinstance(micros, bool) or not isinstance(micros, int):
        raise MoneyError("type", f"micro-units must be an int, got {type(micros).__name__}")
    if abs(micros) > MAX_MONEY_MICROS:
        raise MoneyError("range", f"{micros} micro-units is out of range (max {MAX_MONEY_MICROS})")
    return Decimal(_format_micros(micros))


def _format_micros(micros: int) -> str:
    whole, frac = divmod(abs(micros), _MICROS_PER_UNIT)
    text = str(whole)
    if frac:
        text += "." + f"{frac:06d}".rstrip("0")
    return ("-" + text) if micros < 0 else text


def format_money(value: Any) -> str:
    """Canonical text of an amount: no exponent, no trailing fractional zeros, no ``-0``
    (``"0.3"``, ``"-1.666667"``, ``"100000000.000001"``, ``"5"``). Same text as the Go
    library's ``Money.String()``. Accepts any exact amount (``to_money``)."""
    d = to_money(value)
    if d == 0:
        return "0"
    text = format(d, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text


def _div_round_up(numerator: int, denominator: int) -> int:
    """numerator / denominator rounded ROUND_UP to an integer (denominator > 0): any nonzero
    remainder moves the quotient one AWAY from zero (7/2 -> 4, -7/2 -> -4, 6/2 -> 3) — the
    integer form of ``Decimal.quantize(..., rounding=ROUND_UP)``."""
    q, r = divmod(abs(numerator), denominator)
    if r:
        q += 1
    return -q if numerator < 0 else q


def round_money(value: Any, *, name: str = "amount") -> Decimal:
    """ROUND_UP (away from zero) to 6 places — only when the value has more than 6
    (``Decimal("0.16")`` stays ``Decimal("0.16")``; ``Decimal("0.0000011")`` becomes
    ``Decimal("0.000002")``). Use it where a cost is COMPUTED, nowhere else."""
    d = to_money(value, name=name)
    if d.as_tuple().exponent >= -MONEY_PLACES:
        return d
    with localcontext() as ctx:
        ctx.prec = max(60, len(d.as_tuple().digits) + 10)
        q = d.quantize(MONEY_QUANTUM, rounding=MONEY_ROUNDING)
    # An exact value written with trailing zeros (e.g. "0.1600000") is NOT moved: rounding happens only when the value
    # itself has more than 6 places — so its scale is kept too.
    return d if q == d else q


def _duration_micros(duration: Any) -> int:
    if isinstance(duration, timedelta):
        us = (duration.days * 86400 + duration.seconds) * 1_000_000 + duration.microseconds
    elif isinstance(duration, bool) or isinstance(duration, float):
        raise MoneyError("type", "duration must be a timedelta or seconds as int / Decimal / str "
                                 "(a float time is not exact)")
    elif isinstance(duration, int):
        us = duration * 1_000_000
    elif isinstance(duration, (Decimal, str)):
        us = _micros_of(to_money(duration, name="duration seconds"), "duration seconds")
    else:
        raise MoneyError("type", f"duration must be a timedelta or seconds, got {type(duration).__name__}")
    if us < 0:
        raise MoneyError("range", "duration must not be negative")
    return us


def cost_for(rate: Any, duration: Any) -> Decimal:
    """The cost of running at hourly ``rate`` for ``duration`` (a ``timedelta``, or seconds as
    int / Decimal / str with at most 6 fractional digits).

    ``rate × seconds / 3600`` (multiply, then divide), rounded ROUND_UP — away from zero — to 6
    places, computed with integers so the result is exact (no float, no intermediate rounding): a
    genuine remainder beyond the 6th place adds at most one micro-unit; an exact result is never
    changed. ``rate`` is converted with ``to_money`` (a float is deprecated). The same rule as the
    billing service and the Go library's ``billing.CostForDuration``.

    Derive, do not accumulate: the running cost at a heartbeat is
    ``cost_for(rate, now - started_at)``, not the sum of per-beat costs (each per-beat cost is
    rounded on its own, so a sum can exceed the lifetime cost by up to one micro-unit per beat)."""
    r = to_money(rate, name="rate")
    sign, digits, exponent = r.as_tuple()
    coefficient = int("".join(map(str, digits))) if digits else 0
    if sign:
        coefficient = -coefficient
    us = _duration_micros(duration)
    # rate = coefficient × 10^exponent per hour; duration = us × 10^-6 s.
    # cost in micro-units = coefficient × 10^exponent × us / 3600   (the 10^-6 and 10^6 cancel)
    numerator = coefficient * us
    denominator = _SECONDS_PER_HOUR
    if exponent >= 0:
        numerator *= 10 ** exponent
    else:
        denominator *= 10 ** (-exponent)
    return money_from_micros(_div_round_up(numerator, denominator))


def config_money(raw: Any, *, where: str) -> Decimal:
    """A money value read from ``quota-config.json`` (a JSON number arrives as a float — that
    is not a deprecated call, so no warning). Exact or refused: more than 6 fractional digits,
    or a JSON number with more than 15 significant digits (a double cannot carry it exactly —
    write it as a string), is a MoneyError naming ``where``."""
    if isinstance(raw, bool):
        raise MoneyError("type", f"{where} must be a number, got {raw!r}")
    if isinstance(raw, float):
        d = _float_text(raw, where)
        if len(d.as_tuple().digits) > 15:
            raise MoneyError("precision", f"{where}={raw!r} has more significant digits than a JSON "
                                          "number carries exactly — write it as a string")
    else:
        try:
            d = to_money(raw, name=where)
        except MoneyError:
            raise MoneyError("syntax", f"{where}={raw!r} is not a number")
    try:
        _micros_of(d, where)
    except MoneyError as e:
        raise MoneyError(e.kind, f"{where}={raw!r}: {e}")
    return d


__all__ = [
    "MONEY_PLACES",
    "MONEY_QUANTUM",
    "MONEY_ROUNDING",
    "MAX_MONEY_MICROS",
    "MoneyError",
    "MoneyInput",
    "to_money",
    "money_text",
    "parse_money",
    "exact_money",
    "money_to_micros",
    "money_from_micros",
    "format_money",
    "round_money",
    "cost_for",
    "config_money",
]
