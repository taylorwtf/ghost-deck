"""Shared offline brownout, USB rail, battery health, and thermal safety monitor.

Centralizes safety trip evaluation across Stage 1 ``probe.py``, Stage 2
``profiles.py``, and ``battery_guard.py`` using Python 3 standard library
modules only.

Guardrails:
  - ZERO-MOCK: Never fabricates missing voltage, temperature, USB, or health
    readings. Missing or unreadable sysfs attributes remain ``None`` and do not
    trigger false trips.
  - OFFLINE-FIRST: Standard library only, zero external network calls.
  - SELF-HEALING: Cleanly handles malformed or partial telemetry mappings.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any, Dict, List, Mapping, Optional, Tuple

DEFAULT_FAULT_HEALTH_TOKENS: Tuple[str, ...] = (
    "overheat",
    "dead",
    "over voltage",
    "overvoltage",
    "unspec failure",
    "cold",
    "watchdog timer expire",
    "safety timer expire",
    "over current",
    "overcurrent",
)

REASON_UNDERVOLTAGE = "undervoltage"
REASON_VOLTAGE_SAG = "voltage_sag"
REASON_USB_RAIL_COLLAPSE = "usb_rail_collapse"
REASON_BATTERY_HEALTH_FAULT = "battery_health_fault"
REASON_BATTERY_OVERTEMP = "battery_overtemp"
REASON_SOC_OVERTEMP = "soc_overtemp"

BROWNOUT_REASONS = frozenset(
    (
        REASON_UNDERVOLTAGE,
        REASON_VOLTAGE_SAG,
        REASON_USB_RAIL_COLLAPSE,
    )
)
THERMAL_REASONS = frozenset(
    (
        REASON_BATTERY_OVERTEMP,
        REASON_SOC_OVERTEMP,
    )
)
BATTERY_PAUSE_REASONS = frozenset(
    (
        REASON_BATTERY_OVERTEMP,
        REASON_BATTERY_HEALTH_FAULT,
    )
)


def _parse_optional_float(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(parsed):
        return None
    return parsed


def _parse_optional_bool(value: Any) -> Optional[bool]:
    if isinstance(value, bool):
        return value
    if isinstance(value, int):
        if value == 1:
            return True
        if value == 0:
            return False
        return None
    if isinstance(value, str):
        token = value.strip().lower()
        if token in ("1", "true", "yes", "on"):
            return True
        if token in ("0", "false", "no", "off"):
            return False
    return None


def _parse_voltage_mv(supply: Optional[Mapping[str, Any]]) -> Optional[float]:
    if not isinstance(supply, Mapping):
        return None
    direct = _parse_optional_float(supply.get("voltage_mv"))
    if direct is not None:
        return round(direct, 2)
    raw_uv = _parse_optional_float(supply.get("voltage_now"))
    if raw_uv is not None:
        return round(raw_uv / 1000.0, 2)
    return None


def _parse_battery_temp_c(battery: Optional[Mapping[str, Any]]) -> Optional[float]:
    if not isinstance(battery, Mapping):
        return None
    direct = _parse_optional_float(battery.get("battery_temp_c"))
    if direct is not None:
        return round(direct, 1)
    raw_deci_c = _parse_optional_float(battery.get("temp"))
    if raw_deci_c is not None:
        return round(raw_deci_c / 10.0, 1)
    return None


def _parse_health_token(battery: Optional[Mapping[str, Any]]) -> Optional[str]:
    if not isinstance(battery, Mapping):
        return None
    raw = battery.get("health")
    if isinstance(raw, str):
        cleaned = raw.strip()
        return cleaned if cleaned else None
    return None


def _validate_finite(value: float, name: str) -> float:
    num = float(value)
    if not math.isfinite(num):
        raise ValueError(f"{name} must be a finite number")
    return num


@dataclass(frozen=True)
class SafetyThresholds:
    """Configurable brownout, USB rail, battery health, and thermal limits."""

    voltage_floor_mv: float = 3450.0
    voltage_sag_delta_mv: float = 250.0
    voltage_sag_samples: int = 2
    usb_voltage_floor_mv: float = 4400.0
    battery_temp_max_c: float = 45.0
    soc_temp_max_c: float = 75.0
    fault_health_tokens: Tuple[str, ...] = DEFAULT_FAULT_HEALTH_TOKENS

    def __post_init__(self) -> None:
        _validate_finite(self.voltage_floor_mv, "voltage_floor_mv")
        delta = _validate_finite(self.voltage_sag_delta_mv, "voltage_sag_delta_mv")
        if delta <= 0:
            raise ValueError("voltage_sag_delta_mv must be > 0")
        if (
            isinstance(self.voltage_sag_samples, bool)
            or not isinstance(self.voltage_sag_samples, int)
            or self.voltage_sag_samples < 1
        ):
            raise ValueError("voltage_sag_samples must be an integer >= 1")
        _validate_finite(self.usb_voltage_floor_mv, "usb_voltage_floor_mv")
        _validate_finite(self.battery_temp_max_c, "battery_temp_max_c")
        _validate_finite(self.soc_temp_max_c, "soc_temp_max_c")


@dataclass(frozen=True)
class SafetyEvaluation:
    """Result of evaluating a single telemetry sample against ``SafetyThresholds``."""

    tripped: bool
    reasons: Tuple[str, ...]
    primary_reason: Optional[str]
    brownout_tripped: bool
    thermal_tripped: bool
    battery_fault_tripped: bool
    voltage_mv: Optional[float]
    dv_drop_mv: Optional[float]
    consecutive_sag_samples: int
    battery_temp_c: Optional[float]
    soc_temp_c: Optional[float]
    battery_health: Optional[str]
    usb_online: Optional[bool]
    usb_present: Optional[bool]
    usb_voltage_mv: Optional[float]
    details: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "tripped": self.tripped,
            "reasons": list(self.reasons),
            "primary_reason": self.primary_reason,
            "brownout_tripped": self.brownout_tripped,
            "thermal_tripped": self.thermal_tripped,
            "battery_fault_tripped": self.battery_fault_tripped,
            "voltage_mv": self.voltage_mv,
            "dv_drop_mv": self.dv_drop_mv,
            "consecutive_sag_samples": self.consecutive_sag_samples,
            "battery_temp_c": self.battery_temp_c,
            "soc_temp_c": self.soc_temp_c,
            "battery_health": self.battery_health,
            "usb_online": self.usb_online,
            "usb_present": self.usb_present,
            "usb_voltage_mv": self.usb_voltage_mv,
            "details": dict(self.details),
        }


class SafetyMonitor:
    """Stateful safety evaluator tracking voltage sag, USB collapse, health, and thermals."""

    def __init__(self, thresholds: Optional[SafetyThresholds] = None) -> None:
        self.thresholds = thresholds if thresholds is not None else SafetyThresholds()
        self._fault_tokens = frozenset(
            tok.strip().lower()
            for tok in self.thresholds.fault_health_tokens
            if isinstance(tok, str) and tok.strip()
        )
        self.reset()

    def reset(self) -> None:
        """Reset tracked sample history and aggregate counters."""
        self._prev_voltage_mv: Optional[float] = None
        self._consecutive_sag_samples: int = 0
        self._prev_usb_online: Optional[bool] = None

        self.sample_count: int = 0
        self.min_voltage_mv: Optional[float] = None
        self.max_dv_drop_mv: Optional[float] = None
        self.usb_rail_collapse_count: int = 0
        self.brownout_event_count: int = 0
        self.thermal_event_count: int = 0
        self.health_fault_event_count: int = 0
        self.trip_event_count: int = 0

    def evaluate(
        self,
        *,
        battery: Optional[Mapping[str, Any]] = None,
        usb: Optional[Mapping[str, Any]] = None,
        max_temp_c: Optional[float] = None,
        telemetry: Optional[Mapping[str, Any]] = None,
    ) -> SafetyEvaluation:
        """Evaluate one measured telemetry snapshot and update running statistics."""
        if isinstance(telemetry, Mapping):
            if battery is None:
                raw_bat = telemetry.get("battery")
                if isinstance(raw_bat, Mapping):
                    battery = raw_bat
            if usb is None:
                raw_usb = telemetry.get("usb")
                if isinstance(raw_usb, Mapping):
                    usb = raw_usb
            if max_temp_c is None:
                max_temp_c = telemetry.get("max_temp_c")

        voltage_mv = _parse_voltage_mv(battery)
        battery_temp_c = _parse_battery_temp_c(battery)
        battery_health = _parse_health_token(battery)
        soc_temp_c = _parse_optional_float(max_temp_c)
        if soc_temp_c is not None:
            soc_temp_c = round(soc_temp_c, 1)

        usb_online = (
            _parse_optional_bool(usb.get("online"))
            if isinstance(usb, Mapping)
            else None
        )
        usb_present = (
            _parse_optional_bool(usb.get("present"))
            if isinstance(usb, Mapping)
            else None
        )
        usb_voltage_mv = _parse_voltage_mv(usb)

        reasons: List[str] = []
        details: Dict[str, Any] = {}

        # 1. Battery undervoltage floor
        if (
            voltage_mv is not None
            and voltage_mv <= self.thresholds.voltage_floor_mv
        ):
            reasons.append(REASON_UNDERVOLTAGE)
            details[REASON_UNDERVOLTAGE] = {
                "voltage_mv": voltage_mv,
                "floor_mv": self.thresholds.voltage_floor_mv,
            }

        # 2. Consecutive dV/dt voltage sag
        dv_drop_mv: Optional[float] = None
        if voltage_mv is not None:
            if self.min_voltage_mv is None or voltage_mv < self.min_voltage_mv:
                self.min_voltage_mv = voltage_mv
            if self._prev_voltage_mv is not None:
                dv_drop_mv = round(self._prev_voltage_mv - voltage_mv, 2)
                positive_drop = max(0.0, dv_drop_mv)
                if (
                    self.max_dv_drop_mv is None
                    or positive_drop > self.max_dv_drop_mv
                ):
                    self.max_dv_drop_mv = positive_drop
                if dv_drop_mv >= self.thresholds.voltage_sag_delta_mv:
                    self._consecutive_sag_samples += 1
                else:
                    self._consecutive_sag_samples = 0
                if (
                    self._consecutive_sag_samples
                    >= self.thresholds.voltage_sag_samples
                ):
                    reasons.append(REASON_VOLTAGE_SAG)
                    details[REASON_VOLTAGE_SAG] = {
                        "dv_drop_mv": dv_drop_mv,
                        "delta_threshold_mv": self.thresholds.voltage_sag_delta_mv,
                        "consecutive_samples": self._consecutive_sag_samples,
                        "required_samples": self.thresholds.voltage_sag_samples,
                    }
            self._prev_voltage_mv = voltage_mv
        else:
            # Missing reading: do not fabricate continuity across gaps
            self._prev_voltage_mv = None
            self._consecutive_sag_samples = 0

        # 3. USB rail collapse
        usb_collapse_cause: Optional[str] = None
        if self._prev_usb_online is True and usb_online is False:
            usb_collapse_cause = "online_dropped"
        elif usb_present is True and usb_online is False:
            usb_collapse_cause = "present_but_offline"
        elif (
            usb_voltage_mv is not None
            and (usb_online is True or usb_present is True)
            and usb_voltage_mv <= self.thresholds.usb_voltage_floor_mv
        ):
            usb_collapse_cause = "vbus_undervoltage"

        if usb_online is not None:
            self._prev_usb_online = usb_online

        if usb_collapse_cause is not None:
            reasons.append(REASON_USB_RAIL_COLLAPSE)
            details[REASON_USB_RAIL_COLLAPSE] = {
                "cause": usb_collapse_cause,
                "usb_online": usb_online,
                "usb_present": usb_present,
                "usb_voltage_mv": usb_voltage_mv,
                "usb_voltage_floor_mv": self.thresholds.usb_voltage_floor_mv,
            }

        # 4. Battery health fault
        if (
            battery_health is not None
            and battery_health.lower() in self._fault_tokens
        ):
            reasons.append(REASON_BATTERY_HEALTH_FAULT)
            details[REASON_BATTERY_HEALTH_FAULT] = {
                "health": battery_health,
            }

        # 5. Battery over-temperature
        if (
            battery_temp_c is not None
            and battery_temp_c >= self.thresholds.battery_temp_max_c
        ):
            reasons.append(REASON_BATTERY_OVERTEMP)
            details[REASON_BATTERY_OVERTEMP] = {
                "battery_temp_c": battery_temp_c,
                "max_c": self.thresholds.battery_temp_max_c,
            }

        # 6. SoC thermal limit
        if (
            soc_temp_c is not None
            and soc_temp_c >= self.thresholds.soc_temp_max_c
        ):
            reasons.append(REASON_SOC_OVERTEMP)
            details[REASON_SOC_OVERTEMP] = {
                "soc_temp_c": soc_temp_c,
                "max_c": self.thresholds.soc_temp_max_c,
            }

        reasons_tuple = tuple(reasons)
        tripped = bool(reasons_tuple)
        brownout_tripped = any(r in BROWNOUT_REASONS for r in reasons_tuple)
        thermal_tripped = any(r in THERMAL_REASONS for r in reasons_tuple)
        battery_fault_tripped = any(
            r in BATTERY_PAUSE_REASONS for r in reasons_tuple
        )

        self.sample_count += 1
        if REASON_USB_RAIL_COLLAPSE in reasons_tuple:
            self.usb_rail_collapse_count += 1
        if brownout_tripped:
            self.brownout_event_count += 1
        if thermal_tripped:
            self.thermal_event_count += 1
        if REASON_BATTERY_HEALTH_FAULT in reasons_tuple:
            self.health_fault_event_count += 1
        if tripped:
            self.trip_event_count += 1

        return SafetyEvaluation(
            tripped=tripped,
            reasons=reasons_tuple,
            primary_reason=reasons_tuple[0] if reasons_tuple else None,
            brownout_tripped=brownout_tripped,
            thermal_tripped=thermal_tripped,
            battery_fault_tripped=battery_fault_tripped,
            voltage_mv=voltage_mv,
            dv_drop_mv=dv_drop_mv,
            consecutive_sag_samples=self._consecutive_sag_samples,
            battery_temp_c=battery_temp_c,
            soc_temp_c=soc_temp_c,
            battery_health=battery_health,
            usb_online=usb_online,
            usb_present=usb_present,
            usb_voltage_mv=usb_voltage_mv,
            details=details,
        )

    def summary(self) -> Dict[str, Any]:
        """Return aggregate brownout, USB collapse, and thermal statistics."""
        return {
            "samples_evaluated": self.sample_count,
            "min_voltage_mv": self.min_voltage_mv,
            "max_dv_drop_mv": self.max_dv_drop_mv,
            "usb_rail_collapse_count": self.usb_rail_collapse_count,
            "brownout_event_count": self.brownout_event_count,
            "thermal_event_count": self.thermal_event_count,
            "health_fault_event_count": self.health_fault_event_count,
            "trip_event_count": self.trip_event_count,
        }


__all__ = [
    "BATTERY_PAUSE_REASONS",
    "BROWNOUT_REASONS",
    "DEFAULT_FAULT_HEALTH_TOKENS",
    "REASON_BATTERY_HEALTH_FAULT",
    "REASON_BATTERY_OVERTEMP",
    "REASON_SOC_OVERTEMP",
    "REASON_UNDERVOLTAGE",
    "REASON_USB_RAIL_COLLAPSE",
    "REASON_VOLTAGE_SAG",
    "THERMAL_REASONS",
    "SafetyEvaluation",
    "SafetyMonitor",
    "SafetyThresholds",
]
