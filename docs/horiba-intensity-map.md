# HORIBA intensity mapping in the workspace

In the existing **Intensity map** tab, choose **HORIBA CCD** from the detector
selector. SPAD / IDQ remains the default. The scan grid, mirror settle, scan
order, output folder and autosave controls are shared. HORIBA optics and
acquisition settings are independent of the Spectrum tab and retained while
switching detectors in the same window. SPAD Resume remains SPAD-only.

**Fixed centre** sums the selected wavelength band from one fixed grating
position. **Zero order** sums detector columns; the result is relative CCD
counts, not photon count rate or calibrated optical power. Test exposure does
not move the scan mirror. Check clipping before a map. The laser is not
controlled by this feature.

Each pixel uses a median of three frames before summing. The optional dark
is the median of three closed-shutter frames taken once per map. Five
closed-shutter warm-up exposures are discarded by default on a new detector
configuration. Preview uses one light exposure (and one dark if enabled).
Scan-only changes do not reopen the connection. Settings that affect the
spectral readout use a fresh configuration at the next operation.

The HORIBA worker retains the Spectrum/optical-path reservation while warm.
Tick **Release HORIBA connection after map** to hand the detector back after a
single map or the whole Z focus stack, including after a cooperative Stop.
Wait for **Disconnected** before starting Spectrum, Alignment, or Hyperspectral.
The option starts unticked in each workspace window. With it unticked, use
**Disconnect HORIBA** manually. Test exposure does not trigger auto-release.
Switching to SPAD also disconnects. The mirror is opened only for a map and
returned to the reviewed home position at the end. Stop is cooperative; a
blocked SDK call is not a confirmed hardware abort. Workspace close waits for
cleanup, and unsaved CCD maps are tracked separately from SPAD maps.

The live map uses the same inferno colour map, calibrated aspect, toolbar,
**Log colour scale**, and **Manual limits** controls as SPAD / IDQ. CCD colour
limits are independent. Linear mode allows negative dark-subtracted values.
Log mode hides nonpositive pixels and requires a positive manual minimum.
These controls never change the saved counts. They do not apply to the raw
Test exposure trace.

Saved NPZs include intensity, raw median sums and peaks, all three raw frame
sums and peaks, acquisition order, completed mask, timing, detector settings,
and session/warm-up metadata. An incomplete map may be saved after Stop;
there is no HORIBA resume or Sequences integration in this version. Launching
with simulation does not import the native HORIBA SDK.

For **Multiple Z focuses**, connect Stage, enter the DC levels and sweeps, and
start the HORIBA map. The existing stage motion policy applies and HORIBA
stays connected between planes. Select a retained plane from the dropdown
below **Save results**. A stack save writes an NPZ and PNG per measured plane
and a `run.json` index. Open the stack folder or any plane NPZ in **Analysis**.
Single-map autosave and **Save results** also write a matching PNG. Previously
saved HORIBA NPZs open without conversion as summed CCD counts per exposure.
