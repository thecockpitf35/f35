; cockpit_setup.iss — Inno Setup Installer Script for THE COCKPIT Armageddon v15.3
#define MyAppName "THE COCKPIT Armageddon"
#define MyAppVersion "15.3"
#define MyAppPublisher "The Cockpit Quantitative Systems"
#define MyAppExeName "TheCockpit.exe"

[Setup]
AppId={{8D6B4F7A-91C4-4A89-B243-15C0C4F35E15}
AppName={#MyAppName}
AppVersion={#MyAppVersion}
AppPublisher={#MyAppPublisher}
DefaultDirName={localappdata}\Programs\TheCockpit
DefaultGroupName={#MyAppName}
DisableProgramGroupPage=yes
PrivilegesRequired=lowest
OutputDir=dist_installer
OutputBaseFilename=TheCockpit_Armageddon_v15.3_Setup
SetupIconFile=assets\cockpit_badge.ico
Compression=lzma2/ultra64
SolidCompression=yes
WizardStyle=modern

[Tasks]
Name: "desktopicon"; Description: "Create a Desktop shortcut with The Cockpit F-35 Badge"; GroupDescription: "Additional shortcuts:"

[Files]
Source: "dist_desktop\TheCockpit\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Dirs]
; Provision user-writable runtime & profile directories outside OneDrive/Program Files
Name: "{localappdata}\TheCockpit\round_data"; Permissions: users-modify
Name: "{localappdata}\TheCockpit\logs"; Permissions: users-modify
Name: "{localappdata}\TheCockpit\browser_profile"; Permissions: users-modify
Name: "{localappdata}\TheCockpit\vault"; Permissions: users-modify
Name: "{localappdata}\TheCockpit\archive"; Permissions: users-modify

[Icons]
Name: "{group}\THE COCKPIT Armageddon v15.3"; Filename: "{app}\{#MyAppExeName}"; IconFilename: "{app}\assets\cockpit_badge.ico"
Name: "{autodesktop}\THE COCKPIT v15.3"; Filename: "{app}\{#MyAppExeName}"; IconFilename: "{app}\assets\cockpit_badge.ico"; Tasks: desktopicon

[Run]
Filename: "{app}\{#MyAppExeName}"; Parameters: "--setup"; Description: "Run first-time Operator Login & Vault Setup"; Flags: postinstall nowait skipifsilent
