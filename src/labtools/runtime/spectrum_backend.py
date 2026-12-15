"""Explicit backend composition for the opt-in spectrum service; no eager SDK imports."""

from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from threading import Lock
from typing import Any

import numpy as np

from labtools.acquisition.spectrum_service import RangeBackend, SpectrumService
from labtools.config.spectrum import SpectrumSettings

_REAL_RANGE_OWNERSHIP = Lock()


def _retain_disconnect_failure(primary: BaseException, cleanup: BaseException) -> None:
    """Retain backend teardown without replacing operation/cancellation failure."""
    previous = getattr(primary, "_horiba_cleanup_failures", ())
    primary._horiba_cleanup_failures = (*previous, cleanup)
    primary.add_note(f"HORIBA disconnect also failed: {cleanup!r}")
    primary._labtools_cleanup_failed = True


@asynccontextmanager
async def open_real_range(
    settings: SpectrumSettings,
    *,
    spectrometer_factory: Callable[..., Any] | None = None,
    stitcher=None,
) -> AsyncIterator[RangeBackend]:
    settings.validate()
    if settings.backend != "real":
        raise ValueError("Real adapter refuses simulation settings")
    if spectrometer_factory is None:
        from labtools.devices.horiba_spectrometer import HoribaSpectrometer

        spectrometer_factory = HoribaSpectrometer
    from labtools.acquisition.range_spectrum import (
        capture_range_dark,
        get_range_spectrum,
    )

    if not _REAL_RANGE_OWNERSHIP.acquire(blocking=False):
        raise RuntimeError("HORIBA range backend is already owned by another operation")
    spec = None
    primary = None
    try:
        spec = spectrometer_factory(preset=settings.preset)
        await spec.connect()
        await spec.configure(
            gain=settings.gain,
            speed=settings.speed,
            exposure_time=settings.exposure_s,
            roi=(settings.detector_roi() if settings.first_row or settings.row_count
                 or settings.x_bin_mode == "detector" else None),
            entrance_slit_width_mm=settings.slit_width_mm,
        )

        class Backend:
            async def capture_dark(self) -> tuple[np.ndarray, np.ndarray]:
                x, y, _segments = await self.capture_dark_segments()
                return x, y

            async def capture_dark_segments(self):
                segments = []
                dark = await capture_range_dark(
                    spec,
                    settings.start_nm,
                    settings.end_nm,
                    stitch_pixel_overlap=settings.overlap_pixels,
                    n_frames=settings.n_frames,
                    mode=settings.combine_mode,
                    segments=segments,
                    **({"stitcher": stitcher} if stitcher is not None else {}),
                )
                return dark.wavelength_nm, dark.intensity, tuple(segments)

            async def acquire_with_dark(self, segments):
                return await self.acquire("none", dark_segments=segments)

            async def acquire_live(self, dark_mode, *, dark_segments=(), **live):
                return await self.acquire(dark_mode, dark_segments=dark_segments, **live)

            async def acquire(self, dark_mode: str, *, dark_segments=(), **live) -> tuple[np.ndarray, np.ndarray]:
                return await get_range_spectrum(
                    spec,
                    settings.start_nm,
                    settings.end_nm,
                    stitch_pixel_overlap=settings.overlap_pixels,
                    n_frames=settings.n_frames,
                    mode=settings.combine_mode,
                    dark_mode=dark_mode,
                    **live,
                    **({"dark_segments": dark_segments} if dark_segments else {}),
                    **({"stitcher": stitcher} if stitcher is not None else {}),
                )

        yield Backend()
    except BaseException as exc:
        primary = exc
        raise
    finally:
        try:
            if spec is not None:
                await spec.disconnect()
        except BaseException as cleanup:
            if primary is None:
                raise
            _retain_disconnect_failure(primary, cleanup)
        finally:
            _REAL_RANGE_OWNERSHIP.release()


def create_spectrum_service(*, backend: str) -> SpectrumService:
    """No implicit fallback, connection cache, singleton or cross-process lock."""
    if backend == "real":
        return SpectrumService(open_real_range, open_real_alignment)
    if backend == "simulation":
        from labtools.simulation.spectrum import (
            open_simulated_alignment,
            open_simulated_range,
        )

        return SpectrumService(open_simulated_range, open_simulated_alignment)
    raise ValueError("backend must be real or simulation")


@asynccontextmanager
async def open_real_alignment(settings, *, spectrometer_factory=None):
    """One owned single-centre session; callers may capture repeated frames."""
    settings.validate()
    if settings.backend != "real":
        raise ValueError("Real alignment adapter refuses simulation settings")
    if spectrometer_factory is None:
        from labtools.devices.horiba_spectrometer import HoribaSpectrometer

        spectrometer_factory = HoribaSpectrometer
    if not _REAL_RANGE_OWNERSHIP.acquire(blocking=False):
        raise RuntimeError("HORIBA backend is already owned by another operation")
    spec = None
    primary = None
    try:
        spec = spectrometer_factory(preset=settings.preset)
        await spec.connect()
        slit = ({"entrance_slit_width_mm": settings.slit_width_mm}
                if settings.slit_width_mm is not None else {})
        await spec.configure(
            gain=settings.gain,
            speed=settings.speed,
            exposure_time=settings.exposure_s,
            roi=None,
            **slit,
        )
        actual = float(await spec.set_wavelength(settings.centre_nm))
        if settings.preview_mode == "image":
            await spec.configure_alignment_image()

        class Backend:
            actual_centre_nm = actual

            async def capture(self, subtract_dark):
                if settings.preview_mode == "image":
                    dark = await spec.get_detector_image(open_shutter=False) if subtract_dark else None
                    raw = await spec.get_detector_image()
                    return raw - dark if dark is not None else raw.copy(), raw
                dark_x = dark_y = None
                if subtract_dark:
                    dark_x, dark_y = await spec.get_dark_spectrum(
                        n_frames=1, mode="single"
                    )
                    dark_x = np.asarray(dark_x, dtype=float)
                    dark_y = np.asarray(dark_y, dtype=float)
                x, raw = await spec.get_spectrum(
                    n_frames=1, mode="single", dark_frame_mode="none"
                )
                x = np.asarray(x, dtype=float)
                raw = np.asarray(raw, dtype=float)
                corrected = raw.copy()
                if subtract_dark:
                    if (
                        dark_x.shape != x.shape
                        or dark_y.shape != raw.shape
                        or not np.allclose(dark_x, x, rtol=0.0, atol=1e-8)
                    ):
                        raise RuntimeError("Dark wavelength axis does not match signal")
                    corrected -= dark_y
                order = np.argsort(x)
                return x[order], corrected[order], raw[order]

        yield Backend()
    except BaseException as exc:
        primary = exc
        raise
    finally:
        try:
            if spec is not None:
                await spec.disconnect()
        except BaseException as cleanup:
            if primary is None:
                raise
            _retain_disconnect_failure(primary, cleanup)
        finally:
            _REAL_RANGE_OWNERSHIP.release()
