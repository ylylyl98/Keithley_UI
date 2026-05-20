"""Main window for multi-Keithley 2400 control."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Optional

from PySide6.QtCore import QSettings, Qt, QThreadPool
from PySide6.QtGui import QCloseEvent, QIcon
from PySide6.QtWidgets import (
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QMainWindow,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QTextEdit,
    QToolBar,
    QVBoxLayout,
    QWidget,
)

from controllers.keithley2400 import NO_GPIB_RESOURCES_MESSAGE, Keithley2400Controller
from ui.keithley_panel import FunctionWorker, KeithleyPanel
from utils.app_config import APP_ICON_PATH, APP_NAME, ORG_NAME


class MainWindow(QMainWindow):
    """Container and global safety controls for multiple Keithley panels."""

    PANEL_SETTING_KEYS = [
        "name",
        "resource",
        "show_all_resources",
        "target_voltage",
        "voltage_step",
        "min_voltage",
        "max_voltage",
        "compliance_current",
        "ramp_step",
        "ramp_delay_ms",
        "poll_interval_ms",
    ]

    def __init__(self) -> None:
        super().__init__()
        self.settings = QSettings(ORG_NAME, APP_NAME)
        self.setWindowTitle(APP_NAME)
        if APP_ICON_PATH.exists():
            self.setWindowIcon(QIcon(str(APP_ICON_PATH)))
        self.resize(1180, 820)
        self.panels: list[KeithleyPanel] = []
        self.claimed_resources: dict[str, KeithleyPanel] = {}
        self.panel_counter = 0
        self.thread_pool = QThreadPool.globalInstance()
        self._workers: set[FunctionWorker] = set()
        self._panel_columns = 1

        self._build_ui()
        self._apply_style()
        self._restore_window_settings()
        self._restore_panel_settings()

    def add_keithley_panel(
        self,
        saved_settings: Optional[dict[str, Any]] = None,
        *,
        log_added: bool = True,
    ) -> KeithleyPanel:
        self.panel_counter += 1
        panel = KeithleyPanel(self.panel_counter, self.try_claim_resource, self.release_resource)
        panel.remove_requested.connect(self._remove_panel_requested)
        panel.ready_to_remove.connect(self._remove_panel_now)
        panel.log_event.connect(self._append_global_log)
        panel.resource_state_changed.connect(self._refresh_panel_resource_state)
        if saved_settings:
            panel.apply_settings(saved_settings)
        self.panels.append(panel)
        panel.initialize()
        self._reflow_panels(force=True)
        if log_added:
            self._append_global_log(f"Added {panel.display_name()}.")
        return panel

    @staticmethod
    def normalize_resource(resource: str) -> str:
        return resource.strip().upper()

    def try_claim_resource(self, resource: str, requester: object) -> tuple[bool, str]:
        normalized = self.normalize_resource(resource)
        if not normalized:
            return False, "No VISA resource was selected."

        owner = self.claimed_resources.get(normalized)
        if owner is not None and owner is not requester:
            return False, f"Resource {normalized} is already in use by {owner.display_name()}."

        if isinstance(requester, KeithleyPanel):
            self.claimed_resources[normalized] = requester
        return True, normalized

    def release_resource(self, resource: str, requester: object) -> None:
        normalized = self.normalize_resource(resource)
        owner = self.claimed_resources.get(normalized)
        if owner is requester:
            del self.claimed_resources[normalized]

    def scan_all_gpib(self) -> None:
        if not Keithley2400Controller.pyvisa_available():
            self._append_global_log("ERROR: pyvisa is not available. Install dependencies in the local .venv.")
            QMessageBox.critical(
                self,
                "pyvisa unavailable",
                "pyvisa is not installed or could not be imported.\n\n"
                "Create/activate the local .venv, then run:\n"
                "pip install -r requirements.txt",
            )
            return

        self._append_global_log("Scanning GPIB resources for all panels...")
        self.scan_gpib_button.setEnabled(False)

        def on_result(resources: list[str]) -> None:
            for panel in self.panels:
                panel.update_resource_list(resources, all_resources=False)
            if resources:
                self._append_global_log(f"Found {len(resources)} GPIB resource(s).")
            else:
                self._append_global_log(f"WARNING: {NO_GPIB_RESOURCES_MESSAGE}")
                QMessageBox.warning(self, "No GPIB resources", NO_GPIB_RESOURCES_MESSAGE)

        def on_error(exc: Exception, _trace: str) -> None:
            self._append_global_log(f"ERROR: GPIB scan failed: {exc}")
            QMessageBox.critical(self, "GPIB scan failed", str(exc))

        def on_finished() -> None:
            self.scan_gpib_button.setEnabled(True)

        self._run_worker(Keithley2400Controller.scan_gpib_resources, on_result, on_error, on_finished)

    def scan_all_visa(self) -> None:
        if not Keithley2400Controller.pyvisa_available():
            self._append_global_log("ERROR: pyvisa is not available. Install dependencies in the local .venv.")
            QMessageBox.critical(
                self,
                "pyvisa unavailable",
                "pyvisa is not installed or could not be imported.\n\n"
                "Create/activate the local .venv, then run:\n"
                "pip install -r requirements.txt",
            )
            return

        self._append_global_log("Scanning all VISA resources for all panels...")
        self.scan_visa_button.setEnabled(False)

        def on_result(resources: list[str]) -> None:
            for panel in self.panels:
                panel.update_resource_list(resources, all_resources=True)
            if resources:
                gpib_count = len(
                    [resource for resource in resources if Keithley2400Controller.is_gpib_resource(resource)]
                )
                self._append_global_log(
                    f"Found {len(resources)} VISA resource(s), including {gpib_count} GPIB resource(s)."
                )
                if gpib_count == 0:
                    self._append_global_log(f"WARNING: {NO_GPIB_RESOURCES_MESSAGE}")
            else:
                self._append_global_log("WARNING: No VISA resources found.")
                QMessageBox.warning(
                    self,
                    "No VISA resources",
                    "No VISA resources were found. Check instrument power, cabling, and VISA runtime.",
                )

        def on_error(exc: Exception, _trace: str) -> None:
            self._append_global_log(f"ERROR: VISA scan failed: {exc}")
            QMessageBox.critical(self, "VISA scan failed", str(exc))

        def on_finished() -> None:
            self.scan_visa_button.setEnabled(True)

        self._run_worker(Keithley2400Controller.scan_all_visa_resources, on_result, on_error, on_finished)

    def output_off_all(self) -> None:
        self._append_global_log("Output OFF All requested.")
        for panel in list(self.panels):
            panel.output_off_immediate()

    def safe_shutdown_all(self) -> None:
        self._append_global_log("Safe Shutdown All requested.")
        for panel in list(self.panels):
            panel.safe_shutdown(disconnect_after=False)

    def disconnect_all(self) -> None:
        self._append_global_log("Disconnect All requested.")
        for panel in list(self.panels):
            panel.disconnect_instrument(remove_after=False)

    def closeEvent(self, event: QCloseEvent) -> None:
        self._save_settings()
        for panel in list(self.panels):
            panel.close_for_app_exit()
        event.accept()

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._reflow_panels()

    def _build_ui(self) -> None:
        toolbar = QToolBar("Global Controls")
        toolbar.setMovable(False)
        self.addToolBar(toolbar)

        self.add_button = QPushButton("Add Keithley")
        self.add_button.setToolTip("Add another independent Keithley 2400 panel.")
        self.add_button.clicked.connect(lambda: self.add_keithley_panel())
        self.scan_gpib_button = QPushButton("Scan All GPIB")
        self.scan_gpib_button.setToolTip("Scan GPIB VISA resources and update every panel.")
        self.scan_gpib_button.clicked.connect(self.scan_all_gpib)
        self.scan_visa_button = QPushButton("Scan All VISA")
        self.scan_visa_button.setToolTip("Scan all VISA resources, with GPIB resources shown first.")
        self.scan_visa_button.clicked.connect(self.scan_all_visa)
        self.output_off_all_button = QPushButton("Output OFF All")
        self.output_off_all_button.setToolTip("Immediately send output OFF to every connected Keithley.")
        self.output_off_all_button.clicked.connect(self.output_off_all)
        self.safe_shutdown_all_button = QPushButton("Safe Shutdown All")
        self.safe_shutdown_all_button.setToolTip("Ramp all connected Keithleys to 0 V, then turn outputs OFF.")
        self.safe_shutdown_all_button.clicked.connect(self.safe_shutdown_all)
        self.disconnect_all_button = QPushButton("Disconnect All")
        self.disconnect_all_button.setToolTip("Turn outputs OFF if possible, then disconnect all instruments.")
        self.disconnect_all_button.clicked.connect(self.disconnect_all)

        for widget in [
            self.add_button,
            self.scan_gpib_button,
            self.scan_visa_button,
            self.output_off_all_button,
            self.safe_shutdown_all_button,
            self.disconnect_all_button,
        ]:
            toolbar.addWidget(widget)

        central = QWidget()
        main_layout = QVBoxLayout(central)
        main_layout.setContentsMargins(10, 10, 10, 10)
        main_layout.setSpacing(10)

        summary_row = QHBoxLayout()
        title = QLabel("Keithley 2400 SourceMeter Front Panels")
        title.setObjectName("windowTitle")
        title.setToolTip("Each panel controls one real Keithley 2400/2401 over PyVISA.")
        summary_row.addWidget(title)
        summary_row.addStretch(1)
        main_layout.addLayout(summary_row)

        self.scroll_area = QScrollArea()
        self.scroll_area.setWidgetResizable(True)
        self.scroll_area.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.scroll_area.setFrameShape(QScrollArea.NoFrame)

        scroll_content = QWidget()
        self.panel_layout = QGridLayout(scroll_content)
        self.panel_layout.setContentsMargins(0, 0, 0, 0)
        self.panel_layout.setSpacing(10)

        self.scroll_area.setWidget(scroll_content)
        self.scroll_area.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        main_layout.addWidget(self.scroll_area, stretch=1)

        self.global_log = QTextEdit()
        self.global_log.setReadOnly(True)
        self.global_log.setMaximumHeight(130)
        self.global_log.setPlaceholderText("Global log")
        self.global_log.setToolTip("Global event log for scans, connections, SCPI commands, warnings, and safety actions.")
        main_layout.addWidget(self.global_log)

        self.setCentralWidget(central)

    def _remove_panel_requested(self, panel: KeithleyPanel) -> None:
        if panel.connected:
            panel.disconnect_instrument(remove_after=True)
        else:
            self._remove_panel_now(panel)

    def _remove_panel_now(self, panel: KeithleyPanel) -> None:
        if panel not in self.panels:
            return
        self.panels.remove(panel)
        self.release_resource(panel.connected_resource or panel.pending_resource or "", panel)
        self.panel_layout.removeWidget(panel)
        self._append_global_log(f"Removed {panel.display_name()}.")
        panel.deleteLater()
        self._reflow_panels(force=True)

        if not self.panels:
            self.add_keithley_panel()

    def _refresh_panel_resource_state(self) -> None:
        pass

    def _reflow_panels(self, *, force: bool = False) -> None:
        if not hasattr(self, "panel_layout"):
            return

        viewport_width = self.scroll_area.viewport().width() if hasattr(self, "scroll_area") else self.width()
        columns = 2 if viewport_width >= 1050 else 1
        if not force and columns == self._panel_columns and self.panel_layout.count() == len(self.panels):
            return

        self._panel_columns = columns
        while self.panel_layout.count():
            self.panel_layout.takeAt(0)

        for index, panel in enumerate(self.panels):
            row, column = divmod(index, columns)
            self.panel_layout.addWidget(panel, row, column)

        for column in range(columns):
            self.panel_layout.setColumnStretch(column, 1)

    def _restore_window_settings(self) -> None:
        geometry = self.settings.value("window/geometry")
        if geometry is not None:
            self.restoreGeometry(geometry)

        window_state = self.settings.value("window/state")
        if window_state is not None:
            self.restoreState(window_state)

    def _restore_panel_settings(self) -> None:
        self.settings.beginGroup("panels")
        count = self._settings_int("count", default=0)
        count = max(0, min(count, 16))

        if count == 0:
            self.settings.endGroup()
            self.add_keithley_panel()
            return

        for index in range(count):
            self.settings.beginGroup(str(index))
            panel_settings = {
                key: self.settings.value(key)
                for key in self.PANEL_SETTING_KEYS
                if self.settings.value(key) is not None
            }
            self.settings.endGroup()
            self.add_keithley_panel(panel_settings, log_added=False)

        self.settings.endGroup()
        self._append_global_log(f"Restored {count} saved Keithley panel(s).")

    def _save_settings(self) -> None:
        self.settings.setValue("window/geometry", self.saveGeometry())
        self.settings.setValue("window/state", self.saveState())

        self.settings.beginGroup("panels")
        self.settings.remove("")
        self.settings.setValue("count", len(self.panels))
        for index, panel in enumerate(self.panels):
            self.settings.beginGroup(str(index))
            for key, value in panel.export_settings().items():
                self.settings.setValue(key, value)
            self.settings.endGroup()
        self.settings.endGroup()
        self.settings.sync()

    def _settings_int(self, key: str, *, default: int) -> int:
        value = self.settings.value(key, default)
        try:
            return int(value)
        except (TypeError, ValueError):
            return default

    def _run_worker(
        self,
        function,
        on_result=None,
        on_error=None,
        on_finished=None,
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
                self._append_global_log(f"ERROR: {exc}")

        def cleanup() -> None:
            self._workers.discard(worker)
            if on_finished is not None:
                on_finished()

        worker.signals.error.connect(handle_error)
        worker.signals.finished.connect(cleanup)
        self.thread_pool.start(worker)

    def _append_global_log(self, message: str) -> None:
        stamp = datetime.now().strftime("%H:%M:%S")
        self.global_log.append(f"[{stamp}] {message}")

    def _apply_style(self) -> None:
        self.setStyleSheet(
            """
            QMainWindow {
                background: #f3f4f6;
            }
            QLabel#windowTitle {
                font-size: 18px;
                font-weight: 700;
                color: #111827;
            }
            QToolBar {
                background: #ffffff;
                border-bottom: 1px solid #d7dce2;
                spacing: 8px;
                padding: 6px;
            }
            QPushButton, QToolButton {
                background: #ffffff;
                border: 1px solid #b8c0cc;
                border-radius: 4px;
                padding: 5px 10px;
                color: #111827;
            }
            QPushButton:hover, QToolButton:hover {
                background: #eef2f7;
            }
            QPushButton:disabled, QToolButton:disabled {
                color: #8b95a1;
                background: #edf0f3;
            }
            QLineEdit, QComboBox {
                background: #ffffff;
                border: 1px solid #b8c0cc;
                border-radius: 4px;
                padding: 4px 6px;
                min-height: 24px;
            }
            QTextEdit {
                background: #ffffff;
                border: 1px solid #d2d8e0;
                border-radius: 4px;
                color: #1f2937;
                font-family: Consolas, monospace;
                font-size: 11px;
            }
            QFrame#keithleyPanel {
                background: #ffffff;
                border: 1px solid #ccd3dd;
                border-radius: 8px;
            }
            QLineEdit#panelName {
                font-weight: 700;
                font-size: 14px;
            }
            QFrame#displayFrame {
                background: #151a21;
                border: 1px solid #303846;
                border-radius: 6px;
            }
            QLabel#displayLabel {
                color: #9aa7b5;
                font-size: 10px;
                font-weight: 700;
            }
            QLabel#displayValue {
                color: #f3f8ff;
                font-size: 15px;
                font-weight: 700;
            }
            QLabel#noticeLabel {
                color: #9a5a00;
                font-size: 11px;
                font-weight: 600;
            }
            """
        )
