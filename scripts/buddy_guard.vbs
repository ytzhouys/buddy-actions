' Buddy 开机守护启动器（静默、无窗口）
' 自动查找最新版 pythonw.exe，调用 ensure_tasks.py 重建签到任务并补签。
' 部署到：启动文件夹 + HKCU Run 键（双入口，互为备份）。
Option Explicit

Dim fso, shell, base, dir, pyw, scriptPath, cmd
Set fso = CreateObject("Scripting.FileSystemObject")
Set shell = CreateObject("WScript.Shell")

scriptPath = "C:\Users\Administrator\WorkBuddy\2026-11-27-09-10-00\buddy-actions\scripts\ensure_tasks.py"
pyw = ""

' 1) WorkBuddy 内置 Python（版本目录用通配，避开升级失效）
base = shell.ExpandEnvironmentStrings("%USERPROFILE%") & "\.workbuddy\binaries\python\versions"
If fso.FolderExists(base) Then
    For Each dir In fso.GetFolder(base).SubFolders
        If fso.FileExists(dir.Path & "\pythonw.exe") Then pyw = dir.Path & "\pythonw.exe"
    Next
End If

' 2) PATH 里的 pythonw
If pyw = "" Then
    On Error Resume Next
    pyw = shell.ExpandEnvironmentStrings("%LOCALAPPDATA%\Programs\Python\Python313\pythonw.exe")
    If Not fso.FileExists(pyw) Then pyw = ""
    On Error GoTo 0
End If

If pyw = "" Or Not fso.FileExists(scriptPath) Then
    ' 都找不到就写个失败标记，便于排查（不弹窗打扰）
    On Error Resume Next
    Dim flagPath
    flagPath = shell.ExpandEnvironmentStrings("%LOCALAPPDATA%") & "\BuddyCheckin\guard_missing.txt"
    fso.CreateTextFile(flagPath, True).WriteLine Now & " 找不到 pythonw 或 ensure_tasks.py"
    On Error GoTo 0
    WScript.Quit 1
End If

cmd = """" & pyw & """ """ & scriptPath & """ --boot"
' 0 = 隐藏窗口, False = 不等待
shell.Run cmd, 0, False
