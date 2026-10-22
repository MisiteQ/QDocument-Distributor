Set fso = CreateObject("Scripting.FileSystemObject")
Set ws = CreateObject("WScript.Shell")
rootDir = fso.GetParentFolderName(WScript.ScriptFullName)
backendDir = rootDir & "\backend"
ws.Run "wscript.exe """ & backendDir & "\run_hidden_wmi.vbs""", 0, False
MsgBox "QDD " & Chr(26381) & Chr(21153) & Chr(24050) & Chr(22312) & Chr(21518) & Chr(21488) & Chr(21551) & Chr(21160) & vbCrLf & vbCrLf & "http://localhost:8000", 64, "QDD Document Distributor"