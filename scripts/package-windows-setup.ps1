#requires -Version 7.0
param(
    [Parameter(Mandatory)][string]$Version,
    [Parameter(Mandatory)][ValidatePattern('^[a-f0-9]{20}$')][string]$SetupId,
    [Parameter(Mandatory)][string]$PublicKeyPath,
    [Parameter(Mandatory)][string]$BuildToolsPath,
    [Parameter(Mandatory)][string]$AppReleaseDirectory,
    [Parameter(Mandatory)][string]$OutputRoot
)
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
Set-StrictMode -Version Latest
$bootstrap = Join-Path $PSScriptRoot 'bootstrap'
$node = (Get-Command node.exe).Source
$python = (Get-Command python.exe).Source
$compiler = Join-Path $env:WINDIR 'Microsoft.NET/Framework64/v4.0.30319/csc.exe'
if (Test-Path -LiteralPath $OutputRoot) { throw 'Use a new complete setup staging directory.' }
New-Item -ItemType Directory -Path $OutputRoot | Out-Null

# This exact manifest was authenticated inside the signed 0.8.16 complete
# setup. It pins the original immutable release and all eight payload parts.
$payload = Join-Path $OutputRoot 'reused-bundle.json'
Invoke-WebRequest -Uri 'https://github.com/Ripplescale/Oats_Transcription_Platform/releases/download/setup-78df6e4376ea5af87bd6/bundle.json' -OutFile $payload
if ((Get-FileHash -LiteralPath $payload -Algorithm SHA256).Hash -ne '7CB1729BC74F3E13D5382AF1DB1E6F183324C32965C20A25601C7C964D490AD5') {
    throw 'The previously signed setup manifest differs.'
}

$crtBase = Join-Path $BuildToolsPath 'VC/Redist/MSVC'
$redist = Get-ChildItem -LiteralPath $crtBase -Directory |
    Where-Object { $_.Name -match '^14\.\d+\.\d+$' -and (Test-Path -LiteralPath (Join-Path $_.FullName 'x64/Microsoft.VC143.CRT/msvcp140_1.dll')) } |
    Sort-Object { [version]$_.Name } -Descending | Select-Object -First 1
if (-not $redist) { throw 'Microsoft Visual C++ redistributable files were not found.' }
$inputs = Join-Path $OutputRoot 'inputs'
& (Join-Path $bootstrap 'prepare-inputs.ps1') -Output $inputs -Redist (Join-Path $redist.FullName 'x64/Microsoft.VC143.CRT') -CrtOnly

$checkExe = Join-Path $OutputRoot 'BundleChecks.exe'
& $compiler /nologo /target:exe /platform:x64 "/out:$checkExe" /reference:System.Net.Http.dll /reference:System.Web.Extensions.dll /reference:System.IO.Compression.dll /reference:System.IO.Compression.FileSystem.dll (Join-Path $bootstrap 'PackageCore.cs') (Join-Path $bootstrap 'CoreChecks.cs')
if ($LASTEXITCODE -ne 0) { throw 'Complete setup transport tests did not compile.' }
& $checkExe
if ($LASTEXITCODE -ne 0) { throw 'Complete setup transport tests failed.' }

$env:OATS_BOOTSTRAP_TEST_NODE = $node
& $python -B -m unittest discover -s $bootstrap -p test_bundle.py
if ($LASTEXITCODE -ne 0) { throw 'Complete setup Python checks failed.' }
$installer = Join-Path $AppReleaseDirectory "oats_${Version}_x64-setup.exe"
# The fresh-payload arguments are required by the CLI. In reuse mode it
# uses only the pinned manifest and the separately verified current app.
& $python -B (Join-Path $bootstrap 'build_bundle.py') --runtime $payload --python-base $inputs --inputs $inputs --output $OutputRoot --id $SetupId --reuse-bundle $payload --app-installer $installer --update-feed (Join-Path $AppReleaseDirectory 'latest.json') --public-key $PublicKeyPath --node $node
if ($LASTEXITCODE -ne 0) { throw 'Complete setup build failed.' }
