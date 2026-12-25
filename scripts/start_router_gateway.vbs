' Start the DeepCode router-mcp gateway hidden (safe for Windows Startup).
' Uses WMI Win32_Process.Create so the launcher is independent of any parent
' shell/job that exits immediately after the startup shortcut runs.
Dim fso, scriptDir, root, pythonExe, serviceScript, command, startup, result, wmi, procClass
Set fso = CreateObject("Scripting.FileSystemObject")
scriptDir = fso.GetParentFolderName(WScript.ScriptFullName)
root = fso.GetParentFolderName(scriptDir)
pythonExe = root & "\.venv\Scripts\python.exe"
serviceScript = scriptDir & "\router_gateway_service.py"
command = Chr(34) & pythonExe & Chr(34) & " " & Chr(34) & serviceScript & Chr(34) & " start"
Set wmi = GetObject("winmgmts:\\.\root\cimv2")
Set procClass = wmi.Get("Win32_Process")
Set startup = wmi.Get("Win32_ProcessStartup").SpawnInstance_()
startup.ShowWindow = 0
result = procClass.Create(command, root, startup)
