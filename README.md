# Keithley 2400 Multi SourceMeter Control

Standalone PySide6 front-panel application for controlling multiple real Keithley 2400 SourceMeter instruments through pyvisa.

This project is intended to run inside a local Python `.venv`. It does not include simulation mode, Conda setup, or notebook workflow.

## Install

From this project folder:

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
pip install -r requirements.txt
```

Real Keithley 2400 control through GPIB requires a GPIB cable/controller, the correct Keithley GPIB address, and a system-wide VISA runtime/backend such as NI-VISA, Keysight VISA, or another pyvisa-compatible backend. The Python package `pyvisa` is installed inside this project's local `.venv` from `requirements.txt`; the VISA runtime itself must be installed on Windows separately.

## Run With The Windows Launcher

Double-click:

```text
launch_keithley2400_panel.bat
```

The launcher locates this project folder, creates `.venv` if needed, activates it, upgrades pip, installs `requirements.txt`, and starts the app with `python main.py`. If setup or launch fails, the terminal stays open so the error can be read.

## Run Manually

```powershell
.\.venv\Scripts\Activate.ps1
python main.py
```

## Connect Real Keithley 2400 Instruments Through GPIB

1. Power on the Keithley 2400 instruments.
2. Connect each instrument to the PC through a GPIB cable/controller.
3. Confirm each Keithley 2400 has a unique GPIB address, such as address 1, 2, 3, or 24.
4. Install NI-VISA or another compatible VISA backend system-wide.
5. Start the app by double-clicking `launch_keithley2400_panel.bat`.
6. Click `Scan All GPIB` in the toolbar or `Scan GPIB` in an individual panel.
7. Select a detected GPIB resource, such as `GPIB0::24::INSTR`, or manually type the GPIB resource address.
8. Click `Connect`.
9. Confirm the detected `*IDN?` identity before enabling output.

The app shows GPIB resources first. Non-GPIB VISA resources are hidden by default in each panel and can be shown with the `Show all VISA resources` checkbox or the toolbar `Scan All VISA` button.

Each panel controls one independent Keithley 2400. The main window centrally reserves GPIB/VISA resources during connection, so two panels cannot connect to the same address at the same time, including manually typed addresses.

The panel area uses a responsive grid: on a wide monitor, Keithley panels appear side by side; on a narrower window, they stack vertically. A single global log at the bottom records all panel events.

The app remembers safe UI settings from the previous session, including panel count, panel names, GPIB/VISA addresses, voltage limits, compliance current, ramp settings, polling interval, and window geometry. It does not auto-connect, restore output ON, or restart ramps on launch.

The running application sets its own Windows taskbar identity and icon when launched from `launch_keithley2400_panel.bat`.

## GPIB Troubleshooting

- If no GPIB resources are found, check that the GPIB controller is connected, the Keithley 2400 is powered on, the GPIB address is correct, and NI-VISA or another VISA backend is installed.
- If the app reports that PyVISA is installed but no VISA backend was found, install NI-VISA or another compatible VISA backend on Windows.
- If a manually typed address fails, verify the exact resource string, for example `GPIB0::24::INSTR`.
- Use one unique GPIB address per physical Keithley 2400.

## Safety Notes

- There is no simulation mode. Buttons send real SCPI commands to real hardware.
- Set conservative minimum/maximum voltage limits before applying voltage.
- `Ramp to Voltage` ramps from the current setpoint to the entered voltage using the panel's Ramp Step and Ramp Delay settings.
- Set an appropriate compliance current before enabling output.
- On connect, the app configures voltage-source/current-measure mode and attempts `:OUTP OFF`.
- Current polling starts when output is turned ON and stops when output is OFF. This avoids repeated `:READ?` timeouts on Keithley units that do not return measurements while the source output is disabled.
- On disconnect, the app attempts `:OUTP OFF` before closing the VISA session.
- `Safe Shutdown` ramps the source setting to `0 V` using the panel ramp step/delay, then turns output off.
- `Output OFF All` sends immediate output-off commands to all connected panels.
- `Safe Shutdown All` ramps all connected panels to `0 V`, then turns outputs off.
- Avoid enabling output until wiring, device limits, compliance, and voltage limits have been checked.

## Project Structure

```text
main.py
requirements.txt
controllers/
  keithley2400.py
ui/
  main_window.py
  keithley_panel.py
utils/
  formatting.py
```
