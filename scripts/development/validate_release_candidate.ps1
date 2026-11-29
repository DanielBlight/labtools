[CmdletBinding()]
param()

$ErrorActionPreference = 'Stop'
$script = Join-Path $PSScriptRoot 'release_candidate.py'
uv run --no-project --isolated --python 3.12 python -I $script build
if ($LASTEXITCODE -ne 0) { throw "Windows release validation failed ($LASTEXITCODE)." }
