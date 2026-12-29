param([Parameter(Mandatory)][string]$Cli)
$ErrorActionPreference = 'Stop'
$root = Join-Path $env:RUNNER_TEMP 'oats-mac'
$archive = Join-Path $root 'Oats-arm64.app.tar.gz'
node scripts/mac-release.cjs receive $root
if ($LASTEXITCODE) { throw 'Mac archive changed before signing.' }
& node $Cli signer sign --app-version $env:OATS_RELEASE_VERSION $archive *> $null
if ($LASTEXITCODE) { throw 'Mac update signing failed.' }
node scripts/mac-release.cjs create $root
if ($LASTEXITCODE) { throw 'Mac update verification failed.' }
