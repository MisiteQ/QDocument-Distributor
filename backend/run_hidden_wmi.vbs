' QDD hidden WMI launcher (portable, path-agnostic).
' Reads the python full path from py_path.txt (written by run.bat), falls back to "python".
' Creates a truly independent background process via Win32_Process.Create,
' so the backend survives the launching cmd/wscript exiting.
On Error Resume Next
Set fso = CreateObject("Scripting.FileSystemObject")
Set ws = CreateObject("WScript.Shell")
vbsDir = fso.GetParentFolderName(WScript.ScriptFullName)
pyCmd = "python"
pyPathFile = vbsDir & "\py_path.txt"
If fso.FileExists(pyPathFile) Then
    Set f = fso.OpenTextFile(pyPathFile, 1)
    line = f.ReadLine
    f.Close
    line = Trim(line)
    If Len(line) > 0 Then pyCmd = line
End If
Set objSWbem = GetObject("winmgmts:\\.\root\cimv2")
Set objStartup = objSWbem.Get("Win32_ProcessStartup")
objStartup.ShowWindow = 0
Set objProcess = objSWbem.Get("Win32_Process")
cmdLine = "cmd /c """ & pyCmd & """ main.py >> run.log 2>&1"
ret = objProcess.Create(cmdLine, vbsDir, objStartup, intPID)
WScript.Quit
