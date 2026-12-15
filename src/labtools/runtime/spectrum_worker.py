"""Lazy dedicated asyncio-loop worker for serialized SpectrumService jobs."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Coroutine
from concurrent.futures import Future
from dataclasses import dataclass
from threading import Event, Lock, RLock, Thread, get_ident
from typing import Any

from labtools.acquisition.spectrum_service import SpectrumService


class SpectrumWorkerBusyError(RuntimeError):
    """Expected conflict when a spectrum job already owns the worker."""


class SpectrumWorkerFaultedError(RuntimeError):
    """Normal jobs are rejected after a real backend operation fails."""


@dataclass(frozen=True)
class SpectrumWorkerStatus:
    state: str
    owner: str | None
    job: str | None
    thread_id: int | None
    backend: str


class SpectrumJob:
    """Thread-safe result and cooperative job-boundary cancellation handle."""

    def __init__(self, future: Future, cancel_event: Event) -> None:
        self._future = future
        self._cancel_event = cancel_event

    def cancel(self) -> bool:
        if self._future.done():
            return False
        self._cancel_event.set()
        return True

    def result(self, timeout: float | None = None):
        return self._future.result(timeout)

    def done(self) -> bool:
        return self._future.done()


class AlignmentStreamJob(SpectrumJob):
    """One operation with a bounded latest-frame mailbox, independent of Qt."""

    def __init__(self, job: SpectrumJob, mailbox) -> None:
        super().__init__(job._future, job._cancel_event)
        self._mailbox = mailbox

    def take_latest(self):
        """Consume (sequence, immutable frame), or None. Safe on the UI thread."""
        return self._mailbox.take_latest()


class _AlignmentMailbox:
    def __init__(self) -> None:
        self._lock = Lock()
        self._sequence = 0
        self._latest = None

    def publish(self, frame) -> None:
        with self._lock:
            self._sequence += 1
            self._latest = (self._sequence, frame)

    def take_latest(self):
        with self._lock:
            latest, self._latest = self._latest, None
            return latest


class SpectrumWorker:
    """Own one lazy thread/loop and reject concurrent complete service jobs.

    Cancellation is cooperative at the existing SpectrumService boundaries: before
    opening, after a backend operation and between exposures for live acquisition. It does not interrupt an SDK
    call. The job remains busy until service/context cleanup has completed.
    """

    def __init__(self, service: SpectrumService, *, backend: str) -> None:
        if backend not in {"real", "simulation"}:
            raise ValueError("backend must be real or simulation")
        self._service = service
        self._backend = backend
        self._lock = RLock()
        self._state = "unopened"
        self._owner = None
        self._job = None
        self._thread: Thread | None = None
        self._thread_id: int | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._ready = Event()
        self._active: Future | None = None
        self._close_lock = RLock()
        self._startup_error: BaseException | None = None

    def status(self) -> SpectrumWorkerStatus:
        with self._lock:
            return SpectrumWorkerStatus(
                self._state, self._owner, self._job, self._thread_id, self._backend
            )

    def _thread_main(self) -> None:
        loop = None
        try:
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            with self._lock:
                self._loop = loop
                self._thread_id = get_ident()
                if self._state == "starting":
                    self._state = "available"
        except BaseException as exc:  # noqa: BLE001 - publish startup failure to waiting callers
            with self._lock:
                self._startup_error = exc
                self._state = "faulted"
            if loop is not None:
                loop.close()
            return
        finally:
            self._ready.set()
        try:
            loop.run_forever()
        finally:
            pending = asyncio.all_tasks(loop)
            for task in pending:
                task.cancel()
            if pending:
                loop.run_until_complete(
                    asyncio.gather(*pending, return_exceptions=True)
                )
            loop.run_until_complete(loop.shutdown_asyncgens())
            loop.run_until_complete(loop.shutdown_default_executor())
            loop.close()

    def _ensure_started(self) -> None:
        with self._lock:
            if self._state == "unopened":
                self._state = "starting"
                self._ready.clear()
                self._thread = Thread(
                    target=self._thread_main,
                    name="labtools-spectrum-worker",
                    daemon=False,
                )
                self._thread.start()
            elif self._state in {"closing", "closed"}:
                raise RuntimeError(f"Spectrum worker is {self._state}")
        self._ready.wait()
        if self._startup_error is not None:
            raise RuntimeError(
                "Spectrum worker startup failed"
            ) from self._startup_error

    def _validate_request(self, settings) -> None:
        settings.validate()
        if settings.backend != self._backend:
            raise ValueError("Spectrum settings backend does not match worker")

    def _submit(
        self,
        owner: str,
        job: str,
        operation: Callable[[Callable[[], bool]], Coroutine[Any, Any, Any]],
    ) -> SpectrumJob:
        if not isinstance(owner, str) or not owner.strip():
            raise ValueError("Provide a nonempty spectrum owner")
        if not isinstance(job, str) or not job.strip():
            raise ValueError("Provide a nonempty spectrum job label")
        self._ensure_started()
        cancel_event = Event()
        result_future: Future = Future()
        with self._lock:
            if self._state == "faulted":
                raise SpectrumWorkerFaultedError("Spectrum worker is faulted")
            if self._state != "available":
                raise SpectrumWorkerBusyError(
                    f"Spectrum worker is {self._state}; owner={self._owner!r}, job={self._job!r}"
                )
            self._state, self._owner, self._job = "busy", owner, job
            loop = self._loop

        async def run() -> None:
            value = None
            failure: BaseException | None = None
            cancelled = False
            try:
                value = await operation(cancel_event.is_set)
            except asyncio.CancelledError as exc:
                failure = exc
                cancelled = True
            except BaseException as exc:  # noqa: BLE001 - preserve job failure after state cleanup
                failure = exc
            with self._lock:
                cleanup_failed = bool(
                    getattr(failure, "_labtools_cleanup_failed", False)
                )
                if (
                    failure is None
                    or (cancelled and not cleanup_failed)
                    or self._backend == "simulation"
                ):
                    self._state = "available"
                else:
                    self._state = "faulted"
                self._owner = self._job = None
                self._active = None
            # Publish completion only after ownership/state has been updated.
            if failure is None:
                result_future.set_result(value)
            else:
                result_future.set_exception(failure)

        assert loop is not None
        with self._lock:
            self._active = asyncio.run_coroutine_threadsafe(run(), loop)
        return SpectrumJob(result_future, cancel_event)

    def submit_operation(self, settings, operation, *, owner="spectrum-operation"):
        """Submit one complete trusted service operation on the owning loop/thread."""
        self._validate_request(settings)
        return self._submit(owner, "composed-operation", operation)

    def test_connection(self, settings, *, owner="spectrum") -> SpectrumJob:
        self._validate_request(settings)
        return self._submit(
            owner,
            "test-connection",
            lambda cancelled: self._service.test_connection(
                settings, cancel_requested=cancelled
            ),
        )

    def capture_dark(self, settings, *, owner="spectrum") -> SpectrumJob:
        self._validate_request(settings)
        return self._submit(
            owner,
            "capture-dark",
            lambda cancelled: self._service.capture_dark(
                settings, cancel_requested=cancelled
            ),
        )

    def acquire(
        self, settings, *, owner="spectrum", dark_mode="none", dark=None, publish_frame=None
    ) -> SpectrumJob:
        self._validate_request(settings)
        return self._submit(
            owner,
            "acquire",
            lambda cancelled: self._service.acquire(
                settings,
                dark_mode=dark_mode,
                dark=dark,
                cancel_requested=cancelled,
                **({"publish_frame": publish_frame} if publish_frame is not None else {}),
            ),
        )

    def start_alignment(self, settings, *, owner="spectrum-alignment") -> AlignmentStreamJob:
        """Reserve the shared worker for a complete continuous alignment run."""
        self._validate_request(settings)
        mailbox = _AlignmentMailbox()
        job = self._submit(
            owner,
            "alignment-stream",
            lambda cancelled: self._service.run_alignment(
                settings, publish_frame=mailbox.publish, cancel_requested=cancelled
            ),
        )
        return AlignmentStreamJob(job, mailbox)

    def acquire_alignment(self, settings, *, owner="spectrum-alignment") -> SpectrumJob:
        self._validate_request(settings)
        return self._submit(
            owner,
            "alignment-frame",
            lambda cancelled: self._service.acquire_alignment(
                settings, cancel_requested=cancelled
            ),
        )

    def close(self) -> None:
        """Refuse active jobs; serialize shutdown and join after lazy startup."""
        if get_ident() == self._thread_id:
            raise RuntimeError("Cannot close spectrum worker from its own thread")
        with self._close_lock:
            with self._lock:
                if self._state == "closed":
                    return
                if self._state == "busy":
                    raise SpectrumWorkerBusyError(
                        f"Spectrum worker busy; owner={self._owner!r}, job={self._job!r}"
                    )
                self._state = "closing"
                thread = self._thread
            if thread is not None:
                self._ready.wait()
                with self._lock:
                    loop = self._loop
                if loop is not None and not loop.is_closed():
                    loop.call_soon_threadsafe(loop.stop)
                thread.join()
            with self._lock:
                self._loop = None
                self._thread = None
                self._thread_id = None
                self._state = "closed"

    def is_alive(self) -> bool:
        with self._lock:
            return self._thread is not None and self._thread.is_alive()
