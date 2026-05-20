"""Formatting helpers for instrument values."""

from __future__ import annotations


def format_voltage(value: float | None) -> str:
    """Return a compact voltage display string."""
    if value is None:
        return "-- V"
    return f"{value:.6f} V"


def format_current(value: float | None) -> str:
    """Format current with automatic SI units."""
    if value is None:
        return "-- A"

    abs_value = abs(value)
    if abs_value == 0:
        return "0 A"
    if abs_value >= 1:
        return f"{value:.6g} A"
    if abs_value >= 1e-3:
        return f"{value * 1e3:.6g} mA"
    if abs_value >= 1e-6:
        return f"{value * 1e6:.6g} µA"
    if abs_value >= 1e-9:
        return f"{value * 1e9:.6g} nA"
    return f"{value * 1e12:.6g} pA"


def format_bool_state(value: bool, on_text: str = "ON", off_text: str = "OFF") -> str:
    return on_text if value else off_text
