"""Exercise the shared worker and reservation handoff without native hardware."""

import asyncio
import json
from contextlib import asynccontextmanager, nullcontext
from dataclasses import replace
from pathlib import Path
from threading import Event, get_ident
from types import SimpleNamespace

import numpy as np
import pytest

from labtools.acquisition.horiba_intensity import (
    Settings,
    acquire,
    new_result,
    save_map,
)
from labtools.runtime import horiba_intensity
from labtools.runtime.horiba_intensity import HoribaIntensitySession
from labtools.runtime.operator_spectrum import ensure_operator_spectrum
from labtools.runtime.session import ResourceBusyError
from labtools.runtime.workflow_batch import has_owner
from labtools.simulation.operator_session import SimulatedOperatorSession

PROFILE = Path(__file__).resolve().parents[1] / 'examples/workspace/working-lab/candidate.json'


def test_shared_worker_reuses_session_and_releases_at_handoff(tmp_path, monkeypatch):
    seen = []
    worker_threads = set()
    loops = set()
    start_capture = Event()
    proceed = Event()
    pause = Event()

    @asynccontextmanager
    async def detector(workspace, settings):
        assert has_owner(workspace._ownership, 'Spectrum')
        seen.append('open')
        worker_threads.add(get_ident())
        loops.add(asyncio.get_running_loop())
        frames = 0

        async def capture(light, _x, _y):
            nonlocal frames
            worker_threads.add(get_ident())
            loops.add(asyncio.get_running_loop())
            frames += 1
            if light and pause.is_set():
                pause.clear()
                start_capture.set()
                await asyncio.to_thread(proceed.wait, 3)
            spike = 10000 if light and frames % 3 == 2 else 0
            return np.arange(2.), np.array([20. + spike, 30.]) if light else np.array([2., 3.])

        try:
            yield 0., capture
        finally:
            seen.append('close')
            worker_threads.add(get_ident())
            loops.add(asyncio.get_running_loop())

    @asynccontextmanager
    async def mirror(workspace):
        assert has_owner(workspace._ownership, 'Intensity map')

        async def move(x, y):
            seen.append((x, y))

        try:
            yield SimpleNamespace(move_to=move)
        finally:
            seen.append('home')

    monkeypatch.setattr(horiba_intensity, 'simulated_detector', detector)
    monkeypatch.setattr(horiba_intensity, 'cube_mirror', mirror)
    with SimulatedOperatorSession(PROFILE, preferences_path=tmp_path / 'preferences.json') as workspace:
        runtime = ensure_operator_spectrum(workspace)
        session = HoribaIntensitySession(runtime)
        runtime.intensity = session
        settings = Settings(mode='zero', nx=2, ny=2, settle=0)
        initial = new_result(settings)
        assert session.submit(settings, initial, preview=True).result(5) is None
        assert initial['session_frame_start'] == 5
        assert not any(isinstance(item, tuple) for item in seen)
        with pytest.raises(ResourceBusyError):
            workspace._ownership.reserve('Spectrum')
        config = workspace._ownership.config
        extras = set(config.map_resources) - set(config.spectrum_resources)
        with (
            workspace._ownership.session.reserve('test contention', extras),
            pytest.raises(ResourceBusyError),
        ):
            session.submit(settings, new_result(settings), preview=False)
        assert session.connected
        result = new_result(settings)
        assert session.submit(settings, result, preview=False).result(5) is None
        assert result['reused_session'] and seen.count('open') == 1
        np.testing.assert_equal(result['map'], np.full((2, 2), 45.))
        assert result['sequence'].tolist() == [[0, 1], [3, 2]]
        path = tmp_path / 'map.npz'
        save_map(path, result, settings, 'simulation', 'test', 'complete')
        with np.load(path, allow_pickle=False) as archive:
            assert archive['frame_sums'].shape == (2, 2, 3)
            assert archive['frame_peaks'].max() == 10020
            assert archive['warmup_sums'].size == 5
            assert json.loads(archive['metadata_json'].item())['reused_session']
        pause.set()
        stopped = new_result(settings)
        job = session.submit(settings, stopped, preview=False)
        assert start_capture.wait(3)
        job.cancel()
        proceed.set()
        assert job.result(5) is None
        assert not np.isfinite(stopped['map']).any() and seen[-1] == 'home'
        assert session.connected
        changed = replace(settings, slit=.1)
        assert session.submit(changed, new_result(changed), preview=True).result(5) is None
        assert session.generation == 2 and seen.count('open') == 2
        auto = new_result(changed)
        assert session.submit(changed, auto, preview=False, auto_release=True).result(5) is None
        assert auto['reused_session'] and not session.connected
        assert seen[-2:] == ['home', 'close']
        assert seen.count('close') == 2 and len(loops) == len(worker_threads) == 1
        assert all(state.owner is None for state in workspace._ownership.status().resources)
        # Ordinary Spectrum still uses the same worker after the optical reservation is released.
        with workspace._ownership.reserve('Spectrum'):
            settings = workspace.drafts.values['spectrum']
            spectrum = asyncio.run(runtime.facade.acquire(settings))
            assert spectrum.intensity.ndim == 1


@pytest.mark.parametrize(('primary_error', 'close_fails'), [
    (ValueError, False), (asyncio.CancelledError, False), (None, False), (None, True),
])
def test_failed_map_cleanup_faults_workspace_before_handoff(tmp_path, monkeypatch, primary_error, close_fails):
    from contextlib import nullcontext
    from types import MethodType

    from labtools.runtime.hardware_workspace import HardwareWorkspace
    from labtools.runtime.spectrum_worker import SpectrumWorker
    from labtools.runtime.workspace_mirror import move_manual

    events = []

    @asynccontextmanager
    async def detector(_workspace, _settings):
        async def capture(_light, _x, _y):
            if primary_error is not None:
                raise primary_error('acquisition failed')
            return np.arange(2.), np.array([3., 5.])

        try:
            yield 0., capture
        finally:
            events.append('detector closed')
            if close_fails:
                raise OSError('detector close failed')

    with SimulatedOperatorSession(PROFILE, preferences_path=tmp_path / 'preferences.json') as workspace:
        runtime = ensure_operator_spectrum(workspace)
        runtime.worker.close()
        runtime.worker = SpectrumWorker(runtime.service, backend='real')
        runtime.backend = 'real'
        monkeypatch.setattr(workspace, 'simulation_only', False)
        monkeypatch.setattr(workspace, 'all_hardware_enabled', True, raising=False)
        monkeypatch.setattr(workspace, '_hardware_fault', None, raising=False)
        monkeypatch.setattr(workspace, 'hardware_ready', MethodType(HardwareWorkspace.hardware_ready, workspace), raising=False)
        home = tuple(workspace.plan.hardware_settings[f'home_{name}_voltage_v'] for name in ('x', 'y'))

        def move(x, y):
            if (x, y) == home:
                events.append('home attempted')
                if not close_fails:
                    raise OSError('home failed')
                return
            events.append('scan move')

        factories = SimpleNamespace(labjack=lambda: nullcontext(None),
                                    mirror=lambda *_args, **_kwargs: SimpleNamespace(move=move))
        monkeypatch.setattr(workspace, '_map_transport', SimpleNamespace(_factories=factories), raising=False)
        monkeypatch.setattr(horiba_intensity, 'real_detector', detector)
        session = HoribaIntensitySession(runtime)
        runtime.intensity = session
        settings = Settings(mode='zero', nx=2, ny=2, settle=0, warmup=0, dark=False)
        result = new_result(settings)
        job = session.submit(settings, result, preview=False, auto_release=True)
        if close_fails:
            expected = horiba_intensity.MapDisconnectError
        else:
            expected = RuntimeError if primary_error is asyncio.CancelledError else primary_error or OSError
        with pytest.raises(expected) as caught:
            job.result(5)
        assert caught.value._labtools_cleanup_failed
        if close_fails:
            assert str(caught.value) == 'detector close failed'
            np.testing.assert_equal(result['map'], np.full((2, 2), 8.))
            assert session.batch is not None
        else:
            assert any('home failed' in note for note in caught.value.__notes__)
        if primary_error is asyncio.CancelledError:
            assert isinstance(caught.value.__cause__, asyncio.CancelledError)
        elif primary_error is not None:
            assert str(caught.value) == 'acquisition failed'
        assert events[-2:] == ['home attempted', 'detector closed']
        assert session.faulted and not session.connected
        assert runtime.worker.status().state == 'faulted'
        if not close_fails:
            with pytest.raises(RuntimeError, match='position unconfirmed'):
                move_manual(workspace, *home)
        assert events.count('home attempted') == 1
    assert all(state.owner is None for state in workspace._ownership.status().resources)


@pytest.mark.parametrize('mode', ['fixed', 'zero'])
@pytest.mark.parametrize(('nx', 'ny'), [(250, 2), (2, 250), (250, 250)])
def test_horiba_grid_accepts_up_to_250_points_per_axis(mode, nx, ny):
    settings = Settings(mode=mode, nx=nx, ny=ny)
    settings.validate(-1, 1)
    assert new_result(settings)['map'].shape == (ny, nx)


@pytest.mark.parametrize(('nx', 'ny'), [(251, 250), (250, 251), (1, 250), (250, 1)])
def test_horiba_grid_rejects_points_outside_axis_limits(nx, ny):
    with pytest.raises(ValueError, match='2 to 250 points per axis'):
        Settings(nx=nx, ny=ny).validate(-1, 1)


def test_horiba_full_250_square_grid_visits_every_pixel():
    settings = Settings(mode='zero', nx=250, ny=250, settle=0, dark=False, warmup=0)
    settings.validate(-1, 1)
    result = new_result(settings)
    axis = np.arange(2.)
    values = np.array([2., 3.])

    async def read(light, _x, _y):
        assert light
        return axis, values

    async def move_to(_x, _y):
        pass

    @asynccontextmanager
    async def mirror_factory(_workspace):
        yield SimpleNamespace(move_to=move_to)

    session = SimpleNamespace(
        batch=SimpleNamespace(borrow=lambda _owner: nullcontext()), workspace=None, read=read,
    )
    asyncio.run(acquire(session, settings, Event(), result, preview=False, mirror_factory=mirror_factory))
    expected = np.arange(62_500).reshape(250, 250)
    expected[1::2] = expected[1::2, ::-1].copy()
    np.testing.assert_array_equal(result['sequence'], expected)
    assert np.all(result['map'] == 5.)
