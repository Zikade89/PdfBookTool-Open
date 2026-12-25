; Inno Setup 6 script for PDF 扫描书整理器 (PdfBookTool)
; Build on Windows via:
;   ISCC.exe /DAppVersion=0.1.65 /DSourceDir=dist\PdfBookTool /DOutputDir=release /DOutputBaseFilename=PdfBookTool-0.1.65-win64-Setup packaging\PdfBookTool_windows.iss

#ifndef AppVersion
  #define AppVersion "0.1.65"
#endif
#ifndef SourceDir
  #define SourceDir "..\dist\PdfBookTool"
#endif
#ifndef OutputDir
  #define OutputDir "..\release"
#endif
#ifndef OutputBaseFilename
  #define OutputBaseFilename "PdfBookTool-" + AppVersion + "-win64-Setup"
#endif

[Setup]
AppId={{9A3E5C2E-7D4B-4F8B-8C91-3D2A6E1F0B65}
AppName=PDF 扫描书整理器 (PdfBookTool)
AppVersion={#AppVersion}
AppVerName=PDF 扫描书整理器 {#AppVersion}
AppPublisher=Zikade89
AppPublisherURL=https://github.com/Zikade89/PdfBookTool-Open
AppSupportURL=https://github.com/Zikade89/PdfBookTool-Open/issues
DefaultDirName={localappdata}\Programs\PdfBookTool
DefaultGroupName=PDF 扫描书整理器
DisableProgramGroupPage=yes
PrivilegesRequired=lowest
PrivilegesRequiredOverridesAllowed=dialog
OutputDir={#OutputDir}
OutputBaseFilename={#OutputBaseFilename}
SetupIconFile=..\src\pdf_book_tool\assets\app.ico
UninstallDisplayIcon={app}\PdfBookTool.exe
Compression=lzma2/normal
SolidCompression=yes
WizardStyle=modern
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "Create a desktop shortcut / 创建桌面快捷方式"; GroupDescription: "Additional icons:"; Flags: unchecked

[Files]
Source: "{#SourceDir}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{group}\PDF 扫描书整理器"; Filename: "{app}\PdfBookTool.exe"
Name: "{group}\使用说明书"; Filename: "{app}\使用说明书.md"
Name: "{group}\Uninstall PdfBookTool"; Filename: "{uninstallexe}"
Name: "{autodesktop}\PDF 扫描书整理器"; Filename: "{app}\PdfBookTool.exe"; Tasks: desktopicon

[Run]
Filename: "{app}\PdfBookTool.exe"; Description: "Launch PdfBookTool / 启动 PDF 扫描书整理器"; Flags: nowait postinstall skipifsilent
