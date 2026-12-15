"""Opt-in reusable range-spectrum orchestration, independent of Qt/native SDKs.

The ordinary spectrum GUI uses this service. Each operation owns one backend context;
real connect/use/disconnect therefore stay on the caller's one asyncio loop.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Protocol
from uuid import uuid4

import numpy as np
from numpy.typing import ArrayLike

from labtools.config.spectrum import SpectrumSettings
from labtools.processing.dark_spectrum import (
    DarkSegment,
    DarkSpectrum,
    subtract_dark_spectrum,
)


def owned_vector(values: ArrayLike) -> np.ndarray:
    """Finite nonempty 1D data, copied into an immutable bytes-backed buffer."""
    array = np.asarray(values, dtype=float)
    if array.ndim != 1 or not array.size or not np.isfinite(array).all():
        raise ValueError("Spectrum arrays must be finite, nonempty and one-dimensional")
    return np.frombuffer(array.tobytes(), dtype=float)


@dataclass(frozen=True)
class DarkRecord:
    settings: SpectrumSettings
    wavelength_nm: np.ndarray
    intensity: np.ndarray
    record_id: str
    captured_at: str
    segments: tuple[DarkSegment, ...] = ()

    def __post_init__(self) -> None:
        self.settings.validate()
        if not isinstance(self.segments, tuple) or not all(isinstance(item, DarkSegment) for item in self.segments):
            raise ValueError("Invalid dark segments")
        if not isinstance(self.record_id, str) or not self.record_id.strip():
            raise ValueError("Dark record requires an identifier")
        stamp = datetime.fromisoformat(self.captured_at)
        if stamp.tzinfo is None:
            raise ValueError("Dark timestamp must include a timezone")
        x, y = owned_vector(self.wavelength_nm), owned_vector(self.intensity)
        if x.shape != y.shape:
            raise ValueError("Dark array shapes differ")
        object.__setattr__(self, "wavelength_nm", x)
        object.__setattr__(self, "intensity", y)

    def validate_for(self, settings: SpectrumSettings) -> None:
        settings.validate()
        if self.settings.acquisition_settings() != settings.acquisition_settings():
            raise ValueError(
                "Stored dark settings differ; recapture the dark. No exposure scaling is performed."
            )


@dataclass(frozen=True)
class SpectrumResult:
    settings: SpectrumSettings
    wavelength_nm: np.ndarray
    intensity: np.ndarray
    raw_intensity: np.ndarray | None
    dark_mode: str
    dark_record_id: str | None

    def __post_init__(self) -> None:
        self.settings.validate()
        if self.dark_mode not in {"none", "per_center", "per_frame", "pre_taken"}:
            raise ValueError("Unknown result dark mode")
        if self.dark_mode == "pre_taken":
            if (
                not isinstance(self.dark_record_id, str)
                or not self.dark_record_id.strip()
            ):
                raise ValueError("Corrected result requires a dark record identifier")
        elif self.dark_record_id is not None:
            raise ValueError("Dark record identifier is only valid for pre_taken mode")
        x, y = owned_vector(self.wavelength_nm), owned_vector(self.intensity)
        raw = None if self.raw_intensity is None else owned_vector(self.raw_intensity)
        if x.shape != y.shape or (raw is not None and raw.shape != x.shape):
            raise ValueError("Spectrum result shapes differ")
        object.__setattr__(self, "wavelength_nm", x)
        object.__setattr__(self, "intensity", y)
        object.__setattr__(self, "raw_intensity", raw)


class RangeBackend(Protocol):
    """Already configured backend. Context factory owns connection/cleanup."""

    async def capture_dark(self) -> tuple[np.ndarray, np.ndarray]: ...
    async def acquire(self, dark_mode: str) -> tuple[np.ndarray, np.ndarray]: ...


BackendFactory = Callable[[SpectrumSettings], AbstractAsyncContextManager[RangeBackend]]


class AlignmentBackend(Protocol):
    actual_centre_nm: float

    async def capture(
        self, subtract_dark: bool
    ) -> tuple[np.ndarray, np.ndarray, np.ndarray]: ...


AlignmentBackendFactory = Callable[
    [object], AbstractAsyncContextManager[AlignmentBackend]
]


class SpectrumService:
    """One acquisition path for real/synthetic range backends.

    Cancellation is cooperative before opening and after a complete backend
    operation, and between exposures on the live range path. It does not abort a native call.
    Context cleanup completes before a cancellation/error escapes.
    """

    def __init__(
        self,
        backend_factory: BackendFactory,
        alignment_backend_factory: AlignmentBackendFactory | None = None,
    ) -> None:
        self._backend_factory = backend_factory
        self._alignment_backend_factory = alignment_backend_factory

    @asynccontextmanager
    async def operation(
        self,
        settings: SpectrumSettings,
        *,
        cancel_requested: Callable[[], bool] | None = None,
    ):
        """Borrow one configured range backend for a multi-acquisition operation.

        The returned service preserves normal validation, dark handling and
        result construction while the outer context owns backend teardown.
        """
        settings.validate()
        self._cancel(cancel_requested)
        async with self._backend_factory(settings) as backend:

            @asynccontextmanager
            async def borrowed(request: SpectrumSettings):
                if request != settings:
                    raise ValueError("Operation spectrum settings must match exactly")
                yield backend

            yield SpectrumService(borrowed)

    @staticmethod
    def _cancel(cancel_requested: Callable[[], bool] | None) -> None:
        if cancel_requested is not None and cancel_requested():
            raise asyncio.CancelledError("Spectrum operation cancelled")

    async def run_alignment(
        self,
        settings,
        *,
        publish_frame,
        cancel_requested: Callable[[], bool],
    ) -> None:
        """Hold one backend and resource lease until Stop and teardown complete.

        ``publish_frame`` runs on the worker thread and must not touch Qt. Settings
        are frozen for this run. Cancellation never interrupts a native SDK call.
        """
        from labtools.acquisition.alignment_spectrum import alignment_frame

        settings.validate()
        if self._alignment_backend_factory is None:
            raise RuntimeError("Alignment is unavailable for this service")
        self._cancel(cancel_requested)
        async with self._alignment_backend_factory(settings) as backend:
            while True:
                self._cancel(cancel_requested)
                capture = await backend.capture(settings.subtract_dark)
                self._cancel(cancel_requested)
                publish_frame(alignment_frame(settings, capture, backend.actual_centre_nm))
                if settings.backend == "simulation":
                    # A zero-delay synthetic capture otherwise spins flat out on
                    # the worker thread and competes with Qt for Python execution.
                    # Pace only the continuous display, not real SDK acquisition
                    # or the scripted single-frame API. Check Stop in short waits.
                    loop = asyncio.get_running_loop()
                    deadline = loop.time() + settings.exposure_s
                    while True:
                        self._cancel(cancel_requested)
                        remaining = deadline - loop.time()
                        if remaining <= 0:
                            break
                        await asyncio.sleep(min(0.05, remaining))
                else:
                    await asyncio.sleep(0)

    async def acquire_alignment(
        self,
        settings,
        *,
        cancel_requested: Callable[[], bool] | None = None,
    ):
        """Acquire one immutable alignment frame through the service boundary."""
        from labtools.acquisition.alignment_spectrum import alignment_frame

        settings.validate()
        if self._alignment_backend_factory is None:
            raise RuntimeError("Alignment is unavailable for this service")
        self._cancel(cancel_requested)
        async with self._alignment_backend_factory(settings) as backend:
            capture = await backend.capture(settings.subtract_dark)
            self._cancel(cancel_requested)
            return alignment_frame(settings, capture, backend.actual_centre_nm)

    async def test_connection(
        self,
        settings: SpectrumSettings,
        *,
        cancel_requested: Callable[[], bool] | None = None,
    ) -> None:
        """Open/configure/close the backend, with cleanup before cancellation escapes."""
        settings.validate()
        self._cancel(cancel_requested)
        async with self._backend_factory(settings):
            self._cancel(cancel_requested)

    async def capture_dark(
        self,
        settings: SpectrumSettings,
        *,
        cancel_requested: Callable[[], bool] | None = None,
    ) -> DarkRecord:
        settings.validate()
        self._cancel(cancel_requested)
        async with self._backend_factory(settings) as backend:
            capture_segments = getattr(backend, "capture_dark_segments", None)
            segments = ()
            if capture_segments is None:
                x, y = await backend.capture_dark()
            else:
                x, y, segments = await capture_segments()
            self._cancel(cancel_requested)
            return DarkRecord(
                settings, x, y, uuid4().hex, datetime.now(UTC).isoformat(), segments
            )

    async def acquire(
        self,
        settings: SpectrumSettings,
        *,
        dark_mode: str = "none",
        dark: DarkRecord | None = None,
        cancel_requested: Callable[[], bool] | None = None,
        publish_frame: Callable[[int, int, float, int, np.ndarray, np.ndarray], None] | None = None,
    ) -> SpectrumResult:
        settings.validate()
        if dark_mode not in {"none", "per_center", "per_frame", "pre_taken"}:
            raise ValueError("Unknown dark mode")
        if dark_mode == "pre_taken":
            if dark is None:
                raise ValueError(
                    "A provenance-bearing DarkRecord is required; legacy CSV is unverified"
                )
            dark.validate_for(settings)
        elif dark is not None:
            raise ValueError("Supply a dark only for pre_taken mode")
        self._cancel(cancel_requested)
        async with self._backend_factory(settings) as backend:
            acquire_live = getattr(backend, "acquire_live", None)
            live = publish_frame is not None and acquire_live is not None
            if dark_mode == "pre_taken" and dark.segments:
                if live:
                    x, y = await acquire_live(
                        "none", dark_segments=dark.segments,
                        publish_frame=publish_frame, cancel_requested=cancel_requested,
                    )
                    self._cancel(cancel_requested)
                    return SpectrumResult(settings, x, y, None, dark_mode, dark.record_id)
                acquire_with_dark = getattr(backend, "acquire_with_dark", None)
                if acquire_with_dark is None:
                    raise ValueError("Configured backend cannot apply a per-centre reusable dark")
                x, y = await acquire_with_dark(dark.segments)
                self._cancel(cancel_requested)
                return SpectrumResult(settings, x, y, None, dark_mode, dark.record_id)
            backend_mode = "none" if dark_mode == "pre_taken" else dark_mode
            if live:
                x, y = await acquire_live(
                    backend_mode, publish_frame=publish_frame, cancel_requested=cancel_requested,
                )
            else:
                x, y = await backend.acquire(backend_mode)
            self._cancel(cancel_requested)
            # Validate/copy before subtraction; never mutate caller/backend arrays.
            raw = SpectrumResult(settings, x, y, y, "none", None)
            if dark_mode == "pre_taken":
                corrected = subtract_dark_spectrum(
                    raw.wavelength_nm,
                    raw.intensity,
                    DarkSpectrum(dark.wavelength_nm, dark.intensity),
                )
                return SpectrumResult(
                    settings,
                    raw.wavelength_nm,
                    corrected,
                    raw.intensity,
                    dark_mode,
                    dark.record_id,
                )
            # Legacy fresh-dark paths combine corrected frames internally. Raw
            # cannot be reconstructed for nonlinear reductions; do not invent it.
            return SpectrumResult(
                settings,
                raw.wavelength_nm,
                raw.intensity,
                raw.intensity if dark_mode == "none" else None,
                dark_mode,
                None,
            )
