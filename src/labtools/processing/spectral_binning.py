"""Non-destructive grouping of calibrated adjacent spectral samples."""

import numpy as np


def bin_spectral_samples(wavelength_nm, intensity, factor):
    """Sum counts, mean wavelength, keep the short final group and propagate NaN."""
    if type(factor) is not int or factor < 1:
        raise ValueError("Bin factor must be a positive integer")
    if factor == 1:
        return wavelength_nm, intensity
    x = np.asarray(wavelength_nm, dtype=float)
    y = np.asarray(intensity, dtype=float)
    if x.ndim != 1 or y.shape[-1:] != x.shape:
        raise ValueError("Invalid spectral binning inputs")
    if not x.size:
        return x, y
    edges = np.arange(0, x.size, factor)
    sizes = np.diff(np.append(edges, x.size))
    return np.add.reduceat(x, edges) / sizes, np.add.reduceat(y, edges, axis=-1)
