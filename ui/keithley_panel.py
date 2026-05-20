"""One virtual front panel for one real Keithley 2400."""

from __future__ import annotations

import math
import traceback
from decimal import Decimal
from typing import Any, Callable, Optional

from PySide6.QtCore import QObject, QRunnable, Qt, QThreadPool, QTimer, Signal, Slot
from PySide6.QtGui import QDoubleValidator, QIntValidator
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QSizePolicy,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from controllers.keithley2400 import (
    NO_GPIB_RESOURCES_MESSAGE,
    Keithley2400Controller,
    KeithleyCommands,
    KeithleyConnectionInfo,
)
from utils.formatting import format_current, format_voltage


class WorkerSignals(QObject):
    result = Signal(object)
    error = Signal(object)
    finished = Signal()


class FunctionWorker(QRunnable):
    """Run a blocking function in a Qt thread pool and report result/errors."""

    def __init__(self, function: Callable, *args, **kwargs) -> None:
        super().__init__()
        self.function = function
        self.args = args
        self.kwargs = kwargs
        self.signals = WorkerSignals()

    @Slot()
    def run(self) -> None:
        try:
            result = self.function(*self.args, **self.kwargs)
        except Exception as exc:
            self.signals.error.emit((exc, traceback.format_exc()))
        else:
            self.signals.result.emit(result)
        finally:
            self.signals.finished.emit()


class KeithleyPanel(QFrame):
    """Independent UI and state for one Keithley 2400."""

    remove_requested = Signal(object)
    ready_to_remove = Signal(object)
    resource_state_changed = Signal()
    log_event = Signal(str)
    command_logged = Signal(str)

    READ_FAILURE_LIMIT = 3

    def __init__(
        self,
        panel_number: int,
        try_claim_resource: Callable[[str, object], tuple[bool, str]],
        release_resource: Callable[[str, object], None],
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self.panel_number = panel_number
        self.try_claim_resource = try_claim_resource
        self.release_resource = release_resource
        self.controller = Keithley2400Controller(command_callback=self.command_logged.emit)
        self.thread_pool = QThreadPool.globalInstance()
        self._workers: set[FunctionWorker] = set()
        self._gpib_resources: list[str] = []
        self._all_visa_resources: list[str] = []
        self._connection_token = 0

        self.connected_resource: Optional[str] = None
        self.pending_resource: Optional[str] = None
        self.connected = False
        self.output_on_state = False
        self.voltage_setpoint = 0.0
        self.current_value: Optional[float] = None
        self.read_failures = 0
        self._read_in_flight = False
        self._closing = False

        self._ramp_active = False
        self._ramp_token = 0
        self._ramp_target = 0.0
        self._ramp_step = 0.01
        self._ramp_delay_ms = 50
        self._ramp_finish_action: Optional[str] = None
        self._remove_after_disconnect = False

        self.poll_timer = QTimer(self)
        self.poll_timer.timeout.connect(self._poll_current)

        self.setObjectName("keithleyPanel")
        self.setFrameShape(QFrame.StyledPanel)
        self._build_ui()
        self.command_logged.connect(self._log_command)
        self._set_status("Disconnected", "disconnected")
        self._refresh_controls()

    def initialize(self) -> None:
        """Run startup checks after the main window has connected log signals."""
        self._refresh_pyvisa_state()
        self._refresh_controls()

    def is_resource_claimed(self, resource: str) -> bool:
        normalized = resource.strip().upper()
        claimed = {
            value.strip().upper()
            for value in [self.connected_resource, self.pending_resource]
            if value is not None
        }
        return normalized in claimed

    def display_name(self) -> str:
        return self.name_edit.text().strip() or f"Keithley {self.panel_number}"

    def export_settings(self) -> dict[str, Any]:
        """Export only safe UI configuration, never live hardware state."""
        return {
            "name": self.display_name(),
            "resource": self.resource_combo.currentText().strip(),
            "show_all_resources": self.show_all_resources_checkbox.isChecked(),
            "target_voltage": self.voltage_edit.text().strip(),
            "voltage_step": self.step_combo.currentData(),
            "min_voltage": self.min_voltage_edit.text().strip(),
            "max_voltage": self.max_voltage_edit.text().strip(),
            "compliance_current": self.compliance_edit.text().strip(),
            "ramp_step": self.ramp_step_edit.text().strip(),
            "ramp_delay_ms": self.ramp_delay_edit.text().strip(),
            "poll_interval_ms": self.poll_interval_combo.currentData(),
        }

    def apply_settings(self, settings: dict[str, Any]) -> None:
        """Apply saved UI configuration without connecting or enabling output."""
        self.name_edit.setText(self._setting_text(settings, "name", f"Keithley {self.panel_number}"))

        self.show_all_resources_checkbox.blockSignals(True)
        self.show_all_resources_checkbox.setChecked(
            self._setting_bool(settings, "show_all_resources", default=False)
        )
        self.show_all_resources_checkbox.blockSignals(False)

        resource = self._setting_text(settings, "resource", "")
        if resource:
            if Keithley2400Controller.is_gpib_resource(resource):
                self._gpib_resources = self._deduplicate_resources([resource] + self._gpib_resources)
            self._all_visa_resources = self._deduplicate_resources([resource] + self._all_visa_resources)
        self._refresh_resource_combo()
        if resource:
            self.resource_combo.setEditText(resource)

        self.voltage_edit.setText(self._setting_text(settings, "target_voltage", "0.000000"))
        self.min_voltage_edit.setText(self._setting_text(settings, "min_voltage", "-10"))
        self.max_voltage_edit.setText(self._setting_text(settings, "max_voltage", "10"))
        self.compliance_edit.setText(self._setting_text(settings, "compliance_current", "0.001"))
        self.ramp_step_edit.setText(self._setting_text(settings, "ramp_step", "0.01"))
        self.ramp_delay_edit.setText(self._setting_text(settings, "ramp_delay_ms", "50"))
        self._set_combo_by_data(self.step_combo, settings.get("voltage_step"), default_index=3)
        self._set_combo_by_data(self.poll_interval_combo, settings.get("poll_interval_ms"), default_index=2)
        self._refresh_controls()

    def update_resource_list(self, resources: list[str], *, all_resources: bool = False) -> None:
        resources = self._deduplicate_resources(resources)
        if all_resources:
            self._all_visa_resources = resources
            self._gpib_resources = [
                resource for resource in resources if Keithley2400Controller.is_gpib_resource(resource)
            ]
        else:
            self._gpib_resources = [
                resource for resource in resources if Keithley2400Controller.is_gpib_resource(resource)
            ]
            known_non_gpib = [
                resource
                for resource in self._all_visa_resources
                if not Keithley2400Controller.is_gpib_resource(resource)
            ]
            self._all_visa_resources = self._deduplicate_resources(self._gpib_resources + known_non_gpib)

        self._refresh_resource_combo()

    def scan_gpib(self) -> None:
        if not Keithley2400Controller.pyvisa_available():
            self._warn("pyvisa is not available. Install dependencies in the local .venv.")
            return

        self._log("Scanning GPIB resources...")
        self.scan_button.setEnabled(False)

        def on_result(resources: list[str]) -> None:
            self.update_resource_list(resources, all_resources=False)
            if resources:
                self._log(f"Found {len(resources)} GPIB resource(s).")
            else:
                self._warn(NO_GPIB_RESOURCES_MESSAGE)

        def on_error(exc: Exception, _trace: str) -> None:
            self._error(f"GPIB scan failed: {exc}")

        def on_finished() -> None:
            self._refresh_controls()

        self._run_worker(Keithley2400Controller.scan_gpib_resources, on_result, on_error, on_finished)

    def scan_visa(self) -> None:
        if not Keithley2400Controller.pyvisa_available():
            self._warn("pyvisa is not available. Install dependencies in the local .venv.")
            return

        self._log("Scanning all VISA resources...")
        self.scan_button.setEnabled(False)

        def on_result(resources: list[str]) -> None:
            self.update_resource_list(resources, all_resources=True)
            if resources:
                gpib_count = len(self._gpib_resources)
                self._log(f"Found {len(resources)} VISA resource(s), including {gpib_count} GPIB resource(s).")
                if gpib_count == 0:
                    self._warn(NO_GPIB_RESOURCES_MESSAGE)
            else:
                self._warn("No VISA resources found. Check cables, power, and VISA runtime.")

        def on_error(exc: Exception, _trace: str) -> None:
            self._error(f"VISA scan failed: {exc}")

        def on_finished() -> None:
            self._refresh_controls()

        self._run_worker(Keithley2400Controller.scan_all_visa_resources, on_result, on_error, on_finished)

    def _refresh_resource_combo(self) -> None:
        current_text = self.resource_combo.currentText().strip()
        resources = self._all_visa_resources if self.show_all_resources_checkbox.isChecked() else self._gpib_resources
        self.resource_combo.blockSignals(True)
        self.resource_combo.clear()
        self.resource_combo.addItems(resources)
        self.resource_combo.setEditable(True)
        if current_text:
            index = self.resource_combo.findText(current_text)
            if index >= 0:
                self.resource_combo.setCurrentIndex(index)
            else:
                self.resource_combo.setEditText(current_text)
        self.resource_combo.blockSignals(False)

    def _show_all_resources_toggled(self, checked: bool) -> None:
        if checked and not self._all_visa_resources:
            self.scan_visa()
            return
        self._refresh_resource_combo()

    @staticmethod
    def _deduplicate_resources(resources: list[str]) -> list[str]:
        seen: set[str] = set()
        unique: list[str] = []
        for resource in resources:
            normalized = resource.strip()
            key = normalized.upper()
            if not normalized or key in seen:
                continue
            seen.add(key)
            unique.append(normalized)
        return unique

    @staticmethod
    def _setting_text(settings: dict[str, Any], key: str, default: str) -> str:
        value = settings.get(key, default)
        if value is None:
            return default
        return str(value)

    @staticmethod
    def _setting_bool(settings: dict[str, Any], key: str, *, default: bool) -> bool:
        value = settings.get(key, default)
        if isinstance(value, bool):
            return value
        if isinstance(value, str):
            return value.strip().lower() in {"1", "true", "yes", "on"}
        return bool(value)

    @staticmethod
    def _set_combo_by_data(combo: QComboBox, value: Any, *, default_index: int) -> None:
        target = str(value)
        for index in range(combo.count()):
            if str(combo.itemData(index)) == target:
                combo.setCurrentIndex(index)
                return
        combo.setCurrentIndex(default_index)

    def connect_instrument(self) -> None:
        resource = self.resource_combo.currentText().strip()
        if not resource:
            self._warn("Select or enter a GPIB VISA resource before connecting.")
            return

        compliance = self._parse_positive_float(self.compliance_edit, "compliance current")
        if compliance is None:
            return

        claimed, claim_message = self.try_claim_resource(resource, self)
        if not claimed:
            self._warn(claim_message)
            return
        resource = claim_message
        self._connection_token += 1
        connection_token = self._connection_token

        self.pending_resource = resource
        self._set_status("Connecting", "warning")
        self._log(f"Connecting to {resource}...")
        self._refresh_controls()

        def operation() -> KeithleyConnectionInfo:
            return self.controller.connect(resource, compliance_current=compliance)

        def on_result(info: KeithleyConnectionInfo) -> None:
            if self._closing or connection_token != self._connection_token:
                try:
                    self.controller.disconnect(turn_output_off=True)
                except Exception as exc:
                    self._warn(f"Stale connection cleanup warning: {exc}")
                self.release_resource(resource, self)
                return
            self.connected = True
            self.connected_resource = info.resource_name
            self.pending_resource = None
            self.output_on_state = False
            self.identity_value.setText(info.identity)
            if info.source_voltage is not None:
                self.voltage_setpoint = info.source_voltage
                self.voltage_edit.setText(f"{info.source_voltage:.6f}")
            if info.compliance_current is not None:
                self.compliance_edit.setText(f"{info.compliance_current:.6g}")
                self.compliance_value.setText(format_current(info.compliance_current))
            self._set_output_state(False)
            self._set_status("Connected", "connected")
            self._update_voltage_display()
            self._log(f"Connected: {info.identity}")
            self._log("Output is OFF; current polling will start when output is turned ON.")
            self.resource_state_changed.emit()
            self._refresh_controls()

        def on_error(exc: Exception, _trace: str) -> None:
            self.release_resource(resource, self)
            if connection_token != self._connection_token:
                return
            self.connected = False
            self.connected_resource = None
            self.pending_resource = None
            self._set_status("Error", "error")
            self._error(f"Connection failed: {exc}")
            self.resource_state_changed.emit()
            self._refresh_controls()

        self._run_worker(operation, on_result, on_error)

    def disconnect_instrument(self, *, remove_after: bool = False) -> None:
        self._remove_after_disconnect = remove_after
        self._cancel_ramp()
        self._stop_polling()

        if not self.connected:
            self._mark_disconnected()
            if remove_after:
                self.ready_to_remove.emit(self)
            return

        resource = self.connected_resource or "instrument"
        self._set_status("Disconnecting", "warning")
        self._log(f"Turning output OFF and disconnecting {resource}...")
        self._refresh_controls()

        def operation() -> None:
            self.controller.disconnect(turn_output_off=True)

        def on_result(_result: object) -> None:
            self._log("Disconnected safely.")
            self._mark_disconnected()
            if self._remove_after_disconnect:
                self.ready_to_remove.emit(self)

        def on_error(exc: Exception, _trace: str) -> None:
            self._error(str(exc))
            self._mark_disconnected()
            if self._remove_after_disconnect:
                self.ready_to_remove.emit(self)

        self._run_worker(operation, on_result, on_error)

    def output_off_immediate(self, *, restart_polling: bool = False) -> None:
        if not self.connected:
            return
        self._cancel_ramp()
        self._stop_polling()
        self._log("Sending output OFF.")

        def on_result(_result: object) -> None:
            self._set_output_state(False)
            self._log("Output OFF.")
            if restart_polling and self.connected and self.output_on_state:
                self._start_polling()
            self._refresh_controls()

        def on_error(exc: Exception, _trace: str) -> None:
            self._error(f"Output OFF failed: {exc}")
            if self.output_on_state:
                self._start_polling()

        self._run_worker(self.controller.output_off, on_result, on_error)

    def safe_shutdown(self, *, disconnect_after: bool = False, remove_after: bool = False) -> None:
        if not self.connected:
            if remove_after:
                self.ready_to_remove.emit(self)
            return
        self._remove_after_disconnect = remove_after
        self._start_ramp(target=0.0, finish_action="disconnect" if disconnect_after else "output_off")

    def close_for_app_exit(self) -> None:
        """Best-effort synchronous safety shutdown used during application close."""
        self._closing = True
        self._cancel_ramp()
        self._stop_polling()
        if self.connected:
            try:
                self.controller.disconnect(turn_output_off=True)
            except Exception as exc:
                self._log(f"Close warning: {exc}")
        self._mark_disconnected()

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(12, 12, 12, 12)
        root.setSpacing(10)

        header = QHBoxLayout()
        self.name_edit = QLineEdit(f"Keithley {self.panel_number}")
        self.name_edit.setObjectName("panelName")
        self.name_edit.setMinimumWidth(160)
        self.name_edit.setMaximumWidth(260)
        self.name_edit.setToolTip("Editable name for this physical Keithley panel.")

        self.status_badge = QLabel("Disconnected")
        self.status_badge.setAlignment(Qt.AlignCenter)
        self.status_badge.setMinimumWidth(110)
        self.status_badge.setToolTip("Connection state for this panel.")

        header.addWidget(self.name_edit)
        header.addWidget(self.status_badge)
        header.addStretch(1)

        self.remove_button = QToolButton()
        self.remove_button.setText("Remove")
        self.remove_button.setToolTip("Remove this panel. If connected, the app disconnects safely first.")
        self.remove_button.clicked.connect(lambda: self.remove_requested.emit(self))
        header.addWidget(self.remove_button)
        root.addLayout(header)

        display = QFrame()
        display.setObjectName("displayFrame")
        display_layout = QGridLayout(display)
        display_layout.setContentsMargins(12, 10, 12, 10)
        display_layout.setHorizontalSpacing(14)
        display_layout.setVerticalSpacing(6)

        self.voltage_value = self._display_value("-- V", "Current source voltage setpoint tracked by the UI.")
        self.current_value_label = self._display_value("-- A", "Latest measured current reading from the instrument.")
        self.output_value = self._display_value("OFF", "Whether the Keithley source output is enabled.")
        self.compliance_value = self._display_value("-- A", "Current compliance limit configured on the instrument.")
        self.connection_value = self._display_value("Disconnected", "Current connection state for this panel.")
        self.identity_value = self._display_value("Not connected", "Instrument identity returned by *IDN? after connection.")
        self.identity_value.setWordWrap(True)
        self.identity_value.setTextInteractionFlags(Qt.TextSelectableByMouse)

        display_layout.addWidget(self._display_label("Voltage Setpoint", "Current source voltage setpoint tracked by the UI."), 0, 0)
        display_layout.addWidget(self.voltage_value, 1, 0)
        display_layout.addWidget(self._display_label("Measured Current", "Latest measured current reading from the instrument."), 0, 1)
        display_layout.addWidget(self.current_value_label, 1, 1)
        display_layout.addWidget(self._display_label("Output", "Whether the Keithley source output is enabled."), 0, 2)
        display_layout.addWidget(self.output_value, 1, 2)
        display_layout.addWidget(self._display_label("Compliance", "Current compliance limit configured on the instrument."), 0, 3)
        display_layout.addWidget(self.compliance_value, 1, 3)
        display_layout.addWidget(self._display_label("Connection", "Connection state for this panel."), 2, 0)
        display_layout.addWidget(self.connection_value, 3, 0)
        display_layout.addWidget(self._display_label("Instrument Identity", "Identity string returned by *IDN?."), 2, 1, 1, 3)
        display_layout.addWidget(self.identity_value, 3, 1, 1, 3)
        display_layout.setColumnStretch(1, 1)
        display_layout.setColumnStretch(3, 1)
        root.addWidget(display)

        controls = QWidget()
        grid = QGridLayout(controls)
        grid.setContentsMargins(0, 0, 0, 0)
        grid.setHorizontalSpacing(8)
        grid.setVerticalSpacing(8)

        self.resource_combo = QComboBox()
        self.resource_combo.setEditable(True)
        self.resource_combo.setToolTip("VISA resource address for this Keithley, for example GPIB0::24::INSTR.")
        self.resource_combo.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self.show_all_resources_checkbox = QCheckBox("Show all VISA resources")
        self.show_all_resources_checkbox.setToolTip("Show non-GPIB VISA resources as well as GPIB resources.")
        self.show_all_resources_checkbox.toggled.connect(self._show_all_resources_toggled)
        self.scan_button = QPushButton("Scan GPIB")
        self.scan_button.setToolTip("Scan only GPIB VISA resources visible to PyVISA.")
        self.scan_button.clicked.connect(self.scan_gpib)
        self.connect_button = QPushButton("Connect")
        self.connect_button.setToolTip("Connect to the selected resource, query *IDN?, configure voltage source mode, and keep output OFF.")
        self.connect_button.clicked.connect(self.connect_instrument)
        self.disconnect_button = QPushButton("Disconnect")
        self.disconnect_button.setToolTip("Turn output OFF if possible, then close this instrument connection.")
        self.disconnect_button.clicked.connect(lambda: self.disconnect_instrument(remove_after=False))

        grid.addWidget(self._field_label("GPIB Resource", "VISA resource address for this Keithley, for example GPIB0::24::INSTR."), 0, 0)
        grid.addWidget(self.resource_combo, 0, 1, 1, 2)
        grid.addWidget(self.scan_button, 0, 3)
        grid.addWidget(self.show_all_resources_checkbox, 1, 1)
        grid.addWidget(self.connect_button, 1, 2)
        grid.addWidget(self.disconnect_button, 1, 3)

        self.voltage_edit = QLineEdit("0.000000")
        self.voltage_edit.setToolTip("Target source voltage in volts. Use Ramp to Voltage to move there gradually.")
        self.voltage_edit.setValidator(self._float_validator())
        self.set_voltage_button = QPushButton("Ramp to Voltage")
        self.set_voltage_button.setToolTip("Ramp from the current setpoint to the entered voltage using Ramp Step and Ramp Delay.")
        self.set_voltage_button.clicked.connect(self._set_voltage_from_entry)
        self.step_combo = QComboBox()
        self.step_combo.setToolTip("Voltage increment used by the Up and Down buttons.")
        for label, value in [
            ("10 V", 10.0),
            ("1 V", 1.0),
            ("0.1 V", 0.1),
            ("0.01 V", 0.01),
            ("0.001 V", 0.001),
        ]:
            self.step_combo.addItem(label, value)
        self.step_combo.setCurrentIndex(3)
        self.up_button = QPushButton("Up")
        self.up_button.setToolTip("Increase the source voltage by the selected step size.")
        self.up_button.clicked.connect(lambda: self._step_voltage(1))
        self.down_button = QPushButton("Down")
        self.down_button.setToolTip("Decrease the source voltage by the selected step size.")
        self.down_button.clicked.connect(lambda: self._step_voltage(-1))
        for button in [self.up_button, self.down_button]:
            button.setMinimumWidth(84)
            button.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)

        grid.addWidget(self._field_label("Voltage (V)", "Target source voltage in volts."), 2, 0)
        grid.addWidget(self.voltage_edit, 2, 1)
        grid.addWidget(self.set_voltage_button, 2, 2, 1, 2)
        self.voltage_ramp_notice = QLabel("Voltage entry ramps using Ramp Step and Ramp Delay.")
        self.voltage_ramp_notice.setObjectName("noticeLabel")
        self.voltage_ramp_notice.setToolTip("The entered voltage is reached gradually, not by a direct jump.")
        grid.addWidget(self.voltage_ramp_notice, 3, 1, 1, 3)
        grid.addWidget(self._field_label("Step", "Voltage increment used by the Up and Down buttons."), 4, 0)
        grid.addWidget(self.step_combo, 4, 1)
        grid.addWidget(self.up_button, 4, 2)
        grid.addWidget(self.down_button, 4, 3)

        self.min_voltage_edit = QLineEdit("-10")
        self.min_voltage_edit.setToolTip("Lowest allowed voltage command for this panel.")
        self.min_voltage_edit.setValidator(self._float_validator())
        self.max_voltage_edit = QLineEdit("10")
        self.max_voltage_edit.setToolTip("Highest allowed voltage command for this panel.")
        self.max_voltage_edit.setValidator(self._float_validator())
        self.compliance_edit = QLineEdit("0.001")
        self.compliance_edit.setToolTip("Current compliance limit in amps.")
        self.compliance_edit.setValidator(self._positive_float_validator())
        self.set_compliance_button = QPushButton("Set Compliance")
        self.set_compliance_button.setToolTip("Send the compliance current limit to the connected Keithley.")
        self.set_compliance_button.clicked.connect(self._set_compliance_from_entry)

        grid.addWidget(self._field_label("Min V", "Lowest allowed voltage command for this panel."), 5, 0)
        grid.addWidget(self.min_voltage_edit, 5, 1)
        grid.addWidget(self._field_label("Max V", "Highest allowed voltage command for this panel."), 5, 2)
        grid.addWidget(self.max_voltage_edit, 5, 3)
        grid.addWidget(self._field_label("Compliance (A)", "Maximum allowed current before the SourceMeter limits output."), 6, 0)
        grid.addWidget(self.compliance_edit, 6, 1)
        grid.addWidget(self.set_compliance_button, 6, 2, 1, 2)

        self.ramp_step_edit = QLineEdit("0.01")
        self.ramp_step_edit.setToolTip("Voltage step size used during ramp operations.")
        self.ramp_step_edit.setValidator(self._positive_float_validator())
        self.ramp_delay_edit = QLineEdit("50")
        self.ramp_delay_edit.setToolTip("Delay between ramp steps in milliseconds.")
        self.ramp_delay_edit.setValidator(QIntValidator(0, 60000, self))
        self.ramp_zero_button = QPushButton("Ramp to 0 V")
        self.ramp_zero_button.setToolTip("Ramp from the current setpoint to 0 V using Ramp Step and Ramp Delay.")
        self.ramp_zero_button.clicked.connect(lambda: self._start_ramp(target=0.0, finish_action=None))
        self.poll_interval_combo = QComboBox()
        self.poll_interval_combo.setToolTip("How often current is read while output is ON.")
        for label, value in [("200 ms", 200), ("500 ms", 500), ("1000 ms", 1000), ("2000 ms", 2000)]:
            self.poll_interval_combo.addItem(label, value)
        self.poll_interval_combo.setCurrentIndex(2)
        self.poll_interval_combo.currentIndexChanged.connect(self._poll_interval_changed)

        grid.addWidget(self._field_label("Ramp Step (V)", "Voltage step size used during ramp operations."), 7, 0)
        grid.addWidget(self.ramp_step_edit, 7, 1)
        grid.addWidget(self._field_label("Ramp Delay (ms)", "Delay between ramp steps in milliseconds."), 7, 2)
        grid.addWidget(self.ramp_delay_edit, 7, 3)
        grid.addWidget(self.ramp_zero_button, 8, 0, 1, 2)
        grid.addWidget(self._field_label("Polling", "How often current is read while output is ON."), 8, 2)
        grid.addWidget(self.poll_interval_combo, 8, 3)

        self.output_button = QPushButton("Output ON")
        self.output_button.setToolTip("Toggle the Keithley source output. Output ON applies the configured source voltage.")
        self.output_button.clicked.connect(self._toggle_output)
        self.safe_shutdown_button = QPushButton("Safe Shutdown")
        self.safe_shutdown_button.setToolTip("Ramp to 0 V and then turn output OFF.")
        self.safe_shutdown_button.clicked.connect(lambda: self.safe_shutdown(disconnect_after=False))

        grid.addWidget(self.output_button, 9, 0, 1, 2)
        grid.addWidget(self.safe_shutdown_button, 9, 2, 1, 2)
        grid.setColumnStretch(1, 1)
        grid.setColumnStretch(2, 1)
        grid.setColumnStretch(3, 1)
        root.addWidget(controls)

        self._connected_controls = [
            self.voltage_edit,
            self.set_voltage_button,
            self.step_combo,
            self.down_button,
            self.up_button,
            self.set_compliance_button,
            self.ramp_step_edit,
            self.ramp_delay_edit,
            self.ramp_zero_button,
            self.poll_interval_combo,
            self.output_button,
            self.safe_shutdown_button,
        ]

    def _field_label(self, text: str, tooltip: str) -> QLabel:
        label = QLabel(text)
        label.setToolTip(tooltip)
        return label

    def _display_label(self, text: str, tooltip: str = "") -> QLabel:
        label = QLabel(text)
        label.setObjectName("displayLabel")
        if tooltip:
            label.setToolTip(tooltip)
        return label

    def _display_value(self, text: str, tooltip: str = "") -> QLabel:
        label = QLabel(text)
        label.setObjectName("displayValue")
        if tooltip:
            label.setToolTip(tooltip)
        label.setMinimumWidth(110)
        return label

    def _float_validator(self) -> QDoubleValidator:
        validator = QDoubleValidator(self)
        validator.setNotation(QDoubleValidator.ScientificNotation)
        validator.setDecimals(12)
        return validator

    def _positive_float_validator(self) -> QDoubleValidator:
        validator = self._float_validator()
        validator.setBottom(0.0)
        return validator

    def _refresh_pyvisa_state(self) -> None:
        if Keithley2400Controller.pyvisa_available():
            self._set_status("Disconnected", "disconnected")
            return
        self._set_status("Error", "error")
        self._error(
            "pyvisa is not available. Create/activate the local .venv and run "
            "pip install -r requirements.txt."
        )
        import_error = Keithley2400Controller.pyvisa_import_error()
        if import_error:
            self._log(f"pyvisa import error: {import_error}")

    def _refresh_controls(self) -> None:
        pyvisa_ok = Keithley2400Controller.pyvisa_available()
        busy_connecting = self.pending_resource is not None
        ramp_edit_enabled = self.connected and not self._ramp_active

        self.resource_combo.setEnabled(pyvisa_ok and not self.connected and not busy_connecting)
        self.show_all_resources_checkbox.setEnabled(pyvisa_ok and not self.connected and not busy_connecting)
        self.scan_button.setEnabled(pyvisa_ok and not busy_connecting)
        self.connect_button.setEnabled(pyvisa_ok and not self.connected and not busy_connecting)
        self.disconnect_button.setEnabled(self.connected)

        for widget in self._connected_controls:
            widget.setEnabled(self.connected and not busy_connecting)

        for widget in [
            self.voltage_edit,
            self.set_voltage_button,
            self.step_combo,
            self.down_button,
            self.up_button,
            self.set_compliance_button,
            self.ramp_step_edit,
            self.ramp_delay_edit,
            self.ramp_zero_button,
            self.safe_shutdown_button,
        ]:
            widget.setEnabled(ramp_edit_enabled)

        self.output_button.setEnabled(self.connected)
        self.disconnect_button.setEnabled(self.connected)
        self.remove_button.setEnabled(not busy_connecting)

    def _run_worker(
        self,
        function: Callable,
        on_result: Optional[Callable[[object], None]] = None,
        on_error: Optional[Callable[[Exception, str], None]] = None,
        on_finished: Optional[Callable[[], None]] = None,
    ) -> None:
        worker = FunctionWorker(function)
        self._workers.add(worker)

        if on_result is not None:
            worker.signals.result.connect(on_result)

        def handle_error(payload: object) -> None:
            exc, trace_text = payload
            if on_error is not None:
                on_error(exc, trace_text)
            else:
                self._error(str(exc))

        def cleanup() -> None:
            self._workers.discard(worker)
            if on_finished is not None:
                on_finished()

        worker.signals.error.connect(handle_error)
        worker.signals.finished.connect(cleanup)
        self.thread_pool.start(worker)

    def _set_voltage_from_entry(self) -> None:
        value = self._parse_float(self.voltage_edit, "voltage")
        if value is None:
            return
        self._start_ramp(target=value, finish_action=None)

    def _step_voltage(self, direction: int) -> None:
        step = Decimal(str(self.step_combo.currentData()))
        current = Decimal(str(self.voltage_setpoint))
        next_value = float(current + Decimal(direction) * step)
        self.voltage_edit.setText(f"{next_value:.6f}")
        if self._voltage_is_safe(next_value):
            self._set_voltage(next_value)

    def _set_voltage(self, value: float, *, ramp_token: Optional[int] = None) -> None:
        if not self.connected:
            return
        self._log(f"Setting voltage to {value:.6f} V.")

        def operation() -> float:
            return self.controller.set_source_voltage(value)

        def on_result(result: float) -> None:
            if ramp_token is not None and ramp_token != self._ramp_token:
                return
            self.voltage_setpoint = result
            self.voltage_edit.setText(f"{result:.6f}")
            self._update_voltage_display()
            if ramp_token is not None:
                QTimer.singleShot(self._ramp_delay_ms, lambda: self._ramp_tick(ramp_token))

        def on_error(exc: Exception, _trace: str) -> None:
            self._error(f"Voltage command failed: {exc}")
            if ramp_token is not None:
                self._finish_ramp(success=False)

        self._run_worker(operation, on_result, on_error)

    def _set_compliance_from_entry(self) -> None:
        value = self._parse_positive_float(self.compliance_edit, "compliance current")
        if value is None:
            return
        self._log(f"Setting compliance current to {value:.6g} A.")

        def operation() -> float:
            return self.controller.set_compliance_current(value)

        def on_result(result: float) -> None:
            self.compliance_value.setText(format_current(result))
            self._log(f"Compliance set to {format_current(result)}.")

        def on_error(exc: Exception, _trace: str) -> None:
            self._error(f"Compliance command failed: {exc}")

        self._run_worker(operation, on_result, on_error)

    def _toggle_output(self) -> None:
        if not self.connected:
            return
        if self.output_on_state:
            self.output_off_immediate(restart_polling=False)
            return

        self._log("Sending output ON.")

        def on_result(_result: object) -> None:
            self._set_output_state(True)
            self._log("Output ON.")
            self._start_polling()
            self._refresh_controls()

        def on_error(exc: Exception, _trace: str) -> None:
            self._error(f"Output ON failed: {exc}")

        self._run_worker(self.controller.output_on, on_result, on_error)

    def _start_ramp(self, *, target: float, finish_action: Optional[str]) -> None:
        if not self.connected:
            return

        step = self._parse_positive_float(self.ramp_step_edit, "ramp step")
        delay_ms = self._parse_nonnegative_int(self.ramp_delay_edit, "ramp delay")
        if step is None or delay_ms is None:
            return

        if not self._voltage_is_safe(target, allow_zero_shutdown=target == 0.0):
            return

        self._cancel_ramp(increment_token=False)
        self._stop_polling()
        self._ramp_active = True
        self._ramp_token += 1
        self._ramp_target = target
        self._ramp_step = step
        self._ramp_delay_ms = delay_ms
        self._ramp_finish_action = finish_action
        self._log(f"Ramp start: {self.voltage_setpoint:.6f} V -> {target:.6f} V.")
        self._refresh_controls()
        self._ramp_tick(self._ramp_token)

    def _ramp_tick(self, token: int) -> None:
        if token != self._ramp_token or not self._ramp_active or not self.connected:
            return

        distance = self._ramp_target - self.voltage_setpoint
        if math.isclose(distance, 0.0, abs_tol=1e-12):
            self._finish_ramp(success=True)
            return

        direction = 1.0 if distance > 0 else -1.0
        next_value = self.voltage_setpoint + direction * self._ramp_step
        if (direction > 0 and next_value > self._ramp_target) or (
            direction < 0 and next_value < self._ramp_target
        ):
            next_value = self._ramp_target

        if not self._voltage_is_safe(next_value, allow_zero_shutdown=self._ramp_target == 0.0):
            self._finish_ramp(success=False)
            return

        self._set_voltage(next_value, ramp_token=token)

    def _finish_ramp(self, *, success: bool) -> None:
        finish_action = self._ramp_finish_action
        self._ramp_active = False
        self._ramp_finish_action = None
        self._refresh_controls()

        if success:
            self._log(f"Ramp finished at {self.voltage_setpoint:.6f} V.")
        else:
            self._error("Ramp stopped before reaching target.")

        if success and finish_action == "output_off":
            self.output_off_immediate(restart_polling=False)
        elif success and finish_action == "disconnect":
            self.disconnect_instrument(remove_after=self._remove_after_disconnect)
        elif self.connected and self.output_on_state:
            self._start_polling()

    def _cancel_ramp(self, *, increment_token: bool = True) -> None:
        if increment_token:
            self._ramp_token += 1
        if self._ramp_active:
            self._log("Ramp canceled.")
        self._ramp_active = False
        self._ramp_finish_action = None

    def _poll_interval_changed(self) -> None:
        if self.poll_timer.isActive():
            self.poll_timer.setInterval(int(self.poll_interval_combo.currentData()))

    def _start_polling(self) -> None:
        if not self.connected or not self.output_on_state:
            return
        self.read_failures = 0
        self.poll_timer.start(int(self.poll_interval_combo.currentData()))

    def _stop_polling(self) -> None:
        self.poll_timer.stop()
        self._read_in_flight = False

    def _poll_current(self) -> None:
        if not self.connected or not self.output_on_state or self._read_in_flight or self._ramp_active:
            return
        self._read_in_flight = True

        def on_result(current: float) -> None:
            self._read_in_flight = False
            self.read_failures = 0
            self.current_value = current
            self.current_value_label.setText(format_current(current))

        def on_error(exc: Exception, _trace: str) -> None:
            self._read_in_flight = False
            self.read_failures += 1
            self._warn(f"Current read failed ({self.read_failures}/{self.READ_FAILURE_LIMIT}): {exc}")
            if self.read_failures >= self.READ_FAILURE_LIMIT:
                self._stop_polling()
                self._set_status("Error", "error")
                self._error("Polling stopped after repeated read failures.")

        self._run_worker(self.controller.read_current, on_result, on_error)

    def _mark_disconnected(self) -> None:
        resource_to_release = self.connected_resource or self.pending_resource
        self._connection_token += 1
        self._stop_polling()
        self._cancel_ramp()
        self.connected = False
        self.connected_resource = None
        self.pending_resource = None
        self.output_on_state = False
        self.identity_value.setText("Not connected")
        self.current_value_label.setText("-- A")
        self._set_output_state(False)
        self._set_status("Disconnected", "disconnected")
        if resource_to_release:
            self.release_resource(resource_to_release, self)
        self.resource_state_changed.emit()
        self._refresh_controls()

    def _set_output_state(self, enabled: bool) -> None:
        self.output_on_state = enabled
        self.output_value.setText("ON" if enabled else "OFF")
        self.output_button.setText("Output OFF" if enabled else "Output ON")
        if enabled:
            self.output_value.setStyleSheet("color: #5cff8d;")
        else:
            self.output_value.setStyleSheet("color: #c8ccd2;")

    def _set_status(self, text: str, style: str) -> None:
        self.status_badge.setText(text)
        self.connection_value.setText(text)
        colors = {
            "connected": ("#0f7a3a", "#eafff1"),
            "disconnected": ("#6b7280", "#f4f4f5"),
            "warning": ("#b45309", "#fff7ed"),
            "error": ("#b42318", "#fff1f2"),
        }
        background, foreground = colors.get(style, colors["disconnected"])
        self.status_badge.setStyleSheet(
            f"background: {background}; color: {foreground}; border-radius: 4px; padding: 4px 8px;"
        )

    def _update_voltage_display(self) -> None:
        self.voltage_value.setText(format_voltage(self.voltage_setpoint))

    def _parse_float(self, edit: QLineEdit, label: str) -> Optional[float]:
        text = edit.text().strip()
        try:
            value = float(text)
        except ValueError:
            self._warn(f"Invalid {label}: {text!r}")
            return None
        if not math.isfinite(value):
            self._warn(f"Invalid {label}: value must be finite.")
            return None
        return value

    def _parse_positive_float(self, edit: QLineEdit, label: str) -> Optional[float]:
        value = self._parse_float(edit, label)
        if value is None:
            return None
        if value <= 0:
            self._warn(f"{label.capitalize()} must be greater than 0.")
            return None
        return value

    def _parse_nonnegative_int(self, edit: QLineEdit, label: str) -> Optional[int]:
        text = edit.text().strip()
        try:
            value = int(text)
        except ValueError:
            self._warn(f"Invalid {label}: {text!r}")
            return None
        if value < 0:
            self._warn(f"{label.capitalize()} cannot be negative.")
            return None
        return value

    def _voltage_limits(self) -> Optional[tuple[float, float]]:
        minimum = self._parse_float(self.min_voltage_edit, "minimum voltage")
        maximum = self._parse_float(self.max_voltage_edit, "maximum voltage")
        if minimum is None or maximum is None:
            return None
        if minimum >= maximum:
            self._warn("Minimum voltage must be less than maximum voltage.")
            return None
        return minimum, maximum

    def _voltage_is_safe(self, value: float, *, allow_zero_shutdown: bool = False) -> bool:
        limits = self._voltage_limits()
        if limits is None:
            return False
        minimum, maximum = limits
        if allow_zero_shutdown:
            if math.isclose(value, 0.0, abs_tol=1e-12):
                return True
            moving_toward_zero = value * self.voltage_setpoint >= 0 and abs(value) <= abs(self.voltage_setpoint)
            if moving_toward_zero:
                return True
        if value < minimum or value > maximum:
            self._warn(f"Rejected unsafe voltage {value:.6f} V. Limits are {minimum:.6f} V to {maximum:.6f} V.")
            return False
        return True

    def _log_command(self, command: str) -> None:
        if command.strip() == KeithleyCommands.READ:
            return
        self._log(f"SCPI >> {command}")

    def _log(self, message: str) -> None:
        self.log_event.emit(f"{self.display_name()}: {message}")

    def _warn(self, message: str) -> None:
        self._log(f"WARNING: {message}")

    def _error(self, message: str) -> None:
        self._log(f"ERROR: {message}")
