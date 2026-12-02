"""Standalone iHR intensity mapping trial; no main workspace UI or recipe edits."""

from __future__ import annotations

import argparse
import asyncio
import json
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from dataclasses import asdict, dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from time import monotonic

import numpy as np

from labtools.acquisition.hyperspectral import _atomic_savez
from labtools.config.horiba_presets import detector_options
from labtools.config.spectrum import DETECTOR_SHAPES


@dataclass(frozen=True)
class Settings:
    preset: str = "syncerity"
    mode: str = "fixed"
    centre: float = 900.0
    low: float = 895.0
    high: float = 905.0
    exposure: float = .065
    gain: int = 0
    speed: int = 0
    slit: float = .05
    x0: float = -.1
    x1: float = .1
    y0: float = -.1
    y1: float = .1
    nx: int = 5
    ny: int = 5
    settle: float = .01
    dark: bool = True
    warmup: int = 5

    def validate(self, vmin, vmax):
        options = detector_options(self.preset)
        if self.mode not in {"fixed", "zero"}:
            raise ValueError("Invalid measurement mode")
        if not (options["minimum_exposure_s"] <= self.exposure <= 10 and .001 <= self.slit <= 2):
            raise ValueError("Use a preset-valid exposure (up to 10 s) and slit between 0.001 and 2 mm")
        if self.gain not in dict(options["gains"]).values() or self.speed not in dict(options["speeds"]).values():
            raise ValueError("Gain or readout does not match the detector")
        if self.mode == "fixed" and not (0 < self.centre <= 1500 and 0 < self.low < self.high <= 2200):
            raise ValueError("Choose a positive centre (up to 1500 nm) and an increasing band")
        if not (vmin <= self.x0 < self.x1 <= vmax and vmin <= self.y0 < self.y1 <= vmax):
            raise ValueError("Choose increasing X/Y bounds inside the reviewed mirror voltage limits")
        if not (2 <= self.nx <= 100 and 2 <= self.ny <= 100 and 0 <= self.settle <= 2):
            raise ValueError("Use 2 to 100 points per axis and 0 to 2 s settle")


def select_band(axis, settings):
    if axis.ndim != 1 or not axis.size or not np.isfinite(axis).all():
        raise ValueError("Invalid detector axis")
    if settings.mode == "zero":
        return np.ones(axis.size, dtype=bool)
    delta = np.diff(axis)
    if not (np.all(delta > 0) or np.all(delta < 0)):
        raise ValueError("Fixed-centre wavelength axis is not strictly monotonic")
    if not axis.min() <= settings.low < settings.high <= axis.max():
        raise ValueError(f"Band is outside the single exposure ({axis.min():.2f} to {axis.max():.2f} nm)")
    band = (axis >= settings.low) & (axis <= settings.high)
    if not band.any():
        raise ValueError("No detector channels in the selected band")
    return band


@asynccontextmanager
async def real_detector(workspace, settings):
    spec = workspace.spectrometer_factory(preset=settings.preset)
    async with spec:
        await spec.configure(gain=settings.gain, speed=settings.speed,
                             exposure_time=settings.exposure, entrance_slit_width_mm=settings.slit)
        if settings.mode == "zero":
            from horiba_sdk.core.x_axis_conversion_type import XAxisConversionType

            # Use the installed grating. Do not send zero to wavelength calibration.
            await spec.mono.move_to_target_wavelength(0.0)
            await spec._wait_for_mono()
            actual = float(await spec.mono.get_current_wavelength())
            if not np.isfinite(actual) or abs(actual) > .2:
                raise RuntimeError(f"Zero-order drive verification failed: read back {actual:g} nm")
            await spec.ccd.set_x_axis_conversion_type(XAxisConversionType.NONE)
        else:
            actual = await spec.set_wavelength(settings.centre)
            if not np.isfinite(actual) or abs(actual - settings.centre) > .2:
                raise RuntimeError(f"Centre readback {actual:g} nm differs from target {settings.centre:g} nm")

        async def capture(light, _x, _y):
            if not await spec.ccd.get_acquisition_ready():
                raise RuntimeError("HORIBA CCD not ready")
            axis, values = await spec._acquire_single(open_shutter=light)
            if values.shape != (DETECTOR_SHAPES[settings.preset][1],):
                raise RuntimeError(f"Unexpected HORIBA spectral readout shape: {values.shape}")
            if settings.mode == "zero":
                axis = np.arange(values.size)
            return axis, values

        yield actual, capture


@asynccontextmanager
async def simulated_detector(_workspace, settings):
    actual = 0.0 if settings.mode == "zero" else settings.centre
    columns = DETECTOR_SHAPES[settings.preset][1]
    axis = np.arange(columns, dtype=float) if settings.mode == "zero" else actual + np.linspace(-30, 30, columns)
    centre, width = (columns / 2, 20) if settings.mode == "zero" else (actual, 4)

    async def capture(light, x, y):
        await asyncio.sleep(min(.05, settings.exposure))
        bump = 1000 * np.exp(-((x - .03)**2 + (y + .04)**2) / .006)
        values = 10 + (bump * np.exp(-.5 * ((axis - centre) / width)**2) if light else np.zeros(axis.size))
        return axis, values

    yield actual, capture


class PersistentQuickDetector:
    """Keep the SDK and its reservation on one live event loop."""

    def __init__(self, workspace, detector):
        self.workspace = workspace
        self.detector = detector
        self.loop = asyncio.new_event_loop()
        self.worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="horiba-quick-map")
        self.worker.submit(self._serve)
        self.context = None
        self.capture = None
        self.warmup_sums = ()
        self.warmup_peaks = ()
        self.batch = None
        self.key = None
        self.frame_count = 0
        self.generation = 0
        self.connected = False
        self.faulted = False

    def _serve(self):
        asyncio.set_event_loop(self.loop)
        try:
            self.loop.run_forever()
        finally:
            self.loop.close()

    def submit(self, coro):
        return asyncio.run_coroutine_threadsafe(coro, self.loop)

    @staticmethod
    def signature(settings):
        return (settings.preset, settings.mode, settings.centre if settings.mode == "fixed" else None,
                settings.exposure, settings.gain, settings.speed, settings.slit, settings.warmup)

    async def disconnect(self):
        if self.context is None:
            return
        self.connected = False
        context, self.context = self.context, None
        try:
            await context.__aexit__(None, None, None)
        except BaseException:
            self.faulted = True
            raise
        else:
            self.capture = None
            self.batch.release()
            self.batch = None
            self.key = None

    async def prepare(self, settings, stop, result):
        from labtools.runtime.workflow_batch import Batch

        if self.faulted:
            raise RuntimeError("HORIBA cleanup is uncertain. Close the tool before reconnecting.")
        key = self.signature(settings)
        if stop.is_set():
            return False
        if self.connected and self.key == key:
            result["reused_session"] = True
            return True
        await self.disconnect()
        if stop.is_set():
            return False
        # Map and Spectrum can share resources. Reserve both once, open the mirror only during a map.
        self.batch = Batch(self.workspace._ownership, ("Spectrum", "Intensity map"))
        context = self.detector(self.workspace, settings)
        try:
            with self.batch.borrow("Spectrum"):
                self.actual, self.capture = await context.__aenter__()
        except BaseException:
            self.faulted = True
            raise
        self.context = context
        self.generation += 1
        self.frame_count = 0
        with self.batch.borrow("Spectrum"):
            for _ in range(settings.warmup):
                if stop.is_set():
                    await self.disconnect()
                    return False
                _, values = await self.read(False, 0, 0)
                result["warmup_sums"].append(float(values.sum()))
                result["warmup_peaks"].append(float(values.max()))
        if stop.is_set():
            await self.disconnect()
            return False
        self.warmup_sums = tuple(result["warmup_sums"])
        self.warmup_peaks = tuple(result["warmup_peaks"])
        self.key = key
        self.connected = True
        return True

    async def read(self, light, x, y):
        axis, values = await self.capture(light, x, y)
        self.frame_count += 1
        if (axis.ndim != 1 or axis.shape != values.shape or not values.size
                or not np.isfinite(axis).all() or not np.isfinite(values).all()):
            raise ValueError("Invalid detector frame")
        return axis, values

    async def run(self, settings, stop, result, *, preview, mirror_factory, connect_only=False):
        try:
            if not await self.prepare(settings, stop, result):
                return
            result["session_warmup_sums"] = self.warmup_sums
            result["session_warmup_peaks"] = self.warmup_peaks
            result["actual"] = self.actual
            result["session_generation"] = self.generation
            result["session_frame_start"] = self.frame_count
            if not connect_only:
                await acquire(self, settings, stop, result, preview=preview, mirror_factory=mirror_factory)
        except BaseException as error:
            self.faulted = True
            try:
                await self.disconnect()
            except BaseException as cleanup:  # noqa: BLE001 - retain cleanup failure on primary error
                error.add_note(f"HORIBA disconnect failed: {cleanup!r}")
            raise

    async def finish(self):
        try:
            await self.disconnect()
        finally:
            # Terminal teardown only; do not allow another operation after an uncertain close.
            if self.batch is not None:
                self.batch.release()
                self.batch = None

    def shutdown(self):
        self.loop.call_soon_threadsafe(self.loop.stop)
        self.worker.shutdown(wait=True)


async def acquire(session, settings, stop, result, *, preview, mirror_factory):
    frame_count = 1 if preview else 3

    async def group(light, x, y):
        frames = []
        first = None
        for _ in range(frame_count):
            if stop.is_set():
                return None
            axis, values = await session.read(light, x, y)
            if first is None:
                first = axis.copy()
            elif not np.array_equal(first, axis):
                raise ValueError("Detector axis changed within an exposure group")
            frames.append(values.copy())
        return first, np.stack(frames)

    with session.batch.borrow("Spectrum"):
        dark = await group(False, 0, 0) if settings.dark else None
        if stop.is_set():
            return
        if dark is not None:
            result["dark"] = np.median(dark[1], axis=0)
            result["dark_frame_sums"] = dark[1].sum(axis=1)

        async def point(x, y):
            captured = await group(True, x, y)
            if captured is None:
                return None
            axis, frames = captured
            if dark is not None and not np.array_equal(dark[0], axis):
                raise ValueError("Detector and dark axes do not match")
            if "axis" not in result:
                result["axis"] = axis
                result["band"] = select_band(axis, settings)
            elif not np.array_equal(result["axis"], axis):
                raise ValueError("Detector axis changed during the scan")
            raw = np.median(frames, axis=0)
            band = result["band"]
            corrected = raw - result["dark"] if dark is not None else raw
            return float(corrected[band].sum()), float(frames.max()), raw, frames[:, band].sum(axis=1), frames.max(axis=1)

        if preview:
            sample = await point(0, 0)
            if sample is not None:
                result["preview"] = sample[:3]
            return
        with session.batch.borrow("Intensity map"):
            async with mirror_factory(session.workspace) as mirror:
                started = monotonic()
                sequence = 0
                for iy, y in enumerate(result["y"]):
                    indices = range(settings.nx) if iy % 2 == 0 else range(settings.nx - 1, -1, -1)
                    for ix in indices:
                        if stop.is_set():
                            return
                        x = float(result["x"][ix])
                        await mirror.move_to(x, float(y))
                        await asyncio.sleep(settings.settle)
                        sample = await point(x, float(y))
                        if sample is None:
                            return
                        intensity, peak, raw, sums, peaks = sample
                        at = iy, ix
                        result["frame_sums"][at] = sums
                        result["frame_peaks"][at] = peaks
                        result["raw_sum"][at] = raw[result["band"]].sum()
                        result["median_peak"][at] = raw.max()
                        result["peak"][at] = peak
                        result["sequence"][at] = sequence
                        result["elapsed"][at] = monotonic() - started
                        sequence += 1
                        result["map"][at] = intensity


def new_result(settings):
    shape = settings.ny, settings.nx
    result = {key: np.full(shape, np.nan) for key in ("map", "peak", "raw_sum", "median_peak", "elapsed")}
    result.update(x=np.linspace(settings.x0, settings.x1, settings.nx), y=np.linspace(settings.y0, settings.y1, settings.ny),
                  frame_sums=np.full((*shape, 3), np.nan), frame_peaks=np.full((*shape, 3), np.nan),
                  sequence=np.full(shape, -1, dtype=int), warmup_sums=[], warmup_peaks=[], reused_session=False)
    return result


def save_map(path, result, settings, backend, configuration, state):
    if path.exists():
        raise FileExistsError(path)
    _atomic_savez(path, x_v=result["x"], y_v=result["y"], intensity=result["map"],
                  raw_peak=result["peak"], completed_mask=np.isfinite(result["map"]),
                  detector_axis=result["axis"], selected_channels=result["band"],
                  raw_median_sum=result["raw_sum"], raw_median_peak=result["median_peak"],
                  frame_sums=result["frame_sums"], frame_peaks=result["frame_peaks"],
                  acquisition_index=result["sequence"], elapsed_s=result["elapsed"],
                  warmup_sums=np.asarray(result["session_warmup_sums"]), warmup_peaks=np.asarray(result["session_warmup_peaks"]),
                  dark=result.get("dark", np.empty(0)), dark_frame_sums=result.get("dark_frame_sums", np.empty(0)),
                  metadata_json=json.dumps({
                      "kind": "quick-horiba-map", "settings": asdict(settings), "backend": backend,
                      "state": state, "configuration_id": configuration, "actual_drive_nm": result["actual"],
                      "axis_unit": "pixel" if settings.mode == "zero" else "nm",
                      "quantity": "sum of median channel counts per exposure",
                      "light_frames_per_point": 3, "combine_mode": "median_per_channel",
                      "dark_frames_per_run": 3 if settings.dark else 0,
                      "session_generation": result["session_generation"], "reused_session": result["reused_session"],
                      "session_frame_start": result["session_frame_start"],
                  }))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifest", type=Path, help="Reviewed Labtools workspace candidate.json")
    parser.add_argument("--hardware", action="store_true", help="Use real iHR and LabJack mirror")
    parser.add_argument("--self-test", action="store_true", help="Run both simulated modes without Qt")
    args = parser.parse_args(argv)
    if args.hardware and args.self_test:
        parser.error("--self-test never uses hardware")
    from labtools.runtime.experiment_workflows import cube_mirror

    if args.hardware:
        from labtools.runtime.hardware_workspace import HardwareWorkspace as Session
    else:
        from labtools.simulation.operator_session import (
            SimulatedOperatorSession as Session,
        )

    with (
        TemporaryDirectory(prefix="labtools-quick-map-") as temp,
        Session(args.manifest, preferences_path=Path(temp) / "prefs.json") as workspace,
    ):
            base = workspace.plan.map_config
            limits = base.safe_voltage_min_v, base.safe_voltage_max_v
            if args.self_test:
                for mode in ("fixed", "zero"):
                    settings = Settings(mode=mode, nx=2, ny=2)
                    settings.validate(*limits)
                    result = new_result(settings)
                    session = PersistentQuickDetector(workspace, simulated_detector)
                    try:
                        session.submit(session.run(settings, Event(), result, preview=False, mirror_factory=cube_mirror)).result()
                        again = new_result(settings)
                        session.submit(session.run(settings, Event(), again, preview=False, mirror_factory=cube_mirror)).result()
                        assert again["reused_session"] and not again["warmup_sums"]
                        assert result["session_generation"] == again["session_generation"]
                        assert len(result["warmup_sums"]) == settings.warmup
                    finally:
                        try:
                            session.submit(session.finish()).result()
                        finally:
                            session.shutdown()
                    assert np.isfinite(result["map"]).all()
                    path = Path(temp) / f"{mode}.npz"
                    save_map(path, result, settings, "simulation", workspace.plan.configuration_id, "complete")
                    with np.load(path, allow_pickle=False) as archive:
                        assert archive["completed_mask"].all() and archive["intensity"].shape == (2, 2)
                    print(f"{mode}: 4 simulated pixels; save/reopen passed")
                return 0
            return show_window(workspace, limits, args.hardware, cube_mirror)


def show_window(workspace, limits, hardware, mirror_factory):
    from matplotlib.backends.backend_qtagg import FigureCanvasQTAgg
    from matplotlib.figure import Figure
    from PyQt6.QtCore import Qt, QTimer
    from PyQt6.QtWidgets import (
        QApplication,
        QCheckBox,
        QComboBox,
        QDoubleSpinBox,
        QFileDialog,
        QFormLayout,
        QHBoxLayout,
        QLabel,
        QMessageBox,
        QPushButton,
        QScrollArea,
        QSpinBox,
        QVBoxLayout,
        QWidget,
    )

    from labtools.gui.operator_ui import protect_parameter_wheels

    class Window(QWidget):
        def __init__(self):
            super().__init__()
            self.setWindowTitle("HORIBA Quick Intensity Map | " + ("HARDWARE" if hardware else "SIMULATION"))
            self.resize(1060, 660)
            self.session = PersistentQuickDetector(workspace, real_detector if hardware else simulated_detector)
            self._ending = None
            self._connecting = False
            self._exit_ready = False
            self.future = None
            self.result = None
            self.unsaved = False
            self.faulted = False
            self.form = QWidget()
            form = QFormLayout(self.form)
            self.fields = {}
            defaults = Settings()

            def combo(key, label, entries):
                widget = QComboBox()
                for text, value in entries:
                    widget.addItem(text, value)
                self.fields[key] = widget
                form.addRow(label, widget)
                return widget

            def number(key, label, lower, upper, decimals=3):
                widget = QSpinBox() if isinstance(getattr(defaults, key), int) else QDoubleSpinBox()
                if isinstance(widget, QDoubleSpinBox):
                    widget.setDecimals(decimals)
                    widget.setSingleStep(.01 if key not in {"centre", "low", "high"} else 1.)
                widget.setRange(lower, upper)
                widget.setValue(getattr(defaults, key))
                self.fields[key] = widget
                form.addRow(label, widget)

            preset = combo("preset", "Detector", [("Syncerity", "syncerity"), ("Symphony", "symphony")])
            mode = combo("mode", "Mode", [("Fixed centre / band sum", "fixed"), ("Zero order / column sum", "zero")])
            number("centre", "Centre (nm)", .001, 1500)
            number("low", "Band from (nm)", .001, 2200)
            number("high", "Band to (nm)", .001, 2200)
            number("exposure", "Exposure (s)", .065, 10)
            combo("gain", "Gain", [])
            combo("speed", "Readout", [])
            number("slit", "Entrance slit (mm)", .001, 2)
            for key, label in (("x0", "X start (V)"), ("x1", "X stop (V)"),
                               ("y0", "Y start (V)"), ("y1", "Y stop (V)")):
                number(key, label, *limits)
            number("nx", "X points", 2, 100)
            number("ny", "Y points", 2, 100)
            number("settle", "Mirror settle (s)", 0, 2)
            number("warmup", "Discarded closed-shutter frames", 0, 30)
            dark = QCheckBox("Subtract median dark (3 frames per map)")
            dark.setChecked(True)
            self.fields["dark"] = dark
            form.addRow(dark)
            preset.currentIndexChanged.connect(self.update_detector)
            mode.currentIndexChanged.connect(self.update_mode)
            self.update_detector()
            self.update_mode()

            scroll = QScrollArea()
            scroll.setWidgetResizable(True)
            scroll.setWidget(self.form)
            left = QVBoxLayout()
            left.addWidget(scroll, 1)
            buttons = QHBoxLayout()
            self.preview_button = QPushButton("Test exposure")
            self.start_button = QPushButton("Start map (3 frames/point)")
            self.stop_button = QPushButton("Stop")
            self.save_button = QPushButton("Save map NPZ")
            self.preview_button.clicked.connect(self.preview)
            self.start_button.clicked.connect(self.start)
            self.stop_button.clicked.connect(self.stop)
            self.save_button.clicked.connect(self.save)
            for button in (self.preview_button, self.start_button, self.stop_button, self.save_button):
                buttons.addWidget(button)
            left.addLayout(buttons)
            connection = QHBoxLayout()
            self.connect_button = QPushButton("Connect / configure")
            self.disconnect_button = QPushButton("Disconnect")
            self.connect_button.clicked.connect(self.connect_detector)
            self.disconnect_button.clicked.connect(self.disconnect_detector)
            connection.addWidget(self.connect_button)
            connection.addWidget(self.disconnect_button)
            left.addLayout(connection)
            self.connection = QLabel("Disconnected")
            left.addWidget(self.connection)
            self.status = QLabel("Ready. Test exposure does not move the scan mirror.")
            self.status.setWordWrap(True)
            left.addWidget(self.status)
            self.figure = Figure(layout="constrained")
            self.canvas = FigureCanvasQTAgg(self.figure)
            layout = QHBoxLayout(self)
            layout.addLayout(left, 0)
            layout.addWidget(self.canvas, 1)
            self.timer = QTimer(self)
            self.timer.setInterval(180)
            self.timer.timeout.connect(self.poll)
            self.set_busy(False)
            protect_parameter_wheels(self)

        def update_detector(self):
            preset = self.fields["preset"].currentData()
            options = detector_options(preset)
            for name, key, initial in (("gain", "gains", 0 if preset == "syncerity" else 1),
                                       ("speed", "speeds", options["default_speed"])):
                widget = self.fields[name]
                widget.clear()
                for label, token in options[key]:
                    widget.addItem(label, token)
                widget.setCurrentIndex(widget.findData(initial))
            self.fields["exposure"].setMinimum(options["minimum_exposure_s"])

        def update_mode(self):
            for key in ("centre", "low", "high"):
                self.fields[key].setEnabled(self.fields["mode"].currentData() == "fixed")

        def confirm_replace(self):
            return not self.unsaved or QMessageBox.question(
                self, "Unsaved map", "Discard the unsaved quick map?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            ) == QMessageBox.StandardButton.Yes

        def set_busy(self, busy):
            self.form.setEnabled(not busy)
            self.preview_button.setEnabled(not busy and not self.faulted)
            self.start_button.setEnabled(not busy and not self.faulted)
            self.stop_button.setEnabled(busy and self._ending is None)
            self.connect_button.setEnabled(not busy and not self.faulted)
            self.disconnect_button.setEnabled(not busy and self.session.connected)
            self.save_button.setEnabled(not busy and self.result is not None
                                        and bool(np.isfinite(self.result["map"]).any()))

        def preview(self):
            self.launch(True)

        def start(self):
            self.launch(False)

        def connect_detector(self):
            self.launch(True, connect_only=True)

        def disconnect_detector(self):
            self.end_connection(False)

        def end_connection(self, closing):
            self._ending = "close" if closing else "disconnect"
            self.set_busy(True)
            self.status.setText("Disconnecting HORIBA…")
            operation = self.session.finish if closing else self.session.disconnect
            self.future = self.session.submit(operation())
            self.timer.start()

        def launch(self, preview, *, connect_only=False):
            if self.future is not None or self.faulted:
                return
            if not connect_only and not self.confirm_replace():
                return
            values = {key: (widget.isChecked() if isinstance(widget, QCheckBox) else
                            widget.currentData() if isinstance(widget, QComboBox) else widget.value())
                      for key, widget in self.fields.items()}
            settings = Settings(**values)
            try:
                settings.validate(*limits)
                workspace.plan.verify_sources()
                if hardware:
                    workspace.hardware_ready()
            except (ValueError, RuntimeError, OSError) as exc:
                self.status.setText(str(exc))
                return
            self._connecting = connect_only
            if connect_only:
                self.stop_event = Event()
                self.set_busy(True)
                self.status.setText("Connecting, configuring and warming up HORIBA…")
                self.future = self.session.submit(self.session.run(
                    settings, self.stop_event, new_result(settings), preview=True,
                    mirror_factory=mirror_factory, connect_only=True,
                ))
                self.timer.start()
                return
            self.result = new_result(settings)
            self.settings = settings
            self.unsaved = False
            self._count = 0
            self.stop_event = Event()
            self.figure.clear()
            self.axes = self.figure.add_subplot()
            self._image = None
            self.canvas.draw_idle()
            self.set_busy(True)
            self.status.setText("Configuring detector and grating position…")
            self.future = self.session.submit(self.session.run(
                settings, self.stop_event, self.result, preview=preview, mirror_factory=mirror_factory,
            ))
            self.timer.start()

        def stop(self):
            if self.future is not None:
                self.stop_event.set()
                self.stop_button.setEnabled(False)
                self.status.setText("Stopping after the active device operation and cleanup…")

        def poll(self):
            if self.future is None:
                return
            connected = "Connected" if self.session.connected else "Not ready"
            self.connection.setText(f"{connected} | session {self.session.generation} | {self.session.frame_count} frames")
            done = self.future.done()
            if self._ending is not None or self._connecting:
                if not done:
                    return
                self.timer.stop()
                closing = self._ending == "close"
                try:
                    self.future.result()
                except Exception as error:  # noqa: BLE001 - GUI boundary
                    self.faulted = True
                    self.status.setText(f"HORIBA operation failed: {error}")
                    if closing:
                        QMessageBox.warning(self, "HORIBA cleanup uncertain", str(error))
                else:
                    self.status.setText("HORIBA ready" if self.session.connected else "Disconnected")
                self.future = None
                self._ending = None
                self._connecting = False
                if closing:
                    self.session.shutdown()
                    self._exit_ready = True
                    self.close()
                else:
                    self.set_busy(False)
                return
            count = int(np.isfinite(self.result["map"]).sum())
            if count != self._count:
                self._count = count
                self.draw_map()
                if not self.stop_event.is_set():
                    self.status.setText(f"{count}/{self.result['map'].size} points | peak raw {np.nanmax(self.result['peak']):.6g} counts")
            if not done:
                return
            self.timer.stop()
            try:
                self.future.result()
            except Exception as exc:  # noqa: BLE001 - display failures at the GUI boundary
                from traceback import print_exc

                print_exc()
                self.faulted = self.session.faulted
                self.state = "failed"
                self.status.setText(f"Failed: {exc}" + (" | Close the tool before further hardware use." if hardware else ""))
            else:
                self.state = "stopped" if self.stop_event.is_set() else "complete"
                if "preview" in self.result:
                    value, peak, raw = self.result["preview"]
                    self.axes.plot(self.result["axis"], raw)
                    self.axes.fill_between(self.result["axis"], 0, raw, where=self.result["band"], alpha=.22)
                    self.axes.set(xlabel="Detector column" if self.settings.mode == "zero" else "Wavelength (nm)",
                                  ylabel="Raw counts", title="Test exposure (no scan-mirror movement)")
                    self.canvas.draw_idle()
                    self.status.setText(f"Drive readback {self.result['actual']:.3f} nm | peak raw {peak:.6g} | sum {value:.6g} counts. Check for clipping before mapping.")
                elif count:
                    peak = np.nanmax(self.result["peak"])
                    self.status.setText(f"{self.state.title()}: {count}/{self.result['map'].size} points | peak raw {peak:.6g}. Save map to keep it.")
                else:
                    self.status.setText("Stopped before a map point was acquired.")
            self.unsaved = bool(count)
            self.future = None
            self.set_busy(False)

        def draw_map(self):
            x, y = self.result["x"], self.result["y"]
            hx, hy = (x[1] - x[0]) / 2, (y[1] - y[0]) / 2
            data = self.result["map"].copy()
            if self._image is None:
                self._image = self.axes.imshow(data, origin="lower", interpolation="nearest", aspect="auto",
                                              extent=(x[0]-hx, x[-1]+hx, y[0]-hy, y[-1]+hy))
                self.axes.set(xlabel="Mirror X (V)", ylabel="Mirror Y (V)",
                              title="Zero-order intensity" if self.settings.mode == "zero" else "Fixed-centre band intensity")
                self.figure.colorbar(self._image, ax=self.axes, label="Summed counts / exposure")
            else:
                self._image.set_data(data)
                low, high = float(np.nanmin(data)), float(np.nanmax(data))
                self._image.set_clim(low, high if low < high else low + 1)
            self.canvas.draw_idle()

        def save(self):
            name, _ = QFileDialog.getSaveFileName(self, "Save quick map", str(Path.home() / "horiba_quick_map.npz"), "NumPy archive (*.npz)")
            if name:
                try:
                    path = Path(name).with_suffix(".npz")
                    save_map(path, self.result, self.settings, "real" if hardware else "simulation",
                             workspace.plan.configuration_id, self.state)
                except OSError as exc:
                    self.status.setText(f"Save failed: {exc}")
                else:
                    self.unsaved = False
                    self.status.setText(f"Saved: {path}")

        def closeEvent(self, event):
            if self._exit_ready:
                event.accept()
                return
            event.ignore()
            if self.future is not None:
                if self._ending is None:
                    self.stop()
            elif self.confirm_replace():
                self.end_connection(True)

    QApplication.setHighDpiScaleFactorRoundingPolicy(Qt.HighDpiScaleFactorRoundingPolicy.PassThrough)
    app = QApplication([])
    window = Window()
    window.show()
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
