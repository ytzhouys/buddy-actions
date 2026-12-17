# 幂等重建 Buddy 签到计划任务到专用子文件夹 \BuddyAuto\
# 由开机守护 ensure_tasks.py 调用；也可手动运行。重复运行不会重复建任务。
$ErrorActionPreference = 'Stop'

$workdir = Split-Path -Parent $PSScriptRoot
$startupScript = Join-Path $PSScriptRoot 'local_checkin.py'
$watchdogScript = Join-Path $PSScriptRoot 'watchdog.py'
$folder = '\BuddyAuto\'

# 找 python.exe：优先 WorkBuddy 内置（版本号用通配，避开升级失效），再退回 PATH
$py = $null
$pyCandidates = @(
    (Join-Path $env:USERPROFILE '.workbuddy\binaries\python\versions\*\python.exe'),
    (Join-Path $env:LOCALAPPDATA 'Programs\WorkBuddy\versions\*\resources\python\python.exe')
)
foreach ($pattern in $pyCandidates) {
    $hits = Get-ChildItem -Path $pattern -ErrorAction SilentlyContinue | Sort-Object FullName -Descending
    if ($hits) { $py = $hits[0].FullName; break }
}
if (-not $py) {
    $cmd = Get-Command python -ErrorAction SilentlyContinue
    if ($cmd) { $py = $cmd.Source }
}
if (-not $py -or -not (Test-Path $py)) { throw '找不到 python.exe，无法重建计划任务' }
Write-Output ("Python: {0}" -f $py)

# 任务统一用 pythonw.exe：它是 GUI 版解释器，运行时不弹控制台黑框。
# 脚本各自的输出都写文件（local.log / watchdog.log / travel_claim.log），不依赖 stdout。
$pyw = $py -replace '(?i)python\.exe$', 'pythonw.exe'
if (Test-Path $pyw) {
    Write-Output ("PythonW: {0}" -f $pyw)
} else {
    $pyw = $py
    Write-Output '未找到 pythonw.exe，回退使用 python.exe（会弹控制台窗口）'
}

$principal = New-ScheduledTaskPrincipal -UserId "$env:USERDOMAIN\$env:USERNAME" -LogonType Interactive -RunLevel Limited

# 任务计划文件夹不会自动创建（\BuddyGuard\ 是新加的），逐级建出来
function Ensure-TaskFolder {
    param([string]$Path)
    if ([string]::IsNullOrWhiteSpace($Path)) { return }
    $parts = $Path.Trim('\').Split('\')
    if ($parts.Count -eq 0) { return }
    $svc = New-Object -ComObject Schedule.Service
    $svc.Connect()
    $cur = $svc.GetFolder('\')
    foreach ($seg in $parts) {
        if ([string]::IsNullOrWhiteSpace($seg)) { continue }
        try { $cur = $cur.GetFolder($seg) }
        catch { $cur = $cur.CreateFolder($seg) }
    }
}

function Ensure-Task {
    param(
        [string]$Name,
        [string]$ScriptPath,
        [string]$Arguments,
        [string]$At,
        [int]$TimeoutMin,
        [string]$Description,
        [string]$Python = $py
    )
    $taskPath = $folder + $Name

    # 1) 清掉根路径旧任务（历史遗留，容易被清理/重复触发）
    $legacy = Get-ScheduledTask -TaskName $Name -TaskPath '\' -ErrorAction SilentlyContinue
    if ($legacy) {
        Unregister-ScheduledTask -TaskName $Name -TaskPath '\' -Confirm:$false
        Write-Output ("  已移除根路径旧任务: \{0}" -f $Name)
    }

    # 注意：单引号内反引号不是转义符，会把 ` 写进参数导致 python 找不到脚本（exit 2）
    $argLine = '"{0}"' -f $ScriptPath
    if ($Arguments) { $argLine += ' {0}' -f $Arguments }

    $existing = Get-ScheduledTask -TaskName $Name -TaskPath $folder -ErrorAction SilentlyContinue
    if ($existing) {
        $act = $existing.Actions[0]
        $actOk = ($act.Execute -eq $Python) -and ($act.Arguments -eq $argLine)
        $trgOk = $false
        foreach ($tr in $existing.Triggers) {
            if ($tr.StartBoundary -and $tr.StartBoundary.Contains('T' + $At)) { $trgOk = $true }
        }
        # 关键：任务正在运行时绝不能重建。
        # Unregister 一个正在运行的任务 = 把它杀掉（LastTaskResult 变 0x41306 任务被终止），
        # 2026-12-08 10:30 的兜底任务就是这样"消失"的；12-09、12-10 每天重复一次。
        if ($existing.State -eq 'Running') {
            if ($actOk -and $trgOk) {
                Write-Output ("  正在运行且配置正确，本次不重建: {0}{1}" -f $folder, $Name)
            } else {
                Write-Output ("  正在运行且配置有变，本次不重建（下次自愈再处理）: {0}{1}" -f $folder, $Name)
            }
            return
        }
        if ($actOk -and $trgOk) {
            Write-Output ("  已存在且正确: {0}{1} ({2})" -f $folder, $Name, $At)
            return
        }
        Unregister-ScheduledTask -TaskName $Name -TaskPath $folder -Confirm:$false
        Write-Output ("  配置有变，重建: {0}{1}" -f $folder, $Name)
    }

    $action = New-ScheduledTaskAction -Execute $Python -Argument $argLine -WorkingDirectory $workdir
    $trigger = New-ScheduledTaskTrigger -Daily -At $At
    $settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -ExecutionTimeLimit (New-TimeSpan -Minutes $TimeoutMin)
    Register-ScheduledTask -TaskName $Name -TaskPath $folder -Action $action -Trigger $trigger -Settings $settings -Principal $principal -Description $Description | Out-Null
    Write-Output ("  已创建: {0}{1} ({2})" -f $folder, $Name, $At)
}

Write-Output "=== 确保 Buddy 签到任务位于 $folder ==="
Ensure-Task -Name 'BuddyWatchdogLocalFallback' -ScriptPath $watchdogScript -Arguments '--ensure-watchdog' -At '10:30' -TimeoutMin 10 -Description '签到看门狗本机兜底：确认云端看门狗已运行，未运行则补触发。每天10:30。' -Python $pyw

# 猫出门 1~4 小时，签到脚本只在早上跑一次，归来时没人领 →「领取礼物」按钮会亮一整天。
# 07:00-23:00 每小时跑一次轻量幂等检查，state=arrived 才领，无事静默。
function Ensure-HourlyTask {
    param(
        [string]$Name,
        [string]$ScriptPath,
        [string]$Arguments = '',
        [int[]]$Hours,
        [string]$Minute = '07',
        [string]$Description,
        [string]$Python = $py,
        [string]$TaskPath = $folder
    )
    $fullPath = $TaskPath + $Name
    $legacy = Get-ScheduledTask -TaskName $Name -TaskPath '\' -ErrorAction SilentlyContinue
    if ($legacy) {
        Unregister-ScheduledTask -TaskName $Name -TaskPath '\' -Confirm:$false
        Write-Output ("  已移除根路径旧任务: \{0}" -f $Name)
    }

    $argLine = '"{0}"' -f $ScriptPath
    if ($Arguments) { $argLine += ' {0}' -f $Arguments }
    $triggers = @()
    foreach ($h in $Hours) {
        # 错开整点：机器整点开机时系统任务扎堆，:07 分更稳，也不跟 06:30 签到撞
        $triggers += New-ScheduledTaskTrigger -Daily -At ("{0:D2}:{1}" -f $h, $Minute)
    }

    $existing = Get-ScheduledTask -TaskName $Name -TaskPath $TaskPath -ErrorAction SilentlyContinue
    if ($existing) {
        $act = $existing.Actions[0]
        $actOk = ($act.Execute -eq $Python) -and ($act.Arguments -eq $argLine)
        $trgOk = ($existing.Triggers.Count -eq $Hours.Count)
        # 同上：正在运行的任务不重建，否则会被自己杀掉
        if ($existing.State -eq 'Running') {
            Write-Output ("  正在运行，本次不重建: {0}{1}" -f $TaskPath, $Name)
            return
        }
        if ($actOk -and $trgOk) {
            Write-Output ("  已存在且正确: {0}{1} ({2}个触发点)" -f $TaskPath, $Name, $Hours.Count)
            return
        }
        Unregister-ScheduledTask -TaskName $Name -TaskPath $TaskPath -Confirm:$false
        Write-Output ("  配置有变，重建: {0}{1}" -f $TaskPath, $Name)
    }

    Ensure-TaskFolder -Path $TaskPath
    $action = New-ScheduledTaskAction -Execute $Python -Argument $argLine -WorkingDirectory $workdir
    $settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -ExecutionTimeLimit (New-TimeSpan -Minutes 5)
    Register-ScheduledTask -TaskName $Name -TaskPath $TaskPath -Action $action -Trigger $triggers -Settings $settings -Principal $principal -Description $Description | Out-Null
    Write-Output ("  已创建: {0}{1} ({2}个触发点)" -f $TaskPath, $Name, $Hours.Count)
}

# 猫出门 1~4 小时，签到脚本只在早上跑一次，归来时没人领 →「领取礼物」按钮会亮一整天。
# 全天 24 个触发点（每小时 :07 分）：只要机器当天开过机就能领到，不留时间盲区；
# 本机任务有互斥锁，与 06:30 签到、10:30 兜底不会并发。
# 每日签到改成**每小时 :13 触发一次**（幂等：已签到就 skipped，不重复推卡）。
# 原因：任务是 LogonType Interactive——机器开机但用户还没登录时根本不运行。
# 12-17 实测：07:17 开机、08:49 才登录 → 06:30 那次直接落空，直到 08:53 的
# 每小时兜底才补上。改成每小时后，只要登录着，最多一小时必定签上。
Ensure-HourlyTask -Name 'BuddyDailyCheckin' -ScriptPath $startupScript -Hours (0..23) -Minute '13' -Description 'Buddy 加油站每日签到+派猫（每小时触发一次，幂等：已签到则跳过、不重复推卡）。任务为交互式登录类型，需用户已登录才运行。' -Python $pyw

Ensure-HourlyTask -Name 'BuddyTravelClaim' -ScriptPath (Join-Path $PSScriptRoot 'travel_claim.py') -Hours (0..23) -Minute '07' -Description '猫猫旅行归来自动领取积分（对应成长计划「领取礼物」按钮）。全天每小时一次（:07分），仅state=arrived时领取，幂等静默。' -Python $pyw

# 自愈守护：放在另一个文件夹、另一个名字下。
# 清理Pro 之类工具会删"计划任务 + 开机自启项"，12-12 22:05 就把 \BuddyAuto\ 整个
# 连同 VBS、Run 键一起清了，导致 12-13 开机后什么都没重建。
# 这个任务每小时跑一次 --light：只负责把业务任务和自启入口补回来。
# 常驻守护进程必须由任务计划托管。
# 12-13 实测：用 DETACHED 方式手动拉起的 pythonw，一 spawn 子进程就被拒
# （退出码 5 = ACCESS_DENIED），自己也被清掉；而由任务计划启动的 pythonw
# 全部正常完成（TravelClaim 10:07 / SelfHeal 09:53 / 兜底 10:30 均 exit 0）。
# 所以这里用 AtStartup 触发 + 无限执行时限 + 失败自动重启。
function Ensure-DaemonTask {
    param(
        [string]$Name,
        [string]$ScriptPath,
        [string]$Description,
        [string]$Python = $py
    )
    $taskPath = '\BuddyGuard\'
    $argLine = '"{0}"' -f $ScriptPath

    $existing = Get-ScheduledTask -TaskName $Name -TaskPath $taskPath -ErrorAction SilentlyContinue
    if ($existing) {
        $act = $existing.Actions[0]
        $actOk = ($act.Execute -eq $Python) -and ($act.Arguments -eq $argLine)
        # 触发器也要比对：只看 action 的话，改了触发器（AtStartup→AtStartup+AtLogOn）
        # 永远不会触发重建，12-17 就这么漏了一次
        $trgOk = ($existing.Triggers.Count -eq 2)
        if ($actOk -and $trgOk -and $existing.State -eq 'Running') {
            Write-Output ("  守护已在运行: {0}{1}" -f $taskPath, $Name)
            return
        }
        if ($actOk -and $trgOk) {
            Write-Output ("  已存在且正确: {0}{1}" -f $taskPath, $Name)
            return
        }
        if ($existing.State -eq 'Running') {
            Stop-ScheduledTask -TaskName $Name -TaskPath $taskPath -ErrorAction SilentlyContinue
            Start-Sleep -Seconds 2
        }
        Unregister-ScheduledTask -TaskName $Name -TaskPath $taskPath -Confirm:$false
        Write-Output ("  配置有变，重建: {0}{1}" -f $taskPath, $Name)
    }

    Ensure-TaskFolder -Path $taskPath
    $action = New-ScheduledTaskAction -Execute $Python -Argument $argLine -WorkingDirectory $workdir
    # AtStartup + AtLogOn 双触发：
    #   AtStartup —— 开机即起（用户已登录的常开机场景）
    #   AtLogOn  —— 用户一登录就起（12-17：07:17 开机但 08:49 才登录，
    #                AtStartup 时交互式任务无法运行，靠这个补上）
    $triggers = @(
        (New-ScheduledTaskTrigger -AtStartup),
        (New-ScheduledTaskTrigger -AtLogOn -User "$env:USERDOMAIN\$env:USERNAME")
    )
    $settings = New-ScheduledTaskSettingsSet -ExecutionTimeLimit ([TimeSpan]::Zero) -MultipleInstances IgnoreNew -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1)
    Register-ScheduledTask -TaskName $Name -TaskPath $taskPath -Action $action -Trigger $triggers -Settings $settings -Principal $principal -Description $Description | Out-Null
    Write-Output ("  已创建守护任务: {0}{1}（开机/登录自启，失败自动重启 3 次）" -f $taskPath, $Name)
}

Ensure-HourlyTask -Name 'BuddySelfHeal' -ScriptPath (Join-Path $PSScriptRoot 'ensure_tasks.py') -Arguments '--light' -Hours (0..23) -Minute '53' -Description '自愈守护：每小时检查并重建签到任务 + 修复开机自启入口。仅做存在性自愈，不签到不推送。' -Python $pyw -TaskPath '\BuddyGuard\'
Ensure-DaemonTask -Name 'BuddyDaemon' -ScriptPath (Join-Path $PSScriptRoot 'guard_daemon.py') -Description '常驻自愈守护进程：由任务计划托管（开机自启），每 10 分钟体检+补签+收取。不要用 DETACHED 方式手动启动，会被安全软件拦。' -Python $pyw
Write-Output "=== 完成 ==="
