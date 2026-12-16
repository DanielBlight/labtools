"""HORIBA controls and results embedded in the existing Intensity map page."""

from pathlib import Path
from uuid import uuid4

import numpy as np
from matplotlib.backends.backend_qtagg import FigureCanvasQTAgg, NavigationToolbar2QT
from matplotlib.figure import Figure
from PyQt6.QtCore import QTimer
from PyQt6.QtWidgets import (
    QAbstractSpinBox,
    QCheckBox,
    QComboBox,
    QDoubleSpinBox,
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QProgressBar,
    QPushButton,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from labtools.acquisition.horiba_intensity import Settings, new_result
from labtools.gui.compact_plot import repair_plot_geometry
from labtools.gui.retained_run_controls import allow_replacement
from labtools.gui.workspace_studio import add_card, install_map_colour_limits
from labtools.runtime.horiba_focus import HoribaFocusJob, save_plane, save_stack
from labtools.runtime.horiba_intensity import HoribaIntensitySession, MapDisconnectError
from labtools.runtime.operator_spectrum import ensure_operator_spectrum
from labtools.visualisation.intensity_map import (
    MIRROR_Y_PER_X_SCALE,
    PlotSettings,
    colour_mapping,
)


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
        self.focus_run = None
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
        self.start_button.setObjectName("primaryButton")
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
        self.release_after_map = QCheckBox("Release HORIBA connection after map")
        self.release_after_map.setToolTip(
            "Disconnect after a single map or the entire Z focus stack, including after Stop. "
            "Untick to keep the connection warm. Test exposure is unchanged."
        )
        actions.addWidget(self.release_after_map)
        actions.addWidget(self.disconnect_button)
        actions.addWidget(self.save_result_button)
        self.focus_plane = QComboBox()
        self.focus_plane.setToolTip("Select a retained HORIBA Z-focus plane")
        self.focus_plane.currentIndexChanged.connect(self._show_focus_plane)
        self.focus_plane.hide()
        actions.addWidget(self.focus_plane)
        actions.addWidget(self.connection)
        actions.addWidget(self.status)
        self.start_button.clicked.connect(self._start)
        self.preview_button.clicked.connect(self._preview)
        self.stop_button.clicked.connect(self.request_stop)
        self.disconnect_button.clicked.connect(self.disconnect)
        self.save_result_button.clicked.connect(self.save)
        self.figure = Figure()
        self.canvas = FigureCanvasQTAgg(self.figure)
        self.toolbar = NavigationToolbar2QT(self.canvas, panel)
        self.axes = self.figure.add_subplot()
        self.axes.set_title("HORIBA intensity")
        self.colourbar = None
        self._image = None
        self._plot_values = None
        self._plot_summary = "No map acquired"
        self.plot_meta = QLabel(self._plot_summary)
        self.progress = QProgressBar()
        self.progress.setRange(0, 1)
        self.progress.setValue(0)
        self.log_colour_scale = QCheckBox("Log colour scale")
        self.custom_colour_limits = QCheckBox("Manual limits")
        self.colour_min, self.colour_max = QDoubleSpinBox(), QDoubleSpinBox()
        for box, value in ((self.colour_min, 0), (self.colour_max, 1000)):
            # Dark-subtracted CCD counts may be negative in linear mode.
            box.setRange(-1e15, 1e15)
            box.setDecimals(3)
            box.setSingleStep(100)
            box.setButtonSymbols(QAbstractSpinBox.ButtonSymbols.NoButtons)
            box.setValue(value)
            box.valueChanged.connect(self._refresh_colours)
        install_map_colour_limits(self)
        self.log_colour_scale.toggled.connect(self._refresh_colours)
        self.custom_colour_limits.toggled.connect(self._toggle_limits)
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
        auto_release = not preview and self.release_after_map.isChecked()
        try:
            focus = getattr(self.panel, "focus_controls", None)
            if not preview and focus is not None and focus.enabled.isChecked():
                self.job = HoribaFocusJob(self.session, focus.stage, focus.plan(), settings,
                                          self._auto_root, self._export_plot_settings(), auto_release=auto_release)
            else:
                self.job = self.session.submit(settings, result, preview=preview, auto_release=auto_release)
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
        self.colourbar = None
        self._image = None
        self._plot_values = None
        self._plot_summary = "Waiting for test exposure" if preview else "Waiting for map data"
        self.plot_meta.setText(self._plot_summary)
        self.progress.setRange(0, 1 if preview else result["map"].size)
        self.progress.setValue(0)
        self._set_colour_controls_enabled(not preview)
        self.toolbar.update()
        if not preview:
            self._draw(result)
        else:
            repair_plot_geometry(self)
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
            self.status.setText(f"HORIBA disconnect could not start: {error}")
            return
        self._switch_to_spad = switch_to_spad
        self.disconnecting = True
        self.status.setText("Disconnecting HORIBA…")
        self.refresh()
        self.timer.start()

    def refresh(self):
        state = "Faulted" if self.session.faulted else "Ready / reserved" if self.session.connected else "Disconnected"
        if self.disconnecting and not self.session.faulted:
            state = "Disconnecting"
        self.connection.setText(f"{state} | session {self.session.generation} | {self.session.frame_count} frames")
        available = not self.busy and not self.session.faulted
        self.setEnabled(not self.busy)
        self.scan_card.setEnabled(not self.busy)
        focus = getattr(self.panel, "focus_controls", None)
        if focus is not None and (self.busy or self.panel.detector_selector.currentIndex() == 1):
            focus.setEnabled(not self.busy)
        self.release_after_map.setEnabled(not self.busy)
        self.focus_plane.setEnabled(not self.busy)
        self.output_card.setEnabled(not self.busy)
        self.start_button.setEnabled(available)
        self.preview_button.setEnabled(available)
        self.stop_button.setEnabled(self.busy and not self.disconnecting and not self.stopping)
        self.disconnect_button.setEnabled(not self.busy and self.session.connected)
        self.save_result_button.setEnabled(not self.busy and self.last_result is not None)

    def _resize_plot(self, _event):
        repair_plot_geometry(self)

    def _set_colour_controls_enabled(self, enabled):
        for control in (self.log_colour_scale, self.custom_colour_limits, self.colour_limits_widget):
            control.setEnabled(enabled)

    def _toggle_limits(self, checked):
        self.colour_limits_widget.setVisible(checked)
        self._refresh_colours()

    def _refresh_colours(self, *_):
        if self._image is None or self._plot_values is None:
            return
        use_log = self.log_colour_scale.isChecked()
        settings = PlotSettings(use_log_scale=use_log)
        detail = ""
        if self.custom_colour_limits.isChecked():
            manual = PlotSettings(use_log_scale=use_log, vmin_cps=self.colour_min.value(),
                                  vmax_cps=self.colour_max.value())
            try:
                manual.validate()
            except ValueError as error:
                detail = f" {error} Showing automatic limits."
            else:
                settings = manual
        display, norm = colour_mapping(self._plot_values, settings)
        self._image.set_data(display)
        self._image.set_norm(norm)
        self.colourbar.update_normal(self._image)
        if use_log:
            detail += " Log display hides zero and negative values."
        self.plot_meta.setText(self._plot_summary + detail)
        repair_plot_geometry(self)
        self.canvas.draw_idle()

    def _draw(self, result):
        x, y = result["x"], result["y"]
        data = result["map"].copy()
        self._plot_values = data
        if self._image is None:
            dx, dy = (x[1] - x[0]) / 2, (y[1] - y[0]) / 2
            self._image = self.axes.imshow(
                data, origin="lower", aspect=MIRROR_Y_PER_X_SCALE, interpolation="nearest",
                cmap="inferno", extent=(x[0] - dx, x[-1] + dx, y[0] - dy, y[-1] + dy),
            )
            mode = "Zero order" if self._running_settings.mode == "zero" else "Fixed centre"
            self.axes.set(xlabel="Mirror X voltage (V)", ylabel="Mirror Y voltage (V)", title=f"HORIBA · {mode}")
            self.colourbar = self.figure.colorbar(self._image, ax=self.axes, pad=.03)
            self.colourbar.set_label("Summed CCD counts per exposure")
            self.toolbar.push_current()
        self.progress.setValue(self._count)
        self._plot_summary = f"{self._count}/{data.size} pixels · session {self.session.generation}."
        self._refresh_colours()

    def poll(self):
        if self.job is None:
            return
        if isinstance(self.job, HoribaFocusJob):
            self._poll_focus(self.job)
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
            message = f"Disconnect failed: {error}" if error else "HORIBA disconnected."
            self.status.setText(message)
        elif self._previewing and "preview" in result and error is None:
            total, peak, raw = result["preview"]
            axis = result["axis"]
            self.axes.plot(axis, raw)
            self.axes.fill_between(axis, 0, raw, where=result["band"], alpha=.22)
            self.axes.set(xlabel="Detector column" if self._running_settings.mode == "zero" else "Wavelength (nm)",
                          ylabel="Raw CCD counts", title="Test exposure (no scan-mirror movement)")
            self.progress.setValue(1)
            self.plot_meta.setText("Raw detector trace · map colour controls do not apply.")
            repair_plot_geometry(self)
            self.toolbar.push_current()
            self.canvas.draw_idle()
            self.status.setText(f"Drive {result['actual']:.3f} nm · peak raw {peak:.6g} · summed {total:.6g}. "
                                "Check for clipping before mapping.")
        else:
            disconnect_error = error if isinstance(error, MapDisconnectError) else None
            acquisition_error = None if disconnect_error is not None else error
            state = "failed" if acquisition_error else "stopped" if count < result["map"].size else "complete"
            if self._previewing:
                state = "failed" if acquisition_error else "stopped"
            if count:
                self.last_result = result
                self.focus_run = None
                self.focus_plane.clear()
                self.focus_plane.hide()
                self.settings = self._running_settings
                self.result_saved = False
                self._state = state
            pixels = "pixel" if count == 1 else "pixels"
            message = f"{state.capitalize()}: {count} {pixels}."
            if acquisition_error is not None:
                message += f" {acquisition_error}"
            if disconnect_error is not None:
                message += f" Disconnect failed: {disconnect_error}."
            if count and self._auto_root is not None:
                try:
                    path = self.session.output_folder(self._auto_root) / "map.npz"
                    self._save(path)
                except Exception as exc:  # noqa: BLE001 - report export failure without losing the map
                    message += f" Autosave failed; retained map can still be saved: {exc}"
                else:
                    message += f" Saved: {path}"
            self.status.setText(message)
        self.refresh()
        if getattr(self, "_switch_to_spad", False):
            self._switch_to_spad = False
            if error is None:
                self.panel.detector_selector.setCurrentIndex(0)

    def _export_plot_settings(self):
        if not hasattr(self, "log_colour_scale"):
            return PlotSettings()
        use_log = self.log_colour_scale.isChecked()
        if self.custom_colour_limits.isChecked():
            limits = PlotSettings(use_log_scale=use_log, vmin_cps=self.colour_min.value(),
                                  vmax_cps=self.colour_max.value())
            try:
                limits.validate()
            except ValueError:
                pass  # The live plot also falls back to automatic limits.
            else:
                return limits
        return PlotSettings(use_log_scale=use_log)

    def _poll_focus(self, job):
        done = job.done()
        data = job.current
        if data is not None:
            count = int(np.isfinite(data['map']).sum())
            if data is not self._running_result or count != self._count:
                self._running_result, self._count = data, count
                if count:
                    self._draw(data)
        if not done:
            if not self.stopping and job.run is not None:
                index = len(job.run['maps']) + int(job.run['active'] is not None)
                self.status.setText(f"Z focus plane {index} · {self._count} CCD pixels")
            self.refresh()
            return
        self.timer.stop()
        try:
            error = job.result()
        except Exception as exc:  # noqa: BLE001 - report the worker failure
            error = exc
        self.job = None
        run = job.run
        if run is not None:
            run['maps'][:] = [entry for entry in run['maps'] if np.isfinite(entry['result'].data['map']).any()]
        if run is not None and run['maps']:
            self.focus_run = run
            self.settings = self._running_settings
            self.result_saved = job.saved_path is not None
            self.focus_plane.blockSignals(True)
            self.focus_plane.clear()
            for entry in run['maps']:
                self.focus_plane.addItem(f"Sweep {entry['sweep'] + 1}, Z DC {entry['requested_dc_v']:g} V")
            self.focus_plane.setCurrentIndex(len(run['maps']) - 1)
            self.focus_plane.blockSignals(False)
            self.focus_plane.show()
            self._show_focus_plane(self.focus_plane.currentIndex())
        count = len(run['maps']) if run else 0
        state = run['status'] if run else 'failed'
        message = f"Z focus stack {state}: {count} maps retained."
        if job.saved_path is not None:
            message += f" Saved: {job.saved_path}"
        if error is not None:
            message += f" Acquisition or motion cleanup failed: {error}"
        if job.save_error is not None:
            message += f" Autosave failed; retained stack can still be saved: {job.save_error}"
        if job.disconnect_error is not None:
            message += f" Disconnect failed: {job.disconnect_error}."
        self.status.setText(message)
        self.refresh()

    def _show_focus_plane(self, index):
        if self.busy or self.focus_run is None or not 0 <= index < len(self.focus_run['maps']):
            return
        self.last_result = self.focus_run['maps'][index]['result'].data
        self._running_settings = self.settings
        self._count = int(np.isfinite(self.last_result['map']).sum())
        self.figure.clear()
        self.axes = self.figure.add_subplot()
        if hasattr(self, 'colourbar'):
            self.colourbar = None
            self._set_colour_controls_enabled(True)
            self.progress.setRange(0, self.last_result['map'].size)
            self.toolbar.update()
        self._image = None
        self._draw(self.last_result)
        self.axes.set_title(self.focus_plane.itemText(index))
        self.canvas.draw_idle()

    def _save(self, path):
        save_plane(path, self.last_result, self.settings, self.runtime.backend,
                   self.panel.workspace.plan.configuration_id, self._state, self._export_plot_settings())
        self.result_saved = True

    def save(self):
        if self.busy or self.last_result is None:
            return
        if self.focus_run is not None:
            root = QFileDialog.getExistingDirectory(self, "Save retained HORIBA focus stack in folder")
            if root:
                try:
                    path = Path(root) / ('horiba-focus-' + uuid4().hex[:12])
                    save_stack(path, self.focus_run, self.settings, self.runtime.backend,
                               self.panel.workspace.plan.configuration_id, self._export_plot_settings())
                except Exception as error:  # noqa: BLE001 - keep the stack retryable
                    self.status.setText(f"Save failed; retained stack is unchanged: {error}")
                else:
                    self.result_saved = True
                    self.status.setText(f"Saved focus stack: {path}")
            return
        path, _ = QFileDialog.getSaveFileName(self, "Save HORIBA intensity map", "horiba-map.npz", "NumPy archive (*.npz)")
        if path:
            try:
                path = Path(path).with_suffix(".npz")
                self._save(path)
            except Exception as error:  # noqa: BLE001 - keep the map retryable
                self.status.setText(f"Save failed; retained map is unchanged: {error}")
            else:
                self.status.setText(f"Saved {self._state} map: {path}")
