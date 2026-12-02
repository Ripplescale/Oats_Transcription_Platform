# Run with Windows PowerShell in STA mode and the compiled capture-core test executable.
param([Parameter(Mandatory)][string]$TestExe)
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName PresentationFramework, UIAutomationTypes
$fixtureWindows = @()
try {
    foreach ($mode in @('teams','overlap','zoom')) {
        $window = New-Object Windows.Window
        $window.Title = 'Oats synthetic speaker QA'
        $window.ShowActivated = $false
        $window.ShowInTaskbar = $false
        $window.Height = 145
        $window.Width = 250
        $window.Left = 30 + 270 * $fixtureWindows.Count
        $window.Top = 40
        $panel = New-Object Windows.Controls.StackPanel
        $window.Content = $panel
        $endButton = New-Object Windows.Controls.Button
        $endButton.Content = 'Leave'
        [Windows.Automation.AutomationProperties]::SetAutomationId($endButton,'hangup-button')
        $null = $panel.Children.Add($endButton)
        $labels = switch ($mode) {
            'teams' { 'Priya is speaking' }
            'overlap' { 'Priya is speaking'; 'Ana is speaking' }
            'zoom' { 'Dev, Computer audio unmuted, Active speaker' }
        }
        foreach ($label in $labels) {
            $tile = New-Object Windows.Controls.Button
            $tile.Content = $label
            [Windows.Automation.AutomationProperties]::SetName($tile,$label)
            $null = $panel.Children.Add($tile)
        }
        $window.Show()
        $fixtureWindows += $window
    }
    $env:OATS_QA_SPEAKER_WINDOWS = ($fixtureWindows | ForEach-Object { (New-Object Windows.Interop.WindowInteropHelper($_)).Handle.ToInt64() }) -join ','
    $launch = New-Object System.Diagnostics.ProcessStartInfo
    $launch.FileName = $TestExe
    $launch.Arguments = 'reads_synthetic_windows_via_uia --ignored --nocapture'
    $launch.UseShellExecute = $false
    $launch.CreateNoWindow = $true
    $launch.RedirectStandardOutput = $true
    $launch.RedirectStandardError = $true
    $test = [System.Diagnostics.Process]::Start($launch)
    $output = $test.StandardOutput.ReadToEndAsync()
    $errors = $test.StandardError.ReadToEndAsync()
    $deadline = [DateTime]::UtcNow.AddSeconds(90)
    $frame = New-Object Windows.Threading.DispatcherFrame
    $timer = New-Object Windows.Threading.DispatcherTimer
    $timer.Interval = [TimeSpan]::FromMilliseconds(100)
    $timer.Add_Tick({ if ($test.HasExited -or [DateTime]::UtcNow -ge $deadline) { $frame.Continue = $false } })
    $timer.Start()
    [Windows.Threading.Dispatcher]::PushFrame($frame)
    $timer.Stop()
    if (!$test.HasExited) { $test.Kill(); throw 'Controlled UI Automation test timed out.' }
    $test.WaitForExit()
    Write-Output $output.Result
    if ($errors.Result) { Write-Output $errors.Result }
    if ($test.ExitCode -ne 0) { throw "Controlled UI Automation test exited with $($test.ExitCode)." }
    if ($output.Result -notmatch '1 passed; 0 failed') { throw 'The fixture did not execute its native test.' }
} finally {
    foreach ($window in $fixtureWindows) { $window.Close() }
}
