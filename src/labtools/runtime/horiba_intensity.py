"""Workspace-owned CCD map session on the existing Spectrum worker."""

from pathlib import Path
from types import SimpleNamespace

import numpy as np

from labtools.acquisition.horiba_intensity import (
    acquire,
    real_detector,
    simulated_detector,
)
from labtools.runtime.experiment_workflows import cube_mirror, unique_directory
from labtools.runtime.workflow_batch import Batch


class MapDisconnectError(RuntimeError):
    """Auto-release failed after the map acquisition finished."""


class HoribaIntensitySession:
    def __init__(self, runtime):
        self.runtime = runtime
        self.workspace = runtime.workspace
        self.batch = None
        self.context = None
        self.key = None
        self.generation = 0
        self.frame_count = 0
        self.capture = None
        self.faulted = False

    @property
    def connected(self):
        return self.context is not None and self.key is not None

    def validate(self, settings):
        ws = self.workspace
        ws._require_open()
        ws.plan.verify_sources()
        if self.runtime.backend == "real":
            if not getattr(ws, "all_hardware_enabled", False):
                raise PermissionError("HORIBA mapping requires the full hardware workspace")
            ws.hardware_ready()
        if self.faulted or self.runtime.worker.status().state not in {"available", "unopened"}:
            raise RuntimeError("HORIBA worker is busy or faulted")
        base = ws.plan.map_config
        settings.validate(base.safe_voltage_min_v, base.safe_voltage_max_v)
        options = ws.plan.hardware_settings["detectors"].get(settings.preset)
        if (options is None or settings.gain not in dict(options["gains"]).values()
                or settings.speed not in dict(options["speeds"]).values()
                or settings.exposure < options["minimum_exposure_s"]):
            raise ValueError("Detector settings do not match the reviewed hardware profile")
    def _reserve_scan(self):
        extra = set(self.workspace._ownership.config.map_resources) - set(self.batch.resources)
        return self.workspace._ownership.session.reserve("Sequence", extra) if extra else None

    def reserve_stack(self, settings):
        self.validate(settings)
        fresh = self.batch is None
        if fresh:
            self.batch = Batch(self.workspace._ownership, ("Spectrum",))
        try:
            return self._reserve_scan()
        except BaseException:
            if fresh:
                self._release()
            raise

    def release_stack(self, lease):
        if lease is not None:
            lease.release()
        if not self.connected and not self.faulted:
            self._release()

    def submit(self, settings, result, *, preview, stack_reserved=False, auto_release=False):
        self.validate(settings)
        ws = self.workspace
        fresh = self.batch is None
        if fresh:
            self.batch = Batch(ws._ownership, ("Spectrum",))
        mirror_lease = None
        try:
            if not preview and not stack_reserved:
                mirror_lease = self._reserve_scan()

            async def operation(stopped):
                error = await self._run(settings, result, preview, stopped, mirror_lease)
                # _run has exited the mirror context and released its scan lease.
                if auto_release and not preview and not stack_reserved and self.connected and not self.faulted:
                    try:
                        await self._disconnect(stopped)
                    except Exception as exc:
                        # Propagate to the worker so real cleanup failures still fault it.
                        failure = MapDisconnectError(str(exc))
                        failure._labtools_cleanup_failed = True
                        raise failure from exc
                return error

            return self.runtime.worker._submit(
                "HORIBA intensity", "test exposure" if preview else "intensity map", operation,
            )
        except BaseException:
            if mirror_lease is not None:
                mirror_lease.release()
            if fresh:
                self._release()
            raise

    async def _close_detector(self):
        self.key = None
        self.capture = None
        if self.context is not None:
            ctx, self.context = self.context, None
            try:
                await ctx.__aexit__(None, None, None)
            except BaseException:
                self.faulted = True
                raise

    def _release(self):
        if self.batch is not None:
            self.batch.release()
            self.batch = None

    async def _disconnect(self, _stopped):
        await self._close_detector()
        self._release()

    def disconnect(self):
        return self.runtime.worker._submit("HORIBA intensity", "disconnect", self._disconnect)

    def finish(self):
        # Called at terminal workspace teardown, never while a map is running.
        if self.runtime.worker.status().state == "busy":
            raise RuntimeError("Wait for the HORIBA intensity operation before closing")
        if self.context is not None:
            self.disconnect().result()
        self._release()

    async def read(self, light, x, y):
        axis, values = await self.capture(light, x, y)
        self.frame_count += 1
        if (axis.ndim != 1 or axis.shape != values.shape or not values.size
                or not np.isfinite(axis).all() or not np.isfinite(values).all()):
            raise ValueError("Invalid detector frame")
        return axis, values

    async def _run(self, settings, result, preview, stopped, mirror_lease):
        detector = simulated_detector if self.runtime.backend == "simulation" else real_detector
        key = (settings.preset, settings.mode, settings.centre if settings.mode == "fixed" else None,
               settings.exposure, settings.gain, settings.speed, settings.slit, settings.warmup)
        try:
            if stopped():
                if not self.connected:
                    self._release()
                return None
            if self.key != key:
                await self._close_detector()
                ctx = detector(self.workspace, settings)
                with self.batch.borrow("Spectrum"):
                    actual, self.capture = await ctx.__aenter__()
                    self.context = ctx
                    self.generation += 1
                    self.frame_count = 0
                    self.actual = actual
                    self.warmup_sums, self.warmup_peaks = [], []
                    for _ in range(settings.warmup):
                        if stopped():
                            await self._disconnect(stopped)
                            return None
                        _, frame = await self.read(False, 0, 0)
                        self.warmup_sums.append(float(frame.sum()))
                        self.warmup_peaks.append(float(frame.max()))
                if stopped():
                    await self._disconnect(stopped)
                    return None
                self.key = key
            else:
                result["reused_session"] = True
            result.update(actual=self.actual, session_generation=self.generation,
                          session_frame_start=self.frame_count, session_warmup_sums=self.warmup_sums,
                          session_warmup_peaks=self.warmup_peaks)
            if not preview:
                self.batch.resources = tuple(set(self.batch.resources) | set(self.workspace._ownership.config.map_resources))
            await acquire(self, settings, SimpleNamespace(is_set=stopped), result,
                          preview=preview, mirror_factory=cube_mirror)
        except Exception as error:
            cleanup_failed = getattr(error, "_labtools_cleanup_failed", False)
            if self.faulted:
                raise
            try:
                # Close on the owning loop before a faulted worker refuses new jobs.
                await self._close_detector()
            except BaseException as cleanup:
                error._labtools_cleanup_failed = True
                error.add_note(f"HORIBA disconnect failed: {cleanup!r}")
                raise error from cleanup
            if cleanup_failed or (self.runtime.backend == "real" and not isinstance(error, ValueError)):
                self.faulted = True
                raise
            self._release()
            return error
        finally:
            if self.batch is not None:
                self.batch.resources = self.workspace._ownership.config.spectrum_resources
            if mirror_lease is not None:
                mirror_lease.release()
        return None

    def output_folder(self, root):
        return unique_directory(Path(root), "horiba-intensity")
