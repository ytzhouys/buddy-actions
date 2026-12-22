' Buddy 开机守护启动器（静默、无窗口）
' 作用：
'   1) 立即跑一次 ensure_tasks.py —— 重建签到任务 + 修复开机自启入口 + 补签；
'   2) 拉起常驻自愈守护 guard_daemon.py —— 每 10 分钟检查一次，
'      即使计划任务被清理工具删光，机器开着也能自动恢复（12-13 的教训）。
' 部署到：用户启动文件夹 + 公共启动文件夹 + HKCU/HKLM Run 键（四路冗余）。
Option Explicit

Dim fso, shell, base, dir, pyw, scriptPath, daemonPath, cmd
Set fso = CreateObject("Scripting.FileSystemObject")
Set shell = CreateObject("WScript.Shell")

scriptPath = "C:\Users\Administrator\WorkBuddy\2026-11-27-09-10-00\buddy-actions\scripts\ensure_tasks.py"
daemonPath = "C:\Users\Administrator\WorkBuddy\2026-11-27-09-10-00\buddy-actions\scripts\guard_daemon.py"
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

' 拉起常驻自愈守护（单例：已在跑会自己退出）。
' 12-22 起用：Windows 服务方案因 WorkBuddy 更新清掉内置 Python 里的 pythonservice.exe
' 而失效（12-19~12-22 事件 7000 启动失败）。而本 VBS 内部是**通配查找**
' versions\*\pythonw.exe —— 天然版本无关，WorkBuddy 换 Python 版本也不失效。
If fso.FileExists(daemonPath) Then
    cmd = """" & pyw & """ """ & daemonPath
    shell.Run cmd, 0, False
End If
