"""Fixed-centre and zero-order CCD mapping, shared by workspace and trial tool."""

import asyncio
import json
from contextlib import asynccontextmanager
from dataclasses import asdict, dataclass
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
    serpentine: bool = True

    def validate(self, vmin, vmax):
        options = detector_options(self.preset)
        if type(self.warmup) is not int or not 0 <= self.warmup <= 30:
            raise ValueError("Warm-up must be 0 to 30 frames")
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
            async with asyncio.timeout(45):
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
                    indices = range(settings.nx) if not settings.serpentine or iy % 2 == 0 else range(settings.nx - 1, -1, -1)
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
