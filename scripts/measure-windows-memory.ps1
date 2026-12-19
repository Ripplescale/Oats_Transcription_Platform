# Windows PowerShell 5.1 or newer. Reads memory counters and process relationships only.
[CmdletBinding()]
param(
    [ValidateRange(1, 2147483647)][int]$AppId,
    [ValidateRange(1, 3600)][int]$Samples = 1,
    [ValidateRange(1, 60)][int]$IntervalSeconds = 5,
    [switch]$RequireWebView
)
$ErrorActionPreference = 'Stop'
if (!$AppId) {
    $previews = @(Get-Process -Name 'Oats Live Preview','Oats English Preview' -ErrorAction SilentlyContinue)
    if ($previews.Count -ne 1) { throw 'Open one preview, or pass -AppId with the app process ID from Task Manager.' }
    $AppId = $previews[0].Id
}
$root = Get-Process -Id $AppId
$created = $root.StartTime
$timer = [Diagnostics.Stopwatch]::StartNew()

for ($sample = 0; $sample -lt $Samples; $sample++) {
    if ($sample) { Start-Sleep -Seconds $IntervalSeconds }
    if ($root.HasExited -or (Get-Process -Id $AppId).StartTime -ne $created) {
        throw 'The selected app has closed. No other process will be measured.'
    }
    # Include the embedded browser, its renderers and the speech subprocess.
    # Never read a command line, audio, note, window title or file path.
    $processes = Get-CimInstance -ClassName Win32_Process -Property Name,ProcessId,ParentProcessId
    $ids = [Collections.Generic.HashSet[uint32]]::new()
    [void]$ids.Add([uint32]$AppId)
    do {
        $oldCount = $ids.Count
        foreach ($p in $processes) {
            if ($ids.Contains([uint32]$p.ParentProcessId)) { [void]$ids.Add([uint32]$p.ProcessId) }
        }
    } while ($ids.Count -gt $oldCount)
    $byId = @{}
    foreach ($p in $processes) {
        if ($ids.Contains([uint32]$p.ProcessId)) { $byId[[uint32]$p.ProcessId] = $p.Name }
    }
    $memory = Get-CimInstance -ClassName Win32_PerfRawData_PerfProc_Process -Property IDProcess,WorkingSetPrivate,PrivateBytes
    $groups = @{app = 0L; web = 0L; python = 0L; other = 0L}
    $commit = 0L
    $count = 0
    foreach ($counter in $memory) {
        $id = [uint32]$counter.IDProcess
        if (!$byId.ContainsKey($id)) { continue }
        if ($null -eq $counter.WorkingSetPrivate) { throw 'Private working set counters are unavailable.' }
        $name = $byId[$id]
        $part = if ($id -eq $AppId) { 'app' }
                elseif ($name -eq 'msedgewebview2.exe') { 'web' }
                elseif ($name -in @('python.exe','pythonw.exe')) { 'python' }
                else { 'other' }
        $groups[$part] += [int64]$counter.WorkingSetPrivate
        $commit += [int64]$counter.PrivateBytes
        $count++
    }
    if (!$groups.app) { throw 'No private app memory counter found. Check the app ID and Windows performance counters.' }
    if ($RequireWebView -and !$groups.web) { throw 'No WebView2 memory observed for this app.' }
    # WorkingSetPrivate counts resident, unshared pages. PrivateBytes also
    # includes committed pages outside RAM. Do not add it to the working set.
    [pscustomobject]@{
        elapsed_s = [math]::Round($timer.Elapsed.TotalSeconds, 1)
        processes = $count
        app_mib = [math]::Round($groups.app / 1MB, 1)
        webview_mib = [math]::Round($groups.web / 1MB, 1)
        python_mib = [math]::Round($groups.python / 1MB, 1)
        other_mib = [math]::Round($groups.other / 1MB, 1)
        private_resident_mib = [math]::Round(($groups.app + $groups.web + $groups.python + $groups.other) / 1MB, 1)
        private_commit_mib = [math]::Round($commit / 1MB, 1)
        available_mib = (Get-CimInstance -ClassName Win32_PerfRawData_PerfOS_Memory -Property AvailableMBytes).AvailableMBytes
    }
}
