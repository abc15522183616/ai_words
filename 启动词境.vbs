Option Explicit

' One-click, windowless launcher. All content is ASCII so Windows Script Host
' parses it correctly regardless of the system code page. The entry filename is
' assembled with ChrW to keep this launcher portable across Windows languages.
Dim shell, fso, baseDir, scriptName, scriptPath, command
Set shell = CreateObject("WScript.Shell")
Set fso = CreateObject("Scripting.FileSystemObject")
baseDir = fso.GetParentFolderName(WScript.ScriptFullName)
scriptName = ChrW(&H80CC) & ChrW(&H5355) & ChrW(&H8BCD) & ".pyw"
scriptPath = fso.BuildPath(baseDir, scriptName)
shell.CurrentDirectory = baseDir
command = "pyw -3 " & Chr(34) & scriptPath & Chr(34)
shell.Run command, 0, False
