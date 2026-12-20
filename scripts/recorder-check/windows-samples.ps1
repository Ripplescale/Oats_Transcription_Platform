# Sample only the isolated synthetic call on the disposable runner. All five
# processes are siblings. The preview's own children include WebView2.
[CmdletBinding()]
param(
    [Parameter(Mandatory)][int]$Desktop,
    [Parameter(Mandatory)][int]$Speech,
    [Parameter(Mandatory)][int]$Recorder,
    [Parameter(Mandatory)][int]$Sheet,
    [Parameter(Mandatory)][int]$Slides
)
$ErrorActionPreference = 'Stop'
if ($env:RUNNER_ENVIRONMENT -ne 'github-hosted') { throw 'Only for the disposable recording check' }
$ids = @($Speech, $Recorder, $Sheet, $Slides)
if ((@($Desktop) + $ids | Sort-Object -Unique).Count -ne 5) { throw 'Expected disjoint processes' }
$measure = Join-Path (Split-Path -Parent $PSScriptRoot) 'measure-windows-memory.ps1'
$timer = [Diagnostics.Stopwatch]::StartNew()
for ($i = 5; $i -le 105; $i += 10) {
    $ms = [math]::Max(0L, $i * 1000 - $timer.ElapsedMilliseconds)
    if ($ms) { Start-Sleep -Milliseconds $ms }
    $window = & $measure -AppId $Desktop -RequireWebView
    $counts = @{}
    $counters = Get-CimInstance -ClassName Win32_PerfRawData_PerfProc_Process -Property IDProcess,WorkingSetPrivate,PrivateBytes
    foreach ($c in $counters) {
        $number = [int]$c.IDProcess
        if ($ids -contains $number) { $counts[$number] = $c }
    }
    if ($counts.Count -ne 4) { throw 'A required sample was missing' }
    $app = [math]::Round($window.private_resident_mib + ($counts[$Speech].WorkingSetPrivate + $counts[$Recorder].WorkingSetPrivate) / 1MB, 1)
    $commit = [math]::Round($window.private_commit_mib + ($counts[$Speech].PrivateBytes + $counts[$Recorder].PrivateBytes) / 1MB, 1)
    $row = [ordered]@{
        elapsed_s = [math]::Round($timer.Elapsed.TotalSeconds, 2)
        available_mib = $window.available_mib
        window = $window.private_resident_mib
        browser_in_window = $window.webview_mib
        worker = [math]::Round($counts[$Speech].WorkingSetPrivate / 1MB, 1)
        recorder = [math]::Round($counts[$Recorder].WorkingSetPrivate / 1MB, 1)
        app_private_mib = $app
        app_commit_mib = $commit
        sheet = [math]::Round($counts[$Sheet].WorkingSetPrivate / 1MB, 1)
        slides = [math]::Round($counts[$Slides].WorkingSetPrivate / 1MB, 1)
    }
    Write-Output ('Working memory ' + (ConvertTo-Json -InputObject $row -Compress))
}
