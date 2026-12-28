; Inno Setup script for the bFlipper installer.
;
;   iscc /DAppVersion=0.2.0 packaging\windows\bflipper.iss
;
; Expects PyInstaller's one-directory bundle in dist\bFlipper.
;
; Setup and Uninstall never touch the user's data. Settings, the key archive, downloads and
; logs live in the user's application data folders, outside the program folder, and stay
; when bFlipper is removed.
;
; Extra command-line switches, used when bFlipper updates itself:
;   /WAITAPP=<seconds>  how long to wait for a running bFlipper to quit (default 20)
;   /RELAUNCH=1         start bFlipper again after a silent install
;
; A running bFlipper is asked to quit with "bFlipper.exe --quit", which ends with 0 when it
; has quit, 2 when it is busy (a firmware update, for example) and 1 when it gave no answer.
; On 2, Setup and Uninstall end and say that bFlipper is busy; they never advise to end a
; bFlipper that just refused to be closed.
; bflipper-cli.exe, the command line, holds the same mutex while a command runs and cannot be
; asked: Setup waits for a short command, and says that bFlipper is running during a long one.
; After the install bFlipper is started with "--after-update", which makes it wait for Setup
; to end instead of refusing to start while Setup runs.

#if VER < EncodeVer(6,3,0)
  #error This script needs Inno Setup 6.3 or newer.
#endif

#ifndef AppVersion
  #define AppVersion "0.0.0"
#endif

#define AppName "bFlipper"
#define AppPublisher "Cir0cuit"
#define AppURL "https://github.com/Cir0cuit/bFlipper"
#define AppExe "bFlipper.exe"
; These tie an installed bFlipper to its updates and to the running program
; (src/bflipper/core/runtime.py holds the same values). Never change them.
#define AppGuid "{EB75A5BB-5328-40CD-AB3E-CC7B1250BB41}"
#define AppMutexName "Cir0cuit.bFlipper.Running"
#define SetupMutexName "Cir0cuit.bFlipper.Setup"
#define AppModelId "Cir0cuit.bFlipper"

[Setup]
AppId={{#AppGuid}
AppName={#AppName}
AppVersion={#AppVersion}
AppVerName={#AppName} {#AppVersion}
AppPublisher={#AppPublisher}
AppPublisherURL={#AppURL}
AppSupportURL={#AppURL}/issues
AppUpdatesURL={#AppURL}/releases
VersionInfoVersion={#AppVersion}
DefaultDirName={autopf}\{#AppName}
DefaultGroupName={#AppName}
DisableProgramGroupPage=yes
LicenseFile=..\..\LICENSE
OutputDir=..\..\dist\installer
OutputBaseFilename=bFlipper-{#AppVersion}-windows-setup
SetupIconFile=..\icons\bflipper.ico
UninstallDisplayIcon={app}\{#AppExe}
Compression=lzma2/max
SolidCompression=yes
WizardStyle=modern
; Per user only: no administrator rights and no UAC prompt, also when bFlipper updates itself.
PrivilegesRequired=lowest
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
MinVersion=10.0
; An installed bFlipper holds this mutex while it runs, also when only its icon in the
; notification area shows. Setup and Uninstall refuse to continue while it exists, so program
; files are never half replaced. The name is local to the user's session: another user's
; bFlipper is another installation.
AppMutex={#AppMutexName}
; Setup holds this one while it runs; bFlipper does not start during an install.
SetupMutex={#SetupMutexName}
; bFlipper is closed by asking it (see [Code]), not by the Restart Manager, which would end
; it in the middle of whatever it is doing.
CloseApplications=no
RestartApplications=no
; No Cancel button and no close box while files are being installed. An upgrade first removes
; the old program files (see [InstallDelete]); the rollback after a cancel would not bring
; them back, and bFlipper would be left without them. This also covers the update that
; bFlipper starts with /SILENT, which shows the progress window.
AllowCancelDuringInstall=no
; Uninstall removes the link and key file handler; tell Explorer.
ChangesAssociations=yes

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Messages]
SetupAppRunningError=%1 is still running. It may be hidden in the notification area: right-click its icon there and choose Quit. If there is no icon, end bFlipper.exe in Task Manager. A bflipper-cli command that runs counts as well: wait until it has finished.%n%nThen click OK to continue, or Cancel to exit.
UninstallAppRunningError=%1 is still running. It may be hidden in the notification area: right-click its icon there and choose Quit. If there is no icon, end bFlipper.exe in Task Manager. A bflipper-cli command that runs counts as well: wait until it has finished.%n%nThen click OK to continue, or Cancel to exit.

[Tasks]
Name: "desktopicon"; Description: "Create a &desktop shortcut"; GroupDescription: "Shortcuts:"

[InstallDelete]
; The program files of the version being replaced. A module or Qt plugin that the new version
; no longer ships must not stay behind. No user data lives here. The check keeps Setup from
; deleting a folder of that name that belongs to something else.
Type: filesandordirs; Name: "{app}\_internal"; Check: UpgradesBFlipper

[Files]
Source: "..\..\dist\bFlipper\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{autoprograms}\{#AppName}"; Filename: "{app}\{#AppExe}"; AppUserModelID: "{#AppModelId}"
Name: "{autodesktop}\{#AppName}"; Filename: "{app}\{#AppExe}"; AppUserModelID: "{#AppModelId}"; Tasks: desktopicon

[Run]
Filename: "{app}\{#AppExe}"; Parameters: "--after-update"; Description: "Start {#AppName}"; Flags: nowait postinstall skipifsilent
Filename: "{app}\{#AppExe}"; Parameters: "--after-update"; Flags: nowait skipifnotsilent; Check: RelaunchRequested

; There is deliberately no section that deletes files at uninstall: nothing outside the
; program folder is removed, and the program folder holds only what [Files] put there.

[Code]
const
  UninstallKey = 'Software\Microsoft\Windows\CurrentVersion\Uninstall\{#AppGuid}_is1';
  ClassesKey = 'Software\Classes';
  ProgId = 'bFlipper.Key';

function AppRunning(): Boolean;
begin
  Result := CheckForMutexes('{#AppMutexName}');
end;

// The bFlipper.exe of the installed copy, or '' when there is none.
function InstalledExe(): String;
var
  Dir: String;
begin
  Result := '';
  if RegQueryStringValue(HKEY_CURRENT_USER, UninstallKey, 'Inno Setup: App Path', Dir) then
    if FileExists(AddBackslash(Dir) + '{#AppExe}') then
      Result := AddBackslash(Dir) + '{#AppExe}';
end;

// Returns the exit code of "bFlipper.exe --quit": 0 gone, 2 busy, 1 other; -1 when nothing
// could be asked. The helper has ended when this returns, so it holds no program file open.
function AskAppToQuit(): Integer;
var
  Exe: String;
  Code: Integer;
begin
  Result := -1;
  Exe := InstalledExe();
  if Exe = '' then
    Exit; // no installed copy to ask: the mutex check of Setup or Uninstall takes over
  if Exec(Exe, '--quit', '', SW_HIDE, ewWaitUntilTerminated, Code) then
    Result := Code;
end;

// Used by Setup and by Uninstall: ask a running bFlipper to quit (its window may be hidden)
// and give it time to end. Returns the answer of AskAppToQuit, or 0 when bFlipper does not run.
function CloseRunningApp(Seconds: Integer): Integer;
var
  Ticks: Integer;
begin
  Result := 0;
  if not AppRunning() then
    Exit;
  Result := AskAppToQuit();
  if Result <> 0 then
    Exit; // busy or unreachable: do not wait in silence
  Ticks := 0;
  while AppRunning() and (Ticks < Seconds * 4) do
  begin
    Sleep(250);
    Ticks := Ticks + 1;
  end;
end;

// What Setup and Uninstall say when bFlipper answered that it is busy. Again names what to
// repeat later. The text of the built-in "still running" check (see [Messages]) would tell
// the user to end bFlipper, which is what bFlipper just refused for a good reason.
function BusyText(const Again: String): String;
begin
  Result := '{#AppName} is busy (it may be updating your Flipper) and was not closed.'
    + #13#10#13#10 + 'Wait until it has finished, then ' + Again + '.';
end;

// True when the installed copy is newer than this Setup; Installed gets its version.
function InstalledIsNewer(var Installed: String): Boolean;
var
  Old, Offered: Int64;
begin
  Result := False;
  Installed := '';
  if not RegQueryStringValue(HKEY_CURRENT_USER, UninstallKey, 'DisplayVersion', Installed) then
    Exit;
  if StrToVersion(Installed, Old) then
    if StrToVersion('{#AppVersion}', Offered) then
      Result := ComparePackedVersion(Old, Offered) > 0;
end;

function InitializeSetup(): Boolean;
var
  Installed: String;
begin
  Result := True;

  // A second Setup: say so here, because the built-in check would show the "is running"
  // text above, which is about bFlipper.
  if CheckForMutexes('{#SetupMutexName}') then
  begin
    Log('Another {#AppName} Setup is running.');
    if not WizardSilent() then
      MsgBox('{#AppName} Setup is already running.', mbError, MB_OK);
    Result := False;
    Exit;
  end;

  // An older Setup over a newer bFlipper: never without the user saying so.
  if InstalledIsNewer(Installed) then
  begin
    Log('{#AppName} ' + Installed + ' is installed, this Setup holds {#AppVersion}.');
    if WizardSilent() then
    begin
      Result := False;
      Exit;
    end;
    if MsgBox('{#AppName} ' + Installed + ' is installed, and this Setup holds the older version {#AppVersion}.'
      + #13#10#13#10 + 'Install the older version anyway?', mbConfirmation, MB_YESNO or MB_DEFBUTTON2) <> IDYES then
    begin
      Result := False;
      Exit;
    end;
  end;

  if AppRunning() then
  begin
    if not WizardSilent() then
      if MsgBox('{#AppName} is running. Setup closes it to continue.', mbConfirmation, MB_OKCANCEL) <> IDOK then
      begin
        Result := False;
        Exit;
      end;
    // When bFlipper answers that it is busy, Setup ends here. A silent run is an update that
    // bFlipper started: the updater sees that nothing was installed. A run by hand is told
    // to wait.
    if CloseRunningApp(StrToIntDef(ExpandConstant('{param:WAITAPP|20}'), 20)) = 2 then
    begin
      Log('{#AppName} is busy and did not quit.');
      if not WizardSilent() then
        MsgBox(BusyText('run Setup again'), mbError, MB_OK);
      Result := False;
    end;
  end;
  // Still running without having answered? Setup's own mutex check now asks the user to
  // close it.
end;

function RelaunchRequested(): Boolean;
begin
  Result := ExpandConstant('{param:RELAUNCH|0}') = '1';
end;

// True when the chosen folder already holds a bFlipper, so its program files may be replaced.
function UpgradesBFlipper(): Boolean;
begin
  Result := FileExists(AddBackslash(ExpandConstant('{app}')) + '{#AppExe}');
end;

// bFlipper registers itself for flipperkey: links and key files at run time, per user
// (Archive, "Open flipperkey: links and key files with bFlipper"). Remove that registration
// when it points at this installation, and only then: the command must name this folder's
// bFlipper.exe in full, not a folder whose name merely starts the same way.
function PointsHere(const Key: String): Boolean;
var
  Command: String;
begin
  Result := False;
  if RegQueryStringValue(HKEY_CURRENT_USER, Key + '\shell\open\command', '', Command) then
    Result := Pos('"' + Lowercase(AddBackslash(ExpandConstant('{app}'))) + 'bflipper.exe"', Lowercase(Command)) > 0;
end;

procedure RemoveLinkHandler();
begin
  if PointsHere(ClassesKey + '\flipperkey') then
    RegDeleteKeyIncludingSubkeys(HKEY_CURRENT_USER, ClassesKey + '\flipperkey');
  if PointsHere(ClassesKey + '\' + ProgId) then
  begin
    RegDeleteKeyIncludingSubkeys(HKEY_CURRENT_USER, ClassesKey + '\' + ProgId);
    RegDeleteValue(HKEY_CURRENT_USER, ClassesKey + '\.sub\OpenWithProgids', ProgId);
    RegDeleteValue(HKEY_CURRENT_USER, ClassesKey + '\.rfid\OpenWithProgids', ProgId);
    RegDeleteValue(HKEY_CURRENT_USER, ClassesKey + '\.nfc\OpenWithProgids', ProgId);
    RegDeleteValue(HKEY_CURRENT_USER, ClassesKey + '\.ir\OpenWithProgids', ProgId);
    RegDeleteValue(HKEY_CURRENT_USER, ClassesKey + '\.ibtn\OpenWithProgids', ProgId);
  end;
end;

// The only cleanup at uninstall. usAppMutexCheck comes after the user confirmed and just
// before Uninstall's own check for a running bFlipper. A busy bFlipper ends the uninstall
// (Abort leaves Uninstall when it is called in this step); nothing was removed yet.
procedure CurUninstallStepChanged(CurUninstallStep: TUninstallStep);
begin
  if CurUninstallStep = usAppMutexCheck then
    if CloseRunningApp(20) = 2 then
    begin
      Log('{#AppName} is busy and did not quit.');
      if not UninstallSilent() then
        MsgBox(BusyText('uninstall again'), mbError, MB_OK);
      Abort;
    end;
  if CurUninstallStep = usUninstall then
    RemoveLinkHandler();
end;
