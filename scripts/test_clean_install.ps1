# Installs BuddySetup.exe the way a new user does, checks that Buddy opens and answers, then uninstalls it.
# Made for a throwaway PC such as the GitHub build. It removes the Buddy it installed and keeps its data folder.
param([Parameter(Mandatory = $true)][string]$Setup, [int]$TimeoutMinutes = 12)
$ErrorActionPreference = "Stop"
$App = Join-Path $env:LOCALAPPDATA "BuddyAI"
$Logs = Join-Path $env:TEMP "buddy-clean-install"
if (Test-Path -LiteralPath $App) { throw "Buddy is already installed in $App. This test is for a PC without it." }
New-Item -ItemType Directory -Path $Logs -Force | Out-Null

$clock = [Diagnostics.Stopwatch]::StartNew()
function Say($text) { Write-Host ("[{0,4:N0}s] {1}" -f $clock.Elapsed.TotalSeconds, $text) }
function Check($name, $ok) {
    if ($ok) { Say "ok   $name"; return }
    # What was running and where setup got to. On GitHub this also shows on the build page.
    $running = Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -match 'Buddy|ollama|winget|uv(\.exe)? |unins' } |
        ForEach-Object { "$($_.Name) (started $($_.CreationDate.ToString('HH:mm:ss'))): $($_.CommandLine)" }
    $log = Get-Content -LiteralPath (Join-Path $App "logs\setup.log") -Tail 25 -ErrorAction SilentlyContinue
    $report = (@("FAILED: $name", "Running:") + @($running) + @("End of setup.log:") + @($log)) -join "`n"
    Write-Host $report
    if ($env:GITHUB_ACTIONS) { Write-Host ("::error title=Clean install::" + $report.Replace("%", "%25").Replace("`r", "").Replace("`n", "%0A")) }
    throw "FAILED: $name"
}
function Get-Buddy { @(Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -and $_.CommandLine.Contains("$App\main.py") }) }

$before = [Environment]::GetEnvironmentVariables("User")
$start = Get-Date
$p = Start-Process (Resolve-Path $Setup) -ArgumentList "/SILENT", "/SUPPRESSMSGBOXES", "/NORESTART", "/LOG=$Logs\installer.log" -PassThru
$done = Join-Path $App ".venv\setup-complete"
while (-not (Test-Path -LiteralPath $done) -and -not $p.HasExited -and ((Get-Date) - $start).TotalMinutes -lt $TimeoutMinutes) { Start-Sleep 3 }
Check "setup finished in $([int]((Get-Date) - $start).TotalSeconds) seconds" (Test-Path -LiteralPath $done)
Check "desktop icon" (Test-Path (Join-Path ([Environment]::GetFolderPath("DesktopDirectory")) "Buddy AI.lnk"))

Start-Sleep 45
Check "Buddy is still open after 45 seconds" ((Get-Buddy).Count -gt 0)

$body = @{ model = "qwen2.5:0.5b"; stream = $false; messages = @(@{ role = "user"; content = "Say hello." }) } | ConvertTo-Json -Depth 4
$reply = Invoke-RestMethod "http://127.0.0.1:11434/api/chat" -Method Post -Body $body -ContentType "application/json" -TimeoutSec 180
Check "the installed model answers: $($reply.message.content)" ([bool]$reply.message.content)

$u = Start-Process (Join-Path $App "unins000.exe") -ArgumentList "/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART" -PassThru
$null = $u.Handle      # without this, ExitCode is empty
Check "uninstall finishes within 2 minutes" ($u.WaitForExit(120000))
Start-Sleep 3
Check "uninstall reports success" ($u.ExitCode -eq 0)
Check "Buddy is closed" ((Get-Buddy).Count -eq 0)
Check "only the user's data is left" (-not (Get-ChildItem -LiteralPath $App -Force -ErrorAction SilentlyContinue | Where-Object { $_.Name -notin "data", "models" }))
foreach ($name in "OLLAMA_KEEP_ALIVE", "OLLAMA_CONTEXT_LENGTH", "OLLAMA_KV_CACHE_TYPE", "LLAMA_ARG_CACHE_RAM") {
    Check "$name is back to what it was" ([Environment]::GetEnvironmentVariable($name, "User") -eq $before[$name])
}
Say "Clean install test passed."
