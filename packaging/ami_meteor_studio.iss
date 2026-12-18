; Inno Setup 6 script for AMI Meteor Studio. Compile with packaging\build_windows.ps1
; (passes /DAppVersion=<version from pyproject.toml>) or: ISCC /DAppVersion=0.1.0 packaging\ami_meteor_studio.iss
; Run after PyInstaller: expects dist\AMI Meteor Studio\ ; writes dist\AMI-Meteor-Studio-<version>-Setup.exe

#ifndef AppVersion
  #define AppVersion "0.1.0"
#endif
#define AppName "AMI Meteor Studio"
#define AppExe "AMI Meteor Studio.exe"

[Setup]
; Fixed AppId: never change it, it lets upgrades replace the previous install and the uninstaller find it.
AppId={{6F0D2E4A-5B7C-4C1E-9A38-AD1E7E5C0B42}
AppName={#AppName}
AppVersion={#AppVersion}
AppVerName={#AppName} {#AppVersion}
AppPublisher=AMI
DefaultDirName={autopf}\{#AppName}
DefaultGroupName={#AppName}
DisableProgramGroupPage=yes
; per-user install by default (no admin); the user can still choose "all users" in the dialog
PrivilegesRequired=lowest
PrivilegesRequiredOverridesAllowed=dialog
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
OutputDir=..\dist
OutputBaseFilename=AMI-Meteor-Studio-{#AppVersion}-Setup
SetupIconFile=AppIcon.ico
UninstallDisplayIcon={app}\{#AppExe}
UninstallDisplayName={#AppName}
Compression=lzma2/max
SolidCompression=yes
WizardStyle=modern
CloseApplications=yes

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "Create a &desktop shortcut"; GroupDescription: "Additional shortcuts:"; Flags: unchecked

[Files]
Source: "..\dist\AMI Meteor Studio\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{autoprograms}\{#AppName}"; Filename: "{app}\{#AppExe}"
Name: "{autodesktop}\{#AppName}"; Filename: "{app}\{#AppExe}"; Tasks: desktopicon

[Run]
Filename: "{app}\{#AppExe}"; Description: "Launch {#AppName}"; Flags: nowait postinstall skipifsilent

; Settings (%APPDATA%\AMI Meteor Studio) and the cache (%LOCALAPPDATA%\AMI Meteor Studio) are user data and are kept on uninstall.
