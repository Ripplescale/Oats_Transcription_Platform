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

# Only reuse a committed multilingual payload with a matching public GitHub
# release. The downloader also verifies the bytes of each part on the PC.
$payload = Join-Path $bootstrap 'windows-payload.json'
$manifest = Get-Content -Raw -LiteralPath $payload | ConvertFrom-Json
$payloadId = if ($manifest.PSObject.Properties['payload_id']) { $manifest.payload_id } else { $manifest.id }
if ($payloadId -cnotmatch '^[a-f0-9]{20}$' -or $manifest.parts.Count -notin (1..64)) { throw 'Invalid payload identity or part count.' }
$repo = 'Ripplescale/Oats_Transcription_Platform'
$tag = "setup-$payloadId"
$release = Invoke-RestMethod -Uri "https://api.github.com/repos/$repo/releases/tags/$tag" -Headers @{ Accept = 'application/vnd.github+json' }
if ($release.tag_name -cne $tag -or $release.draft -or $release.prerelease) { throw 'The pinned payload must be published.' }
for ($index = 0; $index -lt $manifest.parts.Count; $index++) {
    $part = $manifest.parts[$index]
    $name = "oats-runtime-$payloadId.zip.part{0:D3}" -f ($index + 1)
    $url = "https://github.com/$repo/releases/download/$tag/$name"
    $assets = @($release.assets | Where-Object { $_.name -ceq $name })
    if ($part.name -cne $name -or $part.url -cne $url -or $part.sha256 -cnotmatch '^[a-f0-9]{64}$' -or
        $part.size -lt 1 -or $part.size -gt 1500MB -or $assets.Count -ne 1 -or $assets[0].state -cne 'uploaded' -or
        $assets[0].size -ne $part.size -or $assets[0].digest -cne "sha256:$($part.sha256)") {
        throw "Missing or mismatched GitHub payload part $name."
    }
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

# Read the actual managed resources without running setup. Check the app
# against both the verified release file and the embedded manifest.
$folder = Join-Path $OutputRoot $SetupId
$bundle = Join-Path $folder 'bundle.json'
$built = Get-Content -Raw -LiteralPath $bundle | ConvertFrom-Json
$appHash = (Get-FileHash -Algorithm SHA256 -LiteralPath $installer).Hash.ToLowerInvariant()
if ($built.id -cne $SetupId -or $built.payload_id -cne $payloadId -or $built.app_version -cne $Version -or
    $built.app_installer_sha256 -cne $appHash -or $built.app_installer_bytes -ne (Get-Item -LiteralPath $installer).Length) {
    throw 'The setup manifest does not match the signed app or pinned payload.'
}
$assembly = [Reflection.Assembly]::LoadFile((Resolve-Path -LiteralPath (Join-Path $folder 'Oats-Setup.exe')).Path)
foreach ($entry in @{ 'app-installer.exe' = $installer; 'bundle.json' = $bundle }.GetEnumerator()) {
    $stream = $assembly.GetManifestResourceStream($entry.Key)
    if (-not $stream) { throw "Missing embedded $($entry.Key)." }
    try {
        if ((Get-FileHash -Algorithm SHA256 -InputStream $stream).Hash -cne (Get-FileHash -Algorithm SHA256 -LiteralPath $entry.Value).Hash) {
            throw "The embedded $($entry.Key) differs from the verified release."
        }
    } finally { $stream.Dispose() }
}
