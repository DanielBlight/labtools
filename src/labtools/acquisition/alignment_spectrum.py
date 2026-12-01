"""Validated single-centre alignment requests and immutable frame results."""

from __future__ import annotations

import math
from dataclasses import dataclass

import numpy as np

from labtools.acquisition.spectrum_service import owned_vector
from labtools.config.horiba_presets import detector_options


@dataclass(frozen=True)
class AlignmentSettings:
    configuration_id: str
    preset: str = "syncerity"
    centre_nm: float = 690.0
    exposure_s: float = 0.1
    subtract_dark: bool = False
    gain: int = 2
    speed: int = 0
    backend: str = "real"
    slit_width_mm: float | None = None
    preview_mode: str = "spectrum"

    def validate(self) -> None:
        if (
            not isinstance(self.configuration_id, str)
            or not self.configuration_id.strip()
        ):
            raise ValueError("A reviewed configuration_id is required")
        if self.preset not in {"syncerity", "symphony"}:
            raise ValueError("Select syncerity or symphony")
        if self.backend not in {"real", "simulation"}:
            raise ValueError("backend must be real or simulation")
        if self.preview_mode not in ("spectrum", "image"):
            raise ValueError("Select spectrum or detector image")
        if self.preview_mode == "image" and self.preset != "syncerity":
            raise ValueError("Detector image requires the multi-row Syncerity preset")
        slit = self.slit_width_mm
        if slit is not None and (type(slit) not in (float, int) or not 0.001 <= slit <= 10):
            raise ValueError("Entrance slit width must be between 0.001 and 10 mm")
        for name in ("centre_nm", "exposure_s"):
            value = getattr(self, name)
            if type(value) not in (int, float) or not math.isfinite(value):
                raise ValueError(f"{name} must be finite")
        if not 0 <= self.centre_nm <= 2200:
            raise ValueError("Centre must be between 0 and 2200 nm")
        minimum = detector_options(self.preset)["minimum_exposure_s"]
        if not minimum <= self.exposure_s <= 1000:
            raise ValueError(
                f"Exposure for {self.preset} must be at least {minimum:g} s "
                "and no greater than 1000 s"
            )
        if type(self.subtract_dark) is not bool:
            raise ValueError("subtract_dark must be a boolean")
        if type(self.gain) is not int or type(self.speed) is not int:
            raise ValueError("Gain and speed must be integer tokens")

    def validate_detector(self, options) -> None:
        self.validate()
        minimum = float(options["minimum_exposure_s"])
        if self.exposure_s < minimum:
            raise ValueError(
                f"Exposure for {self.preset} must be at least {minimum:g} s"
            )
        for name, field in (("gain", "gains"), ("speed", "speeds")):
            if getattr(self, name) not in {token for _, token in options[field]}:
                raise ValueError(f"Unsupported {name} token for {self.preset}")


@dataclass(frozen=True)
class AlignmentResult:
    settings: AlignmentSettings
    wavelength_nm: np.ndarray
    intensity: np.ndarray
    raw_intensity: np.ndarray
    actual_centre_nm: float
    dark_subtracted: bool

    def __post_init__(self) -> None:
        self.settings.validate()
        x = owned_vector(self.wavelength_nm)
        y = owned_vector(self.intensity)
        raw = owned_vector(self.raw_intensity)
        if x.shape != y.shape or x.shape != raw.shape:
            raise ValueError("Alignment result shapes differ")
        if not math.isfinite(self.actual_centre_nm):
            raise ValueError("Alignment centre readback must be finite")
        object.__setattr__(self, "wavelength_nm", x)
        object.__setattr__(self, "intensity", y)
        object.__setattr__(self, "raw_intensity", raw)


@dataclass(frozen=True)
class AlignmentImageResult:
    settings: AlignmentSettings
    intensity: np.ndarray
    raw_intensity: np.ndarray
    actual_centre_nm: float
    dark_subtracted: bool

    def __post_init__(self) -> None:
        self.settings.validate()
        if self.settings.preview_mode != "image" or not math.isfinite(self.actual_centre_nm):
            raise ValueError("Invalid detector image settings or centre readback")
        for name in ("intensity", "raw_intensity"):
            data = np.array(getattr(self, name), dtype=float, copy=True)
            if data.ndim != 2 or min(data.shape) < 2 or not np.isfinite(data).all():
                raise ValueError("Expected a finite multi-row detector image")
            data.setflags(write=False)
            object.__setattr__(self, name, data)
        if self.intensity.shape != self.raw_intensity.shape:
            raise ValueError("Detector image shapes differ")


def alignment_frame(settings, capture, centre):
    if settings.preview_mode == "image":
        corrected, raw = capture
        return AlignmentImageResult(settings, corrected, raw, centre, settings.subtract_dark)
    wavelength, corrected, raw = capture
    return AlignmentResult(settings, wavelength, corrected, raw, centre, settings.subtract_dark)
