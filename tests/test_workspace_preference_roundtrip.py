"""Preference round trips and camera default selection without live devices."""

from pathlib import Path

import pytest

from labtools.runtime.camera_stream import native_camera_available
from labtools.runtime.unified_inputs import merge_display_preferences
from labtools.simulation.operator_session import SimulatedOperatorSession

MANIFEST = Path(__file__).resolve().parents[1] / 'examples/workspace/working-lab/candidate.json'


def test_invalid_focus_keeps_last_valid_group_and_saves_other_tabs(tmp_path):
    path = tmp_path / 'preferences.json'
    with SimulatedOperatorSession(MANIFEST, preferences_path=path) as session:
        session.save_preferences(display={'focus_levels': '0, 1', 'preview_gain': 2.})
        session.save_preferences(display={
            'focus_levels': 'unfinished', 'preview_gain': 3., 'horiba_mode': 'zero',
            'spectrum_advanced': True, 'cube_x_points': 15,
        })
        assert any('focus preferences not saved' in msg for msg in session.drafts.store.messages)
    with SimulatedOperatorSession(MANIFEST, preferences_path=path) as session:
        expected = {
            'focus_levels': '0, 1', 'preview_gain': 3., 'horiba_mode': 'zero',
            'spectrum_advanced': True, 'cube_x_points': 15,
        }
        assert {key: session.drafts.display[key] for key in expected} == expected


def test_invalid_ccd_colour_limits_do_not_block_other_preferences():
    messages = []
    previous = {'horiba_min': -1., 'horiba_max': 1., 'horiba_manual_limits': True}
    assert merge_display_preferences(previous, {'horiba_min': 2., 'preview_gain': 3.}, messages) == {
        **previous, 'preview_gain': 3.,
    }
    assert messages == ['horiba preferences not saved: Manual colour limits must increase']


@pytest.mark.parametrize('outcome', ['connected', 'absent', 'missing_driver'])
def test_uc480_discovery_only_enumerates(monkeypatch, outcome):
    from labtools.devices.uc480_camera import ThorlabsUC480Camera

    def list_cameras():
        if outcome == 'missing_driver':
            raise OSError('UC480 DLL unavailable')
        return [object()] if outcome == 'connected' else []

    def refuse_open(*_args, **_kwargs):
        pytest.fail('Discovery must not instantiate a camera')

    monkeypatch.setattr(ThorlabsUC480Camera, '__init__', refuse_open)
    monkeypatch.setattr(ThorlabsUC480Camera, 'list_cameras', staticmethod(list_cameras))
    assert native_camera_available() is (outcome == 'connected')


def test_workspace_close_and_reopen_restores_controls(tmp_path, monkeypatch):
    pytest.importorskip('PyQt6.QtWidgets', exc_type=ImportError)
    from PyQt6.QtWidgets import QApplication

    from labtools.gui import camera_tools
    from labtools.gui.native_workspace import create_window

    def refuse_probe():
        pytest.fail('Whole-workspace simulation must not enumerate UC480 cameras')

    monkeypatch.setattr(camera_tools, 'native_camera_available', refuse_probe)
    app = QApplication.instance() or QApplication([])
    path = tmp_path / 'preferences.json'
    with SimulatedOperatorSession(MANIFEST, preferences_path=path) as session:
        window = create_window(session)
        mapping, spectrum = window.pages['Intensity map'], window.pages['Spectrum']
        ccd = mapping.horiba_map
        mapping.detector_selector.setCurrentIndex(1)
        mapping.x_points.setValue(250)
        ccd.mode.setCurrentIndex(ccd.mode.findData('zero'))
        ccd.exposure.setValue(.2)
        ccd.warmup.setValue(8)
        ccd.release_after_map.setChecked(True)
        spectrum.advanced_group.setChecked(True)
        spectrum.use_background.setChecked(True)
        spectrum.background_timing.setCurrentIndex(1)
        window.open_camera()
        assert window.camera_window.source.currentData() == 'simulation'
        window.camera_window.exposure_ms.setValue(37.)
        window.camera_window.gain.setValue(4.)
        window.camera_window.display_ms.setValue(55.)
        window.camera_window.crosshair.setChecked(True)
        window.camera_window.close()
        assert window.close()
        app.processEvents()
    with SimulatedOperatorSession(MANIFEST, preferences_path=path) as session:
        window = create_window(session)
        mapping, spectrum = window.pages['Intensity map'], window.pages['Spectrum']
        ccd = mapping.horiba_map
        try:
            assert mapping.detector_selector.currentIndex() == 1
            assert mapping.x_points.value() == 250
            assert ccd.mode.currentData() == 'zero' and ccd.exposure.value() == .2
            assert ccd.warmup.value() == 8 and ccd.release_after_map.isChecked()
            assert spectrum.advanced_group.isChecked() and spectrum.use_background.isChecked()
            assert spectrum.background_timing.currentIndex() == 1
            assert window.camera_window.exposure_ms.value() == 37.
            assert window.camera_window.gain.value() == 4.
            assert window.camera_window.display_ms.value() == 55.
            assert window.camera_window.crosshair.isChecked()
        finally:
            window.close()
            app.processEvents()


@pytest.mark.parametrize('connected', [True, False])
def test_camera_default_does_not_start_or_override_explicit_choice(monkeypatch, connected):
    pytest.importorskip('PyQt6.QtWidgets', exc_type=ImportError)
    from PyQt6.QtWidgets import QApplication

    from labtools.gui import camera_tools

    app = QApplication.instance() or QApplication([])
    monkeypatch.setattr(camera_tools, 'native_camera_available', lambda: connected)
    camera = camera_tools.CameraWindow(factory=lambda **_: pytest.fail('Must not start capture'))
    try:
        camera.prefer_connected_camera()
        assert camera.source.currentData() == ('real' if connected else 'simulation')
        assert not camera.busy
        camera.source.setCurrentIndex(0)
        camera.source.activated.emit(0)
        monkeypatch.setattr(camera_tools, 'native_camera_available', lambda: True)
        camera.prefer_connected_camera()
        assert camera.source.currentData() == 'simulation'
    finally:
        camera.close()
        app.processEvents()
