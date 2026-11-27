"""Retained archive publication without Qt or device access."""
import json
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

from labtools.runtime import retained_results


def test_publish_only_after_complete_archive(tmp_path, monkeypatch):
    rename = Path.rename

    def inspect(source, destination):
        assert source.name.startswith('.retained-')
        assert not destination.exists()
        assert {file.name for file in source.iterdir()} == {'arrays.npz', 'run.json', 'README.txt'}
        return rename(source, destination)

    monkeypatch.setattr(Path, 'rename', inspect)
    target = retained_results.export_retained(tmp_path, {'data': np.array([4.]), 'status': 'cancelled'})
    assert list(tmp_path.iterdir()) == [target]
    document = json.loads((target / 'run.json').read_text(encoding='utf-8'))
    assert document['schema_version'] == 1 and document['result']['status'] == 'cancelled'
    with np.load(target / 'arrays.npz', allow_pickle=False) as archive:
        np.testing.assert_array_equal(archive[document['result']['data']['array']], [4.])


def test_failed_save_leaves_no_public_archive_and_can_retry(tmp_path, monkeypatch):
    original = Path.write_text

    def fail(path, *args, **kwargs):
        if path.name == 'README.txt':
            raise OSError('injected write failure')
        return original(path, *args, **kwargs)

    result = {'data': np.array([4.])}
    with monkeypatch.context() as patch:
        patch.setattr(Path, 'write_text', fail)
        with pytest.raises(OSError, match='injected'):
            retained_results.export_retained(tmp_path, result)
    assert not list(tmp_path.iterdir())
    first = retained_results.export_retained(tmp_path, result)
    second = retained_results.export_retained(tmp_path, result)
    assert first != second


def test_publish_retries_only_transient_windows_permissions(tmp_path, monkeypatch):
    rename = Path.rename
    attempts = []

    def intermittent(source, destination):
        attempts.append(destination)
        if len(attempts) < 3:
            error = PermissionError('sharing violation')
            error.winerror = 32
            raise error
        return rename(source, destination)

    monkeypatch.setattr(Path, 'rename', intermittent)
    monkeypatch.setattr(retained_results.time, 'sleep', lambda _seconds: None)
    target = retained_results.export_retained(tmp_path, {})
    assert attempts == [target] * 3


def test_collision_preserves_earlier_archive(tmp_path, monkeypatch):
    monkeypatch.setattr(retained_results.uuid, 'uuid4', lambda: SimpleNamespace(hex='12345678'))
    one = retained_results.export_retained(tmp_path, {'original': True})
    day = one.name.removeprefix('experiment-').removesuffix('-12345678')
    monkeypatch.setattr(retained_results, 'datetime', SimpleNamespace(now=lambda _utc: SimpleNamespace(strftime=lambda _fmt: day)))
    before = (one / 'run.json').read_bytes()
    with pytest.raises(FileExistsError):
        retained_results.export_retained(tmp_path, {'original': False})
    assert list(tmp_path.iterdir()) == [one]
    assert (one / 'run.json').read_bytes() == before
