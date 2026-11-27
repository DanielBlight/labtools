"""Export retained run data without device calls or reacquisition.

Arrays are NPZ members; JSON describes the original settings, types and run order.
Only the current run is retained by a panel. A new run replaces that retention.
"""

import json
import math
import shutil
import tempfile
import time
import uuid
from contextlib import suppress
from dataclasses import fields, is_dataclass
from datetime import UTC, datetime
from pathlib import Path

import numpy as np


def _publish(staging, target):
    """Publish a complete folder, allowing brief Windows scanner locks."""
    for delay in (0.05, 0.1, 0.2, 0.4, None):
        if target.exists() or target.is_symlink():
            raise FileExistsError(target)
        try:
            staging.rename(target)
        except PermissionError as error:
            if delay is None or getattr(error, "winerror", None) not in {5, 32, 33}:
                raise
            time.sleep(delay)
        else:
            return


def export_retained(root, result, *, label="experiment", settings=None):
    """Write a new unique archive folder; never overwrite an earlier export."""
    root = Path(root)
    target = root / (label + "-" + datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ") + "-" + uuid.uuid4().hex[:8])
    arrays = {}
    def encode(value, key="run"):
        if isinstance(value, np.ndarray):
            name = f"array_{len(arrays):06d}"
            arrays[name] = value
            return {"array": name, "dtype": str(value.dtype), "shape": list(value.shape)}
        if isinstance(value, np.generic):
            return encode(value.item(), key)
        if is_dataclass(value):
            return {"type": type(value).__name__, "fields": {f.name: encode(getattr(value, f.name), key + "." + f.name) for f in fields(value)}}
        if isinstance(value, dict):
            return {str(k): encode(v, key + "." + str(k)) for k, v in value.items()}
        if isinstance(value, (list, tuple)):
            return [encode(v, key + f"[{i}]") for i, v in enumerate(value)]
        if isinstance(value, Path):
            return str(value)
        if isinstance(value, float) and not math.isfinite(value):
            return {"nonfinite": str(value)}
        if value is None or isinstance(value, (str, int, float, bool)):
            return value
        raise TypeError("Unsupported retained result value: " + type(value).__name__)
    document = {"schema_version": 1, "label": label, "settings": encode(settings), "result": encode(result)}
    root.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=".retained-", dir=root))
    try:
        np.savez_compressed(staging / "arrays.npz", **arrays)
        (staging / "run.json").write_text(json.dumps(document, indent=2, allow_nan=False), encoding="utf-8")
        (staging / "README.txt").write_text("Retained acquisition export. run.json references arrays.npz members. Load NPZ with allow_pickle=False. No reacquisition was performed.\n", encoding="utf-8")
        _publish(staging, target)
    except BaseException:
        # Never publish an incomplete result; a hard exit can leave hidden staging.
        with suppress(OSError):
            shutil.rmtree(staging)
        raise
    return target
