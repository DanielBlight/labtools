"""Validated, Qt/native-free requests for the opt-in spectrum service."""

from __future__ import annotations

import math
from dataclasses import dataclass, fields, replace

DETECTOR_SHAPES = {"syncerity": (256, 1024), "symphony": (1, 512)}
X_BIN_FACTORS = (1, 2, 4, 8, 16)
READOUT_DEFAULTS = {"first_row": 0, "row_count": 0, "x_bin_mode": "none", "x_bin_factor": 1}


@dataclass(frozen=True)
class SpectrumSettings:
    """Requested settings, not verified hardware readbacks or a calibration.

    configuration_id identifies the maintainer-reviewed preset/ROI/grating/
    calibration context. Change it after changes not represented by fields.
    No automatic temperature stability or physical shutter check is implied.
    """

    configuration_id: str
    preset: str
    exposure_s: float
    gain: int
    speed: int
    slit_width_mm: float
    start_nm: float
    end_nm: float
    overlap_pixels: int = 20
    n_frames: int = 1
    combine_mode: str = "single"
    backend: str = "real"
    first_row: int = 0
    row_count: int = 0  # Zero means full detector height.
    x_bin_mode: str = "none"
    x_bin_factor: int = 1

    @classmethod
    def from_record(cls, data):
        """Strict schema, with the original full-height, unbinned records supported."""
        required = {field.name for field in fields(cls)}
        if not isinstance(data, dict) or set(data) not in (required, required - READOUT_DEFAULTS.keys()):
            raise ValueError("SpectrumSettings fields must match exactly")
        return cls(**(READOUT_DEFAULTS | data))

    @property
    def software_bin(self):
        return self.x_bin_factor if self.x_bin_mode == "software" else 1

    def acquisition_settings(self):
        """Presentation-only binning must not invalidate an otherwise identical dark."""
        settings = replace(self, x_bin_mode="none", x_bin_factor=1) if self.software_bin != 1 else self
        if settings.first_row == 0 and settings.row_count == DETECTOR_SHAPES[self.preset][0]:
            settings = replace(settings, row_count=0)
        return settings

    def detector_roi(self):
        height, width = DETECTOR_SHAPES[self.preset]
        rows = self.row_count or height
        return {
            "x_origin": 0,
            "x_size": width,
            "x_bin": self.x_bin_factor if self.x_bin_mode == "detector" else 1,
            "y_origin": self.first_row,
            "y_size": rows,
            "y_bin": rows,
        }

    def readout_summary(self):
        roi = self.detector_roi()
        rows = f"rows {self.first_row}-{self.first_row + roi['y_size'] - 1} ({roi['y_size']} binned)"
        binning = "X unbinned" if self.x_bin_mode == "none" else f"X {self.x_bin_factor}x {self.x_bin_mode}"
        return f"{self.preset.title()} | {rows} | {binning}"

    def validate(self) -> None:
        if (
            not isinstance(self.configuration_id, str)
            or not self.configuration_id.strip()
        ):
            raise ValueError("A reviewed configuration_id is required")
        if self.preset not in {"syncerity", "symphony"}:
            raise ValueError("Unknown detector preset")
        height, width = DETECTOR_SHAPES[self.preset]
        if type(self.first_row) is not int or type(self.row_count) is not int:
            raise ValueError("Detector row coordinates must be integers")
        if self.row_count == 0:
            if self.first_row != 0:
                raise ValueError("Full detector must start at row zero")
        elif height == 1 or not (0 <= self.first_row < height and 1 <= self.row_count <= height - self.first_row):
            raise ValueError("Detector row strip is outside the detector or unavailable for this preset")
        if (self.x_bin_mode not in ("none", "detector", "software") or type(self.x_bin_factor) is not int
                or self.x_bin_factor not in X_BIN_FACTORS or (self.x_bin_mode == "none") != (self.x_bin_factor == 1)):
            raise ValueError("Choose no X binning, or 2x, 4x, 8x or 16x detector/software binning")
        if (self.x_bin_mode == "detector" and type(self.overlap_pixels) is int
                and self.overlap_pixels >= width // self.x_bin_factor):
            raise ValueError("Stitch overlap must be smaller than the detector's binned column count")
        if self.backend not in {"real", "simulation"}:
            raise ValueError("backend must be real or simulation")
        for name in ("exposure_s", "slit_width_mm", "start_nm", "end_nm"):
            value = getattr(self, name)
            if type(value) not in (int, float) or not math.isfinite(value):
                raise ValueError(f"{name} must be finite")
        if self.exposure_s <= 0 or self.slit_width_mm <= 0:
            raise ValueError("Exposure and slit width must be positive")
        if self.start_nm < 0 or self.end_nm <= self.start_nm:
            raise ValueError("Require 0 <= start_nm < end_nm")
        for name in ("gain", "speed", "overlap_pixels", "n_frames"):
            if type(getattr(self, name)) is not int:
                raise ValueError(f"{name} must be an integer")
        if min(self.gain, self.speed, self.overlap_pixels) < 0 or self.n_frames < 1:
            raise ValueError("Invalid token, overlap or frame count")
        if self.combine_mode not in {"single", "mean", "median", "sigma_clip"}:
            raise ValueError("Unknown frame combination mode")
        if self.combine_mode == "single" and self.n_frames != 1:
            raise ValueError("single requires one frame")
        if self.combine_mode in {"median", "sigma_clip"} and self.n_frames < 3:
            raise ValueError("median and sigma_clip require at least three frames")
