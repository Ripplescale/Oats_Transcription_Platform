# Generate the same short sentences as the Mac check on this disposable runner.
param([Parameter(Mandatory)][string]$FixtureDirectory)
$ErrorActionPreference = "Stop"
if ($env:RUNNER_ENVIRONMENT -ne "github-hosted") { throw "Only for the recorder test" }
Add-Type -AssemblyName System.Speech
$format = [System.Speech.AudioFormat.SpeechAudioFormatInfo]::new(
    16000, [System.Speech.AudioFormat.AudioBitsPerSample]::Sixteen,
    [System.Speech.AudioFormat.AudioChannel]::Mono)
$sentences = Get-Content -Raw -LiteralPath (Join-Path $FixtureDirectory "phrases.json") | ConvertFrom-Json
for ($i=0; $i -lt $sentences.Count; $i++) {
    $voice = [System.Speech.Synthesis.SpeechSynthesizer]::new()
    try {
        if ($i -ge 3) { $voice.Rate = 1 }
        $voice.SetOutputToWaveFile((Join-Path $FixtureDirectory "$i.wav"), $format)
        $voice.Speak($sentences[$i])
    } finally {
        $voice.Dispose()
    }
}
