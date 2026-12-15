# One-time Ollama setup for JARVIS: server flags + models. Run:  powershell -ExecutionPolicy Bypass -File scripts\setup_ollama.ps1
$flags = @{ OLLAMA_FLASH_ATTENTION = '1'; OLLAMA_KV_CACHE_TYPE = 'q8_0'; OLLAMA_KEEP_ALIVE = '-1'; OLLAMA_MAX_LOADED_MODELS = '2'; OLLAMA_NUM_PARALLEL = '3' }  # 3 parallel slots: brain + web sub-agents
foreach ($k in $flags.Keys) {
    [Environment]::SetEnvironmentVariable($k, $flags[$k], 'User')
    Set-Item -Path "env:$k" -Value $flags[$k]
}
Write-Host "Restarting Ollama with flash attention + q8_0 KV cache..."
Stop-Process -Name 'ollama app', 'ollama' -Force -ErrorAction SilentlyContinue
Start-Sleep 2
Start-Process "$env:LOCALAPPDATA\Programs\Ollama\ollama app.exe"
Start-Sleep 5
ollama pull qwen3-vl:8b-instruct
ollama pull nomic-embed-text
ollama list
