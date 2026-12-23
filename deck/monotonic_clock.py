#!/usr/bin/env python3
"""Stdlib-only monotonic clock helpers for daemon cadence, intervals, and cooldowns."""

import time


def compute_cadence_sleep(
    start_mono,
    cadence_s,
    min_sleep_s=1.0,
    max_sleep_s=None,
    now_mono=None,
):
    """Return a bounded loop sleep duration in [min_sleep_s, max_sleep_s].

    When ``max_sleep_s`` is omitted, the upper bound defaults to
    ``max(min_sleep_s, cadence_s)`` so loop sleeps never exceed the configured
    cadence even if inputs are skewed.
    """
    now = time.monotonic() if now_mono is None else float(now_mono)
    min_s = float(min_sleep_s)
    cad_s = float(cadence_s)
    max_s = max(min_s, cad_s) if max_sleep_s is None else max(min_s, float(max_sleep_s))
    elapsed = now - float(start_mono)
    remaining = cad_s - elapsed
    if remaining < min_s:
        return min_s
    if remaining > max_s:
        return max_s
    return remaining


def interval_due(last_mono, interval_s, now_mono=None):
    """Return True when ``last_mono`` is None or at least ``interval_s`` has elapsed."""
    if last_mono is None:
        return True
    now = time.monotonic() if now_mono is None else float(now_mono)
    return (now - float(last_mono)) >= float(interval_s)


def cooldown_allow(store, key, cool_s, now_mono=None):
    """Allow an event for ``key`` if absent from ``store`` or past ``cool_s``.

    Checks explicit key membership before comparing elapsed monotonic time so
    low device uptime (``time.monotonic() < cool_s``) never suppresses a first
    event.
    """
    now = time.monotonic() if now_mono is None else float(now_mono)
    if key in store and store[key] is not None:
        if (now - float(store[key])) < float(cool_s):
            return False
    store[key] = now
    return True
