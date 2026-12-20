"""Atomberg W2 local protocol. Settings offsets verified on a real W2.

No credentials, cloud requests, remote shells or third-party packages are used.
Unmapped telemetry is deliberately not presented as a named measurement.
"""
from __future__ import annotations

from dataclasses import dataclass
import json
import math
import re

COMMAND_PORT = 5600
STATE_PORT = 5625
MODES = {
    0: "RO + UV",
    1: "Adaptive",
    2: "TasteTune 50–100 ppm",
    3: "TasteTune 75–125 ppm",
    4: "TasteTune 100–150 ppm",
    10: "Vacay",
}
FALLBACK_MODES = {key: MODES[key] for key in (0, 2, 3, 4)}
SETTING_FIELDS = {
    "mode": 17,
    "fallback_mode": 28,
    "idle_sleep": 30,
    "tds_threshold": 32,
    "sleep_mode": 53,
    "start_utc": 54,
    "stop_utc": 55,
}
SLEEP_KEYS = ("sleep_mode", "start_utc", "stop_utc")
# A status ends with "END". Some W2 firmware omits everything from field 52 on,
# the daily sleep schedule included; the other settings and counters come first.
MIN_FIELDS = 53
SLEEP_SCHEDULE_FIELDS = 57
# Capacities recovered from the W2 app's filter-life calculation. These are
# remaining-capacity estimates; replacement history and flow-based smoothing
# are separate app inputs, not part of the local status record.
FILTER_LIFE = {
    "pre_filter_life": ("Pre-filter life", 25000),
    "sediment_filter_life": ("Inline sediment filter life", 25000),
    "pre_carbon_filter_life": ("Pre-carbon filter life", 25000),
    "ro_membrane_life": ("RO membrane life", 12500),
    "uf_membrane_life": ("UF membrane life", 12000),
    "uv_lamp_life": ("UV lamp life", 21600000),
    "pump_life": ("Pump life", 7200000),
    "alkaliser_life": ("Alkaliser life", 12500),
}
OPTIONAL_COUNTER_FIELDS = (19, 24, 25, 26, 27, 40, 44)


def normalize_device_id(value: str) -> str:
    value = value.lower().replace(":", "").replace("-", "")
    if not re.fullmatch(r"[0-9a-f]{12}", value):
        raise ValueError("Invalid Atomberg device ID")
    return value


@dataclass(frozen=True)
class State:
    device_id: str
    fields: tuple[str, ...]

    def counter(self, index: int) -> float | None:
        """Reject invalid optional analytics without losing the device controls."""
        try:
            value = float(self.fields[index])
        except (IndexError, ValueError, TypeError):
            return None
        return value if math.isfinite(value) and 0 <= value <= 1e12 else None

    @property
    def lifetime_water(self) -> float | None:
        value = self.counter(19)
        return None if value is None else value / 1000

    @property
    def water_saved(self) -> float | None:
        ro, uf = self.counter(24), self.counter(25)
        return None if ro is None or uf is None else (ro * 1.5 + uf * 3) / 1000

    @property
    def runtime(self) -> float | None:
        value = self.counter(26)
        return None if value is None else value / 3600

    def filter_life(self, key: str) -> int | None:
        """Remaining original-filter capacity, rounded up as in the app.

        The app switches to the scaled counters after 100 scaled litres.
        An invalid scaled counter must stay unknown, not select the fallback.
        See docs/filter-life.md for the app's additional history/flow inputs.
        """
        capacity = FILTER_LIFE[key][1]
        if key in ("pre_filter_life", "sediment_filter_life", "pre_carbon_filter_life",
                   "ro_membrane_life"):
            scaled = self.counter(40)
            if scaled is None:
                return None
            if scaled > 100000:
                value = self.counter(44) if key == "ro_membrane_life" else scaled
            elif key == "ro_membrane_life":
                value = self.counter(24)
            else:
                ro, uf = self.counter(24), self.counter(25)
                value = None if ro is None or uf is None else 2 * ro + uf
        else:
            index = {"uf_membrane_life": 25, "uv_lamp_life": 26,
                     "pump_life": 27, "alkaliser_life": 19}[key]
            value = self.counter(index)
        if value is None:
            return None
        if key not in ("uv_lamp_life", "pump_life"):
            value /= 1000
        return max(0, min(100, math.ceil((1 - value / capacity) * 100)))

    @property
    def has_sleep_schedule(self) -> bool:
        """Whether this firmware reports the daily sleep schedule."""
        return len(self.fields) >= SLEEP_SCHEDULE_FIELDS

    @property
    def settings(self) -> dict[str, int]:
        return {key: int(self.fields[index]) for key, index in SETTING_FIELDS.items()
                if self.has_sleep_schedule or key not in SLEEP_KEYS}

    def matches(self, expected: dict[str, int]) -> bool:
        actual = self.settings
        return all(
            key in actual and (
                actual[key] % 86400 == value % 86400
                if key in ("start_utc", "stop_utc") else actual[key] == value)
            for key, value in expected.items()
        )


def decode_message(data: bytes) -> tuple[str, State | None] | None:
    """Decode a W2 beacon or a complete status; reject fan and error messages."""
    if not data or len(data) > 8192:
        return None
    try:
        text = data.decode("ascii").strip()
        if re.fullmatch(r"[0-9a-fA-F]{12}_W2", text):
            return normalize_device_id(text[:12]), None
        message = json.loads(bytes.fromhex(text))
        if not isinstance(message, dict):
            return None
        device_id = normalize_device_id(message["device_id"])
        fields = tuple(message["state_string"].split(","))
        if len(fields) < MIN_FIELDS or fields[2] != "W2" or fields[-1] != "END":
            return None
        for index, value in enumerate(fields[:-1]):
            # Optional counters are validated independently by counter().
            # A bad analytics value must not take the working controls offline.
            if index in (1, 2, *OPTIONAL_COUNTER_FIELDS):
                continue
            if not math.isfinite(float(value)):
                return None
        state = State(device_id, fields)
        settings = state.settings
        # Validate settings independently of the command's one-key restriction.
        for key in ("mode", "fallback_mode", "idle_sleep", "tds_threshold"):
            validate_command({key: settings[key]})
        if state.has_sleep_schedule:
            validate_command({key: settings[key] for key in SLEEP_KEYS}
                             if settings["sleep_mode"] else {"sleep_mode": 0})
            if not all(0 <= settings[k] <= 0xFFFFFFFF for k in ("start_utc", "stop_utc")):
                return None
        return device_id, state
    except (ValueError, TypeError, KeyError, AttributeError, UnicodeError):
        return None


def validate_command(command: dict) -> dict[str, int]:
    """Only documented settings; never allow reset, calibration or raw commands."""
    if not isinstance(command, dict) or not command:
        raise ValueError("A setting is required")
    if any(type(value) is not int for value in command.values()):
        raise ValueError("Setting values must be integers")
    if set(command) == {"read"} and command["read"] == 1:
        return dict(command)
    if "sleep_mode" in command:
        enabled = command["sleep_mode"]
        keys = {"sleep_mode", "start_utc", "stop_utc"} if enabled == 1 else {"sleep_mode"}
        if enabled not in (0, 1) or set(command) != keys:
            raise ValueError("An enabled sleep window requires both start and stop times")
        if any(not 0 <= command[key] <= 0xFFFFFFFF for key in keys - {"sleep_mode"}):
            raise ValueError("Sleep times must be valid epoch seconds")
        return dict(command)
    if len(command) != 1:
        raise ValueError("The purifier accepts one setting at a time")
    key, value = next(iter(command.items()))
    valid = ((key == "mode" and value in MODES)
             or (key == "fallback_mode" and value in FALLBACK_MODES)
             or (key == "idle_sleep" and value in (0, 1))
             or (key == "tds_threshold" and 100 <= value <= 300))
    if not valid:
        raise ValueError("Unsupported setting or value")
    return dict(command)
