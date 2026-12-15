"""HORIBA focus stack moves, cooperative stop, and offline CCD output."""

import json
from pathlib import Path

import numpy as np
import pytest
from matplotlib.figure import Figure

from labtools.acquisition.horiba_intensity import Settings
from labtools.analysis.loaders import LoadSession
from labtools.analysis.plotting import render
from labtools.analysis.processing import PlotState, map_values, quantity_key
from labtools.runtime.focus_stack import FocusPlan
from labtools.runtime.horiba_focus import HoribaFocusJob
from labtools.runtime.horiba_intensity import HoribaIntensitySession
from labtools.runtime.operator_spectrum import ensure_operator_spectrum
from labtools.runtime.sample_stage import SampleStage
from labtools.simulation.operator_session import SimulatedOperatorSession
from labtools.visualisation.intensity_map import PlotSettings

PROFILE = Path(__file__).resolve().parents[1] / 'examples/workspace/working-lab/candidate.json'


def test_legacy_horiba_archive_preserves_signed_values_and_units(tmp_path):
    path = tmp_path / 'old-map.npz'
    values = np.array([[-5., 8.], [1., 100.]])
    mask = np.array([[True, True], [True, False]])
    np.savez(path, x_v=[0., 1.], y_v=[0., 1.], intensity=values, completed_mask=mask,
             metadata_json=json.dumps({'kind': 'quick-horiba-map', 'state': 'stopped'}))
    dataset = LoadSession().load(path)
    assert dataset.status == 'stopped' and 'rates' not in dataset.arrays
    expected = values.copy()
    expected[~mask] = np.nan
    np.testing.assert_equal(map_values(dataset, PlotState()), expected)
    assert quantity_key(dataset, PlotState())[2] == 'ccd counts/exposure'
    figure = Figure()
    render(figure, dataset, PlotState())
    assert figure.axes[-1].get_ylabel() == 'Summed CCD counts per exposure'


@pytest.mark.parametrize('stop', [False, True])
def test_stage_focus_stack_reuses_session_and_saves_each_plane(tmp_path, monkeypatch, stop):
    stage = SampleStage(simulated=True, realtime=False)
    token = stage.claim()
    stage.call(token, 'connect')
    stage.release(token)
    try:
        with SimulatedOperatorSession(PROFILE, preferences_path=tmp_path / 'preferences.json') as workspace:
            runtime = ensure_operator_spectrum(workspace)
            session = HoribaIntensitySession(runtime)
            runtime.intensity = session
            if stop:
                original = stage.call
                def traced(token, command, **kwargs):
                    state = original(token, command, **kwargs)
                    if command == 'read' and session.frame_count >= 12:
                        stage.request_stop()
                    return state
                monkeypatch.setattr(stage, 'call', traced)
            settings = Settings(mode='zero', nx=2, ny=2, settle=0, warmup=0, dark=False)
            job = HoribaFocusJob(session, stage, FocusPlan((1., 2.)), settings, tmp_path, PlotSettings())
            job.future.result(timeout=12)
            assert job.result() is None
            assert job.run['status'] == ('stopped' if stop else 'completed')
            entries = job.run['maps']
            assert [entry['requested_dc_v'] for entry in entries] == ([1.] if stop else [1., 2.])
            assert not stage.busy and session.connected and session.generation == 1
            if not stop:
                assert entries[-1]['result'].data['reused_session']
            dataset = LoadSession().load(job.saved_path)
            assert len(dataset.children) == len(entries)
            for index, child in enumerate(dataset.children, 1):
                assert child.kind == 'map' and np.isfinite(map_values(child, PlotState())).all()
                assert (job.saved_path / f'map-{index:04d}.png').read_bytes().startswith(b'\x89PNG')
            session.disconnect().result(5)
            assert all(resource.owner is None for resource in workspace._ownership.status().resources)
    finally:
        stage.shutdown()


def test_workspace_horiba_start_honours_multiple_z_focus(tmp_path, monkeypatch):
    from time import monotonic, sleep

    monkeypatch.setenv('QT_QPA_PLATFORM', 'offscreen')
    qt = pytest.importorskip('PyQt6.QtWidgets', exc_type=ImportError)
    from labtools.gui.native_workspace import create_window

    app = qt.QApplication.instance() or qt.QApplication([])
    monkeypatch.setenv('LOCALAPPDATA', str(tmp_path / 'local'))
    monkeypatch.setenv('PROGRAMDATA', str(tmp_path / 'program'))
    monkeypatch.delenv('LABTOOLS_INSTRUMENT_PROFILE', raising=False)
    monkeypatch.setattr(qt.QMessageBox, 'question', lambda *args: qt.QMessageBox.StandardButton.Yes)
    with SimulatedOperatorSession(PROFILE, preferences_path=tmp_path / 'prefs.json',
                                  output_root=tmp_path, realtime=False) as session:
        window = create_window(session)
        panel = window.pages['Intensity map']
        window.tabs.setCurrentWidget(panel)
        panel.detector_selector.setCurrentIndex(1)
        panel.x_points.setValue(2)
        panel.y_points.setValue(2)
        panel.save_results.setChecked(True)
        panel.output_root.setText(str(tmp_path))
        focus = panel.focus_controls
        token = focus.stage.claim()
        try:
            focus.stage.call(token, 'connect')
        finally:
            focus.stage.release(token)
        focus.enabled.setChecked(True)
        focus.levels.setText('1, 2')
        horiba = panel.horiba_map
        horiba.mode.setCurrentIndex(horiba.mode.findData('zero'))
        horiba.warmup.setValue(0)
        horiba.dark.setChecked(False)
        horiba.start_button.click()
        try:
            deadline = monotonic() + 15
            while horiba.busy and monotonic() < deadline:
                app.processEvents()
                sleep(.01)
            assert not horiba.busy
            assert horiba.focus_plane.count() == 2 and horiba.result_saved
            horiba.focus_plane.setCurrentIndex(0)
            assert 'Z DC 1 V' in horiba.axes.get_title()
            assert len(list(tmp_path.glob('horiba-focus-*/map-*.png'))) == 2
        finally:
            window.close()
            deadline = monotonic() + 15
            while window.any_busy() and monotonic() < deadline:
                app.processEvents()
                sleep(.01)
            app.processEvents()


def test_mixed_folder_horiba_spad_and_spectrum_keep_their_metadata(tmp_path):
    from labtools.acquisition.spectrum_service import SpectrumResult
    from labtools.config.spectrum import SpectrumSettings
    from labtools.io.spectrum_records import save_spectrum_result

    x = y = [0., 1.]
    mask = [[True, True], [False, True]]
    ccd = [[-3., 2.], [99., 4.]]
    np.savez(tmp_path / 'horiba.npz', x_v=x, y_v=y, intensity=ccd, completed_mask=mask,
             metadata_json=json.dumps({'kind': 'quick-horiba-map', 'backend': 'real', 'state': 'stopped',
                                       'quantity': 'sum of median channel counts per exposure'}))
    np.savez(tmp_path / 'intensity_map_complete.npz', x_v=x, y_v=y, completed_mask=mask,
             summed_count_rate_cps=[[10., 20.], [0., 30.]])
    (tmp_path / 'intensity_map_metadata.json').write_text(
        json.dumps({'kind': 'intensity-map', 'backend': 'real', 'complete': True}), encoding='utf-8')
    (tmp_path / 'spectrum_metadata.json').write_text(
        json.dumps({'kind': 'dark', 'schema_version': 99, 'backend': 'simulation'}), encoding='utf-8')
    settings = SpectrumSettings(configuration_id='test', backend='real', start_nm=500, end_nm=600,
                                preset='syncerity', exposure_s=.065, gain=0, speed=0, slit_width_mm=.1)
    save_spectrum_result(tmp_path / 'spectrum.npz', SpectrumResult(settings, [500, 600], [1, 2],
                                                                  [1, 2], 'none', None))
    (tmp_path / 'metadata.json').write_text(
        json.dumps({'backend': 'simulation', 'schema_version': 99}), encoding='utf-8')
    root = LoadSession().load(tmp_path)
    horiba, spad, spectrum = (next(node for node in root.children if node.source.stem == name)
                              for name in ('horiba', 'intensity_map_complete', 'spectrum'))
    assert horiba.status == 'stopped' and spad.status == 'completed'
    assert not any(node.synthetic for node in (horiba, spad, spectrum))
    assert spectrum.kind == 'spectrum' and spectrum.metadata['schema_version'] == 1
    assert horiba.metadata['quantity'] == 'sum of median channel counts per exposure'
    np.testing.assert_equal(horiba.arrays['mask'], mask)
    np.testing.assert_equal(map_values(horiba, PlotState()), [[-3., 2.], [np.nan, 4.]])
    np.testing.assert_equal(map_values(spad, PlotState()), [[10., 20.], [np.nan, 30.]])
    assert quantity_key(horiba, PlotState()) != quantity_key(spad, PlotState())


@pytest.mark.parametrize('stop', [False, True])
def test_focus_releases_before_export_and_keeps_outcomes_separate(tmp_path, monkeypatch, stop):
    from contextlib import asynccontextmanager
    from threading import get_ident

    from labtools.runtime import horiba_focus, horiba_intensity

    events = []
    detector = horiba_intensity.simulated_detector
    save_stack = horiba_focus.save_stack

    @asynccontextmanager
    async def traced_detector(workspace, settings):
        events.append(('open', get_ident()))
        async with detector(workspace, settings) as value:
            yield value
        events.append(('close', get_ident()))
        if not stop:
            raise OSError('detector disconnect failed')

    monkeypatch.setattr(horiba_intensity, 'simulated_detector', traced_detector)
    stage = SampleStage(simulated=True, realtime=False)
    try:
        token = stage.claim()
        try:
            stage.call(token, 'connect')
        finally:
            stage.release(token)
        with SimulatedOperatorSession(PROFILE, preferences_path=tmp_path / 'preferences.json') as workspace:
            runtime = ensure_operator_spectrum(workspace)
            session = HoribaIntensitySession(runtime)
            runtime.intensity = session
            if stop:
                stage_call = stage.call

                def stop_after_first_plane(token, command, **kwargs):
                    result = stage_call(token, command, **kwargs)
                    if command == 'read' and session.frame_count >= 12:
                        stage.request_stop()
                    return result

                monkeypatch.setattr(stage, 'call', stop_after_first_plane)

            def export(*args):
                events.append(('export', get_ident()))
                assert not session.connected and not stage.busy
                if stop:
                    raise OSError('PNG failed')
                return save_stack(*args)

            monkeypatch.setattr(horiba_focus, 'save_stack', export)
            settings = Settings(mode='zero', nx=2, ny=2, settle=0, warmup=0, dark=False)
            job = HoribaFocusJob(session, stage, FocusPlan((1., 2.)), settings, tmp_path,
                                 PlotSettings(), auto_release=True)
            job.future.result(timeout=12)
            assert job.result() is None
            assert [name for name, _ in events] == ['open', 'close', 'export']
            assert events[0][1] == events[1][1] != events[2][1]
            assert job.run['status'] == ('stopped' if stop else 'completed')
            assert len(job.run['maps']) == (1 if stop else 2)
            if stop:
                assert str(job.save_error) == 'PNG failed'
                assert job.saved_path is None and job.disconnect_error is None
                assert all(resource.owner is None for resource in workspace._ownership.status().resources)
                path = save_stack(tmp_path / 'retry', job.run, settings, runtime.backend,
                                  workspace.plan.configuration_id)
                values = job.run['maps'][0]['result'].data['map']
                np.testing.assert_equal(map_values(LoadSession().load(path).children[0], PlotState()), values)
            else:
                assert str(job.disconnect_error) == 'detector disconnect failed' and session.faulted
                assert session.batch is not None  # Keep the reservation after a failed close.
                assert job.save_error is None and (job.saved_path / 'map-0002.png').is_file()
    finally:
        stage.shutdown()
