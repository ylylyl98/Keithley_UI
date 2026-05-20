"""PyVISA backend for real Keithley 2400 SourceMeter instruments."""

from __future__ import annotations

import re
import threading
import time
from dataclasses import dataclass
from typing import Callable, Optional, Sequence

try:
    import pyvisa
    from pyvisa.errors import VisaIOError
except Exception as exc:  # pragma: no cover - exercised only without pyvisa installed.
    pyvisa = None  # type: ignore[assignment]
    VisaIOError = Exception  # type: ignore[assignment]
    _PYVISA_IMPORT_ERROR: Exception | None = exc
else:
    _PYVISA_IMPORT_ERROR = None


class KeithleyError(RuntimeError):
    """Controlled exception for instrument and VISA failures."""


NO_VISA_BACKEND_MESSAGE = (
    "PyVISA is installed, but no VISA backend was found. "
    "Please install NI-VISA or another compatible VISA backend."
)

NO_GPIB_RESOURCES_MESSAGE = (
    "No GPIB resources found. Check that the GPIB controller is connected, "
    "the Keithley 2400 is powered on, the GPIB address is correct, and NI-VISA "
    "or another VISA backend is installed."
)


class KeithleyCommands:
    """Centralized SCPI command strings for a Keithley 2400."""

    CLEAR_STATUS = "*CLS"
    IDN = "*IDN?"
    SOURCE_FUNCTION_VOLTAGE = ":SOUR:FUNC VOLT"
    SET_SOURCE_VOLTAGE = ":SOUR:VOLT {value:.12g}"
    QUERY_SOURCE_VOLTAGE = ":SOUR:VOLT?"
    SENSE_FUNCTION_CURRENT = ':SENS:FUNC "CURR"'
    SET_CURRENT_COMPLIANCE = ":SENS:CURR:PROT {value:.12g}"
    QUERY_CURRENT_COMPLIANCE = ":SENS:CURR:PROT?"
    FORMAT_VOLTAGE_CURRENT = ":FORM:ELEM VOLT,CURR"
    ARM_SOURCE_IMMEDIATE = ":ARM:SOUR IMM"
    ARM_COUNT_ONE = ":ARM:COUN 1"
    TRIGGER_SOURCE_IMMEDIATE = ":TRIG:SOUR IMM"
    TRIGGER_COUNT_ONE = ":TRIG:COUN 1"
    SOURCE_DELAY_ZERO = ":SOUR:DEL 0"
    OUTPUT_ON = ":OUTP ON"
    OUTPUT_OFF = ":OUTP OFF"
    READ = ":READ?"


@dataclass(frozen=True)
class KeithleyConnectionInfo:
    """Information discovered during connection."""

    resource_name: str
    identity: str
    source_voltage: Optional[float]
    compliance_current: Optional[float]


class Keithley2400Controller:
    """Thread-safe controller for one real Keithley 2400 VISA session."""

    def __init__(
        self,
        *,
        timeout_ms: int = 5000,
        command_callback: Optional[Callable[[str], None]] = None,
    ) -> None:
        self.timeout_ms = timeout_ms
        self.command_callback = command_callback
        self.resource_name: Optional[str] = None
        self.identity: str = ""
        self.last_source_voltage: Optional[float] = None
        self.last_compliance_current: Optional[float] = None
        self.output_enabled = False

        self._resource_manager = None
        self._instrument = None
        self._lock = threading.RLock()

    @staticmethod
    def pyvisa_available() -> bool:
        return pyvisa is not None

    @staticmethod
    def pyvisa_import_error() -> str:
        if _PYVISA_IMPORT_ERROR is None:
            return ""
        return str(_PYVISA_IMPORT_ERROR)

    @staticmethod
    def require_pyvisa() -> None:
        if pyvisa is None:
            raise KeithleyError(
                "pyvisa is not installed or could not be imported. "
                "Install dependencies in the local .venv with: pip install -r requirements.txt"
            )

    @classmethod
    def scan_all_visa_resources(cls) -> list[str]:
        """Return all VISA resources visible to pyvisa, with GPIB resources first."""
        cls.require_pyvisa()
        manager = None
        try:
            manager = cls._open_resource_manager()
            return cls._sort_resources(list(manager.list_resources()))
        except Exception as exc:
            if isinstance(exc, KeithleyError):
                raise
            raise KeithleyError(f"Could not scan VISA resources: {cls._friendly_visa_error(exc)}") from exc
        finally:
            if manager is not None:
                try:
                    manager.close()
                except Exception:
                    pass

    @classmethod
    def scan_gpib_resources(cls) -> list[str]:
        """Return only GPIB VISA resources such as GPIB0::24::INSTR."""
        return [resource for resource in cls.scan_all_visa_resources() if cls.is_gpib_resource(resource)]

    @classmethod
    def list_resources(cls) -> list[str]:
        """Backward-compatible alias for all-resource scans."""
        return cls.scan_all_visa_resources()

    @staticmethod
    def is_gpib_resource(resource_name: str) -> bool:
        return resource_name.strip().upper().startswith("GPIB")

    def connect(self, resource_name: str, compliance_current: Optional[float] = None) -> KeithleyConnectionInfo:
        """Open a VISA resource, identify it, configure voltage-source mode, and turn output off."""
        resource_name = resource_name.strip()
        if not resource_name:
            raise KeithleyError("No VISA resource was selected.")

        self.require_pyvisa()

        with self._lock:
            if self._instrument is not None:
                self.disconnect(turn_output_off=True)

            try:
                self._resource_manager = self._open_resource_manager()
                self._instrument = self._resource_manager.open_resource(resource_name)
                self.resource_name = resource_name
                self._configure_session_io()

                identity = self.query_identity()
                self.configure_voltage_source(compliance_current=compliance_current)

                # Start every UI session from a known safe output state.
                self.output_off()

                source_voltage = self.query_source_voltage(default=None)
                compliance = self.query_compliance_current(default=compliance_current)

                self.identity = identity
                self.last_source_voltage = source_voltage
                self.last_compliance_current = compliance

                return KeithleyConnectionInfo(
                    resource_name=resource_name,
                    identity=identity,
                    source_voltage=source_voltage,
                    compliance_current=compliance,
                )
            except Exception as exc:
                self._close_session()
                if isinstance(exc, KeithleyError):
                    raise
                raise KeithleyError(
                    f"Failed to connect to {resource_name}: {self._friendly_visa_error(exc)}"
                ) from exc

    def disconnect(self, *, turn_output_off: bool = True) -> None:
        """Disconnect the VISA session, attempting output OFF first."""
        output_error: Optional[Exception] = None
        with self._lock:
            if self._instrument is not None and turn_output_off:
                try:
                    self.output_off()
                except Exception as exc:
                    output_error = exc

            self._close_session()

        if output_error is not None:
            raise KeithleyError(f"Disconnected, but output OFF failed first: {output_error}") from output_error

    def configure_voltage_source(self, compliance_current: Optional[float] = None) -> None:
        """Configure the 2400 for voltage source and current measurement."""
        with self._lock:
            self._write(KeithleyCommands.CLEAR_STATUS)
            self._write(KeithleyCommands.SOURCE_FUNCTION_VOLTAGE)
            self._write(KeithleyCommands.SENSE_FUNCTION_CURRENT)
            self._write(KeithleyCommands.FORMAT_VOLTAGE_CURRENT)
            self._configure_immediate_single_point_read()
            if compliance_current is not None:
                self.set_compliance_current(compliance_current)

    def _configure_immediate_single_point_read(self) -> None:
        """Make :READ? perform one immediate measurement instead of waiting for an external trigger."""
        self._write(KeithleyCommands.ARM_SOURCE_IMMEDIATE)
        self._write(KeithleyCommands.ARM_COUNT_ONE)
        self._write(KeithleyCommands.TRIGGER_SOURCE_IMMEDIATE)
        self._write(KeithleyCommands.TRIGGER_COUNT_ONE)
        self._write(KeithleyCommands.SOURCE_DELAY_ZERO)

    def query_identity(self) -> str:
        with self._lock:
            return self._query(KeithleyCommands.IDN).strip()

    def query_source_voltage(self, *, default: Optional[float] = None) -> Optional[float]:
        with self._lock:
            try:
                response = self._query(KeithleyCommands.QUERY_SOURCE_VOLTAGE)
                value = float(response.strip().split(",")[0])
            except Exception:
                return default
            self.last_source_voltage = value
            return value

    def query_compliance_current(self, *, default: Optional[float] = None) -> Optional[float]:
        with self._lock:
            try:
                response = self._query(KeithleyCommands.QUERY_CURRENT_COMPLIANCE)
                value = float(response.strip().split(",")[0])
            except Exception:
                return default
            self.last_compliance_current = value
            return value

    def set_source_voltage(self, value: float) -> float:
        with self._lock:
            self._write(KeithleyCommands.SET_SOURCE_VOLTAGE.format(value=value))
            self.last_source_voltage = value
            return value

    def set_compliance_current(self, value: float) -> float:
        if value <= 0:
            raise KeithleyError("Compliance current must be greater than 0 A.")

        with self._lock:
            self._write(KeithleyCommands.SET_CURRENT_COMPLIANCE.format(value=value))
            self.last_compliance_current = value
            return value

    def output_on(self) -> bool:
        with self._lock:
            self._write(KeithleyCommands.OUTPUT_ON)
            self.output_enabled = True
            return True

    def output_off(self) -> bool:
        with self._lock:
            self._write(KeithleyCommands.OUTPUT_OFF)
            self.output_enabled = False
            return False

    def read_current(self) -> float:
        """Read measured current using :READ? and parse the returned data."""
        with self._lock:
            response = self._query(KeithleyCommands.READ)
            return self._parse_current_from_reading(response)

    def ramp_voltage(
        self,
        *,
        start: float,
        target: float,
        step: float,
        delay_s: float,
        stop_event: Optional[threading.Event] = None,
        point_callback: Optional[Callable[[float], None]] = None,
    ) -> float:
        """Blocking ramp helper for non-UI callers. The UI uses timer-driven ramping."""
        if step <= 0:
            raise KeithleyError("Ramp step must be greater than 0 V.")
        if delay_s < 0:
            raise KeithleyError("Ramp delay cannot be negative.")

        last_value = start
        for point in self.build_ramp_points(start=start, target=target, step=step):
            if stop_event is not None and stop_event.is_set():
                break
            last_value = self.set_source_voltage(point)
            if point_callback is not None:
                point_callback(last_value)
            if delay_s:
                time.sleep(delay_s)
        return last_value

    @staticmethod
    def build_ramp_points(*, start: float, target: float, step: float) -> Sequence[float]:
        if step <= 0:
            raise KeithleyError("Ramp step must be greater than 0 V.")

        distance = target - start
        if distance == 0:
            return [target]

        direction = 1.0 if distance > 0 else -1.0
        points: list[float] = []
        current = start
        while True:
            next_value = current + direction * step
            if (direction > 0 and next_value >= target) or (direction < 0 and next_value <= target):
                points.append(target)
                break
            points.append(next_value)
            current = next_value
        return points

    def _configure_session_io(self) -> None:
        instrument = self._require_instrument()
        try:
            instrument.timeout = self.timeout_ms
            instrument.write_termination = "\n"
            instrument.read_termination = "\n"
        except Exception:
            # Some VISA backends expose read/write termination differently.
            pass

    @classmethod
    def _open_resource_manager(cls):
        try:
            return pyvisa.ResourceManager()  # type: ignore[union-attr]
        except Exception as exc:
            message = cls._friendly_visa_error(exc)
            if message == NO_VISA_BACKEND_MESSAGE:
                raise KeithleyError(message) from exc
            raise

    @staticmethod
    def _friendly_visa_error(exc: Exception) -> str:
        text = str(exc)
        lowered = text.lower()
        no_backend_markers = [
            "could not locate a visa implementation",
            "no visa implementation",
            "no visa library",
            "visa library not found",
            "unable to locate visa",
        ]
        if any(marker in lowered for marker in no_backend_markers):
            return NO_VISA_BACKEND_MESSAGE
        return text

    @classmethod
    def _sort_resources(cls, resources: list[str]) -> list[str]:
        def key(resource: str) -> tuple[int, int, int, str]:
            match = re.match(r"^GPIB(\d*)::(\d+)::", resource.strip(), flags=re.IGNORECASE)
            if match:
                board_text, address_text = match.groups()
                board = int(board_text or 0)
                address = int(address_text)
                return (0, board, address, resource)
            return (1, 9999, 9999, resource)

        return sorted(resources, key=key)

    def _write(self, command: str) -> None:
        instrument = self._require_instrument()
        self._notify_command(command)
        try:
            instrument.write(command)
        except VisaIOError as exc:
            raise KeithleyError(f"VISA write failed for {command}: {exc}") from exc
        except Exception as exc:
            raise KeithleyError(f"Instrument write failed for {command}: {exc}") from exc

    def _query(self, command: str) -> str:
        instrument = self._require_instrument()
        self._notify_command(command)
        try:
            return str(instrument.query(command))
        except VisaIOError as exc:
            raise KeithleyError(f"VISA query failed for {command}: {exc}") from exc
        except Exception as exc:
            raise KeithleyError(f"Instrument query failed for {command}: {exc}") from exc

    def _require_instrument(self):
        if self._instrument is None:
            raise KeithleyError("No Keithley 2400 is connected.")
        return self._instrument

    def _notify_command(self, command: str) -> None:
        if self.command_callback is not None:
            try:
                self.command_callback(command)
            except Exception:
                pass

    def _close_session(self) -> None:
        instrument = self._instrument
        manager = self._resource_manager

        self._instrument = None
        self._resource_manager = None
        self.resource_name = None
        self.output_enabled = False

        if instrument is not None:
            try:
                instrument.close()
            except Exception:
                pass
        if manager is not None:
            try:
                manager.close()
            except Exception:
                pass

    @staticmethod
    def _parse_current_from_reading(response: str) -> float:
        tokens = [token for token in re.split(r"[\s,]+", response.strip()) if token]
        numbers: list[float] = []
        for token in tokens:
            try:
                numbers.append(float(token))
            except ValueError:
                continue

        if len(numbers) >= 2:
            return numbers[1]
        if len(numbers) == 1:
            return numbers[0]
        raise KeithleyError(f"Could not parse current from READ? response: {response!r}")
