; Inno Setup script for Buddy AI (native Windows BuddySetup.exe)
; Compile with: iscc installer\BuddySetup.iss (after running scripts\build_release.ps1)

[Setup]
AppId={{8E3C6B14-5A2F-4F4A-9B88-BUDDYAI00001}
AppName=Buddy AI
AppPublisher=Buddy AI
AppVersion=0.2.0
UninstallDisplayIcon={app}\assets\buddy.ico
UninstallDisplayName=Buddy AI
DefaultDirName={localappdata}\BuddyAI
DefaultGroupName=Buddy AI
OutputDir=..\dist
OutputBaseFilename=BuddySetup
SetupIconFile=..\assets\buddy.ico
Compression=lzma2
SolidCompression=yes
PrivilegesRequired=lowest
; Inno Setup 6.7 blocks folder links made without administrator rights, and everything setup starts inherits that.
; uv keeps its Python behind such a link, so setup failed with "untrusted mount point" (os error 448).
; The protection is for elevated installers. This one never asks for administrator rights.
#if Ver >= 0x06070000
RedirectionGuard=no
#endif
WizardStyle=modern
CloseApplications=yes

[Files]
Source: "..\dist\BuddyAI\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{group}\Buddy AI"; Filename: "{app}\BuddyAI.exe"; WorkingDir: "{app}"; IconFilename: "{app}\assets\buddy.ico"
Name: "{group}\Uninstall Buddy AI"; Filename: "{uninstallexe}"; IconFilename: "{app}\assets\buddy.ico"
Name: "{autodesktop}\Buddy AI"; Filename: "{app}\BuddyAI.exe"; WorkingDir: "{app}"; IconFilename: "{app}\assets\buddy.ico"

; {sysnative}: 32-bit PowerShell cannot see nvidia-smi, so PCs with an NVIDIA card got the settings for PCs without one.
[Run]
Filename: "{sysnative}\WindowsPowerShell\v1.0\powershell.exe"; Parameters: "-NoProfile -ExecutionPolicy Bypass -File ""{app}\scripts\install_buddy.ps1"" -NonInteractive"; Description: "Finish setting up Buddy AI and launch"; Flags: postinstall runascurrentuser

[UninstallRun]
Filename: "{sysnative}\WindowsPowerShell\v1.0\powershell.exe"; Parameters: "-NoProfile -ExecutionPolicy Bypass -File ""{app}\scripts\uninstall_buddy.ps1"" -Silent -KeepAppDir{code:RemovalFlags}"; Flags: runhidden; RunOnceId: "BuddyAICleanupVenv"

[UninstallDelete]
Type: filesandordirs; Name: "{app}\.venv"
Type: filesandordirs; Name: "{app}\logs"
Type: filesandordirs; Name: "{app}\__pycache__"
Type: filesandordirs; Name: "{app}\.pytest_cache"
Type: files; Name: "{app}\*.log"

[Code]
var
  RemoveData, RemoveModels: Boolean;

function RemovalFlags(Param: String): String;
begin
  Result := '';
  if RemoveData then Result := Result + ' -RemoveUserData';
  if RemoveModels then Result := Result + ' -RemoveModels';
end;

{ Both questions default to No, and a silent uninstall keeps everything. }
function InitializeUninstall(): Boolean;
begin
  Result := True;
  if UninstallSilent then Exit;
  RemoveData := MsgBox('Also delete your Buddy chats, memories and settings?' + #13#10 + 'Choose No to keep them for a later install.',
    mbConfirmation, MB_YESNO or MB_DEFBUTTON2) = IDYES;
  if DirExists(ExpandConstant('{localappdata}\BuddyAI\models')) then
    RemoveModels := MsgBox('Also delete the AI models Buddy downloaded?' + #13#10 + 'Other programs that use Ollama may be using them too.',
      mbConfirmation, MB_YESNO or MB_DEFBUTTON2) = IDYES;
end;
