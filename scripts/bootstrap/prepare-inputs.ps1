#requires -Version 7.0
param([Parameter(Mandatory)][string]$Output, [string]$Redist = 'C:/BuildTools-STT/VC/Redist/MSVC/14.44.35112/x64/Microsoft.VC143.CRT', [switch]$CrtOnly)
$ErrorActionPreference = 'Stop'
$Output = [IO.Path]::GetFullPath($Output)
New-Item -ItemType Directory -Force -Path $Output | Out-Null
function Fetch([string]$Name, [string]$Url) {
    $target = Join-Path $Output $Name
    if (-not (Test-Path -LiteralPath $target)) { Invoke-WebRequest -Uri $Url -OutFile $target }
}
if (-not $CrtOnly) {
    Fetch 'Apache-2.0.txt' 'https://www.apache.org/licenses/LICENSE-2.0.txt'
    Fetch 'OpenMDW-1.1.txt' 'https://raw.githubusercontent.com/OpenMDW/OpenMDW/main/1.1/LICENSE.OpenMDW-1.1'
    Fetch 'IndicConformer-model-card.md' 'https://huggingface.co/parismitaglobalsolutions/indicconformer-sherpa-onnx/raw/9721eb71eea141fae0982cfcdb9dd2e3d4953c4a/README.md'
    Fetch 'Silero-LICENSE' 'https://raw.githubusercontent.com/snakers4/silero-vad/v6.2.3/LICENSE'
    Fetch 'WebView2.exe' 'https://go.microsoft.com/fwlink/?LinkId=2124701'
}
Copy-Item -LiteralPath (Join-Path $Redist 'msvcp140.dll') -Destination (Join-Path $Output 'msvcp140.dll')
$files = @{}
New-Item -ItemType Directory -Force -Path (Join-Path $Output 'msvc') | Out-Null
foreach ($dll in Get-ChildItem -LiteralPath $Redist -Filter '*.dll' -File) { Copy-Item -LiteralPath $dll.FullName -Destination (Join-Path $Output ('msvc/' + $dll.Name)) }
$inputs = @('msvcp140.dll')
if (-not $CrtOnly) { $inputs += 'WebView2.exe' }
foreach ($name in $inputs + @(Get-ChildItem -LiteralPath (Join-Path $Output 'msvc') -Filter '*.dll' -File | ForEach-Object { 'msvc/' + $_.Name })) {
    $path = Join-Path $Output $name
    $signature = Get-AuthenticodeSignature -LiteralPath $path
    if ($signature.Status -ne 'Valid' -or $signature.SignerCertificate.Subject -notmatch 'O=Microsoft Corporation,') { throw "Microsoft signature verification failed for $name" }
    $files[$name] = @{ sha256 = (Get-FileHash -LiteralPath $path -Algorithm SHA256).Hash.ToLowerInvariant(); publisher = $signature.SignerCertificate.Subject }
}
@{ schema = 1; files = $files; webview_source = 'https://go.microsoft.com/fwlink/?LinkId=2124701' } | ConvertTo-Json -Depth 6 | Set-Content -LiteralPath (Join-Path $Output 'verified-inputs.json') -Encoding utf8NoBOM
Write-Output 'Redistributable inputs verified. Nothing was installed.'
