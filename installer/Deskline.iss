#ifndef AppVersion
  #define AppVersion "26.1.2"
#endif
#ifndef PayloadDir
  #define PayloadDir "..\dist\installer_payload\Deskline"
#endif
#ifndef OutputDir
  #define OutputDir "..\dist"
#endif

[Setup]
AppId={{B7F29E4A-8D41-4C5E-9A2B-6E1F83D5C210}
AppName=Deskline
AppVersion={#AppVersion}
AppVerName=Deskline {#AppVersion}
VersionInfoVersion={#AppVersion}
VersionInfoProductVersion={#AppVersion}
AppPublisher=Deskline
AppPublisherURL=https://github.com/Aero99op/deskline
AppSupportURL=https://github.com/Aero99op/deskline/issues
AppUpdatesURL=https://github.com/Aero99op/deskline/releases
DefaultDirName={autopf}\Deskline
DefaultGroupName=Deskline
DisableProgramGroupPage=yes
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
PrivilegesRequired=lowest
PrivilegesRequiredOverridesAllowed=dialog
OutputDir={#OutputDir}
OutputBaseFilename=Deskline-Setup
SetupIconFile=deskline.ico
UninstallDisplayIcon={app}\Deskline.exe
Compression=lzma2/max
SolidCompression=yes
WizardStyle=modern
CloseApplications=force
RestartApplications=no
AllowNoIcons=yes

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"

[Files]
Source: "{#PayloadDir}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{autoprograms}\Deskline\Deskline"; Filename: "{app}\Deskline.exe"; IconFilename: "{app}\Deskline.exe"; Comment: "Launch Deskline Remote Desktop"
Name: "{autoprograms}\Deskline\Uninstall Deskline"; Filename: "{uninstallexe}"
Name: "{autodesktop}\Deskline"; Filename: "{app}\Deskline.exe"; IconFilename: "{app}\Deskline.exe"; Tasks: desktopicon; Comment: "Launch Deskline Remote Desktop"

[Run]
Filename: "{app}\Deskline.exe"; Description: "{cm:LaunchProgram,Deskline}"; Flags: nowait postinstall skipifsilent

[UninstallDelete]
Type: dirifempty; Name: "{app}"
