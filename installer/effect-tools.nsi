Unicode true

!define APPNAME "effect-tools"
!ifndef APPVERSION
  !define APPVERSION "0.1.0"
!endif
!define PUBLISHER "STYTY"

Name "${APPNAME}"
OutFile "output\effect-tools-setup.exe"
InstallDir "$PROGRAMFILES64\effect-tools"
InstallDirRegKey HKLM "Software\${PUBLISHER}\${APPNAME}" "InstallDir"
RequestExecutionLevel admin
SetCompressor /SOLID lzma

!include "MUI2.nsh"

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
