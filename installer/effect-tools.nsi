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
RequestExecutionLevel admin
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
