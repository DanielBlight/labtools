"""ROI provenance, dark compatibility and non-destructive X binning."""

import asyncio
import json
from dataclasses import asdict, replace

import numpy as np
import pytest

from labtools.acquisition.hyperspectral import (
    HyperspectralService,
    load_hyperspectral_result,
)
from labtools.config.hyperspectral import HyperspectralConfig
from labtools.config.spectrum import READOUT_DEFAULTS, SpectrumSettings
from labtools.io.spectrum_records import (
    load_dark_record,
    save_dark_record,
    save_spectrum_result,
)
from labtools.processing.spectral_binning import bin_spectral_samples
from labtools.runtime.spectrum_backend import create_spectrum_service, open_real_range
from labtools.simulation.hyperspectral import open_simulated_hyperspectral_mirror


@pytest.fixture
def settings():
    return SpectrumSettings("readout", "syncerity", 0.1, 2, 0, 0.5, 800, 900, backend="simulation")


@pytest.mark.parametrize("change", [
    {"first_row": 12}, {"first_row": 255, "row_count": 2}, {"row_count": True},
    {"preset": "symphony", "row_count": 1}, {"x_bin_mode": "detector", "x_bin_factor": 3},
    {"x_bin_mode": "software"}, {"x_bin_factor": 2},
    {"x_bin_mode": "detector", "x_bin_factor": 16, "overlap_pixels": 64},
])
def test_invalid_readout_refused(settings, change):
    with pytest.raises(ValueError):
        replace(settings, **change).validate()


def test_detector_roi_is_used_by_range_session(settings):
    seen = []

    class Fake:
        async def connect(self):
            seen.append("connect")

        async def configure(self, **kwargs):
            seen.append(kwargs["roi"])

        async def disconnect(self):
            seen.append("disconnect")

    async def open_for(value):
        async with open_real_range(replace(value, backend="real"), spectrometer_factory=lambda **_: Fake()):
            pass

    software = replace(settings, first_row=100, row_count=32, x_bin_mode="software", x_bin_factor=4)
    asyncio.run(open_for(software))
    asyncio.run(open_for(replace(software, x_bin_mode="detector")))
    roi = {"x_origin": 0, "x_size": 1024, "x_bin": 1, "y_origin": 100, "y_size": 32, "y_bin": 32}
    assert seen == ["connect", roi, "disconnect", "connect", roi | {"x_bin": 4}, "disconnect"]


def test_dark_must_match_hardware_not_software(settings, tmp_path):
    svc = create_spectrum_service(backend="simulation")
    dark = asyncio.run(svc.capture_dark(settings))
    path = tmp_path / "dark.npz"
    save_dark_record(path, dark)
    restored = load_dark_record(path)
    restored.validate_for(replace(settings, x_bin_mode="software", x_bin_factor=4))
    for different in (replace(settings, first_row=80, row_count=24),
                      replace(settings, x_bin_mode="detector", x_bin_factor=2)):
        with pytest.raises(ValueError, match="recapture"):
            restored.validate_for(different)
    legacy = {key: value for key, value in asdict(settings).items() if key not in READOUT_DEFAULTS}
    assert SpectrumSettings.from_record(legacy) == settings
    with pytest.raises(ValueError):
        SpectrumSettings.from_record(legacy | {"row_count": 24})


def test_bin_preserves_counts_and_keeps_final_short_group():
    x = np.arange(5.)
    y = np.array([[1., 2., 3., 4., 5.], [1., np.nan, 3., 4., 5.]])
    x2, y2 = bin_spectral_samples(x, y, 2)
    np.testing.assert_array_equal(x2, [.5, 2.5, 4.])
    np.testing.assert_equal(y2, [[3., 7., 5.], [np.nan, 7., 5.]])
    assert y2[0].sum() == y[0].sum() and y.shape == (2, 5)


def test_software_keeps_full_spectrum_and_cube(settings, tmp_path):
    settings = replace(settings, first_row=110, row_count=32, x_bin_mode="software", x_bin_factor=4)
    spec = create_spectrum_service(backend="simulation")
    result = asyncio.run(spec.acquire(settings))
    detector = asyncio.run(spec.acquire(replace(settings, x_bin_mode="detector")))
    assert result.wavelength_nm.size == 64 and detector.wavelength_nm.size == 16
    spectrum_path = tmp_path / "spectrum.npz"
    save_spectrum_result(spectrum_path, result)
    with np.load(spectrum_path, allow_pickle=False) as archive:
        np.testing.assert_equal(archive["intensity"], result.intensity)
        assert json.loads(archive["metadata"].item())["settings"] == asdict(settings)
    config = HyperspectralConfig("cube", settings, -0.1, 0.1, 2, -0.1, 0.1, 2, backend="simulation")
    svc = HyperspectralService(spec, open_simulated_hyperspectral_mirror)
    cube_path = tmp_path / "cube.npz"
    cube = asyncio.run(svc.acquire(config, output_path=cube_path))
    reopened = load_hyperspectral_result(cube_path)
    assert reopened.intensity.shape == (2, 2, 64)
    np.testing.assert_equal(cube.intensity, reopened.intensity)
    assert reopened.provenance.first_row == 110 and reopened.provenance.row_count == 32
    assert reopened.provenance.x_bin_mode == "software" and reopened.provenance.x_bin_factor == 4
