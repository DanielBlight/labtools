"""One durable SQLite transaction per completed hyperspectral pixel."""

import json
import sqlite3
from contextlib import closing, contextmanager
from dataclasses import asdict

import numpy as np

from labtools.config.hyperspectral import HyperspectralConfig
from labtools.config.spectrum import SpectrumSettings


def checkpoint_path(output):
    return output.with_name(output.name + '.checkpoint.sqlite3')


@contextmanager
def open_checkpoint(output, config, *, resume, resume_allowed=True, source_identity=None):
    path = checkpoint_path(output)
    if resume:
        if not path.is_file():
            raise FileNotFoundError(f'No hyperspectral checkpoint: {path}')
    else:
        output.parent.mkdir(parents=True, exist_ok=True)
        # Reserve a new path without ever truncating an existing run.
        with path.open('xb'):
            pass
    db = sqlite3.connect(path.as_uri() + '?mode=rw', uri=True, timeout=0)
    try:
        db.execute('PRAGMA locking_mode=EXCLUSIVE')
        db.execute('PRAGMA synchronous=FULL')
        db.execute('BEGIN EXCLUSIVE')
        identity = config.identity()
        if not resume:
            db.execute('CREATE TABLE run (version INTEGER, identity TEXT, config TEXT, resumable INTEGER, '
                       'source_identity TEXT, mirror TEXT, dark_hash TEXT, axis BLOB)')
            db.execute('INSERT INTO run VALUES (1, ?, ?, ?, ?, NULL, NULL, NULL)',
                       (identity, json.dumps(asdict(config)), int(resume_allowed), source_identity))
            db.execute('CREATE TABLE pixels (point INTEGER PRIMARY KEY, intensity BLOB NOT NULL)')
        record = db.execute('SELECT version, identity, resumable, source_identity FROM run').fetchall()
        if len(record) != 1 or record[0][:2] != (1, identity):
            raise ValueError('Checkpoint does not match the current grid, Spectrum settings, dark mode or backend')
        if resume and record[0][3] != source_identity:
            raise ValueError('Workspace source files changed since the checkpoint was created')
        if resume and not record[0][2]:
            raise ValueError('This cube belongs to an annealing sequence and cannot be resumed independently')
        db.commit()
        yield db
    finally:
        db.close()


def resume_config(output, *, source_identity=None):
    """Read the original settings without opening any hardware."""
    uri = checkpoint_path(output).resolve().as_uri() + '?mode=rw'
    with closing(sqlite3.connect(uri, uri=True, timeout=0)) as db:
        record = db.execute(
            'SELECT version, identity, config, resumable, source_identity FROM run',
        ).fetchone()
    if record is None:
        raise ValueError('Checkpoint has no run metadata')
    version, identity, payload, resumable, saved_source = record
    if saved_source != source_identity:
        raise ValueError('Workspace source files changed since the checkpoint was created')
    if version != 1 or not resumable:
        raise ValueError('Unsupported checkpoint or cube belongs to an annealing sequence')
    data = json.loads(payload)
    data['spectrum'] = SpectrumSettings(**data['spectrum'])
    config = HyperspectralConfig(**data)
    if config.identity() != identity:
        raise ValueError('Checkpoint settings failed integrity validation')
    return config


def restore_pixels(db, shape):
    mirror, dark_hash, axis_blob = db.execute('SELECT mirror, dark_hash, axis FROM run').fetchone()
    axis = np.frombuffer(axis_blob or b'', dtype='<f8').copy()
    if axis.size and (not np.isfinite(axis).all() or not mirror):
        raise ValueError('Invalid hyperspectral checkpoint axis or mirror identity')
    cube = np.full((*shape, axis.size), np.nan)
    mask = np.zeros(shape, dtype=bool)
    for expected, (point, blob) in enumerate(db.execute('SELECT point, intensity FROM pixels ORDER BY point')):
        if point != expected or point >= mask.size or not axis.size or len(blob) != axis.nbytes:
            raise ValueError('Invalid hyperspectral checkpoint pixel sequence or shape')
        iy, ix = divmod(point, shape[1])
        cube[iy, ix] = np.frombuffer(blob, dtype='<f8')
        mask[iy, ix] = True
    return axis, cube, mask, mirror, dark_hash


def commit_pixel(db, point, axis, intensity, mirror, dark_hash):
    with db:
        if point == 0:
            db.execute('UPDATE run SET axis=?, mirror=?, dark_hash=?',
                       (np.asarray(axis, dtype='<f8').tobytes(), mirror, dark_hash))
        db.execute('INSERT INTO pixels VALUES (?, ?)',
                   (point, np.asarray(intensity, dtype='<f8').tobytes()))
