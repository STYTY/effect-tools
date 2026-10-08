Unicode true

!define APPNAME "effect-tools"
!ifndef APPVERSION
  !define APPVERSION "0.1.0"
!endif
!define PUBLISHER "STYTY"

Name "${APPNAME}"
; Two builds share this script. Without BUNDLEMODEL the installer stays small and the semantic
; model is fetched on first use; with it the ONNX model ships inside the payload so the
; knowledge base works on a machine that has no internet access at all.
!ifdef BUNDLEMODEL
  OutFile "output\effect-tools-setup-with-model.exe"
!else
  OutFile "output\effect-tools-setup.exe"
!endif
InstallDir "$PROGRAMFILES64\effect-tools"
InstallDirRegKey HKLM "Software\${PUBLISHER}\${APPNAME}" "InstallDir"

; Elevation. "admin" makes Windows raise the UAC prompt when the installer is opened, because the
; install writes to $PROGRAMFILES64 and to HKLM. Windows identifies NSIS installers by their
; embedded manifest and asks for administrator rights; without this line the extraction later fails
; with an access-denied write to Program Files.
;
; What this does NOT do is remove the "unknown publisher" warning: that comes from the file being
; unsigned, and only an Authenticode signature changes it (see scripts/sign_artefacts.ps1).
RequestExecutionLevel admin

; Declare which Windows versions the manifest claims, and that the installer is DPI aware. Without
; ManifestSupportedOS, Windows 8.1+ reports a faked version number to the process; without
; ManifestDPIAware the window is bitmap-scaled and looks blurry at 125%/150% scaling.
ManifestSupportedOS all
ManifestDPIAware true

; Version resource. This is what the Properties dialog and the UAC prompt read, so an unsigned
; build still shows the product and vendor instead of nothing at all.
; VIProductVersion requires exactly four numeric parts, so the version is extended rather than
; hard-coded: a bumped pyproject.toml must not need a second edit here.
!define APPVER4 "${APPVERSION}.0.0.0"
!searchparse /noerrors "${APPVER4}" `` APPVER4 "${APPVERSION}.0.0.0"
VIProductVersion "${APPVERSION}.0.0.0"
VIAddVersionKey /LANG=1033 "ProductName" "${APPNAME}"
VIAddVersionKey /LANG=1033 "FileDescription" "${APPNAME} 安装程序"
VIAddVersionKey /LANG=1033 "FileVersion" "${APPVERSION}"
VIAddVersionKey /LANG=1033 "ProductVersion" "${APPVERSION}"
VIAddVersionKey /LANG=1033 "CompanyName" "${PUBLISHER}"
VIAddVersionKey /LANG=1033 "LegalCopyright" "Copyright (C) ${PUBLISHER}"
; The same standard keys have to exist for every language the installer ships, otherwise makensis
; warns 9100 and the Chinese Properties tab shows blanks.
VIAddVersionKey /LANG=2052 "ProductName" "${APPNAME}"
VIAddVersionKey /LANG=2052 "FileDescription" "${APPNAME} 安装程序"
VIAddVersionKey /LANG=2052 "FileVersion" "${APPVERSION}"
VIAddVersionKey /LANG=2052 "ProductVersion" "${APPVERSION}"
VIAddVersionKey /LANG=2052 "CompanyName" "${PUBLISHER}"
VIAddVersionKey /LANG=2052 "LegalCopyright" "Copyright (C) ${PUBLISHER}"
; LZMA solid compression is what makes the shipping installer small, and what makes it slow: on
; a 564 MB payload it costs about 95 seconds. Iterating on the UI does not need that, so a
; /DFAST build swaps in zlib and finishes in a fraction of the time. Shipping builds keep LZMA.
!ifdef FAST
  SetCompressor zlib
!else
  SetCompressor /SOLID lzma
!endif

!include "MUI2.nsh"

; Icon paths are relative to this file: build_installer.ps1 does
; Push-Location installer before calling makensis.
Icon "..\assets\icons\effect-tools.ico"
!define MUI_ICON "..\assets\icons\effect-tools.ico"
!define MUI_UNICON "..\assets\icons\effect-tools.ico"

!define MUI_ABORTWARNING
!define MUI_FINISHPAGE_RUN "$INSTDIR\effect-tools.exe"

!insertmacro MUI_PAGE_WELCOME
!insertmacro MUI_PAGE_LICENSE "..\LICENSE"
!insertmacro MUI_PAGE_DIRECTORY
!insertmacro MUI_PAGE_COMPONENTS
!insertmacro MUI_PAGE_INSTFILES
!insertmacro MUI_PAGE_FINISH

!insertmacro MUI_UNPAGE_CONFIRM
!insertmacro MUI_UNPAGE_INSTFILES
!insertmacro MUI_UNPAGE_FINISH

!insertmacro MUI_LANGUAGE "English"
!insertmacro MUI_LANGUAGE "SimpChinese"

Section "effect-tools (required)" SecMain
  SectionIn RO
  SetOutPath "$INSTDIR"
  File /r "..\release\effect-tools\*"

  WriteUninstaller "$INSTDIR\Uninstall.exe"
  WriteRegStr HKLM "Software\${PUBLISHER}\${APPNAME}" "InstallDir" "$INSTDIR"
  WriteRegStr HKLM "Software\Microsoft\Windows\CurrentVersion\Uninstall\${APPNAME}" "DisplayName" "${APPNAME}"
  WriteRegStr HKLM "Software\Microsoft\Windows\CurrentVersion\Uninstall\${APPNAME}" "DisplayVersion" "${APPVERSION}"
  WriteRegStr HKLM "Software\Microsoft\Windows\CurrentVersion\Uninstall\${APPNAME}" "Publisher" "${PUBLISHER}"
  WriteRegStr HKLM "Software\Microsoft\Windows\CurrentVersion\Uninstall\${APPNAME}" "DisplayIcon" "$INSTDIR\effect-tools.exe"
  WriteRegStr HKLM "Software\Microsoft\Windows\CurrentVersion\Uninstall\${APPNAME}" "UninstallString" '"$INSTDIR\Uninstall.exe"'

  CreateDirectory "$SMPROGRAMS\effect-tools"
  CreateShortcut "$SMPROGRAMS\effect-tools\effect-tools.lnk" "$INSTDIR\effect-tools.exe"
  CreateShortcut "$SMPROGRAMS\effect-tools\Uninstall effect-tools.lnk" "$INSTDIR\Uninstall.exe"
SectionEnd

Section /o "Desktop shortcut" SecDesktop
  CreateShortcut "$DESKTOP\effect-tools.lnk" "$INSTDIR\effect-tools.exe"
SectionEnd

Section "Uninstall"
  Delete "$DESKTOP\effect-tools.lnk"
  RMDir /r "$SMPROGRAMS\effect-tools"
  DeleteRegKey HKLM "Software\Microsoft\Windows\CurrentVersion\Uninstall\${APPNAME}"
  DeleteRegKey HKLM "Software\${PUBLISHER}\${APPNAME}"
  RMDir /r "$INSTDIR"
SectionEnd
