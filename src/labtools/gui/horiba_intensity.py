"""HORIBA controls and results embedded in the existing Intensity map page."""

from pathlib import Path

import numpy as np
from matplotlib.backends.backend_qtagg import FigureCanvasQTAgg
from matplotlib.figure import Figure
from PyQt6.QtCore import QTimer
from PyQt6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDoubleSpinBox,
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from labtools.acquisition.horiba_intensity import Settings, new_result, save_map
from labtools.gui.retained_run_controls import allow_replacement
from labtools.gui.workspace_studio import add_card
from labtools.runtime.horiba_intensity import HoribaIntensitySession
from labtools.runtime.operator_spectrum import ensure_operator_spectrum


class HoribaMapControls(QWidget):
    def __init__(self, panel, scan_card, output_card):
        super().__init__(panel)
        self.panel = panel
        self.scan_card = scan_card
        self.output_card = output_card
        self.runtime = ensure_operator_spectrum(panel.workspace)
        self.session = HoribaIntensitySession(self.runtime)
        self.runtime.intensity = self.session
        self.job = None
        self.last_result = None
        self.result_saved = False
        self.disconnecting = False
        self.stopping = False
        self.settings = None
        controls = QVBoxLayout(self)
        controls.setContentsMargins(0, 0, 0, 0)

        def number(low, high, value):
            box = QDoubleSpinBox()
            box.setDecimals(3)
            box.setRange(low, high)
            box.setValue(value)
            return box

        self.detector = QComboBox()
        for name in panel.workspace.plan.hardware_settings["detectors"]:
            self.detector.addItem(name.title(), name)
        self.mode = QComboBox()
        self.mode.addItem("Fixed centre", "fixed")
        self.mode.addItem("Zero order", "zero")
        self.centre = number(.001, 1500, 900)
        self.low = number(.001, 2200, 895)
        self.high = number(.001, 2200, 905)
        self.exposure = number(.065, 10, .065)
        self.slit = number(.001, 2, .05)
        self.gain, self.speed = QComboBox(), QComboBox()
        add_card(controls, "HORIBA CCD", [
            ("Detector preset", self.detector), ("Optical mode", self.mode),
            ("Exposure per frame (s)", self.exposure), ("Gain", self.gain),
            ("Readout", self.speed), ("Entrance slit (mm)", self.slit),
        ])
        self.band = add_card(controls, "Fixed-centre wavelength band", [
            ("Centre (nm)", self.centre), ("Band from (nm)", self.low), ("Band to (nm)", self.high),
        ])
        self.mode.currentIndexChanged.connect(self._mode_changed)
        self.detector.currentIndexChanged.connect(self._preset_changed)
        syncerity = self.detector.findData("syncerity")
        if syncerity >= 0:
            self.detector.setCurrentIndex(syncerity)
        self._preset_changed()
        self.start_button = QPushButton("Start map")
        self.preview_button = QPushButton("Test exposure")
        self.stop_button = QPushButton("Stop")
        self.disconnect_button = QPushButton("Disconnect HORIBA")
        self.save_result_button = QPushButton("Save results…")
        self.status = QLabel("Disconnected. Test exposure does not move the scan mirror.")
        self.status.setWordWrap(True)
        self.status.setMinimumWidth(0)
        self.dark = QCheckBox("Subtract one median dark per run")
        self.dark.setChecked(True)
        self.warmup = QSpinBox()
        self.warmup.setRange(0, 30)
        self.warmup.setValue(5)
        self.connection = QLabel("Disconnected")
        self.connection.setWordWrap(True)
        details_toggle = QPushButton("Acquisition details")
        details_toggle.setCheckable(True)
        controls.addWidget(details_toggle)
        details = add_card(controls, "Three-frame median per map point", [
            ("Discarded dark frames", self.warmup), (None, self.dark),
            (None, QLabel("Saved files include raw frame sums, peaks and acquisition order.")),
        ])
        details.hide()
        details_toggle.toggled.connect(details.setVisible)
        self.actions = QWidget(panel)
        actions = QVBoxLayout(self.actions)
        actions.setContentsMargins(0, 0, 0, 0)
        row = QHBoxLayout()
        for button in (self.preview_button, self.start_button, self.stop_button):
            row.addWidget(button)
        actions.addLayout(row)
        actions.addWidget(self.disconnect_button)
        actions.addWidget(self.save_result_button)
        actions.addWidget(self.connection)
        actions.addWidget(self.status)
        self.start_button.clicked.connect(self._start)
        self.preview_button.clicked.connect(self._preview)
        self.stop_button.clicked.connect(self.request_stop)
        self.disconnect_button.clicked.connect(self.disconnect)
        self.save_result_button.clicked.connect(self.save)
        self.figure = Figure(layout="constrained")
        self.canvas = FigureCanvasQTAgg(self.figure)
        self.axes = self.figure.add_subplot()
        self.axes.set_title("HORIBA intensity")
        self.timer = QTimer(self)
        self.timer.setInterval(160)
        self.timer.timeout.connect(self.poll)
        self.refresh()

    @property
    def retained_run(self):
        return self

    def unsaved(self):
        return self.last_result is not None and not self.result_saved

    @property
    def busy(self):
        return self.job is not None

    def _mode_changed(self):
        self.band.setVisible(self.mode.currentData() == "fixed")

    def _preset_changed(self):
        options = self.panel.workspace.plan.hardware_settings["detectors"][self.detector.currentData()]
        for box, key, initial in ((self.gain, "gains", 0 if self.detector.currentData() == "syncerity" else 1),
                                  (self.speed, "speeds", options["default_speed"])):
            box.clear()
            for label, token in options[key]:
                box.addItem(label, token)
            box.setCurrentIndex(max(0, box.findData(initial)))
        self.exposure.setMinimum(options["minimum_exposure_s"])

    def snapshot(self):
        p = self.panel
        return Settings(
            preset=self.detector.currentData(), mode=self.mode.currentData(), centre=self.centre.value(),
            low=self.low.value(), high=self.high.value(), exposure=self.exposure.value(), gain=self.gain.currentData(),
            speed=self.speed.currentData(), slit=self.slit.value(), dark=self.dark.isChecked(), warmup=self.warmup.value(),
            x0=p.x_start.value(), x1=p.x_stop.value(), y0=p.y_start.value(), y1=p.y_stop.value(),
            nx=p.x_points.value(), ny=p.y_points.value(), settle=p.settle.value(), serpentine=p.serpentine.isChecked(),
        )

    def _start(self):
        self.launch(False)

    def _preview(self):
        self.launch(True)

    def launch(self, preview):
        if self.busy or self.panel.map_controller.busy or (not preview and not allow_replacement(self, "HORIBA intensity")):
            return
        self._auto_root = None
        if not preview and self.panel.save_results.isChecked():
            root = self.panel.output_root.text().strip()
            if not root:
                self.status.setText("Choose a map output folder or turn off automatic saving.")
                return
            self._auto_root = Path(root)
        settings = self.snapshot()
        result = new_result(settings)
        try:
            self.job = self.session.submit(settings, result, preview=preview)
        except (ValueError, RuntimeError, OSError) as error:
            self.status.setText(str(error))
            return
        self.stopping = False
        self._previewing = preview
        self._running_result = result
        self._running_settings = settings
        self._count = 0
        self.figure.clear()
        self.axes = self.figure.add_subplot()
        self._image = None
        self.canvas.draw_idle()
        self.status.setText("Preparing HORIBA. Allow time for grating movement and warm-up.")
        self.refresh()
        self.timer.start()

    def request_stop(self):
        if self.busy and not self.disconnecting:
            self.stopping = True
            self.job.cancel()
            self.status.setText("Stopping after the current device operation…")
            self.refresh()

    def disconnect(self, _checked=False, *, switch_to_spad=False):
        if self.busy or not self.session.connected:
            return
        try:
            self.job = self.session.disconnect()
        except RuntimeError as error:
            self.status.setText(str(error))
            return
        self._switch_to_spad = switch_to_spad
        self.disconnecting = True
        self.status.setText("Disconnecting HORIBA…")
        self.refresh()
        self.timer.start()

    def refresh(self):
        state = "Faulted" if self.session.faulted else "Ready / reserved" if self.session.connected else "Disconnected"
        self.connection.setText(f"{state} | session {self.session.generation} | {self.session.frame_count} frames")
        available = not self.busy and not self.session.faulted
        self.setEnabled(not self.busy)
        self.scan_card.setEnabled(not self.busy)
        self.output_card.setEnabled(not self.busy)
        self.start_button.setEnabled(available)
        self.preview_button.setEnabled(available)
        self.stop_button.setEnabled(self.busy and not self.disconnecting and not self.stopping)
        self.disconnect_button.setEnabled(not self.busy and self.session.connected)
        self.save_result_button.setEnabled(not self.busy and self.last_result is not None)

    def _draw(self, result):
        x, y = result["x"], result["y"]
        data = result["map"].copy()
        low, high = float(np.nanmin(data)), float(np.nanmax(data))
        if self._image is None:
            dx, dy = (x[1] - x[0]) / 2, (y[1] - y[0]) / 2
            self._image = self.axes.imshow(data, origin="lower", aspect="auto", interpolation="nearest",
                                          extent=(x[0]-dx, x[-1]+dx, y[0]-dy, y[-1]+dy))
            mode = "Zero order" if self._running_settings.mode == "zero" else "Fixed centre"
            self.axes.set(xlabel="Mirror X (V)", ylabel="Mirror Y (V)", title=f"HORIBA · {mode}")
            self.figure.colorbar(self._image, ax=self.axes, label="Summed CCD counts per exposure")
        else:
            self._image.set_data(data)
        self._image.set_clim(low, high if high > low else low + 1)
        self.canvas.draw_idle()

    def poll(self):
        if self.job is None:
            return
        done = self.job.done()
        if not self.disconnecting:
            result = self._running_result
            count = int(np.isfinite(result["map"]).sum())
            if count != self._count:
                self._count = count
                self._draw(result)
                if not self.stopping:
                    self.status.setText(f"{count}/{result['map'].size} pixels · session {self.session.generation}")
        if not done:
            self.refresh()
            return
        self.timer.stop()
        try:
            error = self.job.result()
        except Exception as exc:  # noqa: BLE001 - report the worker failure
            error = exc
        self.job = None
        if self.disconnecting:
            self.disconnecting = False
            self.status.setText(f"Disconnect failed: {error}" if error else "Disconnected. Spectrum and SPAD are available.")
        elif self._previewing and "preview" in result and error is None:
            total, peak, raw = result["preview"]
            axis = result["axis"]
            self.axes.plot(axis, raw)
            self.axes.fill_between(axis, 0, raw, where=result["band"], alpha=.22)
            self.axes.set(xlabel="Detector column" if self._running_settings.mode == "zero" else "Wavelength (nm)",
                          ylabel="Raw CCD counts", title="Test exposure (no scan-mirror movement)")
            self.canvas.draw_idle()
            self.status.setText(f"Drive {result['actual']:.3f} nm · peak raw {peak:.6g} · summed {total:.6g}. "
                                "Check for clipping before mapping.")
        else:
            if count:
                self.last_result = result
                self.settings = self._running_settings
                self.result_saved = False
                self._state = "failed" if error else "stopped" if self.stopping else "complete"
            self.status.setText(f"Failed: {error}" if error else f"{'Stopped' if self.stopping else 'Complete'}: {count} pixels.")
            if count and self._auto_root is not None:
                try:
                    path = self.session.output_folder(self._auto_root) / "map.npz"
                    self._save(path)
                except OSError as exc:
                    self.status.setText(f"Autosave failed; retained map can still be saved: {exc}")
        self.refresh()
        if getattr(self, "_switch_to_spad", False):
            self._switch_to_spad = False
            if error is None:
                self.panel.detector_selector.setCurrentIndex(0)

    def _save(self, path):
        save_map(path, self.last_result, self.settings, self.runtime.backend,
                 self.panel.workspace.plan.configuration_id, self._state)
        self.result_saved = True
        self.status.setText(f"Saved {self._state} map: {path}")

    def save(self):
        if self.busy or self.last_result is None:
            return
        path, _ = QFileDialog.getSaveFileName(self, "Save HORIBA intensity map", "horiba-map.npz", "NumPy archive (*.npz)")
        if path:
            try:
                self._save(Path(path).with_suffix(".npz"))
            except OSError as error:
                self.status.setText(f"Save failed; retained map is unchanged: {error}")
