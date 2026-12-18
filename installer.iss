; Instalador de TakeMyNotes (Inno Setup 6). Lo compila build.bat después del .exe:
;   ISCC installer.iss   ->   dist\TakeMyNotes-Setup-<versión>.exe
;
; Instala POR USUARIO en %LOCALAPPDATA%\Programs\TakeMyNotes, sin pedir admin. No es por
; comodidad: la app guarda notas\ y settings.json junto al .exe (BASE en takemynotes.py), y en
; Program Files no podría escribirlos.

#define AppName "TakeMyNotes"
; la versión la pone build.bat (/DAppVersion=) desde VERSION de takemynotes.py
#ifndef AppVersion
  #define AppVersion "dev"
#endif
#define AppExe "TakeMyNotes.exe"

[Setup]
; El AppId identifica la app entre versiones: no cambiarlo nunca, o se instala otra al lado.
AppId={{43E6774D-9FD2-4405-9C02-A72AF7587592}
AppName={#AppName}
AppVersion={#AppVersion}
AppVerName={#AppName} {#AppVersion}
DefaultDirName={localappdata}\Programs\{#AppName}
DefaultGroupName={#AppName}
DisableProgramGroupPage=yes
PrivilegesRequired=lowest
OutputDir=dist
OutputBaseFilename={#AppName}-Setup-{#AppVersion}
Compression=lzma2
SolidCompression=yes
WizardStyle=modern
UninstallDisplayIcon={app}\{#AppExe}
SetupIconFile=ui\icon.ico
UninstallDisplayName={#AppName}
; Windows 10 1809 o posterior, 64 bits: WebView2 y el OCR de Windows lo necesitan
MinVersion=10.0.17763
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
; la app se cierra sola con --quit (ver [Code]); el Restart Manager no sabe preguntarle al widget
; si está grabando
CloseApplications=no

[Languages]
Name: "spanish"; MessagesFile: "compiler:Languages\Spanish.isl"

[Tasks]
Name: "desktopicon"; Description: "Crear un acceso en el escritorio"; Flags: unchecked
Name: "startup"; Description: "Abrir el widget al iniciar Windows"; Flags: unchecked

[Files]
; la app en una carpeta (--onedir): el .exe y su _internal
Source: "dist\TakeMyNotes\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Dirs]
; los datos del usuario: se crean acá y el desinstalador NO los borra
Name: "{app}\notas"; Flags: uninsneveruninstall

[Icons]
; La carpeta del menú Inicio. Cada acceso es el mismo .exe con otro argumento (ver el final de
; takemynotes.py); si esa parte ya está abierta, la trae al frente en vez de abrir otra.
Name: "{group}\{#AppName}"; Filename: "{app}\{#AppExe}"; \
  Comment: "Mostrar el widget de grabación"
Name: "{group}\Sesiones"; Filename: "{app}\{#AppExe}"; Parameters: "--window"; \
  Comment: "Abrir la ventana con las reuniones grabadas"
Name: "{group}\Configuración"; Filename: "{app}\{#AppExe}"; Parameters: "--settings"; \
  Comment: "API keys, tema, prueba de audio"
Name: "{group}\Cerrar {#AppName}"; Filename: "{app}\{#AppExe}"; Parameters: "--quit"; \
  Comment: "Cierra el widget y la ventana (pregunta si estás grabando)"
Name: "{group}\Carpeta de notas"; Filename: "{app}\notas"; \
  Comment: "Transcripciones, audio y capturas en disco"
Name: "{group}\Desinstalar {#AppName}"; Filename: "{uninstallexe}"
Name: "{autodesktop}\{#AppName}"; Filename: "{app}\{#AppExe}"; Tasks: desktopicon
Name: "{userstartup}\{#AppName}"; Filename: "{app}\{#AppExe}"; Tasks: startup

[Run]
Filename: "{app}\{#AppExe}"; Description: "Abrir {#AppName}"; Flags: nowait postinstall skipifsilent

[UninstallRun]
; cerrarla antes de borrar el .exe: si no, queda en uso y el desinstalador no lo puede quitar
Filename: "{app}\{#AppExe}"; Parameters: "--quit"; RunOnceId: "CerrarApp"; \
  Flags: waituntilterminated skipifdoesntexist

[Code]
// La ventana de notas usa WebView2 (Edge). Windows 11 lo trae; Windows 10 puede no tenerlo, y
// sin él la ventana no abre (17/12: el instalador «no se instaló bien» en otra PC).
function WebView2Instalado(): Boolean;
var V: String;
begin
  Result :=
    RegQueryStringValue(HKLM, 'SOFTWARE\WOW6432Node\Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}', 'pv', V) or
    RegQueryStringValue(HKCU, 'Software\Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}', 'pv', V);
  Result := Result and (V <> '') and (V <> '0.0.0.0');
end;

procedure CurStepChanged(CurStep: TSetupStep);
var Code: Integer;
begin
  if (CurStep = ssPostInstall) and not WebView2Instalado() then
    if SuppressibleMsgBox('Falta Microsoft Edge WebView2, que usa la ventana de notas.' + #13#10 +
              '¿Abrir la página de descarga? (el widget funciona igual sin él)',
              mbConfirmation, MB_YESNO, IDNO) = IDYES then
      ShellExec('open', 'https://go.microsoft.com/fwlink/p/?LinkId=2124703', '', '',
                SW_SHOWNORMAL, ewNoWait, Code);
end;

// Al actualizar: cerrar la versión que está corriendo antes de reemplazar el .exe.
function PrepareToInstall(var NeedsRestart: Boolean): String;
var
  Code: Integer;
  Exe: String;
begin
  Result := '';
  Exe := ExpandConstant('{app}\{#AppExe}');
  // la 1.0006 y anteriores devuelven 0 siempre; desde la 1.0007, 1 si siguen abiertas
  if FileExists(Exe) and Exec(Exe, '--quit', '', SW_HIDE, ewWaitUntilTerminated, Code)
     and (Code <> 0) then
    Result := 'TakeMyNotes sigue abierto (¿grabando o transcribiendo?). Ciérralo y vuelve a intentar.';
end;
