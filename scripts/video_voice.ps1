param([Parameter(Mandatory=$true)][string]$Manifest)
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Speech
Add-Type -ReferencedAssemblies System.Speech -TypeDefinition @'
using System;
using System.Collections.Generic;
using System.Speech.Synthesis;

public static class BuddySpeech
{
    public class Word
    {
        public string text { get; set; }
        public double start { get; set; }
    }

    public static List<Word> Speak(SpeechSynthesizer voice, string text)
    {
        var words = new List<Word>();
        EventHandler<SpeakProgressEventArgs> handler = (sender, progress) =>
            words.Add(new Word { text = progress.Text, start = progress.AudioPosition.TotalSeconds });
        voice.SpeakProgress += handler;
        try { voice.Speak(text); }
        finally { voice.SpeakProgress -= handler; }
        return words;
    }
}
'@
$items = Get-Content -LiteralPath $Manifest -Raw -Encoding UTF8 | ConvertFrom-Json
$format = New-Object System.Speech.AudioFormat.SpeechAudioFormatInfo(48000, 'Sixteen', 'Mono')
$voice = New-Object System.Speech.Synthesis.SpeechSynthesizer
try {
    $voice.Rate = 2
    foreach ($item in $items) {
        $voice.SetOutputToWaveFile($item.path, $format)
        $words = @()
        if ($item.text) {
            $words = @([BuddySpeech]::Speak($voice, $item.text))
        }
        else {
            $silence = New-Object System.Speech.Synthesis.PromptBuilder
            $silence.AppendBreak([TimeSpan]::FromMilliseconds(200))
            $voice.Speak($silence)
        }
        $voice.SetOutputToNull()
        ConvertTo-Json -InputObject $words -Compress | Set-Content -LiteralPath "$($item.path).words.json" -Encoding UTF8
    }
}
finally { $voice.Dispose() }
