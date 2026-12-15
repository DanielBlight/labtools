"""Actual unified Qt tabs, small simulated runs and responsive plot geometry."""

import shutil
import time
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest
from matplotlib.colors import LogNorm

pytest.importorskip("PyQt6.QtWidgets", exc_type=ImportError)
from PyQt6.QtCore import Qt
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication, QFileDialog, QFormLayout, QMessageBox

from labtools.gui.native_workspace import create_window
from labtools.runtime.session import ResourceBusyError
from labtools.simulation.operator_session import SimulatedOperatorSession
from labtools.visualisation.intensity_map import MIRROR_Y_PER_X_SCALE

ROOT = Path(__file__).resolve().parents[1]


def spin(app, predicate):
    deadline = time.monotonic() + 8
    while not predicate():
        app.processEvents()
        assert time.monotonic() < deadline, "Experiment GUI timed out"
        time.sleep(0.002)
    app.processEvents()


@pytest.fixture
def window(tmp_path, monkeypatch):
    app = QApplication.instance() or QApplication([])
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
    monkeypatch.setenv("PROGRAMDATA", str(tmp_path / "program"))
    monkeypatch.delenv("LABTOOLS_INSTRUMENT_PROFILE", raising=False)
    monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.StandardButton.Yes)
    shutil.copytree(ROOT / "examples/workspace/working-lab", tmp_path / "bundle")
    workspace = SimulatedOperatorSession(tmp_path / "bundle/candidate.json", preferences_path=tmp_path / "p.json", output_root=tmp_path, realtime=False)
    widget = create_window(workspace)
    widget.show()
    app.processEvents()
    widget.pages["Intensity map"].x_points.setValue(2)
    widget.pages["Intensity map"].y_points.setValue(2)
    widget.pages["Annealing"].x_points.setValue(1)
    widget.pages["Annealing"].y_points.setValue(1)
    widget.pages["Annealing"].passes.setValue(1)
    widget.pages["Hyperspectral"].x_points.setValue(2)
    widget.pages["Hyperspectral"].y_points.setValue(2)
    widget.pages["Hyperspectral"].output.setText(str(tmp_path / "cubes"))
    widget.pages["Sequences"].output.setText(str(tmp_path / "sequences"))
    yield app, widget, workspace
    widget.stop_all()
    spin(app, lambda: not widget.any_busy())
    widget.close()
    spin(app, lambda: workspace._closed)


def test_program_preview_and_single_point_run(window):
    app, widget, _ = window
    panel = widget.pages["Anneal programs"]
    panel.preview()
    assert "1 point exposures" in panel.log.toPlainText()
    panel.start()
    spin(app, lambda: not panel.busy)
    assert panel.last_result["status"] == "completed"
    assert panel.last_result["completed_points"] == 1


def test_cube_panel_acquires_selectable_spectra_and_releases(window):
    app, widget, workspace = window
    panel = widget.pages["Hyperspectral"]
    spectrum = widget.pages["Spectrum"]
    spectrum.apply_detector_rows(100, 32)
    spectrum.x_bin_mode.setCurrentIndex(spectrum.x_bin_mode.findData("software"))
    spectrum.x_bin_factor.setCurrentIndex(spectrum.x_bin_factor.findData(4))
    assert "Rows 100-131" in panel.spectrum_summary.text()
    panel.start()
    spin(app, lambda: not panel.busy)
    assert panel.last_result is not None, panel.status.text()
    assert panel.last_result.completed_points == 4
    assert panel.last_result.intensity.shape[-1] == 64
    assert panel.last_result.provenance.first_row == 100
    panel.show_pixel(1, 1)
    assert len(panel.spectrum_axes.lines[0].get_xdata()) == 16
    assert panel.spectrum_axes.get_title() == "Selected: X=2 V, Y=2 V"
    assert all(state.owner is None for state in workspace._ownership.status().resources)


@pytest.mark.parametrize("measurement", ["Spectrum", "Intensity map", "Hyperspectral"])
def test_sequence_tab_runs_each_measurement(window, measurement):
    app, widget, _ = window
    panel = widget.pages["Sequences"]
    panel.measurement.setCurrentText(measurement)
    panel.cycles.setValue(2)
    panel.start()
    spin(app, lambda: not panel.busy)
    assert panel.last_result is not None, panel.status.text()
    assert panel.last_result["status"] == "completed"
    assert len(panel.last_result["steps"]) == 5


def test_sequence_stop_all_and_close_wait_for_task(window):
    app, widget, workspace = window
    panel = widget.pages["Sequences"]
    panel.cycles.setValue(100)
    panel.start()
    assert widget.any_busy()
    widget.stop_all()
    widget.close()
    spin(app, lambda: workspace._closed)
    assert panel.last_result["status"] == "cancelled"


def test_busy_cube_refuses_overlapping_workflow(window):
    app, widget, workspace = window
    panel = widget.pages["Hyperspectral"]
    panel.start()
    assert panel.busy
    with pytest.raises(ResourceBusyError):
        workspace._ownership.reserve("Annealing")
    widget.stop_all()
    spin(app, lambda: not widget.any_busy())


def test_camera_form_wrap_and_narrow_map_label_bounds(window):
    app, widget, _ = window
    camera = widget.camera_window
    forms = camera.findChildren(QFormLayout)
    assert forms and all(form.rowWrapPolicy() == QFormLayout.RowWrapPolicy.WrapAllRows for form in forms)
    mapping = widget.pages["Intensity map"]
    widget.tabs.setCurrentWidget(mapping)
    widget.resize(820, 650)
    app.processEvents()
    from labtools.gui.compact_plot import repair_plot_geometry

    repair_plot_geometry(mapping)
    mapping.canvas.draw()
    bounds = mapping.axes.yaxis.label.get_window_extent(mapping.canvas.get_renderer())
    assert bounds.x0 >= 0
    assert mapping.axes.get_position().width > 0


def test_workspace_settings_roundtrip_includes_new_tabs(window, tmp_path):
    _, widget, _ = window
    program = widget.pages["Anneal programs"]
    sequence = widget.pages["Sequences"]
    cube = widget.pages["Hyperspectral"]
    program.mode.setCurrentText("Dwell ramp array")
    program.first_dwell.setValue(0.01)
    program.last_dwell.setValue(0.1)
    program.spacing.setCurrentText("Logarithmic")
    sequence.cycles.setValue(3)
    cube.dark.setCurrentText("per_frame")
    path = tmp_path / "settings.json"
    widget.workspace_hub.export_settings(path)
    program.first_dwell.setValue(1)
    sequence.cycles.setValue(1)
    cube.dark.setCurrentText("none")
    widget.workspace_hub.load_settings(path)
    assert program.first_dwell.value() == 0.01
    assert sequence.cycles.value() == 3
    assert cube.dark.currentText() == "per_frame"


def test_cube_arrows_follow_display_without_skipping_unacquired_pixels(window, monkeypatch):
    app, widget, workspace = window
    panel = widget.pages["Hyperspectral"]
    widget.tabs.setCurrentWidget(panel)
    widget.activateWindow()
    app.processEvents()
    panel.start()
    spin(app, lambda: not panel.busy)
    panel.select_pixel(SimpleNamespace(inaxes=panel.map_axes, xdata=panel._cube_x[0],
                                       ydata=panel._cube_y[0], button=1))
    app.processEvents()
    assert panel.canvas.hasFocus()
    QTest.keyClick(panel.canvas, Qt.Key.Key_Left)
    assert panel._selected_cube_pixel == (0, 0)
    QTest.keyClick(panel.canvas, Qt.Key.Key_Right)
    assert panel._selected_cube_pixel == (0, 1)
    assert panel._pixel_marker.get_xdata()[0] == panel._cube_x[1]
    acquire = panel._spectrum_at
    monkeypatch.setattr(panel, "_spectrum_at", lambda y, x: None if (y, x) == (1, 1) else acquire(y, x))
    QTest.keyClick(panel.canvas, Qt.Key.Key_Up)
    assert panel._selected_cube_pixel == (0, 1)
    panel.map_axes.invert_xaxis()
    QTest.keyClick(panel.canvas, Qt.Key.Key_Right)
    assert panel._selected_cube_pixel == (0, 0)
    QTest.keyClick(panel.canvas, Qt.Key.Key_Up)
    assert panel._selected_cube_pixel == (1, 0)
    panel.x_points.setFocus()
    QTest.keyClick(panel.x_points, Qt.Key.Key_Up)
    assert panel._selected_cube_pixel == (1, 0)
    assert all(state.owner is None for state in workspace._ownership.status().resources)


def test_horiba_detector_selector_switches_back_to_spad_after_disconnect(window):
    app, widget, workspace = window
    panel = widget.pages['Intensity map']
    horiba = panel.horiba_map
    widget.tabs.setCurrentWidget(panel)
    assert panel.detector_selector.currentText() == 'SPAD / IDQ'
    panel.detector_selector.setCurrentIndex(1)
    panel.x_points.setValue(2)
    panel.y_points.setValue(2)
    panel.save_results.setChecked(False)
    horiba.warmup.setValue(0)
    horiba.start_button.click()
    spin(app, lambda: not horiba.busy)
    assert horiba.unsaved() and horiba.last_result['map'].shape == (2, 2)
    assert horiba.session.connected and not panel.map_controller.busy
    assert horiba.toolbar.isVisibleTo(panel)
    assert horiba.log_colour_scale.text() == panel.log_colour_scale.text()
    assert horiba.custom_colour_limits.text() == panel.custom_colour_limits.text()
    assert horiba._image.get_cmap().name == panel.image.get_cmap().name
    assert horiba.axes.get_aspect() == pytest.approx(MIRROR_Y_PER_X_SCALE)
    assert horiba.progress.value() == 4
    assert horiba.colourbar.ax.get_ylabel() == 'Summed CCD counts per exposure'

    raw = np.array([[-5., 0.], [2., 20.]])
    horiba.last_result['map'][:] = raw
    horiba._draw(horiba.last_result)
    horiba.custom_colour_limits.setChecked(True)
    assert horiba.colour_limits_widget.isVisibleTo(panel)
    horiba.colour_min.setValue(-10)
    horiba.colour_max.setValue(30)
    assert horiba._image.get_clim() == (-10, 30)
    horiba.log_colour_scale.setChecked(True)
    assert isinstance(horiba._image.norm, LogNorm)
    assert 'Showing automatic limits' in horiba.plot_meta.text()
    assert horiba._image.get_clim() == (2, 20)
    horiba.colour_min.setValue(1)
    assert horiba._image.get_clim() == (1, 30)
    np.testing.assert_array_equal(np.ma.getmaskarray(horiba._image.get_array()), [[True, True], [False, False]])
    np.testing.assert_array_equal(horiba.last_result['map'], raw)
    assert not panel.log_colour_scale.isChecked()
    assert not panel.custom_colour_limits.isChecked()

    horiba.preview_button.click()
    spin(app, lambda: not horiba.busy)
    assert horiba.colourbar is None and horiba.axes.lines
    assert not horiba.log_colour_scale.isEnabled()
    assert horiba.log_colour_scale.isChecked()
    assert horiba.unsaved()
    panel.detector_selector.setCurrentIndex(0)
    spin(app, lambda: not horiba.busy)
    assert panel.detector_selector.currentText() == 'SPAD / IDQ'
    assert horiba.unsaved() and not horiba.session.connected
    assert all(state.owner is None for state in workspace._ownership.status().resources)


@pytest.mark.parametrize('focus_stack', [False, True])
def test_horiba_auto_release_allows_spectrum_without_manual_disconnect(window, focus_stack):
    app, widget, workspace = window
    panel = widget.pages['Intensity map']
    widget.tabs.setCurrentWidget(panel)
    panel.detector_selector.setCurrentIndex(1)
    panel.save_results.setChecked(False)
    focus = panel.focus_controls
    focus.enabled.setChecked(focus_stack)
    if focus_stack:
        token = focus.stage.claim()
        try:
            focus.stage.call(token, 'connect')
        finally:
            focus.stage.release(token)
        focus.levels.setText('1, 2')
    horiba = panel.horiba_map
    assert not horiba.release_after_map.isChecked()
    horiba.release_after_map.setChecked(True)
    horiba.mode.setCurrentIndex(horiba.mode.findData('zero'))
    horiba.warmup.setValue(0)
    horiba.start_button.click()
    assert horiba.busy and not horiba.release_after_map.isEnabled()
    spin(app, lambda: not horiba.busy)
    assert not horiba.session.connected
    assert horiba.connection.text().startswith('Disconnected')
    assert horiba.unsaved() and horiba.save_result_button.isEnabled()
    assert all(state.owner is None for state in workspace._ownership.status().resources)
    if focus_stack:
        assert len(horiba.focus_run['maps']) == 2
        assert horiba.focus_run['maps'][1]['result'].data['reused_session']
    spectrum = widget.pages['Spectrum']
    widget.tabs.setCurrentWidget(spectrum)
    spectrum.acquire_spectrum()
    spin(app, lambda: spectrum.latest_result is not None)


@pytest.mark.parametrize('stop', [False, True])
def test_horiba_single_map_reports_acquisition_save_and_disconnect_separately(window, tmp_path, monkeypatch, stop):
    from contextlib import asynccontextmanager

    from labtools.runtime import horiba_focus, horiba_intensity

    app, widget, workspace = window
    panel = widget.pages['Intensity map']
    widget.tabs.setCurrentWidget(panel)
    panel.detector_selector.setCurrentIndex(1)
    panel.focus_controls.enabled.setChecked(False)
    panel.save_results.setChecked(True)
    panel.output_root.setText(str(tmp_path / 'maps'))
    horiba = panel.horiba_map
    horiba.release_after_map.setChecked(True)
    horiba.mode.setCurrentIndex(horiba.mode.findData('zero'))
    horiba.warmup.setValue(0)
    detector = horiba_intensity.simulated_detector
    acquire = horiba_intensity.acquire
    plot = horiba_focus.plot_intensity_map
    exports = []

    @asynccontextmanager
    async def detector_with_close_error(*args):
        async with detector(*args) as value:
            yield value
        raise OSError('injected close failure')

    async def stop_after_first_pixel(session, settings, cancel, result, **kwargs):
        await acquire(session, settings, SimpleNamespace(
            is_set=lambda: cancel.is_set() or np.isfinite(result['map']).any(),
        ), result, **kwargs)

    def plot_after_release(*args, **kwargs):
        exports.append(not horiba.session.connected)
        assert horiba.runtime.worker.status().state == 'available'
        if stop:
            assert all(resource.owner is None for resource in workspace._ownership.status().resources)
            raise OSError('injected PNG failure')
        return plot(*args, **kwargs)

    if stop:
        monkeypatch.setattr(horiba_intensity, 'acquire', stop_after_first_pixel)
    else:
        monkeypatch.setattr(horiba_intensity, 'simulated_detector', detector_with_close_error)
    monkeypatch.setattr(horiba_focus, 'plot_intensity_map', plot_after_release)
    horiba.start_button.click()
    spin(app, lambda: not horiba.busy)
    assert exports == [True]
    assert horiba._state == ('stopped' if stop else 'complete')
    values = horiba.last_result['map'].copy()
    assert np.isfinite(values).sum() == (1 if stop else 4)
    if stop:
        assert 'Stopped: 1 pixel.' in horiba.status.text()
        assert 'Autosave failed' in horiba.status.text()
        assert horiba.unsaved() and horiba.save_result_button.isEnabled()
        assert not list((tmp_path / 'maps').rglob('map.npz'))
        retry = tmp_path / 'retry.npz'
        monkeypatch.setattr(horiba_focus, 'plot_intensity_map', plot)
        monkeypatch.setattr(QFileDialog, 'getSaveFileName', lambda *_: (str(retry), ''))
        horiba.save()
        assert horiba.result_saved and retry.with_suffix('.png').is_file()
        with np.load(retry) as archive:
            np.testing.assert_equal(archive['intensity'], values)
    else:
        assert 'Complete: 4 pixels.' in horiba.status.text()
        assert 'Disconnect failed: injected close failure' in horiba.status.text()
        assert 'Saved:' in horiba.status.text()
        assert horiba.result_saved and horiba.session.faulted
        path, = (tmp_path / 'maps').rglob('map.npz')
        assert path.with_suffix('.png').is_file()
        with np.load(path) as archive:
            np.testing.assert_equal(archive['intensity'], values)
