# Release-candidate validation

Use the [Windows wheel candidate and no-hardware rehearsal](windows-release-rehearsal.md)
for the supported build, install, validation and rollback route. Local Windows
and CI both invoke `scripts/development/validate_release_candidate.ps1`.

The previous metadata-only smoke and test-skipping options are retired. The
release route builds one wheel, runs the non-hardware suite, and checks the
installed CLI, simulation workspace and Analysis before publishing a release
bundle. Preserve its `release-record.json`, the CI or local validation log, and
the separate operator rehearsal evidence. No hardware acceptance is implied.
