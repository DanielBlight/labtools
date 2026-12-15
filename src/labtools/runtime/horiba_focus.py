"""Coordinate repeated CCD maps using the existing stage focus runner."""

import json
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from dataclasses import dataclass, replace
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from time import sleep
from uuid import uuid4

import numpy as np

from labtools.acquisition.horiba_intensity import new_result, save_map
from labtools.runtime.focus_stack import run_focus_stack
from labtools.visualisation.intensity_map import plot_intensity_map


@dataclass
class Plane:
    data: dict

    @property
    def complete(self):
        return bool(np.isfinite(self.data['map']).all())


def save_plane(path, result, settings, backend, configuration, state, plot_settings=None):
    """Publish the archive last, so an archive signals a complete pair."""
    path = Path(path)
    png = path.with_suffix('.png')
    if path.exists() or png.exists():
        raise FileExistsError(f'Output already exists: {path} or {png}')
    path.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix='.horiba-', dir=path.parent) as temp:
        temporary = Path(temp) / path.name
        save_map(temporary, result, settings, backend, configuration, state)
        figure, _ = plot_intensity_map(
            result['x'], result['y'], result['map'], show=False,
            output_path=temporary.with_suffix('.png'), settings=plot_settings,
            title='HORIBA intensity | ' + ('Zero order' if settings.mode == 'zero' else 'Fixed centre'),
            colour_label='Summed CCD counts per exposure',
        )
        figure.clear()
        temporary.with_suffix('.png').replace(png)
        try:
            temporary.replace(path)
        except OSError:
            with suppress(OSError):
                png.unlink()
            raise


def save_stack(path, run, settings, backend, configuration, plot_settings=None):
    """Write each measured plane and a relocatable Analysis index."""
    path = Path(path)
    if path.exists():
        raise FileExistsError(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix='.horiba-stack-', dir=path.parent) as temp:
        staging = Path(temp) / 'stack'
        staging.mkdir()
        entries = []
        for entry in run['maps']:
            plane = entry['result']
            if not np.isfinite(plane.data['map']).any():
                continue
            name = f'map-{len(entries) + 1:04d}.npz'
            state = 'complete' if plane.complete else run['status']
            save_plane(staging / name, plane.data, settings, backend, configuration, state, plot_settings)
            entries.append({key: entry[key] for key in ('sweep', 'level', 'requested_dc_v', 'stage_before')}
                           | {'result_folder': name, 'status': state})
        document = {key: run[key] for key in ('status', 'initial_stage', 'coarse_history', 'simulated_stage') if key in run}
        document.update(kind='multi-z-horiba-map', backend=backend, maps=entries)
        if 'error' in run:
            document['error'] = run['error']
        (staging / 'run.json').write_text(json.dumps(document, indent=2, allow_nan=False), encoding='utf-8')
        staging.rename(path)
    return path


class HoribaFocusJob:
    def __init__(self, session, stage, plan, settings, output, plot_settings, *, auto_release=False):
        base = session.workspace.plan.map_config
        plan.validate()
        if settings.nx * settings.ny * len(plan.voltages) * plan.sweeps > 250_000:
            raise ValueError('HORIBA focus stacks are limited to 250,000 total pixels')
        config = replace(base, x_start_v=settings.x0, x_stop_v=settings.x1,
                         y_start_v=settings.y0, y_stop_v=settings.y1, x_points=settings.nx,
                         y_points=settings.ny, save_results=False)
        config.validate()
        if not stage.connected:
            raise RuntimeError('Open Stage and Connect before starting multiple Z focuses')
        token = stage.claim()
        try:
            lease = session.reserve_stack(settings)
        except BaseException:
            stage.release(token)
            raise
        self.stop = Event()
        self.run = None
        self.current = None
        self.saved_path = None
        self.save_error = None
        self.disconnect_error = None
        self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix='horiba-focus')
        try:
            self.future = self.executor.submit(self._run, session, stage, token, lease, plan, config,
                                               settings, output, plot_settings, auto_release)
        except BaseException:
            self.executor.shutdown(wait=False)
            try:
                session.release_stack(lease)
            finally:
                stage.release(token)
            raise

    def done(self):
        return self.future.done()

    def cancel(self):
        self.stop.set()

    def result(self):
        try:
            return self.future.result()
        finally:
            self.executor.shutdown()

    def _run(self, session, stage, token, lease, plan, config, settings, output, plot_settings, auto_release):
        def retain(run):
            self.run = run

        def acquire(_config, *, cancel_requested, **_kwargs):
            data = new_result(settings)
            self.current = data
            if cancel_requested():
                return Plane(data)
            job = session.submit(settings, data, preview=False, stack_reserved=True)
            try:
                while not job.done():
                    if cancel_requested():
                        job.cancel()
                    sleep(.02)
                error = job.result()
                if error is not None:
                    raise error
            except Exception:
                if np.isfinite(data['map']).any():
                    entry = self.run['active']
                    entry['result'] = Plane(data)
                    self.run['maps'].append(entry)
                    self.run['active'] = None
                raise
            return Plane(data)

        error = None
        try:
            run_focus_stack(stage, token, plan, config, acquire, cancel_requested=self.stop.is_set, retain=retain)
        except Exception as exc:  # noqa: BLE001 - retained results must survive a failed plane
            error = exc
            active = self.run.get('active') if self.run else None
            if active is not None and 'result' in active and np.isfinite(active['result'].data['map']).any():
                self.run['maps'].append(active)
                self.run['active'] = None
        finally:
            try:
                try:
                    session.release_stack(lease)
                finally:
                    stage.release(token)
            except Exception as exc:  # noqa: BLE001 - preserve the primary failure and retained planes
                if error is None:
                    error = exc
                else:
                    error.add_note(f'Focus stack ownership cleanup also failed: {exc}')
            else:
                if auto_release and session.connected and not session.faulted:
                    try:
                        # Submit on the detector's owning worker, not the stack coordinator.
                        session.disconnect().result()
                    except Exception as exc:  # noqa: BLE001 - report worker failure separately from export
                        self.disconnect_error = exc
        measured = self.run and any(np.isfinite(entry['result'].data['map']).any() for entry in self.run['maps'])
        if output is not None and measured:
            try:
                path = Path(output) / ('horiba-focus-' + uuid4().hex[:12])
                self.saved_path = save_stack(path, self.run, settings, session.runtime.backend,
                                             session.workspace.plan.configuration_id, plot_settings)
            except Exception as exc:  # noqa: BLE001 - report export failure without losing retained planes
                self.save_error = exc
        return error
