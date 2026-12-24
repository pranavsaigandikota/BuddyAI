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
    assert "exit code 23" in (tmp_path / "logs/setup.log").read_text(encoding="utf-8", errors="replace")
    assert not (tmp_path / ".venv/setup-complete").exists()


def _app(tmp_path):
    app = tmp_path / "BuddyAI"
    (app / "scripts").mkdir(parents=True)
    (app / "data").mkdir()
    shutil.copy(ROOT / "scripts/uninstall_buddy.ps1", app / "scripts/uninstall_buddy.ps1")
    return app


def _uninstall(app, *flags, **env):
    r = subprocess.run([str(POWERSHELL), "-NoProfile", "-ExecutionPolicy", "Bypass", "-File",
                        str(app / "scripts/uninstall_buddy.ps1"), "-Silent", "-KeepAppDir", *flags],
                       capture_output=True, text=True, env={**os.environ, **env})
    assert r.returncode == 0, r.stdout + r.stderr


def test_uninstall_never_deletes_shared_ollama_models(tmp_path):
    app, shared, local = _app(tmp_path), tmp_path / "shared-models", tmp_path / "local"
    (shared / "blobs").mkdir(parents=True)
    (local / "BuddyAI" / "models").mkdir(parents=True)
    _uninstall(app, "-RemoveModels", OLLAMA_MODELS=str(shared), LOCALAPPDATA=str(local))
    assert (shared / "blobs").exists()
    assert not (local / "BuddyAI" / "models").exists()


def test_uninstall_keeps_shortcuts_of_another_install(tmp_path):
    app, roaming = _app(tmp_path), tmp_path / "roaming"
    menu = roaming / "Microsoft/Windows/Start Menu/Programs"
    menu.mkdir(parents=True)
    make = ("$w=New-Object -ComObject WScript.Shell;foreach($p in @(@('Buddy.lnk',$env:MINE),@('Buddy AI.lnk',$env:OTHER))){"
            "$s=$w.CreateShortcut((Join-Path $env:MENU $p[0]));$s.TargetPath=(Join-Path $p[1] 'BuddyAI.exe');$s.Save()}")
    subprocess.run([str(POWERSHELL), "-NoProfile", "-Command", make], check=True,
                   env={**os.environ, "MENU": str(menu), "MINE": str(app), "OTHER": str(tmp_path / "BuddyAI-other")})
    assert len(list(menu.glob("*.lnk"))) == 2
    _uninstall(app, APPDATA=str(roaming))
    assert [p.name for p in menu.glob("*.lnk")] == ["Buddy AI.lnk"]


def test_uninstall_restores_ollama_settings_it_changed(tmp_path):
    import json
    import winreg

    app = _app(tmp_path)
    names = {"OLLAMA_BUDDYTEST_RESTORE": "ours", "OLLAMA_BUDDYTEST_CHANGED": "edited-by-user", "OLLAMA_BUDDYTEST_NEW": "ours",
             "LLAMA_ARG_BUDDYTEST": "ours"}
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment", 0, winreg.KEY_ALL_ACCESS) as key:
        def read(name):
            try:
                return winreg.QueryValueEx(key, name)[0]
            except FileNotFoundError:
                return None
        try:
            for name, value in names.items():
                winreg.SetValueEx(key, name, 0, winreg.REG_SZ, value)
            (app / "data/install-state.json").write_text(json.dumps({
                "previous": {"OLLAMA_BUDDYTEST_RESTORE": "before", "OLLAMA_BUDDYTEST_CHANGED": "before", "OLLAMA_BUDDYTEST_NEW": None,
                             "LLAMA_ARG_BUDDYTEST": None},
                "applied": {**{n: "ours" for n in names}, "PATH": "ours"}}), encoding="utf-8-sig")
            _uninstall(app)
            assert read("OLLAMA_BUDDYTEST_RESTORE") == "before"
            assert read("OLLAMA_BUDDYTEST_CHANGED") == "edited-by-user"
            assert read("OLLAMA_BUDDYTEST_NEW") is None
            assert read("LLAMA_ARG_BUDDYTEST") is None
        finally:
            for name in names:
                if read(name) is not None:
                    winreg.DeleteValue(key, name)


def test_uninstall_stops_buddy_but_not_a_neighbouring_folder(tmp_path):
    app, neighbour = _app(tmp_path), tmp_path / "BuddyAI_legacy"
    neighbour.mkdir()
    ping = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32/PING.EXE"
    running = []
    try:
        for folder in (app, neighbour):
            exe = shutil.copy(ping, folder / "stand-in.exe")
            running.append(subprocess.Popen([str(exe), "-n", "60", "127.0.0.1"], stdout=subprocess.DEVNULL))
        _uninstall(app)
        assert running[0].wait(timeout=5) is not None
        assert running[1].poll() is None
    finally:
        for p in running:
            p.kill()
            p.wait()


def test_installer_lets_setup_follow_uv_folder_links():
    # Without this, setup started by the installer cannot open uv's Python: "untrusted mount point (os error 448)".
    lines = (ROOT / "installer/BuddySetup.iss").read_text(encoding="utf-8").splitlines()
    # 32-bit PowerShell cannot see nvidia-smi, so graphics cards went unnoticed.
    assert sum(line.startswith('Filename: "{sysnative}') for line in lines) == 2
    assert "RedirectionGuard=no" in lines and "PrivilegesRequired=lowest" in lines
