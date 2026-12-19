# Windows PowerShell 5.1. Uses synthetic voices only and never opens a recording device.
[CmdletBinding()]
param(
    [Parameter(Mandatory)][string]$Config,
    [string]$English,
    [string]$Lab,
    [string]$Callhome,
    [ValidateRange(2, 360)][int]$Repeats = 6,
    [ValidateRange(0, 2048)][int]$WorkerMiB = 0,
    [switch]$Alternating,
    [switch]$Trace
)
$ErrorActionPreference = 'Stop'
$Config = (Resolve-Path -LiteralPath $Config).Path
$runtime = Get-Content -Raw -LiteralPath $Config | ConvertFrom-Json
$python = $runtime.models.nemotron.python_executable
if (!$python -or !(Test-Path -LiteralPath $python -PathType Leaf)) { throw 'Missing the Oats speech runtime' }
if ($WorkerMiB -and $WorkerMiB -lt 128) { throw 'The test working set must be at least 128 MiB' }
$audioFolder = Join-Path ([IO.Path]::GetTempPath()) ('oats-timing-' + [guid]::NewGuid().ToString('N'))
New-Item -ItemType Directory -Path $audioFolder | Out-Null
Write-Output "Synthetic WAV and word timings in $audioFolder"
Add-Type -AssemblyName System.Speech
if (!('OatsGeneratedSpeechTiming' -as [type])) {
Add-Type -ReferencedAssemblies System.Speech -TypeDefinition @'
using System;
using System.IO;
using System.Collections.Generic;
using System.Speech.Synthesis;
using System.Speech.AudioFormat;
public static class OatsGeneratedSpeechTiming {
    public static string[] Sample(string text, string path) {
        var events = new List<string>();
        using (var s = new SpeechSynthesizer()) {
            s.Rate = 0;
            s.SpeakProgress += delegate(object sender, SpeakProgressEventArgs e) {
                events.Add(e.Text + " " + e.AudioPosition.TotalMilliseconds.ToString(System.Globalization.CultureInfo.InvariantCulture));
            };
            var format = new SpeechAudioFormatInfo(16000, AudioBitsPerSample.Sixteen, AudioChannel.Mono);
            s.SetOutputToWaveFile(path, format);
            s.Speak(text);
        }
        return events.ToArray();
    }
}
'@
}
$sentences=[ordered]@{mic="The meeting starts at nine on Monday. Please bring the sales report and the new budget. We need to check the numbers."; far="We can deliver the first order on Friday. Please confirm the price and the shipping address. We will update the customer."}
foreach($name in $sentences.Keys){
    $path=Join-Path $audioFolder "$name-timed.wav"
    if(Test-Path -LiteralPath $path){throw 'A previous speech timing sample is present'}
    $events=[OatsGeneratedSpeechTiming]::Sample($sentences[$name],$path)
    $events | Set-Content -LiteralPath (Join-Path $audioFolder "$name-timed.txt") -Encoding ascii
}
$arguments = @(
    '-I', '-B', (Join-Path $PSScriptRoot 'qualify-live-call.py'),
    '--config', $Config, '--microphone', (Join-Path $audioFolder 'mic-timed.wav'),
    '--system', (Join-Path $audioFolder 'far-timed.wav'),
    '--repeats', $Repeats, '--pace', '--require-live'
)
if ($English) { $arguments += @('--english', $English) }
if ($Lab) { $arguments += @('--lab', $Lab) }
if ($Callhome) { $arguments += @('--callhome', $Callhome) }
if ($WorkerMiB) { $arguments += @('--windows-budget', $WorkerMiB) }
if ($Trace) { $arguments += '--trace' }
if ($Alternating) { $arguments += '--alternating' } else { $arguments += @('--marks', $audioFolder) }
& $python @arguments
if ($LASTEXITCODE) { throw 'The two-track speech test failed' }
