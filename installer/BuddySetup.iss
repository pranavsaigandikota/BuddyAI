; Inno Setup script for Buddy AI (native Windows BuddySetup.exe)
; Compile with: iscc installer\BuddySetup.iss (after running scripts\build_release.ps1)

[Setup]
AppId=Buddy AI
AppName=Buddy AI
UninstallDisplayIcon={app}\assets\buddy.ico
AppVersion=1.0.0
DefaultDirName={localappdata}\BuddyAI
DefaultGroupName=Buddy AI
OutputDir=..\dist
OutputBaseFilename=BuddySetup
SetupIconFile=..\assets\buddy.ico
Compression=lzma2
SolidCompression=yes
PrivilegesRequired=lowest
WizardStyle=modern

[Files]
Source: "..\dist\BuddyAI\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{group}\Buddy AI"; Filename: "{app}\run_buddy.bat"; WorkingDir: "{app}"; IconFilename: "{app}\assets\buddy.ico"

[Run]
Filename: "powershell.exe"; Parameters: "-NoProfile -ExecutionPolicy Bypass -File ""{app}\scripts\install_buddy.ps1"""; Description: "Install Ollama, Python dependencies, and launch Buddy"; Flags: postinstall runascurrentuser
