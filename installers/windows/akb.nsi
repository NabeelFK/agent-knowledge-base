Unicode true
RequestExecutionLevel user
SetCompressor zlib

!include "MUI2.nsh"
!include "LogicLib.nsh"
!include "x64.nsh"
!include "${MANIFEST}"

!ifndef PRODUCT
  !define PRODUCT "AKB"
!endif
!define UNINSTALL_KEY "Software\Microsoft\Windows\CurrentVersion\Uninstall\${PRODUCT}"

Name "${PRODUCT}"
OutFile "${OUTPUT}"
InstallDir "$LOCALAPPDATA\Programs\${PRODUCT}"
InstallDirRegKey HKCU "${UNINSTALL_KEY}" "InstallLocation"
VIAddVersionKey "LegalCopyright" "Copyright (c) 2026 Nabeel Furqan"
VIProductVersion "${WINDOWS_VERSION}"
VIAddVersionKey "ProductName" "AKB"
VIAddVersionKey "FileDescription" "AKB Windows Installer"
VIAddVersionKey "FileVersion" "${VERSION}"

!define MUI_ICON "${ICON}"
!define MUI_UNICON "${ICON}"
!define MUI_HEADERIMAGE
!define MUI_HEADERIMAGE_RIGHT
!define MUI_HEADERIMAGE_BITMAP "${__FILEDIR__}/branding/header.bmp"
!define MUI_HEADERIMAGE_BITMAP_STRETCH AspectFitHeight
!define MUI_WELCOMEFINISHPAGE_BITMAP "${__FILEDIR__}/branding/wizard.bmp"
!define MUI_WELCOMEFINISHPAGE_BITMAP_STRETCH AspectFitHeight
!define MUI_BGCOLOR "FFFFFF"
!define MUI_TEXTCOLOR "111827"
!define MUI_ABORTWARNING
!define MUI_FINISHPAGE_RUN
!define MUI_FINISHPAGE_RUN_FUNCTION OpenSetup
!define MUI_FINISHPAGE_RUN_TEXT "Open AKB Setup"

!define MUI_WELCOMEPAGE_TITLE "Install AKB"
!define MUI_WELCOMEPAGE_TEXT "Install AKB for your Windows account.$\r$\n$\r$\nAKB Setup opens after installation. There you choose where to keep your knowledge and which tools to connect."
!insertmacro MUI_PAGE_WELCOME
!define MUI_PAGE_HEADER_TEXT "Application location"
!define MUI_PAGE_HEADER_SUBTEXT "Choose the folder for the AKB application."
!define MUI_DIRECTORYPAGE_TEXT_TOP "Setup installs the application here. You will choose a separate folder for your knowledge when you open AKB Setup."
!define MUI_PAGE_CUSTOMFUNCTION_LEAVE CheckDirectory
!insertmacro MUI_PAGE_DIRECTORY
!define MUI_PAGE_HEADER_TEXT "Installing AKB"
!define MUI_PAGE_HEADER_SUBTEXT "Copying the application and adding its Start Menu shortcuts."
!insertmacro MUI_PAGE_INSTFILES
!define MUI_FINISHPAGE_TITLE "AKB is installed"
!define MUI_FINISHPAGE_TEXT "Open AKB Setup to choose a workspace, set up processing, and connect the tools you use. You can also open AKB Setup later from the Start Menu."
!insertmacro MUI_PAGE_FINISH
!insertmacro MUI_UNPAGE_CONFIRM
!insertmacro MUI_UNPAGE_INSTFILES
!insertmacro MUI_LANGUAGE "English"

Function .onInit
  ${IfNot} ${RunningX64}
    MessageBox MB_ICONSTOP "This AKB installer requires 64-bit Windows." /SD IDOK
    Abort
  ${EndIf}
FunctionEnd

Function OpenSetup
  Exec '"$INSTDIR\payload\gui\AKB.Setup.exe" --config "$LOCALAPPDATA\${PRODUCT}\config.toml"'
FunctionEnd

Function CheckDirectory
  ReadRegStr $0 HKCU "${UNINSTALL_KEY}" "InstallLocation"
  ${If} $0 != ""
  ${AndIf} $0 != $INSTDIR
    MessageBox MB_ICONSTOP "Repair or upgrade AKB in its existing installation folder: $0." /SD IDOK
    SetErrorLevel 2
    Abort
  ${EndIf}
  ${If} ${FileExists} "$INSTDIR\Uninstall.exe"
  ${AndIf} $0 != $INSTDIR
    MessageBox MB_ICONSTOP "This folder already has an uninstaller. Choose an unused folder." /SD IDOK
    SetErrorLevel 2
    Abort
  ${EndIf}
  ${If} ${FileExists} "$INSTDIR\payload\*.*"
  ${AndIfNot} ${FileExists} "$INSTDIR\payload\akb-install.marker"
    MessageBox MB_ICONSTOP "This folder contains another application. Choose an unused folder." /SD IDOK
    Abort
  ${EndIf}
  ${If} ${FileExists} "$INSTDIR\app\Scripts\akb.exe"
    MessageBox MB_ICONSTOP "This folder already has a separately managed AKB installation. Choose another location." /SD IDOK
    Abort
  ${EndIf}
  ; An update that ran while AKB was open can leave files that were in use. Retire them now.
  ${If} ${FileExists} "$INSTDIR\previous\owned-files.json"
  ${AndIf} ${FileExists} "$INSTDIR\payload\akb-install.marker"
  ${AndIfNot} ${FileExists} "$INSTDIR\incoming\*.*"
    nsExec::Exec '"$INSTDIR\payload\runtime\python.exe" -I -B "$INSTDIR\payload\retire_payload.py" "$INSTDIR"'
    Pop $1
  ${EndIf}
  ${If} ${FileExists} "$INSTDIR\incoming\*.*"
  ${OrIf} ${FileExists} "$INSTDIR\previous\*.*"
    MessageBox MB_ICONSTOP "A previous install needs attention. Keep this folder and choose repair after reviewing its incoming and previous folders." /SD IDOK
    Abort
  ${EndIf}
FunctionEnd

Section "AKB"
  Call CheckDirectory
  SetOutPath "$INSTDIR\incoming"
  SetOverwrite off
  File /r "${PAYLOAD}\*"
  SetOutPath "$INSTDIR"
  ClearErrors
  ${If} ${FileExists} "$INSTDIR\payload\akb-install.marker"
    ; Windows can rename the folder of a running program, which would lose files that it needs.
    nsExec::ExecToStack /TIMEOUT=15000 '"$INSTDIR\incoming\runtime\python.exe" -I -B "$INSTDIR\incoming\lock_owners.py" "$INSTDIR\payload"'
    Pop $2
    Pop $3
    ${If} $2 == 0
    ${AndIf} $3 != ""
      !insertmacro RemovePayload "$INSTDIR\incoming"
      MessageBox MB_ICONSTOP "AKB is still in use, so nothing was changed.$\r$\n$3$\r$\nClose AKB Setup and the tray, stop the monitor, and disconnect AKB MCP sessions in your coding apps. Then run this installer again." /SD IDOK
      SetErrorLevel 2
      Abort
    ${EndIf}
    ; Capture GetLastError immediately, before cleanup can overwrite it.
    System::Call 'kernel32::MoveFileW(w "$INSTDIR\payload", w "$INSTDIR\previous") i.r0 ?e'
    Pop $1
    ${If} $0 = 0
      nsExec::ExecToStack /TIMEOUT=5000 '"$INSTDIR\incoming\runtime\python.exe" -I -B "$INSTDIR\incoming\lock_owners.py" "$INSTDIR\payload"'
      Pop $2
      Pop $3
      ${If} $2 != 0
        StrCpy $3 ""
      ${EndIf}
      !insertmacro RemovePayload "$INSTDIR\incoming"
      MessageBox MB_ICONSTOP "Windows could not rename the installed AKB folder (error $1).$\r$\n$3$\r$\nClose AKB Setup and the tray, stop the monitor, and disconnect AKB MCP sessions in your coding apps. Then run this installer again. If this persists, check folder permissions." /SD IDOK
      Abort
    ${EndIf}
  ${EndIf}
  ClearErrors
  Rename "$INSTDIR\incoming" "$INSTDIR\payload"
  ${If} ${Errors}
    Rename "$INSTDIR\previous" "$INSTDIR\payload"
    !insertmacro RemovePayload "$INSTDIR\incoming"
    MessageBox MB_ICONSTOP "AKB could not switch to the new files." /SD IDOK
    Abort
  ${EndIf}
  ${If} ${FileExists} "$INSTDIR\previous\owned-files.json"
    ExecWait '"$INSTDIR\payload\runtime\python.exe" "$INSTDIR\payload\retire_payload.py" "$INSTDIR"' $1
    ${If} $1 != 0
      DetailPrint "The previous application files could not be retired. They remain in the previous folder."
    ${EndIf}
  ${Else}
    !insertmacro RemovePayload "$INSTDIR\previous"
  ${EndIf}
  CreateDirectory "$LOCALAPPDATA\${PRODUCT}"
  CreateDirectory "$SMPROGRAMS\${PRODUCT}"
  CreateShortCut "$SMPROGRAMS\${PRODUCT}\AKB Setup.lnk" "$INSTDIR\payload\gui\AKB.Setup.exe" '--config "$LOCALAPPDATA\${PRODUCT}\config.toml"'
  CreateShortCut "$SMPROGRAMS\${PRODUCT}\Import saved videos.lnk" "$INSTDIR\payload\gui\AKB.Setup.exe" '--config "$LOCALAPPDATA\${PRODUCT}\config.toml" --import'
  CreateShortCut "$SMPROGRAMS\${PRODUCT}\AKB Tray.lnk" "$INSTDIR\payload\runtime\pythonw.exe" '-m akb --config "$LOCALAPPDATA\${PRODUCT}\config.toml" tray' "$INSTDIR\payload\akb-icon.ico"
  WriteUninstaller "$INSTDIR\Uninstall.exe"
  WriteRegStr HKCU "${UNINSTALL_KEY}" "DisplayName" "${PRODUCT}"
  WriteRegStr HKCU "${UNINSTALL_KEY}" "DisplayVersion" "${VERSION}"
  WriteRegStr HKCU "${UNINSTALL_KEY}" "DisplayIcon" "$INSTDIR\payload\akb-icon.ico"
  WriteRegStr HKCU "${UNINSTALL_KEY}" "InstallLocation" "$INSTDIR"
  WriteRegStr HKCU "${UNINSTALL_KEY}" "UninstallString" '"$INSTDIR\Uninstall.exe"'
  WriteRegDWORD HKCU "${UNINSTALL_KEY}" "NoModify" 1
SectionEnd

Section "Uninstall"
  !insertmacro RemovePayload "$INSTDIR\payload"
  !insertmacro RemovePayload "$INSTDIR\incoming"
  !insertmacro RemovePayload "$INSTDIR\previous"
  Delete "$SMPROGRAMS\${PRODUCT}\AKB Setup.lnk"
  Delete "$SMPROGRAMS\${PRODUCT}\Import saved videos.lnk"
  Delete "$SMPROGRAMS\${PRODUCT}\AKB Tray.lnk"
  RMDir "$SMPROGRAMS\${PRODUCT}"
  DeleteRegKey HKCU "${UNINSTALL_KEY}"
  Delete "$INSTDIR\Uninstall.exe"
  RMDir "$INSTDIR"
SectionEnd
