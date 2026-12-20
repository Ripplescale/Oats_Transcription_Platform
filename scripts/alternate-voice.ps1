# This test uses installed synthetic voices and writes directly to a WAV file.
[CmdletBinding()]
param([Parameter(Mandatory)][string]$Folder)
$ErrorActionPreference = 'Stop'
if ($env:RUNNER_ENVIRONMENT -ne 'github-hosted') { throw 'Only for a disposable Windows speech check' }
$destination = Join-Path (Resolve-Path -LiteralPath $Folder).Path 'alternate-computer.wav'
if (Test-Path -LiteralPath $destination) { throw 'Output already exists' }
Add-Type -AssemblyName System.Speech
$voice = [System.Speech.Synthesis.SpeechSynthesizer]::new()
try {
    $original = $voice.Voice.Id
    $other = $voice.GetInstalledVoices() | Where-Object {
        $_.Enabled -and $_.VoiceInfo.Id -ne $original -and $_.VoiceInfo.Culture.TwoLetterISOLanguageName -eq 'en'
    } | Select-Object -First 1
    if ($null -eq $other) {
        Write-Output 'No different English voice available on this host'
        return
    }
    $voice.SelectVoice($other.VoiceInfo.Name)
    if ($voice.Voice.Id -eq $original) { throw 'Expected a different voice' }
    $voice.Rate = 0
    $format = [System.Speech.AudioFormat.SpeechAudioFormatInfo]::new(
        16000, [System.Speech.AudioFormat.AudioBitsPerSample]::Sixteen,
        [System.Speech.AudioFormat.AudioChannel]::Mono)
    $voice.SetOutputToWaveFile($destination, $format)
    $voice.Speak('We can deliver the first order on Friday. Please confirm the price and the shipping address. We will update the customer.')
    Write-Output "Alternate generated voice $($voice.Voice.Name)"
} finally {
    $voice.Dispose()
}
