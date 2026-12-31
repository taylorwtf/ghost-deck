"""Shared stdlib-only numeric and CLI validation helpers for deck/lab modules.

Rejects NaN, +/-Inf, booleans, and out-of-domain numeric inputs at package and
CLI boundaries without any external dependencies (OFFLINE-FIRST invariant).
"""
from __future__ import annotations

import argparse
import math
from typing import Any, Callable, Optional


_MAX_INT_REPR_BITS = 256


def _format_invalid_value(value: Any, *, max_len: int = 80) -> str:
    """Return a bounded, safe string representation of an invalid numeric input.

    Summarizes huge integers by sign and bit length without invoking
    ``int.__repr__`` so values exceeding ``sys.get_int_max_str_digits()``
    never trigger a secondary ``ValueError`` during error formatting.
    """
    if isinstance(value, int) and not isinstance(value, bool):
        bits = value.bit_length()
        if bits > _MAX_INT_REPR_BITS:
            sign = "-" if value < 0 else ""
            return f"<{sign}{type(value).__name__} ({bits} bits)>"
        return repr(value)
    try:
        rendered = repr(value)
    except Exception:
        return f"<{type(value).__name__}>"
    if len(rendered) > max_len:
        return f"{rendered[: max_len - 3]}..."
    return rendered


def parse_finite_float(value: Any, *, allow_str: bool = False) -> Optional[float]:
    """Parse ``value`` as a finite float, or return ``None`` if invalid.

    Always rejects ``None``, ``bool``, ``NaN``, ``+/-Inf``, and oversized
    integers that overflow float conversion. By default only accepts numeric
    ``int``/``float`` inputs (strict JSON number semantics); set
    ``allow_str=True`` to also parse numeric strings.
    """
    if value is None or isinstance(value, bool):
        return None
    if not allow_str and not isinstance(value, (int, float)):
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(parsed):
        return None
    return parsed


def require_finite_float(value: Any, name: str = "value") -> float:
    """Validate and return a finite, non-boolean float, or raise ``ValueError``."""
    if isinstance(value, bool):
        raise ValueError(f"Invalid {name}: boolean value {value!r} is not allowed")
    try:
        fval = float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(
            f"Invalid {name}: expected finite float, got {_format_invalid_value(value)}"
        ) from exc
    if not math.isfinite(fval):
        raise ValueError(
            f"Invalid {name}: non-finite float {_format_invalid_value(value)} is not allowed"
        )
    return fval


def require_positive_float(value: Any, name: str = "value") -> float:
    """Validate and return a finite, non-boolean float strictly greater than 0.0."""
    fval = require_finite_float(value, name)
    if fval <= 0.0:
        raise ValueError(
            f"Invalid {name}: must be > 0, got {_format_invalid_value(value)}"
        )
    return fval


def require_non_negative_float(value: Any, name: str = "value") -> float:
    """Validate and return a finite, non-boolean float >= 0.0."""
    fval = require_finite_float(value, name)
    if fval < 0.0:
        raise ValueError(
            f"Invalid {name}: must be >= 0, got {_format_invalid_value(value)}"
        )
    return fval


def require_bounded_float(
    value: Any,
    name: str = "value",
    *,
    min_value: Optional[float] = None,
    max_value: Optional[float] = None,
    clamp: bool = False,
) -> float:
    """Validate a finite, non-boolean float against optional [min_value, max_value] bounds.

    When ``clamp=True``, valid finite values outside the bounds are clamped to
    ``[min_value, max_value]`` while non-finite or boolean inputs still raise
    ``ValueError``. When ``clamp=False``, out-of-bounds values raise ``ValueError``.
    """
    fval = require_finite_float(value, name)
    if min_value is not None and max_value is not None and min_value > max_value:
        raise ValueError(
            f"Invalid bounds for {name}: min_value ({min_value}) > max_value ({max_value})"
        )
    if clamp:
        if min_value is not None and fval < min_value:
            fval = float(min_value)
        if max_value is not None and fval > max_value:
            fval = float(max_value)
        return fval
    if min_value is not None and fval < min_value:
        raise ValueError(
            f"Invalid {name}: must be >= {min_value}, got {_format_invalid_value(value)}"
        )
    if max_value is not None and fval > max_value:
        raise ValueError(
            f"Invalid {name}: must be <= {max_value}, got {_format_invalid_value(value)}"
        )
    return fval


def require_int(
    value: Any,
    name: str = "value",
    *,
    min_value: Optional[int] = None,
    max_value: Optional[int] = None,
    clamp: bool = False,
) -> int:
    """Validate and return a non-boolean integer, rejecting booleans and floats."""
    if isinstance(value, bool):
        raise ValueError(f"Invalid {name}: boolean value {value!r} is not allowed")
    if isinstance(value, float):
        raise ValueError(f"Invalid {name}: expected integer, got float {value!r}")
    if isinstance(value, int):
        ival = value
    else:
        try:
            ival = int(value)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"Invalid {name}: expected integer, got {value!r}") from exc
    if min_value is not None and max_value is not None and min_value > max_value:
        raise ValueError(
            f"Invalid bounds for {name}: min_value ({min_value}) > max_value ({max_value})"
        )
    if clamp:
        if min_value is not None and ival < min_value:
            ival = min_value
        if max_value is not None and ival > max_value:
            ival = max_value
        return ival
    if min_value is not None and ival < min_value:
        raise ValueError(f"Invalid {name}: must be >= {min_value}, got {value!r}")
    if max_value is not None and ival > max_value:
        raise ValueError(f"Invalid {name}: must be <= {max_value}, got {value!r}")
    return ival


def argparse_finite_float(raw: str) -> float:
    """argparse ``type=`` converter accepting any finite float."""
    try:
        return require_finite_float(raw, "value")
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from exc


def argparse_positive_float(raw: str) -> float:
    """argparse ``type=`` converter accepting only finite floats > 0.0."""
    try:
        return require_positive_float(raw, "value")
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from exc


def argparse_non_negative_float(raw: str) -> float:
    """argparse ``type=`` converter accepting only finite floats >= 0.0."""
    try:
        return require_non_negative_float(raw, "value")
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from exc


def argparse_bounded_float(
    *,
    min_value: Optional[float] = None,
    max_value: Optional[float] = None,
    name: str = "value",
) -> Callable[[str], float]:
    """Return an argparse ``type=`` converter enforcing finite [min_value, max_value] bounds."""

    def _convert(raw: str) -> float:
        try:
            return require_bounded_float(
                raw,
                name,
                min_value=min_value,
                max_value=max_value,
                clamp=False,
            )
        except ValueError as exc:
            raise argparse.ArgumentTypeError(str(exc)) from exc

    return _convert


def argparse_int(
    *,
    min_value: Optional[int] = None,
    max_value: Optional[int] = None,
    name: str = "value",
) -> Callable[[str], int]:
    """Return an argparse ``type=`` converter enforcing integer [min_value, max_value] bounds."""

    def _convert(raw: str) -> int:
        try:
            return require_int(
                raw,
                name,
                min_value=min_value,
                max_value=max_value,
                clamp=False,
            )
        except ValueError as exc:
            raise argparse.ArgumentTypeError(str(exc)) from exc

    return _convert


__all__ = [
    "argparse_bounded_float",
    "argparse_finite_float",
    "argparse_int",
    "argparse_non_negative_float",
    "argparse_positive_float",
    "parse_finite_float",
    "require_bounded_float",
    "require_finite_float",
    "require_int",
    "require_non_negative_float",
    "require_positive_float",
]
