"""Application identity and shared paths."""

from __future__ import annotations

from pathlib import Path

ORG_NAME = "Local Instrument Control"
APP_NAME = "Keithley 2400 Multi SourceMeter Control"
APP_USER_MODEL_ID = "local.instrumentcontrol.keithley2400panel"

PROJECT_ROOT = Path(__file__).resolve().parents[1]
APP_ICON_PATH = PROJECT_ROOT / "assets" / "keithley2400_icon.svg"
