; effect-tools 安装程序（NSIS 3.x）
;
; 由 scripts\build_installer.ps1 调用：
;     makensis /DAPPVERSION=2.0.0 effect-tools.nsi
;
; 两个构建共用这一份脚本：
;   - 默认：装到 $PROGRAMFILES64\effect-tools，写 HKLM，需要管理员；
;   - /DTESTMODE：装到 %LOCALAPPDATA%\effect-tools-test，写 HKCU，不需要提权。
;     这是给自动化验证用的：可以在不弹 UAC 的情况下跑完整个安装/卸载流程。
;
; 载荷就是 build_release.ps1 装配出来的 dist\effect-tools（exe + bin + 声明文件）。

Unicode true

!define APPNAME "effect-tools"
!ifndef APPVERSION
  !define APPVERSION "2.0.0"
!endif
!define PUBLISHER "STYTY"

!ifdef TESTMODE
  !define REGROOT HKCU
  !define SETUPFILE "..\dist\effect-tools-setup-test.exe"
  !define TARGETDIR "$LOCALAPPDATA\effect-tools-test"
  RequestExecutionLevel user
!else
  !define REGROOT HKLM
  !define SETUPFILE "..\dist\effect-tools-setup.exe"
  !define TARGETDIR "$PROGRAMFILES64\effect-tools"
  RequestExecutionLevel admin
!endif

; /DSANDBOXSAFE：把开始菜单快捷方式放进安装目录、并且不写注册表。
; 只用于在受限环境（DSH 沙箱把子进程跑在低完整性、只能写 workspace）里验证
; 「解包 + Uninstall.exe + 卸载」这条链路；正式包永远不会带这个开关。
!ifdef SANDBOXSAFE
  !define SHORTCUTROOT "$INSTDIR\start-menu"
!else
  !define SHORTCUTROOT "$SMPROGRAMS\effect-tools"
!endif

Name "${APPNAME}"
OutFile "${SETUPFILE}"
InstallDir "${TARGETDIR}"
InstallDirRegKey ${REGROOT} "Software\${PUBLISHER}\${APPNAME}" "InstallDir"

; Windows 8.1+ 会向进程谎报版本号；高 DPI 下不声明会得到位图缩放后的糊界面。
ManifestSupportedOS all
ManifestDPIAware true

; 版本资源：属性页与 UAC 提示读这里，未签名的包也能显示产品名和厂商。
VIProductVersion "${APPVERSION}.0.0.0"
VIAddVersionKey /LANG=1033 "ProductName" "${APPNAME}"
VIAddVersionKey /LANG=1033 "FileDescription" "${APPNAME} 安装程序"
VIAddVersionKey /LANG=1033 "FileVersion" "${APPVERSION}"
VIAddVersionKey /LANG=1033 "ProductVersion" "${APPVERSION}"
VIAddVersionKey /LANG=1033 "CompanyName" "${PUBLISHER}"
VIAddVersionKey /LANG=1033 "LegalCopyright" "Copyright (C) ${PUBLISHER}"
VIAddVersionKey /LANG=2052 "ProductName" "${APPNAME}"
VIAddVersionKey /LANG=2052 "FileDescription" "${APPNAME} 安装程序"
VIAddVersionKey /LANG=2052 "FileVersion" "${APPVERSION}"
VIAddVersionKey /LANG=2052 "ProductVersion" "${APPVERSION}"
VIAddVersionKey /LANG=2052 "CompanyName" "${PUBLISHER}"
VIAddVersionKey /LANG=2052 "LegalCopyright" "Copyright (C) ${PUBLISHER}"

; LZMA 实心压缩：发布用；迭代界面用 /DFAST 换 zlib，快很多。
!ifdef FAST
  SetCompressor zlib
!else
  SetCompressor /SOLID lzma
!endif

!include "MUI2.nsh"

Icon "..\icons\icon.ico"
!define MUI_ICON "..\icons\icon.ico"
!define MUI_UNICON "..\icons\icon.ico"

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
  ; dist\effect-tools 里是 exe + bin\（EROFS 运行库）+ 声明与许可证
  File /r "..\dist\effect-tools\*"

  WriteUninstaller "$INSTDIR\Uninstall.exe"
  !ifndef SANDBOXSAFE
  WriteRegStr ${REGROOT} "Software\${PUBLISHER}\${APPNAME}" "InstallDir" "$INSTDIR"
  WriteRegStr ${REGROOT} "Software\Microsoft\Windows\CurrentVersion\Uninstall\${APPNAME}" "DisplayName" "${APPNAME}"
  WriteRegStr ${REGROOT} "Software\Microsoft\Windows\CurrentVersion\Uninstall\${APPNAME}" "DisplayVersion" "${APPVERSION}"
  WriteRegStr ${REGROOT} "Software\Microsoft\Windows\CurrentVersion\Uninstall\${APPNAME}" "Publisher" "${PUBLISHER}"
  WriteRegStr ${REGROOT} "Software\Microsoft\Windows\CurrentVersion\Uninstall\${APPNAME}" "DisplayIcon" "$INSTDIR\effect-tools.exe"
  WriteRegStr ${REGROOT} "Software\Microsoft\Windows\CurrentVersion\Uninstall\${APPNAME}" "UninstallString" '"$INSTDIR\Uninstall.exe"'
  WriteRegDWORD ${REGROOT} "Software\Microsoft\Windows\CurrentVersion\Uninstall\${APPNAME}" "NoModify" 1
  WriteRegDWORD ${REGROOT} "Software\Microsoft\Windows\CurrentVersion\Uninstall\${APPNAME}" "NoRepair" 1
  !endif

  CreateDirectory "${SHORTCUTROOT}"
  CreateShortcut "${SHORTCUTROOT}\effect-tools.lnk" "$INSTDIR\effect-tools.exe"
  CreateShortcut "${SHORTCUTROOT}\卸载 effect-tools.lnk" "$INSTDIR\Uninstall.exe"
SectionEnd

Section /o "桌面快捷方式" SecDesktop
  CreateShortcut "$DESKTOP\effect-tools.lnk" "$INSTDIR\effect-tools.exe"
SectionEnd

Section "Uninstall"
  Delete "$DESKTOP\effect-tools.lnk"
  RMDir /r "${SHORTCUTROOT}"
  !ifndef SANDBOXSAFE
  DeleteRegKey ${REGROOT} "Software\Microsoft\Windows\CurrentVersion\Uninstall\${APPNAME}"
  DeleteRegKey ${REGROOT} "Software\${PUBLISHER}\${APPNAME}"
  !endif
  ; 只删安装目录；%LOCALAPPDATA%\effect-tools 下的用户数据（提醒、导入的工具）保留。
  RMDir /r "$INSTDIR"
SectionEnd
