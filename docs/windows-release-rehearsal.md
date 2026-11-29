# Windows wheel candidate and no-hardware rehearsal

This route qualifies the **same wheel** in CI, on the development PC, and in a
fresh lab-PC-style simulation install. Do not copy an installed virtual
environment to another path or overwrite a working lab deployment. The sample
profile in this bundle is for simulation rehearsal; it is not a hardware approval.

## Task 2: Build and verify

On Windows x64, with Git and uv **0.13.4**:

```powershell
Set-Location 'C:\Dev\labtools'
uv python install 3.12
if ($LASTEXITCODE -ne 0) { throw 'CPython setup failed.' }
& '.\scripts\development\validate_release_candidate.ps1'
$record = Get-Content -Raw '.\dist\release-candidate\release-record.json' | ConvertFrom-Json
$record | ConvertTo-Json -Depth 8
```

Run against a clean committed tree. Move any existing `dist\release-candidate`
elsewhere first; do not overwrite a validated bundle. The complete non-hardware
suite runs against the same wheel in a separate locked dev environment. The
installed CLI, simulation preflight, offscreen Qt workspace and Analysis
loader/fit must all pass in a clean runtime environment outside the checkout.
The runtime install uses the hash-pinned Analysis export, then installs the
one project wheel without resolving dependencies. Dependency fetches require a
trusted package index or populated uv cache. `pyft232` is locked as an sdist;
its hash is checked, but its build environment (like the project's setuptools
build environment) is not a claim of bit-for-bit reproducibility. Use the
recorded wheel, not a local rebuild, for Task 3. Do not bypass missing packages
or hash errors. Do not copy or supply vendor files for the simulation gate.

Keep the entire CI artifact or `dist\release-candidate` directory together. Its
record includes the commit, wheel and every payload file's SHA-256, runtime and
smoke results. The manifest is not a signature: obtain the bundle and compare
the wheel digest with a trusted CI or maintainer record before running its code.
Use Task 2 output or CI logs to capture the exact pytest pass/skip totals.

## Task 3: Install the exact artifact and rehearse

On a Windows operator-style account, start with a trusted unpacked bundle and
new deployment directory. These example paths keep the candidate separate from
any previous release. Run the same steps on the development PC if the lab PC
is busy; record which machine and account you used.

```powershell
$bundle = (Resolve-Path 'C:\Dev\labtools\dist\release-candidate').Path
$record = Get-Content -Raw (Join-Path $bundle 'release-record.json') | ConvertFrom-Json
$wheel = Join-Path $bundle $record.wheel
$expected = $record.sha256.PSObject.Properties[$record.wheel].Value
if ((Get-FileHash -LiteralPath $wheel -Algorithm SHA256).Hash -ne $expected) {
    throw 'Wheel SHA-256 mismatch.'
}
$root = Join-Path $env:LOCALAPPDATA ('LabtoolsRehearsal\' + $record.commit.Substring(0,12) + '-' + (Get-Date -Format 'yyyyMMddHHmmss'))
$installer = Join-Path $bundle 'release_candidate.py'
uv run --no-project --isolated --python 3.12 python -I $installer install $root
if ($LASTEXITCODE -ne 0) { throw 'Fresh candidate install or smoke failed.' }
Get-Content -Raw (Join-Path $root 'installed.json')
$installedPython = Join-Path $root '.venv\Scripts\python.exe'
$launcher = Join-Path $root 'release_candidate.py'
& $installedPython -I $launcher launch $root
if ($LASTEXITCODE -ne 0) { throw 'Candidate launch failed.' }
```

The launch command uses **simulation only** with an explicit copy of
`profile\candidate.json`, separate preferences and a separate `outputs` root.
Do not use a hardware launch flag. Run these steps before closing that window:

| Step | Expected observation / evidence to keep |
| --- | --- |
| Acquire an Intensity map on a 2-by-2 grid, a single Spectrum and a 2-by-2 Hyperspectral cube, saving each to a separate folder under `outputs`. | Simulated results complete; the selected cube pixel shows its spectrum and physical mirror voltages. Keep the saved paths and note the completed point counts. |
| In Analysis, open one saved run, then open `reference-peak.csv` from the deployment root. Enable the single Gaussian fit. | Saved data renders; the reference fit centres near 720 nm with FWHM near 7.06446 nm. Keep the fit values and a plot export. |
| Start a longer realtime simulation scan, then stop it during acquisition. | It returns to idle and permits a new run. Record the reported completion/cancellation state, and save any retained partial data or explicitly discard it before the next checks. |
| Uncheck Spectrum automatic CSV and PNG saves, then acquire. Attempt Start again, choose **No**, then try closing and choose **No**. | Both actions warn about unsaved results; the same spectrum remains plotted and **Save results** is available. |
| Use **Save results** to save the Spectrum to a valid rehearsal folder. Close, then rerun the `launch` command. | No unsaved-spectrum warning for the saved result (clear any other unsaved tab deliberately first); the installed workspace reopens and the saved spectrum can be loaded again. |
| Run the forced-save retry probe below after exiting the GUI. | No completed publication from the failed attempt; the same map remains available and the retry publishes a complete result. |
| Rehearse rollback as below. | The previous install starts from its own interpreter/profile; candidate and previous data are not moved or overwritten. |

Run the installed-wheel retry probe once the manual GUI window is closed:

```powershell
& $installedPython -I $launcher retry $root
if ($LASTEXITCODE -ne 0) { throw 'Installed-wheel save-retry rehearsal failed.' }
Get-ChildItem -LiteralPath $root -Filter 'save-retry.json' -Recurse |
    ForEach-Object { Get-Content -Raw -LiteralPath $_.FullName }
```

The probe uses a small simulated intensity map, declines the two prompts,
then substitutes a regular file for the output directory returned by the
folder chooser. The actual asynchronous save worker must fail without
clearing the retained run. It then retries using a real directory, verifies
`run.json` and `arrays.npz`, and checks that close no longer prompts. The
probe keeps its files and evidence in a new `save-retry-*` directory.

### Rollback without touching operator data

Close the candidate. The rehearsal never changes the active shortcut. For a
previous side-by-side candidate installed using this same route, set `$previous`
to its actual root and run its own launcher in simulation. On an existing lab
deployment without this launcher, reopen the saved **previous simulation**
shortcut as-is, not its hardware shortcut. If there is no previous install or
shortcut, mark rollback rehearsal blocked; do not count relaunch as rollback.

```powershell
$previous = 'C:\Labtools-Releases\<previous-verified-install>'
$priorPython = Join-Path $previous '.venv\Scripts\python.exe'
$priorLauncher = Join-Path $previous 'release_candidate.py'
if (-not (Test-Path -LiteralPath (Join-Path $previous 'installed.json'))) {
    throw 'Set $previous to an actual previously verified deployment.'
}
& $priorPython -I $priorLauncher launch $previous
if ($LASTEXITCODE -ne 0) { throw 'Previous simulation launch failed.' }
```

Record each observation as **pass**, **fail**, **blocked**, or **not run**, with
machine, commit, SHA-256 and output/evidence paths. Keep the current deployment
unchanged until all gates pass. If a patch changes release contents, rebuild
from the new commit and rehearse the replacement artifact. Controlled hardware
acceptance is separate and requires the existing native driver, SDK, bitness,
profile, access and safety checks in `lab-pc-deployment.md`.
