; radzproxy setup — per-user NSIS installer (no admin rights).
; Installs the tray GUI + CLI to %LOCALAPPDATA%\Programs\radzproxy,
; adds it to the user PATH (so `radzproxy` works from any terminal),
; and creates Start Menu shortcuts. User data (gui-profiles.json, vpn\*.ovpn,
; bin\sing-box.exe, config.toml) is never overwritten or deleted.
;
; Build:  makensis installer/radzproxy.nsi
;         (expects dist/radzproxy.exe and
;          gui/target/release/radzproxy-gui.exe to exist;
;          override with /DCLI_EXE=... /DGUI_EXE=... /DVERSION=x.y.z)

!ifndef VERSION
  !define VERSION "0.3.0"
!endif
!ifndef CLI_EXE
  !define CLI_EXE "..\dist\radzproxy.exe"
!endif
!ifndef GUI_EXE
  !define GUI_EXE "..\gui\target\release\radzproxy-gui.exe"
!endif

!define APPNAME "radzproxy"
!define PUBLISHER "RahadyanDev"
!define APPURL "https://github.com/RahadyanDev/radzproxy"
!define UNINSTALL_KEY "Software\Microsoft\Windows\CurrentVersion\Uninstall\radzproxy"

Unicode True
Name "${APPNAME} ${VERSION}"
OutFile "..\dist\radzproxy-${VERSION}-setup.exe"
InstallDir "$LOCALAPPDATA\Programs\radzproxy"
InstallDirRegKey HKCU "Software\radzproxy" "InstallDir"
RequestExecutionLevel user
SetCompressor /SOLID lzma
BrandingText "radzproxy — local proxy ports backed by OpenVPN"

VIProductVersion "${VERSION}.0"
VIAddVersionKey "ProductName" "${APPNAME}"
VIAddVersionKey "FileDescription" "radzproxy setup — local HTTP+SOCKS5 proxy ports backed by OpenVPN profiles, with tray GUI"
VIAddVersionKey "CompanyName" "${PUBLISHER}"
VIAddVersionKey "FileVersion" "${VERSION}"
VIAddVersionKey "ProductVersion" "${VERSION}"
VIAddVersionKey "LegalCopyright" "Made by Brudzewo Muse AI"

!include "MUI2.nsh"
!include "LogicLib.nsh"
!include "StrFunc.nsh"
${StrRep}
${UnStrRep}

!define MUI_ICON "radzproxy.ico"
!define MUI_UNICON "radzproxy.ico"
!define MUI_ABORTWARNING

!define MUI_WELCOMEPAGE_TITLE "Selamat datang di setup radzproxy"
!define MUI_WELCOMEPAGE_TEXT "radzproxy menjalankan port proxy lokal (HTTP+SOCKS5) di belakang tunnel OpenVPN, mirip OpenVPN GUI Client tapi komputer kamu tetap memakai IP ISP asli — hanya aplikasi yang diarahkan ke port lokal yang keluar lewat VPN.$\r$\n$\r$\nSetup ini memasang GUI tray + CLI untuk user kamu saja (tanpa admin) dan menambahkannya ke PATH.$\r$\n$\r$\nSatu hal yang tidak ikut terpasang: sing-box.exe. Download dari github.com/SagerNet/sing-box/releases lalu taruh di folder bin di dalam folder install.$\r$\n$\r$\nKlik Next untuk lanjut."
!insertmacro MUI_PAGE_WELCOME
!insertmacro MUI_PAGE_DIRECTORY
!insertmacro MUI_PAGE_INSTFILES

!define MUI_FINISHPAGE_TITLE "radzproxy terpasang"
!define MUI_FINISHPAGE_TEXT "Langkah terakhir: taruh sing-box.exe (>= 1.14) di folder bin di dalam folder install, lalu buka GUI-nya, tambah profil .ovpn, dan Connect.$\r$\n$\r$\nGUI-nya tinggal di system tray; klik kanan ikonnya untuk connect/disconnect per profil."
!define MUI_FINISHPAGE_RUN "$INSTDIR\radzproxy-gui.exe"
!define MUI_FINISHPAGE_RUN_TEXT "Jalankan radzproxy GUI sekarang"
!insertmacro MUI_PAGE_FINISH

!insertmacro MUI_UNPAGE_CONFIRM
!insertmacro MUI_UNPAGE_INSTFILES
!insertmacro MUI_UNPAGE_FINISH

!insertmacro MUI_LANGUAGE "Indonesian"
!insertmacro MUI_LANGUAGE "English"

; --- PATH helpers --------------------------------------------------------
; StrContains: pushes "1" if $R2 is found inside $R1, else "".
; (Classic NSIS wiki snippet; comparison is case-insensitive.)
Function StrContains
  Exch $R2
  Exch 1
  Exch $R1
  Push $R3
  Push $R4
  Push $R5
  StrLen $R3 $R1
  StrLen $R4 $R2
  StrCpy $R5 0
  loop:
    StrCpy $R0 $R1 $R4 $R5
    StrCmp $R0 $R2 found
    IntCmp $R5 $R3 notfound
    IntOp $R5 $R5 + 1
    Goto loop
  found:
    StrCpy $R0 "1"
    Goto done
  notfound:
    StrCpy $R0 ""
  done:
    Pop $R5
    Pop $R4
    Pop $R3
    Pop $R1
    Pop $R2
    Exch $R0
FunctionEnd

!macro BroadcastPathChange
  SendMessage 0xffff 0x001A 0 "STR:Environment" /TIMEOUT=5000
!macroend

Function AddToPath
  ReadRegStr $0 HKCU "Environment" "Path"
  Push ";$0;"
  Push ";$INSTDIR;"
  Call StrContains
  Pop $1
  ${If} $1 == "1"
    DetailPrint "$INSTDIR sudah ada di PATH user."
    Return
  ${EndIf}
  ${If} $0 == ""
    WriteRegExpandStr HKCU "Environment" "Path" "$INSTDIR"
  ${Else}
    WriteRegExpandStr HKCU "Environment" "Path" "$0;$INSTDIR"
  ${EndIf}
  !insertmacro BroadcastPathChange
  DetailPrint "$INSTDIR ditambahkan ke PATH user."
FunctionEnd

Function un.RemoveFromPath
  ReadRegStr $0 HKCU "Environment" "Path"
  ${If} $0 == ""
    Return
  ${EndIf}
  ${UnStrRep} $0 $0 ";$INSTDIR;" ";"
  ${UnStrRep} $0 $0 "$INSTDIR;" ""
  ${UnStrRep} $0 $0 ";$INSTDIR" ""
  ${If} $0 == "$INSTDIR"
    StrCpy $0 ""
  ${EndIf}
  ${UnStrRep} $0 $0 ";;" ";"
  WriteRegExpandStr HKCU "Environment" "Path" "$0"
  !insertmacro BroadcastPathChange
  DetailPrint "$INSTDIR dihapus dari PATH user."
FunctionEnd

; --- Install -------------------------------------------------------------
Section "radzproxy" SecMain
  SetOutPath "$INSTDIR"
  File "/oname=radzproxy.exe" "${CLI_EXE}"
  File "/oname=radzproxy-gui.exe" "${GUI_EXE}"
  File "..\README.md"
  File "..\LICENSE"
  File "radzproxy.ico"

  ; Starter config only when the user does not have one yet.
  ${IfNot} ${FileExists} "$INSTDIR\config.toml"
    File "/oname=config.toml" "..\config.example.toml"
  ${EndIf}

  CreateDirectory "$INSTDIR\bin"
  CreateDirectory "$INSTDIR\vpn"
  ${IfNot} ${FileExists} "$INSTDIR\bin\README.txt"
    FileOpen $0 "$INSTDIR\bin\README.txt" w
    FileWrite $0 "Put sing-box.exe (>= 1.14) in this folder: https://github.com/SagerNet/sing-box/releases$\r$\n"
    FileClose $0
  ${EndIf}
  ${IfNot} ${FileExists} "$INSTDIR\vpn\README.txt"
    FileOpen $0 "$INSTDIR\vpn\README.txt" w
    FileWrite $0 "Put your .ovpn files in this folder (the GUI also copies imported profiles here).$\r$\n"
    FileClose $0
  ${EndIf}

  WriteUninstaller "$INSTDIR\uninstall.exe"
  WriteRegStr HKCU "Software\radzproxy" "InstallDir" "$INSTDIR"

  WriteRegStr HKCU "${UNINSTALL_KEY}" "DisplayName" "radzproxy"
  WriteRegStr HKCU "${UNINSTALL_KEY}" "DisplayVersion" "${VERSION}"
  WriteRegStr HKCU "${UNINSTALL_KEY}" "Publisher" "${PUBLISHER}"
  WriteRegStr HKCU "${UNINSTALL_KEY}" "DisplayIcon" "$INSTDIR\radzproxy.ico"
  WriteRegStr HKCU "${UNINSTALL_KEY}" "UninstallString" '"$INSTDIR\uninstall.exe"'
  WriteRegStr HKCU "${UNINSTALL_KEY}" "QuietUninstallString" '"$INSTDIR\uninstall.exe" /S'
  WriteRegStr HKCU "${UNINSTALL_KEY}" "InstallLocation" "$INSTDIR"
  WriteRegStr HKCU "${UNINSTALL_KEY}" "URLInfoAbout" "${APPURL}"
  WriteRegDWORD HKCU "${UNINSTALL_KEY}" "NoModify" 1
  WriteRegDWORD HKCU "${UNINSTALL_KEY}" "NoRepair" 1
  WriteRegDWORD HKCU "${UNINSTALL_KEY}" "EstimatedSize" 12000

  Call AddToPath

  CreateDirectory "$SMPROGRAMS\radzproxy"
  CreateShortCut "$SMPROGRAMS\radzproxy\radzproxy GUI.lnk" \
    "$INSTDIR\radzproxy-gui.exe" "" "$INSTDIR\radzproxy.ico"
  CreateShortCut "$SMPROGRAMS\radzproxy\Folder install (taruh sing-box.exe di bin).lnk" \
    "$INSTDIR" "" "$INSTDIR\radzproxy.ico"
  CreateShortCut "$SMPROGRAMS\radzproxy\Uninstall radzproxy.lnk" \
    "$INSTDIR\uninstall.exe" "" "$INSTDIR\radzproxy.ico"
  CreateShortCut "$DESKTOP\radzproxy GUI.lnk" \
    "$INSTDIR\radzproxy-gui.exe" "" "$INSTDIR\radzproxy.ico"
SectionEnd

; --- Uninstall -----------------------------------------------------------
; Removes the program and PATH entry. User data stays: gui-profiles.json,
; config.toml, vpn\*.ovpn and bin\sing-box.exe are left in place.
Section "Uninstall"
  Call un.RemoveFromPath

  Delete "$DESKTOP\radzproxy GUI.lnk"
  Delete "$SMPROGRAMS\radzproxy\radzproxy GUI.lnk"
  Delete "$SMPROGRAMS\radzproxy\Folder install (taruh sing-box.exe di bin).lnk"
  Delete "$SMPROGRAMS\radzproxy\Uninstall radzproxy.lnk"
  RMDir "$SMPROGRAMS\radzproxy"

  Delete "$INSTDIR\radzproxy.exe"
  Delete "$INSTDIR\radzproxy-gui.exe"
  Delete "$INSTDIR\README.md"
  Delete "$INSTDIR\LICENSE"
  Delete "$INSTDIR\radzproxy.ico"
  Delete "$INSTDIR\uninstall.exe"
  RMDir "$INSTDIR"

  DeleteRegKey HKCU "${UNINSTALL_KEY}"
  DeleteRegKey HKCU "Software\radzproxy"

  DetailPrint "Profil, config, file .ovpn dan sing-box.exe kamu tidak dihapus (masih di $INSTDIR)."
SectionEnd
