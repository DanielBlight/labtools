# Detector rows and X binning

In **Spectrum > Detector ROI and binning**, use **Full detector** (the default)
or a **Custom strip**. First row is zero-based; the selected rows are combined
into one spectrum. Symphony only exposes its single row. The range backend
still uses all columns. Hyperspectral takes a snapshot of these settings at
Start and does not change them during the scan.

In the workspace **Alignment** window, start a **Detector image** preview on
Syncerity. Drag vertically over the illuminated stripe and use **Use these rows
in Spectrum** to copy the proposed rows to the matching Spectrum detector.
The preview stays full-height. Check the stripe at several centre wavelengths
before choosing a strip for a wide scan.

- **None**: Existing unbinned X readout and processing.
- **Detector**: Request 2x, 4x, 8x or 16x at the detector. An individual
  exposure must return the expected number of bins and calibrated wavelengths;
  the original per-column samples cannot be recovered. The stitched spectrum
  length can differ from an exposure's bin count.
- **Software**: Acquire unbinned in X. After dark correction and stitching,
  the Spectrum plot and Hyperspectral pixel preview sum neighbouring samples
  and use the mean wavelength for each group. A short last group is kept.
  Saved spectrum and cube data retain their full acquired spectral resolution
  within the chosen row strip. This is not a new archive of individual camera
  frames or of detector rows removed by the ROI. On saved data use **Analysis >
  Software bin** to reprocess a spectrum or selected cube pixel without
  modifying the source. Changing software binning does not change the live
  integrated map calculation.

Changing detector rows or hardware X binning requires a matching dark. A change
in software factor alone does not. Older records with the original settings
schema are interpreted as full-height and unbinned, not as custom-strip darks.

Before a long run, use a short test spectrum and a small scan. Check the
calibrated wavelength axis and stitching at the chosen detector bin factor.
If the SDK returns the wrong frame dimensions, acquisition fails rather than
silently reverting to unbinned data. No live hardware acceptance is implied by
passing the fake-transport tests.
