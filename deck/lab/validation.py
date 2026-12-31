"""Shared stdlib-only numeric and CLI validation helpers for deck/lab modules.

Rejects NaN, +/-Inf, booleans, and out-of-domain numeric inputs at package and
CLI boundaries without any external dependencies (OFFLINE-FIRST invariant).
"""
from __future__ import annotations

import argparse
import math
from typing import Any, Callable, Optional


def parse_finite_float(value: Any, *, allow_str: bool = False) -> Optional[float]:
    """Parse ``value`` as a finite float, or return ``None`` if invalid.

    Always rejects ``None``, ``bool``, ``NaN``, and ``+/-Inf``. By default only
    accepts numeric ``int``/``float`` inputs (strict JSON number semantics);
    set ``allow_str=True`` to also parse numeric strings.
    """
    if value is None or isinstance(value, bool):
        return None
    if not allow_str and not isinstance(value, (int, float)):
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(parsed):
        return None
    return parsed


def parse_non_negative_float(value: Any, *, allow_str: bool = False) -> Optional[float]:
    """Parse ``value`` as a finite float >= 0.0, or return ``None`` if invalid.

    Always rejects ``None``, ``bool``, ``NaN``, ``+/-Inf``, and values < 0.0.
    By default only accepts numeric ``int``/``float`` inputs (strict JSON
    number semantics); set ``allow_str=True`` to also parse numeric strings.
    """
    parsed = parse_finite_float(value, allow_str=allow_str)
    if parsed is None or parsed < 0.0:
        return None
    return 0.0 if parsed == 0.0 else parsed


def require_finite_float(value: Any, name: str = "value") -> float:
    """Validate and return a finite, non-boolean float, or raise ``ValueError``."""
    if isinstance(value, bool):
        raise ValueError(f"Invalid {name}: boolean value {value!r} is not allowed")
    try:
        fval = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"Invalid {name}: expected finite float, got {value!r}") from exc
    if not math.isfinite(fval):
        raise ValueError(f"Invalid {name}: non-finite float {value!r} is not allowed")
    return fval


def require_positive_float(value: Any, name: str = "value") -> float:
    """Validate and return a finite, non-boolean float strictly greater than 0.0."""
    fval = require_finite_float(value, name)
    if fval <= 0.0:
        raise ValueError(f"Invalid {name}: must be > 0, got {value!r}")
    return fval


def require_non_negative_float(value: Any, name: str = "value") -> float:
    """Validate and return a finite, non-boolean float >= 0.0."""
    fval = require_finite_float(value, name)
    if fval < 0.0:
        raise ValueError(f"Invalid {name}: must be >= 0, got {value!r}")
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
        raise ValueError(f"Invalid {name}: must be >= {min_value}, got {value!r}")
    if max_value is not None and fval > max_value:
        raise ValueError(f"Invalid {name}: must be <= {max_value}, got {value!r}")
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
    "parse_non_negative_float",
    "require_bounded_float",
    "require_finite_float",
    "require_int",
    "require_non_negative_float",
    "require_positive_float",
]
