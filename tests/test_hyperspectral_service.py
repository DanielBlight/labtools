from __future__ import annotations

import asyncio
import subprocess
import sys
from dataclasses import replace

import numpy as np
import pytest

from labtools.acquisition.hyperspectral import (
    HyperspectralService,
    load_hyperspectral_result,
    save_hyperspectral_result,
)
from labtools.config.hyperspectral import HyperspectralConfig
from labtools.config.spectrum import SpectrumSettings
from labtools.runtime.spectrum_backend import create_spectrum_service
from labtools.simulation.hyperspectral import open_simulated_hyperspectral_mirror


def run(coro):
    return asyncio.run(coro)


@pytest.fixture
def config():
    spectrum = SpectrumSettings(
        "hyperspectral-test-spectrum-v1",
        "syncerity",
        0.1,
        2,
        0,
        0.5,
        500.0,
        600.0,
        backend="simulation",
    )
    return HyperspectralConfig(
        "hyperspectral-test-v1",
        spectrum,
        -0.1,
        0.1,
        3,
        -0.2,
        0.2,
        2,
    )


def service():
    return HyperspectralService(
        create_spectrum_service(backend="simulation"),
        open_simulated_hyperspectral_mirror,
    )


@pytest.mark.parametrize(
    "change",
    [
        {"configuration_id": ""},
        {"x_points": 0},
        {"y_points": True},
        {"settle_time_s": -1},
        {"backend": "real"},
        {"dark_mode": "bad"},
    ],
)
def test_validation(config, change):
    with pytest.raises(ValueError):
        run(service().acquire(replace(config, **change)))


def test_deterministic_dimensions_axes_progress_and_provenance(config):
    events = []
    first = run(service().acquire(config, progress=events.append))
    second = run(service().acquire(config))
    assert first.status == "complete"
    assert first.intensity.shape == (2, 3, 64)
    assert np.array_equal(first.x_v, np.linspace(-0.1, 0.1, 3))
    assert np.array_equal(first.y_v, np.linspace(-0.2, 0.2, 2))
    assert np.array_equal(first.intensity, second.intensity)
    assert first.provenance.synthetic is True
    assert first.provenance.scan_order == "y-major/x-minor"
    assert first.provenance.simulation_model_id
    assert [event.phase for event in events].count("point_completed") == 6
    assert not first.intensity.flags.writeable


def test_cooperative_cancellation_preserves_partial_output(config, tmp_path):
    calls = 0

    def cancel():
        nonlocal calls
        calls += 1
        return calls > 3

    path = tmp_path / "partial.npz"
    result = run(service().acquire(config, cancel_requested=cancel, output_path=path))
    assert result.status == "cancelled"
    assert 0 < result.completed_points < 6
    restored = load_hyperspectral_result(path)
    assert restored.status == "cancelled"
    assert np.array_equal(restored.completed_mask, result.completed_mask)
    assert np.isnan(restored.intensity[~restored.completed_mask]).all()


def test_persistence_round_trip_and_overwrite_refusal(config, tmp_path):
    value = run(service().acquire(config))
    path = tmp_path / "cube.npz"
    save_hyperspectral_result(value, path)
    restored = load_hyperspectral_result(path)
    assert np.array_equal(restored.intensity, value.intensity)
    with pytest.raises(FileExistsError):
        save_hyperspectral_result(value, path)


def test_backend_identity_mismatch(config):
    async def real_factory():
        raise AssertionError

    class Bad:
        backend_identity = "real:test"

        async def move_to(self, x_v, y_v):
            pass

        async def home(self):
            pass

    from contextlib import asynccontextmanager

    @asynccontextmanager
    async def bad_factory():
        yield Bad()

    from labtools.acquisition.hyperspectral import HyperspectralAcquisitionError

    with pytest.raises(
        HyperspectralAcquisitionError, match="acquisition failed"
    ) as caught:
        run(
            HyperspectralService(
                create_spectrum_service(backend="simulation"), bad_factory
            ).acquire(config)
        )
    assert isinstance(caught.value.__cause__, ValueError)


def test_borrowed_and_owned_service_close(config):
    class ClosingSpectra:
        closed = 0

        async def acquire(self, settings, **kwargs):
            return await create_spectrum_service(backend="simulation").acquire(settings)

        async def close(self):
            self.closed += 1

    borrowed = ClosingSpectra()
    owned = ClosingSpectra()

    async def exercise():
        async with HyperspectralService(borrowed, open_simulated_hyperspectral_mirror):
            pass
        async with HyperspectralService(
            owned, open_simulated_hyperspectral_mirror, owns_spectrum_service=True
        ):
            pass

    run(exercise())
    assert borrowed.closed == 0
    assert owned.closed == 1


def test_clean_process_import_isolation():
    code = """
import sys
import labtools.config.hyperspectral
import labtools.acquisition.hyperspectral
import labtools.simulation.hyperspectral
blocked = [n for n in sys.modules if n.startswith(('PyQt', 'labtools.devices', 'horiba_sdk', 'u6'))]
assert not blocked, blocked
"""
    subprocess.run([sys.executable, "-c", code], check=True)


def test_failure_exposes_immutable_partial_result(config):
    from contextlib import asynccontextmanager

    from labtools.acquisition.hyperspectral import HyperspectralAcquisitionError

    class FailingSpectra:
        calls = 0

        async def acquire(self, settings, **kwargs):
            self.calls += 1
            if self.calls == 2:
                raise OSError("detector failed")
            return await create_spectrum_service(backend="simulation").acquire(settings)

    class Mirror:
        backend_identity = "simulation:test"

        async def move_to(self, x_v, y_v):
            pass

        async def home(self):
            pass

    @asynccontextmanager
    async def mirrors():
        yield Mirror()

    with pytest.raises(HyperspectralAcquisitionError) as caught:
        run(HyperspectralService(FailingSpectra(), mirrors).acquire(config))
    assert isinstance(caught.value.__cause__, OSError)
    assert caught.value.partial_result.status == "failed"
    assert caught.value.partial_result.completed_points == 1
    assert not caught.value.partial_result.intensity.flags.writeable


def test_session_provider_reserves_before_open_and_releases_after_operation():
    from labtools.runtime.hyperspectral import HyperspectralMirrorProvider
    from labtools.runtime.session import InstrumentSession

    opened = []

    class Device:
        def move(self, x, y):
            opened.append((x, y))

        def home(self):
            opened.append("home")

        def close(self):
            opened.append("close")

    session = InstrumentSession(
        {"mirror": lambda: Device()}, cleanup_methods={"mirror": ("home",)}
    )
    provider = HyperspectralMirrorProvider(session)
    with session.reserve("conflict", ("mirror",)):

        async def conflict():
            async with provider():
                pass

        with pytest.raises(RuntimeError):
            run(conflict())
        assert opened == []

    async def use():
        async with provider() as mirror:
            assert session.reservations() == {"mirror": "hyperspectral-service"}
            await mirror.move_to(0.1, 0.2)
            await mirror.home()
        assert session.reservations() == {}

    run(use())
    session.close()
    assert opened == [(0.1, 0.2), "home", "close"]


def test_operation_spectrum_backend_opens_once_for_cube(config):
    from contextlib import asynccontextmanager

    from labtools.acquisition.spectrum_service import SpectrumService
    from labtools.runtime.hyperspectral import open_hyperspectral_service

    opens = closes = 0
    base = create_spectrum_service(backend="simulation")

    @asynccontextmanager
    async def counted(settings):
        nonlocal opens, closes
        opens += 1
        async with base._backend_factory(settings) as backend:
            try:
                yield backend
            finally:
                closes += 1

    async def exercise():
        async with open_hyperspectral_service(
            config,
            spectrum_service=SpectrumService(counted),
            mirror_factory=open_simulated_hyperspectral_mirror,
        ) as operation:
            return await operation.acquire(config)

    assert run(exercise()).status == "complete"
    assert (opens, closes) == (1, 1)


def test_operation_rejects_settings_change(config):
    from dataclasses import replace

    service = create_spectrum_service(backend="simulation")

    async def exercise():
        async with service.operation(config.spectrum) as operation:
            await operation.acquire(replace(config.spectrum, exposure_s=0.2))

    with pytest.raises(ValueError, match="match exactly"):
        run(exercise())


def test_runtime_cancellation_before_resources_open(config):
    from contextlib import asynccontextmanager

    from labtools.runtime.hyperspectral import open_hyperspectral_service

    opened = False

    @asynccontextmanager
    async def forbidden_mirror():
        nonlocal opened
        opened = True
        yield

    async def exercise():
        async with open_hyperspectral_service(
            config,
            spectrum_service=create_spectrum_service(backend="simulation"),
            mirror_factory=forbidden_mirror,
            cancel_requested=lambda: True,
        ):
            pass

    with pytest.raises(RuntimeError, match="cancelled before startup"):
        run(exercise())
    assert opened is False


def test_real_range_ownership_conflict_prevents_second_factory():
    from labtools.runtime.spectrum_backend import open_real_range

    settings = SpectrumSettings(
        "ownership-test", "syncerity", 0.1, 2, 0, 0.5, 500, 600, backend="real"
    )
    created = 0

    class Spec:
        async def connect(self):
            pass

        async def configure(self, **kwargs):
            pass

        async def disconnect(self):
            pass

    def factory(**kwargs):
        nonlocal created
        created += 1
        return Spec()

    async def exercise():
        async with open_real_range(settings, spectrometer_factory=factory):
            with pytest.raises(RuntimeError, match="already owned"):
                async with open_real_range(settings, spectrometer_factory=factory):
                    pass

    run(exercise())
    assert created == 1


def test_one_dark_before_first_move_and_post_stitch_subtraction(config, tmp_path):
    from contextlib import asynccontextmanager

    from labtools.acquisition.spectrum_service import SpectrumService
    from labtools.io.spectrum_records import load_dark_record, save_dark_record

    events = []
    axis = np.array([500.0, 501.0, 502.0])

    class Backend:
        async def capture_dark(self):
            events.append("capture")
            return axis, np.array([2., 3., 4.])

        async def acquire(self, mode):
            assert mode == "none"  # Already-stitched signal, with no fresh dark.
            events.append("signal")
            return axis, np.array([5., 7., 9.])

    class Mirror:
        backend_identity = "real:contract-fake"

        async def move_to(self, _x, _y):
            events.append("move")

        async def home(self):
            return None

    @asynccontextmanager
    async def backend(settings):
        assert settings.n_frames == 10 and settings.combine_mode == "sigma_clip"
        yield Backend()

    @asynccontextmanager
    async def mirror():
        yield Mirror()

    settings = replace(config.spectrum, backend="real", n_frames=10, combine_mode="sigma_clip")
    request = replace(config, spectrum=settings, backend="real", dark_mode="once_per_map")
    darks, pixels = [], []
    service_ = HyperspectralService(SpectrumService(backend), mirror)
    result = run(service_.acquire(request, dark_callback=darks.append,
        pixel_callback=lambda *pixel: pixels.append(pixel)))
    assert events == ["capture", *(["move", "signal"] * 6)]
    assert len(darks) == 1 and result.provenance.dark_record_id == darks[0].record_id
    assert result.provenance.n_frames == 10
    np.testing.assert_array_equal(result.intensity, np.broadcast_to([3., 4., 5.], (2, 3, 3)))
    assert not pixels[0][3].flags.writeable
    np.testing.assert_array_equal(pixels[0][3], [3., 4., 5.])
    path = tmp_path / "dark.npz"
    save_dark_record(path, darks[0])
    record = load_dark_record(path)
    events.clear()
    run(service_.acquire(replace(request, dark_mode="pre_taken"), dark=record))
    assert "capture" not in events
    events.clear()
    mismatched = replace(request, dark_mode="pre_taken", spectrum=replace(settings, n_frames=9))
    with pytest.raises(ValueError, match="settings differ"):
        run(service_.acquire(mismatched, dark=record))
    assert not events


def test_process_exit_recovers_committed_pixels_and_original_dark(config, tmp_path):
    import json
    import subprocess
    import sys
    from dataclasses import asdict

    from labtools.analysis.loaders import LoadSession
    from labtools.io.hyperspectral_checkpoint import checkpoint_path, resume_config

    config = replace(config, dark_mode='once_per_map')
    output = tmp_path / 'cube.npz'
    script = '''
import asyncio, json, os, sys
from pathlib import Path
from labtools.acquisition.hyperspectral import HyperspectralService
from labtools.config.hyperspectral import HyperspectralConfig
from labtools.config.spectrum import SpectrumSettings
from labtools.simulation.hyperspectral import open_simulated_hyperspectral_mirror
from labtools.runtime.spectrum_backend import create_spectrum_service

settings = json.loads(sys.argv[1])
settings['spectrum'] = SpectrumSettings(**settings['spectrum'])
config = HyperspectralConfig(**settings)
service = HyperspectralService(create_spectrum_service(backend='simulation'), open_simulated_hyperspectral_mirror)
def crash(event):
    if event.phase == 'point_started' and event.completed_points == 2:
        os._exit(73)
asyncio.run(service.acquire(config, output_path=Path(sys.argv[2]), progress=crash))
'''
    process = subprocess.run([sys.executable, '-c', script, json.dumps(asdict(config)), str(output)],
                             capture_output=True, timeout=20, check=False)
    assert process.returncode == 73, process.stderr.decode()
    assert not output.exists()
    assert checkpoint_path(output).is_file()
    assert resume_config(output) == config
    dark_path = output.with_name('dark.npz')
    original_dark = dark_path.read_bytes()
    dark_path.write_bytes(original_dark + b'changed')
    with pytest.raises(ValueError, match='dark is missing or changed'):
        run(service().acquire(config, output_path=output, resume=True))
    dark_path.write_bytes(original_dark)
    with pytest.raises(ValueError, match='does not match'):
        run(service().acquire(replace(config, x_points=4), output_path=output, resume=True))
    events = []
    result = run(service().acquire(config, output_path=output, resume=True, progress=events.append))
    assert [(event.y_index, event.x_index) for event in events if event.phase == 'point_started'] == [
        (0, 2), (1, 0), (1, 1), (1, 2),
    ]
    assert not any(event.phase == 'capturing_dark' for event in events)
    assert dark_path.read_bytes() == original_dark
    assert result.provenance.resumed_from_points == 2
    np.testing.assert_array_equal(result.intensity, run(service().acquire(config)).intensity)
    assert not checkpoint_path(output).exists()
    assert LoadSession().load(output).arrays['mask'].all()


def test_checkpoint_survives_final_archive_failure(config, tmp_path, monkeypatch):
    from labtools.acquisition import hyperspectral
    from labtools.io.hyperspectral_checkpoint import checkpoint_path

    output = tmp_path / 'cube.npz'

    def fail(*_args, **_kwargs):
        raise OSError('final save failed')

    with monkeypatch.context() as patch:
        patch.setattr(hyperspectral, 'save_hyperspectral_result', fail)
        with pytest.raises(OSError, match='final save failed'):
            run(service().acquire(config, output_path=output))
    assert checkpoint_path(output).exists() and not output.exists()
    events = []
    result = run(service().acquire(config, output_path=output, resume=True, progress=events.append))
    assert result.completed_points == 6 and result.provenance.resumed_from_points == 6
    assert not any(event.phase == 'point_started' for event in events)


def test_sequence_checkpoint_refuses_independent_resume(config, tmp_path):
    from labtools.io.hyperspectral_checkpoint import resume_config

    output = tmp_path / 'cube.npz'
    run(service().acquire(config, output_path=output, resume_allowed=False, cancel_requested=lambda: True))
    with pytest.raises(ValueError, match='annealing sequence'):
        resume_config(output)
    with pytest.raises(ValueError, match='annealing sequence'):
        run(service().acquire(config, output_path=output, resume=True))


def test_checkpoint_excludes_concurrent_writer_and_changed_source(config, tmp_path):
    import sqlite3

    from labtools.io.hyperspectral_checkpoint import open_checkpoint, resume_config

    output = tmp_path / 'cube.npz'
    with (
        open_checkpoint(output, config, resume=False, source_identity='original'),
        pytest.raises(sqlite3.OperationalError, match='locked'),
        open_checkpoint(output, config, resume=True, source_identity='original'),
    ):
        pytest.fail('Two acquisition writers must not share a checkpoint')
    with pytest.raises(ValueError, match='source files changed'):
        resume_config(output, source_identity='changed')
    with pytest.raises(ValueError, match='source files changed'):
        run(service().acquire(config, output_path=output, resume=True, source_identity='changed'))
    assert resume_config(output, source_identity='original') == config
