"""Build and install an offline-operation Windows Labtools release candidate."""

import argparse
import csv
import hashlib
import json
import math
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import time
import tomllib
from datetime import UTC, datetime
from importlib.metadata import distribution
from pathlib import Path
from unittest.mock import patch

PROFILE = ('candidate.json', 'profile.json', 'map.json', 'spectrum.json', 'source-record.json')
RECORD = 'release-record.json'
PINS = 'requirements-analysis.txt'
PROFILE_DIR = 'workspace-profile'
REFERENCE = 'reference-peak.csv'
RUNBOOK = 'windows-release-rehearsal.md'
SCRIPT = 'release_candidate.py'
PYTHON = '3.12'
UV_VERSION = '0.13.4'
NATIVE = [
    'Simulation and Analysis use no native instrument drivers.',
    'Real workflows require a separately approved local profile, existing vendor software and permissions.',
    'Depending on workflow: HORIBA SDK/ICL and licence, LabJack driver, IDQ network access,',
    'compatible ANC350 USB driver/DLL and backend, Thorlabs Kinesis or UC480 DLLs,',
    'and the configured serial/VISA backend. Check bitness and compatibility against the lab PC inventory.',
]


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def run(*args, cwd, env=None, capture=False, timeout=900):
    return subprocess.run(
        [str(arg) for arg in args], cwd=cwd, env=env, check=True, text=True,
        stdout=subprocess.PIPE if capture else None, timeout=timeout,
    ).stdout


def git(repo, *args):
    return run('git', *args, cwd=repo, capture=True).strip()


def digest(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def write_json(path, data):
    path.write_text(json.dumps(data, indent=2) + '\n', encoding='utf-8')


def runtime_env(root, *, offscreen):
    env = os.environ.copy()
    for key in ('PYTHONPATH', 'PYTHONHOME', 'VIRTUAL_ENV', 'LABTOOLS_INSTRUMENT_PROFILE',
                'QT_QPA_PLATFORM', 'MPLBACKEND', 'UV_PROJECT_ENVIRONMENT'):
        env.pop(key, None)
    env.update(LOCALAPPDATA=str(root / 'Local'), APPDATA=str(root / 'Roaming'),
               PROGRAMDATA=str(root / 'ProgramData'), MPLCONFIGDIR=str(root / 'Matplotlib'))
    if offscreen:
        env.update(QT_QPA_PLATFORM='offscreen', MPLBACKEND='Agg')
    return env


def windows():
    require(sys.platform == 'win32' and platform.machine().upper() in {'AMD64', 'X86_64'}
            and sys.maxsize > 2**32 and sys.version_info[:2] == (3, 12),
            'Run the release route with Windows x64 CPython 3.12.')


def check_uv(root):
    version = run('uv', '--version', cwd=root, capture=True).strip()
    require(version.split()[1] == UV_VERSION, f'Expected uv {UV_VERSION}; got {version}')
    return version


def python_at(root):
    return root / '.venv' / 'Scripts' / 'python.exe'


def cli_at(root):
    return python_at(root).with_name('labtools.exe')


def launch_args(root):
    return ('workspace', 'launch', root / 'profile' / 'candidate.json', '--simulate',
            '--simulation-output', root / 'outputs')


def reference(path):
    # Analytic synthetic fixture, not instrument data. Matches the existing Gaussian test.
    with path.open('w', encoding='utf-8', newline='') as stream:
        stream.write('# SYNTHETIC reference Gaussian, centre 720 nm, sigma 3 nm\n')
        writer = csv.writer(stream)
        writer.writerow(('wavelength_nm', 'intensity'))
        for index in range(101):
            x = 700 + index * 0.4
            writer.writerow((x, 12 + 500 * math.exp(-0.5 * ((x - 720) / 3)**2)))


def analysis_fit(path):
    from labtools.analysis.loaders import LoadSession
    from labtools.analysis.processing import PlotState, fit_peak, spectrum_values

    session = LoadSession()
    try:
        x, y = spectrum_values(session.load(path), PlotState())
        fitted, result = fit_peak(x, y)
        require(len(x) == 101 and abs(result['centre_nm'] - 720) < 1e-6
                and abs(result['fwhm_nm'] - 2.354820045 * 3) < 1e-5
                and max(abs(fitted - y)) < 1e-3, 'Unexpected reference peak fit')
        return {'points': len(x), 'centre_nm': result['centre_nm'], 'fwhm_nm': result['fwhm_nm']}
    finally:
        session.close()


def smoke_stage(message):
    print(f"[installed-wheel smoke] {message}", file=sys.stderr, flush=True)


def qt_smoke(root, expected_version):
    smoke_stage(f"start: Python {sys.version.split()[0]} at {sys.executable}")
    smoke_stage('import h5py')
    import h5py
    smoke_stage('import lmfit')
    import lmfit
    smoke_stage('import scipy')
    import scipy
    smoke_stage('import Qt widgets')
    from PyQt6.QtWidgets import QApplication

    smoke_stage('import Labtools workspace')
    import labtools
    from labtools.gui.native_workspace import create_window
    from labtools.simulation.operator_session import SimulatedOperatorSession

    smoke_stage('verify installed wheel provenance')
    dist = distribution('lab-tools')
    require(Path(labtools.__file__).resolve().is_relative_to(Path(sys.prefix).resolve()),
            'Labtools was not imported from the installed environment')
    direct = json.loads(dist.read_text('direct_url.json') or '{}')
    require(dist.version == expected_version and direct.get('url', '').endswith('.whl')
            and 'dir_info' not in direct, 'Expected a direct wheel install, not a source install')
    smoke_stage('create QApplication')
    app = QApplication([])
    smoke_stage('enter simulated operator session')
    with SimulatedOperatorSession(root / 'profile' / 'candidate.json', realtime=False,
                                  output_root=root / 'outputs') as workspace:
        smoke_stage('create workspace window')
        widget = create_window(workspace)
        smoke_stage('show workspace')
        widget.show()
        app.processEvents()
        smoke_stage('check visible workspace after events')
        require(widget.isVisible() and widget.analysis_panel is not None
                and 'Hyperspectral' in widget.pages, 'Simulation workspace/Analysis did not open')
        smoke_stage('close workspace window')
        require(widget.close(), 'Fresh simulation workspace did not close')
        smoke_stage('process events after workspace close')
        app.processEvents()
        smoke_stage('exit simulated operator session')
    smoke_stage('fit synthetic reference peak')
    report = analysis_fit(root / REFERENCE)
    smoke_stage('reference peak fit completed')
    report['extras'] = {m.__name__: m.__version__ for m in (h5py, lmfit, scipy)}
    print(json.dumps(report))
    smoke_stage('JSON emitted; returning from Qt smoke')


def retry_rehearsal(root):
    """Exercise the installed save worker with a deterministic invalid chooser result."""
    from PyQt6.QtWidgets import QApplication, QFileDialog, QMessageBox

    from labtools.gui.native_workspace import create_window
    from labtools.gui.retained_run_controls import has_unsaved
    from labtools.simulation.operator_session import SimulatedOperatorSession

    app = QApplication([])

    def until(predicate):
        deadline = time.monotonic() + 30
        while not predicate():
            require(time.monotonic() < deadline, 'Timed out waiting for simulated result or save')
            app.processEvents()
            time.sleep(0.01)

    (root / 'outputs').mkdir()
    blocker = root / 'outputs' / 'not-a-folder.txt'
    blocker.write_text('Rehearsal fixture; not a directory.', encoding='utf-8')
    retry = root / 'outputs' / 'retry'
    with SimulatedOperatorSession(root / 'profile' / 'candidate.json', realtime=False,
                                  output_root=root / 'outputs', preferences_path=root / 'prefs.json') as workspace:
        widget = create_window(workspace)
        widget.show()
        app.processEvents()
        panel = widget.pages['Intensity map']
        panel.x_points.setValue(2)
        panel.y_points.setValue(2)
        panel.save_results.setChecked(False)
        panel.start_new()
        until(lambda: not panel.map_controller.busy)
        original = panel.retained_run.get()
        require(original is not None and has_unsaved(panel), 'No unsaved map after acquisition')
        with patch.object(QMessageBox, 'question', return_value=QMessageBox.StandardButton.No) as confirm:
            panel.start_new()
            require(panel.retained_run.get() is original and not panel.map_controller.busy,
                    'Declining replacement did not preserve the acquisition')
            require(not widget.close() and confirm.call_count == 2,
                    'Expected replacement and close confirmations')
        button = panel.save_retained_button
        for destination, unsaved in ((blocker, True), (retry, False)):
            until(button.isEnabled)
            with patch.object(QFileDialog, 'getExistingDirectory', return_value=str(destination)) as chooser:
                button.click()
                require(chooser.called and getattr(button, '_save_job', None) is not None,
                        'Manual save worker did not start')
            until(lambda: getattr(button, '_save_job', None) is None)
            require(has_unsaved(panel) == unsaved and panel.retained_run.get() is original,
                    'Manual save changed the retained acquisition or its expected save state')
        runs = list(retry.glob('*/run.json'))
        require(len(runs) == 1 and (runs[0].parent / 'arrays.npz').is_file(), 'Retry did not publish one complete run')
        with patch.object(QMessageBox, 'question', return_value=QMessageBox.StandardButton.No) as confirm:
            require(widget.close() and not confirm.called, 'Saved map still prompted on close')
        app.processEvents()
    evidence = {'declined_replacement': 'pass', 'declined_close': 'pass', 'failed_save_retained': 'pass',
                'retry_published': str(runs[0]), 'saved_close': 'pass'}
    write_json(root / 'save-retry.json', evidence)
    print(json.dumps(evidence, indent=2))


def payload(bundle, record):
    wheel = record['wheel']
    require(re.fullmatch(r'lab_tools-[a-zA-Z0-9._+-]+\.whl', wheel), 'Invalid release wheel name')
    names = (wheel, PINS, SCRIPT, REFERENCE, RUNBOOK, *(f'{PROFILE_DIR}/{p}' for p in PROFILE))
    return {name: digest(bundle / name) for name in names}


def install(bundle, root, record):
    require(payload(bundle, record) == record['sha256'], 'Release payload SHA-256 mismatch')
    # Never overwrite an existing deployment or operator data.
    root.mkdir(parents=True, exist_ok=False)
    shutil.copytree(bundle / PROFILE_DIR, root / 'profile')
    shutil.copy2(bundle / REFERENCE, root / REFERENCE)
    runner = root / SCRIPT
    shutil.copy2(bundle / SCRIPT, runner)
    (root / 'outputs').mkdir()
    env = runtime_env(root, offscreen=True)
    run('uv', 'venv', '--python', PYTHON, root / '.venv', cwd=root, env=env)
    exe = python_at(root)
    run('uv', 'pip', 'sync', '--require-hashes', '--python', exe, bundle / PINS, cwd=root, env=env)
    run('uv', 'pip', 'install', '--no-deps', '--python', exe, bundle / record['wheel'], cwd=root, env=env)
    run('uv', 'pip', 'check', '--python', exe, cwd=root, env=env)
    help_text = run(cli_at(root), '--help', cwd=root, env=env, capture=True, timeout=60)
    require('workspace' in help_text and 'measure' in help_text, 'Installed CLI help missing commands')
    report = json.loads(run(cli_at(root), *launch_args(root), '--headless',
                            cwd=root, env=env, capture=True, timeout=90))
    require(report.get('backend') == 'simulation' and report.get('hardware_opened') is False
            and report.get('native_execution_enabled') is False, 'Simulation is not isolated from hardware')
    # Leave stderr attached to the CI log; the captured stdout must be JSON.
    fit = json.loads(run(exe, '-I', '-X', 'faulthandler', '-u', runner,
                         '_smoke', root, record['version'], cwd=root, env=env,
                         capture=True, timeout=90))
    require(payload(bundle, record) == record['sha256'], 'Payload changed during installation')
    smoke = {'installed_cli': 'pass', 'simulation_headless': 'pass', 'qt_workspace': 'pass',
             'reference_analysis': fit, 'python': run(exe, '--version', cwd=root, env=env, capture=True).strip()}
    write_json(root / 'installed.json', {'release': record, 'local_smoke': smoke})
    print(json.dumps(smoke, indent=2))
    return smoke


def quality(repo, wheel, temp, env):
    dev = temp / 'test-venv'
    test_env = dict(env, UV_PROJECT_ENVIRONMENT=str(dev))
    run('uv', 'sync', '--locked', '--group', 'dev', '--extra', 'analysis', '--no-install-project',
        '--python', PYTHON, cwd=repo, env=test_env)
    exe = dev / 'Scripts' / 'python.exe'
    run('uv', 'pip', 'install', '--no-deps', '--python', exe, wheel, cwd=repo, env=env)
    run(exe, '-m', 'ruff', 'check', 'src', 'tests', 'scripts/development/release_candidate.py', cwd=repo, env=env)
    run(exe, '-m', 'compileall', '-q', 'src', cwd=repo, env=env)
    run(exe, '-m', 'pytest', '-q', '-ra', '-m', 'not hardware', cwd=repo, env=env, timeout=1800)


def build(repo):
    require(not git(repo, 'status', '--porcelain'), 'Release validation requires a clean working tree')
    commit = git(repo, 'rev-parse', 'HEAD')
    uv = check_uv(repo)
    final = repo / 'dist' / 'release-candidate'
    require(not final.exists(), 'Archive or move dist/release-candidate before building again')
    final.parent.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='labtools-rc-', dir=final.parent) as stage, \
            tempfile.TemporaryDirectory(prefix='labtools-validation-') as scratch:
        bundle = Path(stage) / 'payload'
        bundle.mkdir()
        temp = Path(scratch).resolve()
        require(not temp.is_relative_to(repo), 'Temporary validation directory is inside the checkout')
        env = runtime_env(temp, offscreen=True)
        run('uv', 'export', '--locked', '--no-default-groups', '--extra', 'analysis', '--no-emit-project',
            '--output-file', bundle / PINS, cwd=repo, env=env)
        run('uv', 'build', '--wheel', '--python', PYTHON, '--out-dir', bundle, cwd=repo, env=env)
        wheels = list(bundle.glob('*.whl'))
        require(len(wheels) == 1, 'Expected one project wheel')
        wheel = wheels[0]
        wheel_hash = digest(wheel)
        quality(repo, wheel, temp, env)
        require(digest(wheel) == wheel_hash, 'Wheel changed during the non-hardware suite')
        profile = bundle / PROFILE_DIR
        profile.mkdir()
        for name in PROFILE:
            shutil.copy2(repo / 'examples' / 'workspace' / 'working-lab' / name, profile / name)
        shutil.copy2(Path(__file__), bundle / SCRIPT)
        shutil.copy2(repo / 'docs' / RUNBOOK, bundle / RUNBOOK)
        reference(bundle / REFERENCE)
        record = {
            'schema_version': 1, 'version': tomllib.loads((repo / 'pyproject.toml').read_text(encoding='utf-8'))['project']['version'],
            'commit': commit, 'wheel': wheel.name, 'lock_sha256': digest(repo / 'uv.lock'),
            'target': 'Windows x64 CPython 3.12', 'uv': uv,
            'native_prerequisites': NATIVE, 'rollback_commands': RUNBOOK,
            'non_hardware_pytest': 'pass; see validation log for totals', 'operator_rehearsal': 'not run',
        }
        record['sha256'] = payload(bundle, record)
        record['build_smoke'] = install(bundle, temp / 'clean-install', record)
        require(not git(repo, 'status', '--porcelain') and git(repo, 'rev-parse', 'HEAD') == commit,
                'Source changed during validation; refusing to publish')
        record['validated_utc'] = datetime.now(UTC).isoformat()
        write_json(bundle / RECORD, record)
        bundle.rename(final)
    print(f'Validated {record["version"]} at {commit}: {record["sha256"][wheel.name]}')
    print(final)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    commands.add_parser('build')
    for name in ('install', 'launch', 'retry', '_retry'):
        commands.add_parser(name).add_argument('root', type=Path)
    smoke = commands.add_parser('_smoke')
    smoke.add_argument('root', type=Path)
    smoke.add_argument('version')
    args = parser.parse_args()
    windows()
    if args.command == 'build':
        build(Path(__file__).resolve().parents[2])
    elif args.command == '_smoke':
        qt_smoke(args.root, args.version)
    elif args.command == '_retry':
        retry_rehearsal(args.root)
    elif args.command == 'install':
        bundle = Path(__file__).resolve().parent
        root = args.root.resolve()
        require(not root.is_relative_to(bundle) and not any((parent / '.git').exists() for parent in root.parents),
                'Choose a deployment directory outside the release bundle and any Git checkout')
        check_uv(bundle)
        record = json.loads((bundle / RECORD).read_text(encoding='utf-8'))
        require(record.get('schema_version') == 1 and 'build_smoke' in record, 'Not a validated release bundle')
        install(bundle, root, record)
    else:
        root = args.root.resolve()
        require((root / 'installed.json').is_file(), 'No successful installed-wheel smoke record in this directory')
        if args.command == 'retry':
            probe = Path(tempfile.mkdtemp(prefix='save-retry-', dir=root))
            shutil.copytree(root / 'profile', probe / 'profile')
            run(python_at(root), '-I', root / SCRIPT, '_retry', probe, cwd=probe,
                env=runtime_env(probe, offscreen=True), timeout=180)
        else:
            run(cli_at(root), *launch_args(root), '--simulation-realtime', cwd=root,
                env=runtime_env(root, offscreen=False), timeout=None)


if __name__ == '__main__':
    main()
