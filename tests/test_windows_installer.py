import os
from pathlib import Path
import shutil
import subprocess

import pytest

ROOT = Path(__file__).resolve().parents[1]
POWERSHELL = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32/WindowsPowerShell/v1.0/powershell.exe"
pytestmark = pytest.mark.skipif(not POWERSHELL.exists(), reason="Windows PowerShell 5.1 required")


def test_installer_is_ascii_and_parses_on_windows_powershell():
    script = ROOT / "scripts/install_buddy.ps1"
    script.read_text(encoding="ascii")
    (ROOT / "Install-Buddy.bat").read_text(encoding="ascii")
    command = "$tokens=$null;$errors=$null;[System.Management.Automation.Language.Parser]::ParseFile($env:BUDDY_INSTALLER_TEST,[ref]$tokens,[ref]$errors)|Out-Null;if($errors.Count){$errors;exit 1}"
    result = subprocess.run([str(POWERSHELL), "-NoProfile", "-Command", command], env={**os.environ, "BUDDY_INSTALLER_TEST": str(script)}, capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr


def test_installer_stops_when_python_environment_creation_fails(tmp_path):
    (tmp_path / "scripts").mkdir()
    shutil.copy(ROOT / "scripts/install_buddy.ps1", tmp_path / "scripts/install_buddy.ps1")
    harness = tmp_path / "test.ps1"
    harness.write_text('''
function ollama { $global:LASTEXITCODE = 0 }
function uv { $global:LASTEXITCODE = 23 }
function Invoke-WebRequest { return "ok" }
& "$PSScriptRoot\\scripts\\install_buddy.ps1" -Features coding -SkipModelDownload -NoShortcuts -NoLaunch -NoPersistentSettings
''', encoding="ascii")
    result = subprocess.run([str(POWERSHELL), "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(harness)], capture_output=True, text=True)
    assert result.returncode != 0
    assert "Python environment creation failed (exit code 23)" in result.stdout + result.stderr
    assert "Setup checks completed" not in result.stdout
