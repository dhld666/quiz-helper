Set WshShell = CreateObject("WScript.Shell")
CurrentDir = CreateObject("Scripting.FileSystemObject").GetParentFolderName(WScript.ScriptFullName)
WshShell.CurrentDirectory = CurrentDir
WshShell.Run "pythonw """ & CurrentDir & "\quiz_helper.py""", 0, False
