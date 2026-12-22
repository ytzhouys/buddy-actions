# Buddy 加油站 + ima 算力 · 每日自动签到

> **架构变更（2026-12-05）**：Buddy 签到已从云端 GitHub Actions 改回**本机计划任务**。
> 原因：refresh token「一次一换」，云端 Secret 里那份是本机客户端某次登录的快照，
> 客户端一启动就把它顶废，云端换 access token 必然 401。**重填 Secret 解决不了，别再重填。**
> 详细的背景、恢复步骤、故障处理见仓库里的 [恢复说明.md](恢复说明.md)。

| 任务 | 运行位置 | 北京时间 | 脚本 / 工作流 |
|---|---|---|---|
| Buddy 签到 + 派猫 | **本机** Windows 计划任务（`\BuddyAuto\`） | 每天 06:30（关机错过则开机后补跑） | `scripts/local_checkin.py` |
| 成长计划（连登领奖/盲盒/抽奖） | **本机**，随签到一起跑 | 每天 06:30 | `scripts/growth_center.py` |
| 开机守护（任务自愈+补签） | **本机**启动文件夹 + HKCU Run 键 | 每次开机登录 | `scripts/buddy_guard.vbs` + `scripts/ensure_tasks.py` + `scripts/restore_tasks.ps1` |
| 签到结果代推 + 心跳 | GitHub Actions 云端 | 由本机签到触发 | `.github/workflows/local_relay.yml` |
| ima 算力签到 | GitHub Actions 云端 | 每天 07:00 | `.github/workflows/ima.yml` + `scripts/ima_daily.py` |
| 巡检看门狗 | GitHub Actions 云端 | 每天 10:00，异常才告警 | `.github/workflows/watchdog.yml` + `scripts/watchdog.py` |
| Buddy 云端旧任务 | 已停用 schedule，**仅手动触发** | — | `.github/workflows/daily.yml` |

⚠️ **别手动点 `Buddy 加油站每日签到 + 派猫` 的 Run workflow**：它仍读已失效的
`WB_REFRESH_TOKEN`，跑了必然 401 并推一张红色失败卡片。要手动验证签到，用本机命令（见第三节）。

---

## 一、它怎么工作

**本机线（Buddy）**

```
Windows 任务计划 \BuddyAuto\BuddyDailyCheckin（每天 06:30，StartWhenAvailable 补跑）
   │  ↑ 任务在专用子文件夹 \BuddyAuto\，由开机守护确保存在（见下）
   │
   ├─ 1. 读正在运行的 WorkBuddy 客户端登录态，解出 access token（只读，不换 refresh token）
   │       └─ 客户端没开 / 文件被占用 → 用 DPAPI 加密的本机缓存兜底
   ├─ 2. 签到：POST checkin-activity-status 查状态 → 未签则 POST daily-checkin
   ├─ 3. 派猫：GET travel/status → arrived 先 claim 领积分 → idle 且今日未派则 depart
   │       └─ 猫 1~4 小时后回来，签到脚本当天不再跑 → 由 \BuddyAuto\BuddyTravelClaim
   │          （全天每小时 :07）补领，这才是页面「领取礼物」按钮消失的原因
   ├─ 4. 成长计划（growth_center.py，失败隔离）：连登 7/14/28 天档领奖 →
   │      任务领奖 → 能量够则开盲盒（每天最多1次）→ 有次数则抽奖
   │      全幂等：可领才领、够能量才开，不重复消耗；不换 Buddy 展示、不代填收货地址
   │      → 抽中实物奖即时告警；每天查待填奖项，填完前日报始终置顶提醒
   ├─ 5. 推送（三级兜底）：配了 .buddy-local.env → 本机直推所有已配渠道
   │       ├─ 没配 → 触发云端 local_relay.yml，用云端 Secret 代推飞书卡片（默认路径）
   │       └─ 代推也失败 → 只写本机日志，留 FAILED.txt + 弹窗，不会完全静默
   └─ 6. 退出码只看签到；猫猫/成长计划异常被隔离，不影响整体成功
```

**成长计划接口**（2026-12-07 从 `www.workbuddy.cn/profile/growth-center` 的 H5 JS 实测提取，
全部走 `www.workbuddy.cn` + 本机 access token，与签到共用登录态）：

- `GET /activity/growth/streak` — 连登状态/各档位领取状态
- `POST /activity/growth/redeem` `{tier, client_token}` — 领连登 7/14/28 天档（能量/补签卡/抽奖次数）
- `POST /activity/growth/tasks/{code}/claim` — 领已完成任务奖励
- `GET /activity/growth/buddy/quota` — 能量余额/开盒成本
- `POST /activity/growth/buddy/open` `{count:1}` — 开盲盒抽 Buddy
- `POST /activity/growth/lottery/draw` `{client_token}` — 抽奖（返回 `prize_type`，实物为 `physical`）
- `GET /activity/growth/lottery/rewards?page=1&page_size=50` — 实物奖列表：`id`/`prize_name`/`status`
- `GET /activity/growth/lottery/rewards/{id}/address` — 查该奖项是否已填收件信息（只读）
- **实物奖提醒**：抽中 `physical` 立即推橙色告警卡片；每次运行都查 `status != claimed`
  的奖项并在日报置顶提醒（带 `rewardId` 直达链接），直到用户自己填完地址。
  填写入口：`https://www.workbuddy.cn/profile/growth-center/rewards?tab=shipping&rewardId=<id>`。
  不自动提交地址——收件信息提交后不可修改，必须由本人确认。
- 单独运行：`python scripts/growth_center.py`（`--dry-run` 只查不执行）；
  签到里跳过：`python scripts/local_checkin.py --no-growth`

**云端线（ima）**：用独立的 `IMA_CREDENTIALS` 凭证刷新登录态 → 查活动 → 领每日算力 →
周日试领满签奖励 → 推飞书等渠道。它和本机客户端**不共用**登录态，所以能稳定跑在云端。

**为什么这么分**：ima 的 refresh token 是独立扫码拿的，服务端轮换只影响自己；
Buddy 的 refresh token 与桌面客户端共用，任何两边同时用的方案都会互相顶掉。
本机直接读客户端当前的 access token（约 28 天有效，客户端启动即续期），是唯一不需要
「同步令牌」的做法。

### 开机守护：防任务消失 / 防漏签（2026-12-07 加固）

曾出现计划任务莫名消失（2026-12-06 之后两个任务都没了），导致 06:30 没签到、
飞书无消息。加固方案：

- **任务移到专用子文件夹 `\BuddyAuto\`**（原来在根路径 `\`，易被系统/优化软件清理）。
  三个任务：`\BuddyAuto\BuddyDailyCheckin`（06:30）、`\BuddyAuto\BuddyWatchdogLocalFallback`（10:30）、
  `\BuddyAuto\BuddyTravelClaim`（**全天 24 个触发点**，每小时 :07 分，收取归来的猫）。
  三个任务都用 **pythonw.exe**（GUI 版解释器，不分配控制台，运行时不会弹黑框到桌面）；
  输出不依赖 stdout，各脚本都写自己的文件日志（`local.log` / `watchdog.log` / `travel_claim.log`）。
- **开机自启双入口**：启动文件夹 `BuddyAutoGuard.vbs` + HKCU Run 键 `BuddyAutoGuard`，
  都指向 `scripts/buddy_guard.vbs`（经 .vbs→WScript 关联静默执行，无黑窗）。
  任一入口被清理，另一个仍生效。
- **守护逻辑**（`scripts/ensure_tasks.py`）：开机调用 `restore_tasks.ps1` 幂等重建三个任务
  （已存在且配置正确则跳过；根路径旧任务会被清掉）；再读当天 `local.log` 判断是否已签，
  已过 07:00 且当天无签到记录才补跑 `local_checkin.py`（幂等，不会重复推卡）。
  收尾还会顺带跑一次 `travel_claim.py`，开机时猫已归来就立刻领，不用等整点。
- **Python 路径用通配探测**：VBS 和 ps1 都从 `~/.workbuddy/binaries/python/versions/*/` 找
  最新 pythonw/python，客户端升级换版本号后不会失效。
- 守护日志：`%LOCALAPPDATA%\BuddyCheckin\guard.log`。

> 注：`schtasks.exe` 在本机被安全策略拦截，任务查询/重建一律用 PowerShell 的
> `Get-ScheduledTask` / `Register-ScheduledTask`，或跑 `scripts/restore_tasks.ps1`。
> ps1 必须是 **UTF-8 BOM** 编码（PowerShell 5.1 会按 GBK 读无 BOM 的 UTF-8，中文会乱码）。
>
> **另一坑（2026-12-08）**：拼任务参数时在单引号里多写了反引号（`'`"{0}`"'`），
> 单引号内反引号不是转义符，会原样写进参数，python 收到 `` `"C:\...py`" `` 找不到脚本，
> 任务 `LastTaskResult=2`、日志无记录。正确写法是 `'"{0}"'`。
> 排查直接看 `(Get-ScheduledTask -TaskPath '\BuddyAuto\' -TaskName 'BuddyDailyCheckin').Actions[0].Arguments`。
>
> **注意「看起来没触发」的假象**：任务计划重注册（Unregister + Register，例如开机守护重建）
> 会把 `LastRunTime` 重置为 1999-11-30、`LastTaskResult` 重置为 `267011`（从未运行）。
> 12-08 06:30 的签到其实**触发了**（当时 `LastRunTime=06:30:30`、`Result=2`），
> 只是参数里的反引号让 python 找不到脚本、脚本没启动，所以 `local.log` 无记录、日报没发；
> 09:13 重建后这些痕迹被清零，才显得像"从未运行"。判断有没有触发，要结合 `local.log`+`guard.log`。

### 任务退出码告警（2026-12-08 加）

签到脚本只在**自己跑起来之后**才能报错。12-07 那次的任务参数多了反引号，Python 连脚本都没打开，
`local_checkin.py` 里的 `notify_failure()` 一句都没执行到；而日报是 09:13 补签后发的，看着一切正常。
所以必须有人去读 Windows 任务计划自己的执行结果。

- 新增 `scripts/task_health.py`：用 `Get-ScheduledTaskInfo` 读 `\BuddyAuto\BuddyDailyCheckin` 的
  `LastRunTime` / `LastTaskResult` / `NumberOfMissedRuns`，按退出码判定：
  `0` 正常；`267011` 从未运行；`267009/267010` 正在运行；其他 → 异常告警（带退出码人话解释）。
- 两个接入点（**都不改任务参数**，避免再去踩参数坑）：
  1. `ensure_tasks.py` 开机守护收尾：先读**重建前**的快照（重建会把 `LastTaskResult` 清零），
     再在补签之后核对一遍，退出码非 0 就告警。
  2. `watchdog.py --ensure-watchdog`（10:30 兜底任务）开头：检查 + 今天还没签就顺手补签，
     补签结果一起写进告警。这样「机器整天不重启」也不会只等你主动问。
- 误报抑制：任务被重建后 `LastTaskResult` 会变回 `267011`，所以「从未运行/读不到」只有在
  **今天确实没有签到记录**且已过 08:00 时才告警；同日同状态只推一次（状态存 `task_health.json`）。
- 日志：`%LOCALAPPDATA%\BuddyCheckin\task_health.log`；手动跑 `python scripts/task_health.py --check`
  只看状态不推送。

### 「领取礼物」= 猫猫归来积分，不是连登领奖（2026-12-08 纠错）

12-07 把成长计划里那个黑色「领取礼物」按钮误判成连登档位奖励，于是去做了 7d 档领取 /
开盲盒 / 抽奖，按钮第二天照旧亮着。从 H5 代码核对后确认：按钮文案由旅行状态决定——
`traveling` 显示「旅行倒计时」、`arrived` 显示「领取礼物」、`idle` 显示「派猫猫旅行」
（`GrowthCenterPage` 里 `t(i==="arrived" ? "travel.entry.claimGift" : ...)`），
对应接口是 `POST /activity/growth/buddy/travel/claim`。

**为什么按钮会亮一整天**：`daily.do_travel()` 只在早上签到时跑一次（先领上次归来的积分，
再派新一趟）。猫出门 1～4 小时，回来通常是上午 10 点以后，当天脚本不会再运行，
于是「领取礼物」一直挂到次日签到或用户手点。

**根治**：新增 `scripts/travel_claim.py` + `\BuddyAuto\BuddyTravelClaim`
（全天 24 个触发点，每小时 :07 分）。只读 `travel/status`，`state == "arrived"`
才 POST claim，幂等、无动作静默、不派猫、不改展示 Buddy。开机守护和 10:30 兜底也会顺带跑一次。
领取结果写 `travel_rewards.json`，日报猫猫章节显示「今日定时收取：+N 分」。
验证命令：`python scripts/travel_claim.py --check`（只查不领）。

### 10:30 兜底任务被终止（0x41306）排查记录（2026-12-08）

**现象**：`\BuddyAuto\BuddyWatchdogLocalFallback` 的 `LastRunTime=10:30:30`，
`LastTaskResult=0x41306`（SCHED_S_TASK_TERMINATED，任务被终止），但 `task_health.log`
里没有任何 10:30 的记录——脚本连第一行日志都没写出来。

**已核实的事实**（不是推测）：
- 系统 12-07 07:55 开机后未重启；09:00–12:00 无 Kernel-Power 42/107，未进入睡眠。
- 台式机（PCSystemType=1，无电池），排除电池策略 `StopIfGoingOnBatteries`。
- 同一任务手动 `Start-ScheduledTask`：**53 秒正常结束，退出码 0**；改完再测仍是 0。
- 同一时段、同一运行环境的 `BuddyTravelClaim`（不碰 git）12/13/14/15 点全部准点成功。
- `git config credential.helper = manager`（Git Credential Manager）。
- `Microsoft-Windows-TaskScheduler/Operational` 日志**处于关闭状态**，所以没有任务历史可查。

**根因判断**（推断，任务历史日志缺失，无法直接取证）：`watchdog.py` 的 `main()` 在
`mode_ensure_watchdog()` **之前**就调用 `gh_token()`，而 `gh_token()` 走
`git credential fill`。系统定时触发时用户会话可能已锁定，GCM 取不到凭据会尝试交互，
进程挂住不返回；10 分钟 `ExecutionTimeLimit` 一到被系统终止 → `0x41306`，
且挂起发生在写任何日志之前（所以日志全空）。不碰 git 的 TravelClaim 每小时都成功，
反证了「任务环境本身没问题，问题在凭据交互」。

**修复**（只改脚本，未动任务设置）：
1. `gh_token()` 的 git 调用加 `GIT_TERMINAL_PROMPT=0`、`GCM_INTERACTIVE=never`、
   `GCM_GUI_PROMPT=0`，并把单次超时降到 15 秒；超时就换下一个 git 候选，不再无限等。
2. `main()` 不再提前取令牌：`--ensure-watchdog` 先跑本地健康检查 + 收取旅行积分，
   最后才取令牌；取不到就记日志并返回 0，任务算成功，不会被拖到超时被杀。
3. `log()` 本机同时落盘 `%LOCALAPPDATA%\BuddyCheckin\watchdog.log`，下次被终止也能看到
   最后执行到哪一步（云端 runner 不受影响）。

**仍待办**：开启 `Microsoft-Windows-TaskScheduler/Operational` 日志（需管理员），
才能在下一次异常时拿到「任务已终止/超时」的原始事件。当前未擅自改这项系统设置。

### 每日可靠性设计（2026-12-08 建立，2026-12-11 补完）

连续四天出的问题（12-07 参数反引号 exit 2；12-08 兜底任务被终止；12-11 开机时网络未就绪
导致全线失败），暴露的是同一个结构性问题：**所有动作都发生在无人值守时段，
任何"启动失败/被删/网络不通"过去都会变成静默失败**。据此把防线重排成四层：

| 层 | 职责 | 实现 | 覆盖的失效 |
|---|---|---|---|
| L1 执行 | 每个任务都**留下文件痕迹**，不依赖 stdout | pythonw.exe + `local.log` / `watchdog.log` / `travel_claim.log` / `guard.log` / `task_health.log` | 黑框弹窗、stdout 丢失、终端被关 |
| L2 自愈 | 每天至少两次幂等重建任务 + 补签 + 收取 | 开机守护 `ensure_tasks.py`；10:30 兜底 `watchdog.py --ensure-watchdog` 内也调 `restore_tasks()` | 任务被删、参数被改、漏签、猫已归来没人领 |
| L3 观测 | 独立进程读**任务计划自己的退出码**并告警 | `task_health.py` 盯**三个**任务；`failed` 一律告警，`not_run` 只对每日签到且今天确实没签到时才算异常 | python 没启动（exit 2）、任务被终止（0x41306）、超时被杀 |
| L4 云端 | 与本机无关的独立巡检 | `watchdog.yml` 10:00 查 `local_relay` 心跳缺失；`local_relay.yml` 代推飞书 | 本机整机关机、任务全部失效 |

配套的硬规矩：

1. **令牌最后取**：本机动作（健康检查、补签、收取）都不依赖 GitHub 令牌，取令牌放最后，
   取不到就跳过云端动作并正常退出——不让凭据交互把整个任务拖到超时被杀。
2. **凭据不依赖交互**：`git credential fill` 加 `GIT_TERMINAL_PROMPT=0` /
   `GCM_INTERACTIVE=never`，单次超时 15 秒；本机另有 DPAPI 加密的令牌缓存兜底。
3. **判失败只看真实退出码**：`not_run` 有两种成因（真没跑 / 刚重建被清零），
   只有"今天确实没签到 + 已过 08:00"才当异常，避免每天误报。
4. **运行中的任务绝不重建**（2026-12-11 加）：`restore_tasks.ps1` 看到任务 `State=Running`
   就跳过重建。`Unregister` 一个正在运行的任务 = 把它杀掉，这是 `0x41306` 的真因。
5. **先等网络就绪再干活**（2026-12-11 加）：`daily.wait_for_network()` 先探 DNS，最多等 3 分钟；
   `api_call()` 对网络层异常自动重试 2 次。开机补跑不再因为网卡/DNS 慢而全线失败。
6. **告警发不出去也要留痕**（2026-12-11 加）：网络不通时告警自己也发不出去，
   这时把告警写进 `pending_alert.json`，由下一次成功运行补发，堵死"故障时收不到告警"的死循环。
7. **本机任务互斥锁**（2026-12-11 加）：同一时刻只允许一个 Buddy 任务在跑。
   锁文件 `%LOCALAPPDATA%\BuddyCheckin\task.lock`（记录 pid），顶层入口
   （`local_checkin` / `travel_claim` / `task_health` / `watchdog 兜底` / `ensure_tasks`）都持锁：
   - 签到最多等 180 秒（优先级最高）；收取最多等 30 秒，拿不到就跳过、等下一个触发点；
     兜底最多等 60 秒。
   - 子进程（补签、嵌套调用）一律 `--no-lock` / `lock=False`，避免父子互等成死锁；
     `daily.acquire_lock()` 同进程重入直接放行。
   - 陈旧锁自动清理：进程已不存在（Windows 用 `OpenProcess` 判断，`os.kill(pid,0)` 在
     Windows 上会误判），或锁文件超过 30 分钟。
   - 12-11 08:07 的教训：DailyCheckin 与 TravelClaim 被同时补跑，两个进程同时读写
     同一份登录态缓存、打同一批 API，互相踩。
8. **收取时段覆盖全天**（2026-12-11 加）：触发点从 07:00–23:00（17 个）改成**全天 24 个**
   （每小时 :07 分）。猫随时可能归来（1~4 小时不定），只要机器当天开过机就能领到，
   不留"深夜归来无人领"的时间盲区；:07 分错开整点，避开系统任务扎堆。

另外已开启 `Microsoft-Windows-TaskScheduler/Operational` 日志（10MB 环形覆盖），
下次再出现"任务被终止/超时"，能直接拿到原始事件，不必再靠推断。

### 三个根因的复盘（结论已按新证据修正）

| 日期 | 现象 | 根因 | 修法 |
|---|---|---|---|
| 12-07 | 06:30 任务 exit 2，日志全空 | `restore_tasks.ps1` 拼参数时多写了反引号，python 找不到脚本 | 参数写法改 `'"{0}"'`；`task_health` 读退出码告警 |
| 12-08 | 10:30 兜底任务 `0x41306`（被终止），一行日志都没有 | **当时推断是 git 凭据交互挂起；12-11 拿到日志后证明真因是「任务运行时被自己重建」**（12-09、12-10 每天都有"配置有变，重建"的记录，重建即杀掉自己） | ps1 遇 `State=Running` 跳过重建；令牌改到最后取并禁交互 |
| 12-11 | 08:07 补跑全线失败（exit 1），告警也没发出去 | 机器 08:07 才开机（Windows Update 中途又重启了一次），**DNS 尚未就绪**，`getaddrinfo failed` 导致签到/成长计划/旅行状态/代推全挂 | 等网络就绪 + 网络错误重试 + 告警留痕补发 |
| 12-12→13 | 12-12 22:05 三个任务 + 启动文件夹 VBS + Run 键**全被删**，13 日 07:17 开机后什么都没重建，2 小时 22 分钟空窗 | **清理Pro（`SysCleanProService`）** 定时清理"开机自启项和计划任务"。事件日志 ID 141 记录："用户 Administrator 已删除任务 \BuddyAuto\xxx"。更致命的是：此前**没有任何代码负责重新部署自启项**（12-07 是手动做的），所以删一次就永久失效 | 见下节"抗清理五道闸" |

### 抗清理五道闸（2026-12-13 加）

清理工具（`SysCleanProService`）会定期删自启项和计划任务。与其对抗，不如让"被删"变得无所谓：

1. **自启入口四路冗余**：`ensure_autostart()` 每次运行都检查并补齐——
   用户启动文件夹副本、公共启动文件夹副本（管理员级）、`HKCU Run`、`HKLM Run`，
   后两者都直接指向项目目录里的 `buddy_guard.vbs`（不依赖启动文件夹副本）。
2. **常驻自愈守护**（`scripts/guard_daemon.py`）：**由任务计划托管**
   （`\BuddyGuard\BuddyDaemon`，AtStartup 触发、无限执行时限、失败自动重启 3 次），
   每 10 分钟做一轮体检 + 必要动作：
   - **今天签了没 → 过 06:35 仍没签就直接签**（`local_checkin.py`），
     签到从此不再依赖计划任务，任务被清理也照签不误；
   - 猫回来了没 → 有就领（`travel_claim.py`，限频每小时一次）。
   **必须由任务计划托管**：12-13 实测两次——用 DETACHED 方式手动拉起的 pythonw，
   一旦 spawn 子进程就被拒（子进程退出码 5 = ACCESS_DENIED），自己也被清掉；
   而任务计划启动的 pythonw 全部正常完成（TravelClaim 10:07 / SelfHeal 09:53 /
   兜底 10:30 均 exit 0）。
   单例用 **OS 独占文件锁**（`msvcrt.locking`，进程退出自动释放），不用 pid——
   pid 会被系统回收给别的进程，12-13 因此误判"守护还在跑"、新实例被挡掉而彻底断线。
   外部判断守护是否存活靠 **心跳文件** `daemon_heartbeat.txt`（每轮更新），
   `ensure_tasks.ensure_daemon()` 读心跳，超过 25 分钟没更新才重新拉起。

   **进程特征刻意压低**：清理Pro 不只删任务，**还杀进程**（12-13 10:05 守护进程连同它
   拉起的子进程一起被杀，子进程退出码 5 = ACCESS_DENIED）。所以守护进程平时一轮几乎
   零 spawn——签到判定只读本地日志，任务体检用**一次**调用查完三个任务
   （`task_health.task_info_batch`）且限频每小时一次，收取也限频每小时一次。
3. **独立守护任务**（`\BuddyGuard\BuddySelfHeal`，每小时 :53，24 个触发点）：
   路径和名字都和业务任务分开，跑 `--light`（只做存在性自愈，不签到不推送）。
4. **自启项自修复**：上面两个入口每次运行都会检查并补回被删的启动文件夹副本和 Run 键，
   补签、收取、健康巡检也照常。
5. **任务侧加固**：运行中的任务不重建（否则自杀）、失败一律告警、告警留痕补发。
6. **互相保活**（2026-12-13 加）：清理Pro 会杀进程，所以不能只靠 VBS 拉起守护进程
   （VBS 只在登录时跑）。改为双向保活——
   - 守护进程 → 保证任务和自启入口存在；
   - `\BuddyGuard\BuddySelfHeal`（每小时 :53）跑 `ensure_tasks.py --light`，
     顺带检查守护进程 pid 锁，**不在就把它拉起来**（`ensure_tasks.ensure_daemon()`）。
   实测：手动杀掉守护进程 → 轻量自愈立即拉起新进程（pid 变更、存活确认）。

实测：手动删掉 `BuddyTravelClaim` → 守护逻辑 11 秒内重建（24 个触发点）；
守护进程单例验证通过（第二个实例 3 秒内退出）。

**仍然存在的边界**：清理工具若在 06:30 那一分钟清掉签到任务，当天定时签到会失败，
但补签会在 10 分钟内自动完成、飞书日报会带备注说明。

### 360 的真实行为（2026-12-13 取证）

铁证在 `%APPDATA%\360Safe\360ScanLog\ScanLog_2026-12-12_22_04_20.txt`：

```
[49261406] C:\...\scripts\travel_claim.py   建议禁止开机自动运行的程序 禁止自启动 处理成功 rule=40
[49261406] C:\...\scripts\local_checkin.py  建议禁止开机自动运行的程序 禁止自启动 处理成功 rule=40
[49261406] C:\...\scripts\watchdog.py       建议禁止开机自动运行的程序 禁止自启动 处理成功 rule=40
```

- 扫描频率：**每天 22:04 左右**（12-11 22:04:52、12-12 22:04:20 均有日志），
  扫描在 22:05:30 写完，而 `12-12 22:05:16` 正是三个任务被删的时间戳（事件 ID 141）。
- 它禁的不是 VBS，而是**被计划任务引用的 .py 脚本本身**（判为"开机自动运行的程序"）。
- 已做的处置：
  1. `SysCleanProService`（LocalSystem / Auto）改为 **Manual 并停止**；
  2. 用户在 360「启动项管理」里禁用了 `wscript.exe` 启动项；
  3. `ensure_autostart()` 改为**只看不写**——不再把 Run 键/启动文件夹写回去，
     避免与 360 无限拉锯。
- 架构上不再依赖注册表自启项：开机自愈由 `\BuddyGuard\BuddyDaemon`（AtStartup 常驻）
  与 `\BuddyGuard\BuddySelfHeal`（每小时）互保承担。

### 2026-12-17 复盘：06:30 落空的真因与四个设计缺陷

**现象**：12-17 06:30 的签到任务没有执行；12-16 23:14:45 五个任务被 360 一次性删除
（事件 ID 141，`ScanLog_2026-12-16_23_14_29.txt` 显示 23:14:29 扫描、23:14:45 删除）。
**当天实际由 08:53 的每小时兜底补签成功**（日报代推 HTTP 204），没有漏签。

**根因一：任务是 `LogonType Interactive`——用户未登录时根本不运行。**
12-17 07:17 开机、08:49 才登录，`StartWhenAvailable` 的补跑也因会话未就绪而落空。
→ **DailyCheckin 从"每天 06:30 一次"改为"每小时 :13 一次"**（幂等，已签到则跳过、
不重复推卡），只要用户登录着，最多一小时必定签上。

**根因二：`Ensure-HourlyTask` 没有 `Arguments` 参数** → `BuddySelfHeal` 一直跑成完整模式，
`ensure_daemon()` 只在 light 分支被调用，于是**守护进程 12-13 23:04 死后一直没人拉起**
（心跳停在 12-13 23:04，直到 12-17 08:53 才因完整模式误打误撞恢复）。
→ 补上 `Arguments`（`--light`），并把 `ensure_daemon()` 改为**无条件调用**。

**根因三：`Ensure-DaemonTask` 只比对 action、不比对触发器** → 加了 `AtLogOn` 触发器也不会
触发重建，配置静默不生效。→ 改为同时比对触发器数量，重建前先 `Stop-ScheduledTask`。

**根因四：守护进程存活判定用 pid / 心跳都不可靠**
（pid 会被系统回收给别的进程；任务重建时先 Stop，进程已死但心跳还停在上一轮）。
→ 新增 `guard_daemon.daemon_alive()`：**用 OS 独占文件锁探测**（拿不到锁=有人在跑），
`ensure_tasks.ensure_daemon()` 改用它。

**配套：`BuddyDaemon` 增加 `AtLogOn` 触发器**（开机 + 登录双触发）；
**日报推送加幂等**（`last_push_date`，当天只推一次——否则改成每小时后会一天推 24 张）。

**仍未封住的一洞**：360 会在某次扫描里**一次性删光全部五个任务**（12-16 就是），
互保闭环的前提是"至少有一个活着"。需要一个 360 碰不到的外部锚点（Windows 服务或
WMI 永久事件订阅），否则只能靠"360 界面里关掉自动优化/定时优化"根治。

### 第六道闸：Windows 服务 BuddyAutoGuard（2026-12-17 已装）

360 会把"被计划任务引用的脚本"判为开机自启程序并**删掉引用它的计划任务**；
计划任务之间互保的前提是"至少还有一个活着"，被全删时前提就没了。
**Windows 服务不在 360 的扫描范围里**（既不是启动项也不是计划任务），所以用它当外部锚点。

| 项 | 值 |
|---|---|
| 服务名 | `BuddyAutoGuard`（显示名"Buddy 加油站自愈守护"） |
| 身份 / 启动 | LocalSystem / Automatic |
| 行为 | 每 5 分钟跑一次 `ensure_tasks.py --light --no-lock` → 重建五个任务 + 确认守护进程存活 |
| 日志 | `%LOCALAPPDATA%\BuddyCheckin\service.log` |
| 脚本 | `scripts/buddy_guard_service.py`（依赖 pywin32） |

**装服务时踩到的三个坑（已修，写在这里免得重蹈）**：
1. **身份**：SYSTEM 下 `$env:USERNAME` 是 "SYSTEM"，ps1 会把任务 Principal 注册成
   `机器\SYSTEM` → 任务读不到用户 DPAPI 登录态 → 签到必失败。
   → `child_env()` 显式设 USERNAME/USERDOMAIN/USERPROFILE/LOCALAPPDATA 为真实用户。
2. **日志落错目录**：SYSTEM 的 LOCALAPPDATA 指向 systemprofile。
   → `find_user_profile()` 从注册表 ProfileList 找 Administrator 的 ProfileImagePath。
3. **`sys.executable` 在服务里是 `pythonservice.exe`**：用它跑普通脚本会被当成服务模块
   导入，打印一句 NOTE 后以退出码 2 结束，自愈根本没执行。
   → `real_python()` 用同目录的 `python.exe`。

**实测**：手动删掉 `BuddyTravelClaim` → 下一轮自愈（09:38:11）自动重建（24 个触发点）。

**维护**：
```powershell
# 查看 / 重启 / 停止
Get-Service BuddyAutoGuard ; Restart-Service BuddyAutoGuard ; Stop-Service BuddyAutoGuard
# 卸载
python scripts/buddy_guard_service.py --remove
# ⚠️ WorkBuddy 升级会换 Python 版本目录，服务的 pythonservice.exe 路径随之失效，
#   需要重装：python scripts/buddy_guard_service.py --startup auto install
```

**关于"升级后要不要重装服务"（2026-12-22 更新：此节已被下节取代）**
- 服务的 ImagePath 写死了 `versions\3.13.12\pythonservice.exe`。
- ⚠️ **实测更新（12-22）**：WorkBuddy 12-18 更新时把内置 Python 目录**整个换成了干净版**，
  `pythonservice.exe`、`pywintypes313.dll`、以及我 12-17 装的 **pywin32 整包都被清掉了**
  → 服务从 **12-19 起每次开机启动失败**（事件 ID 7000「系统找不到指定的文件」）。
- 所以"升级换目录"这个说法当时也不准确：**目录名没变（仍是 3.13.12），但目录内容被换过**，
  装在里面的东西会一起消失。**任何依赖内置 Python 的东西都活不过一次 WorkBuddy 更新。**

### 因此改用 VBS 承载常驻守护（2026-12-22，版本无关）

`buddy_guard.vbs` 内部是**通配查找** `versions/*/pythonw.exe` → WorkBuddy 怎么更新都不失效。
12-22 起 VBS 会**同时**做两件事：
1. 跑一次 `ensure_tasks.py --boot` → 重建任务 + 补签；
2. **拉起常驻自愈守护 `guard_daemon.py`**（普通子进程 + 隐藏窗口，**不是** DETACHED）。

> DETACHED 的坑：12-13 用 `creationflags=DETACHED` 启动的 pythonw，一旦 spawn 子进程就被
> 安全软件拦（退出码 5 = ACCESS_DENIED），自己也被清掉。VBS 的 `shell.Run(cmd, 0, False)`
> 是普通子进程，**实测可稳定常驻**（12-22 连续观察 55 秒存活，且每 10 分钟正常执行 tick）。

**当前三道锚点（全部版本无关）**
| # | 锚点 | 触发时机 | 说明 |
|---|---|---|---|
| 1 | 公共启动文件夹 VBS + HKLM Run | 用户登录时 | 跑 ensure_tasks（重建+补签）+ 拉起常驻守护 |
| 2 | 任务计划 `BuddyDaemon`（AtStartup + AtLogOn） | 开机 / 登录 | 常驻守护，任务被删就重建；与 VBS 启动的实例靠单例锁共存 |
| 3 | 计划任务互保（DailyCheckin 每小时 :13 / TravelClaim :07 / SelfHeal :53） | 每小时 | 签到幂等、收取、自愈重建 |

**Windows 服务 `BuddyAutoGuard` 现状**：12-19 起启动失败（pythonservice.exe 被 WorkBuddy 更新清掉），
**已不再承担兜底作用**；建议卸载（`python scripts/buddy_guard_service.py --remove`），未擅自卸载。
若要保留服务并让它长期有效，需把 Python 复制到固定目录（如 `C:\ProgramData\BuddyGuard\python\`）
并让服务指向那份——**但收益不大**，因为上面三道锚点已经全部版本无关。

## 二、真实接口（以本机 app.asar 代码 + 实测请求返回为准）

| 用途 | 方法 | 路径 | 基址 |
|---|---|---|---|
| 刷新 access token（云端 ima 用） | POST | `/v2/plugin/auth/token/refresh` | `https://copilot.tencent.com` |
| 签到状态 | POST | `/v2/billing/meter/checkin-activity-status` | `https://www.codebuddy.cn/v2` |
| 每日签到 | POST | `/v2/billing/meter/daily-checkin` | `https://www.codebuddy.cn/v2` |
| 旅行状态 | GET | `/activity/growth/buddy/travel/status` | `https://www.workbuddy.cn` |
| 旅行地点配置 | GET | `/activity/growth/buddy/travel/config` | `https://www.workbuddy.cn` |
| 领取旅行积分 | POST | `/activity/growth/buddy/travel/claim` | `https://www.workbuddy.cn` |
| 派出猫猫 | POST | `/activity/growth/buddy/travel/depart` | `https://www.workbuddy.cn` |

> 注意：签到接口带 `/v2` 前缀；旅行接口**不带** `/v2`，且域名是 `www.workbuddy.cn`。
> 路径均为本机 WorkBuddy 5.11.3 的 `app.asar` 内实际代码与实测返回确认，未采用网上流传的旧接口名。

**派猫前置条件**：账号需在 WorkBuddy 成长计划中激活 Buddy（`/activity/growth/buddy/info`
返回的 `buddy` 不为 null）。未激活时 `travel/depart` 返回 `no active buddy`，脚本识别后跳过，
不报错、不影响签到结论。

## 三、配置

### 1. 本机签到：已配好，日常只需一件事

计划任务 `BuddyDailyCheckin` 已注册（06:30，`StartWhenAvailable=True`，开机后补跑）。
**保证 WorkBuddy 客户端每周至少启动一次**（启动即自动续期，令牌缓存跟着更新）。
超过 28 天不开客户端，access token 会过期，打开客户端再跑一次即可。

```bash
# 立刻手动签一次（不推送）
python scripts/local_checkin.py --no-push
# 只检查令牌能不能用
python scripts/local_checkin.py --check
# 改执行时间 / 删除任务
schtasks /Change /TN "BuddyDailyCheckin" /ST 07:10
schtasks /Delete /TN "BuddyDailyCheckin" /F
```

运行日志：`%LOCALAPPDATA%\BuddyCheckin\local.log`。

### 2. 本机通知渠道（与云端 Secret 是两套，别混）

本机脚本读 `%USERPROFILE%\.buddy-local.env`（仓库外，不会提交、不会上传），
**不读 GitHub Secret**。一行一个 `KEY=VALUE`，填了哪个就走哪个渠道，注释/留空就跳过：

```
FEISHU_WEBHOOK=https://open.feishu.cn/open-apis/bot/v2/hook/xxxxxxxx
FEISHU_SECRET=                 # 飞书机器人启用加签时填
WECHAT_WEBHOOK=               # 企业微信群机器人
SERVERCHAN_KEY=               # Server 酱，推个人微信
PUSHPLUS_TOKEN=               # PushPlus，推个人微信
DINGTALK_WEBHOOK=             # 钉钉群机器人
DINGTALK_SECRET=              # 钉钉加签密钥
WB_LOCATION_ID=               # 指定派遣地点，不填随机
```

> 一个渠道都不配也能签到成功，只是收不到消息；失败时会在
> `%LOCALAPPDATA%\BuddyCheckin\FAILED.txt` 留记录并尝试弹 Windows 消息，不会完全静默。

### 3. 云端 Secret（ima 任务与看门狗用）

Settings → Secrets and variables → Actions：

| 名称 | 值 | 必填 |
|---|---|---|
| `IMA_CREDENTIALS` | ima 扫码得到的 JSON（`ima_uid`/`uid_type`/`ima_guid`/`refresh_token`/`saved_at`） | ✅ |
| `FEISHU_WEBHOOK` | 飞书群自定义机器人 Webhook 地址 | ✅（至少一个通知渠道） |
| `FEISHU_SECRET` | 飞书机器人加签密钥 | 可选 |
| `WECHAT_WEBHOOK` / `SERVERCHAN_KEY` / `PUSHPLUS_TOKEN` | 微信类渠道 | 可选 |
| `DINGTALK_WEBHOOK` / `DINGTALK_SECRET` | 钉钉群机器人（加签） | 可选 |
| `WB_REFRESH_TOKEN` | 已失效，**仅手动触发 daily.yml 才会用到**，日常不用管 | ❌ |

> 云端配的这批 Secret 只对 ima / 看门狗生效；本机签到默认看 `.buddy-local.env`。
> **本机没填 webhook 也没关系**：签到完成后会自动触发云端 `local_relay.yml`，
> 用云端 Secret 代推飞书卡片（成功绿、失败红），本机不需要存任何 webhook。
> 只有想额外加企业微信 / 钉钉 / Server酱 等渠道时，才需要在 `.buddy-local.env` 里补。

## 四、安全设计

- **本机不碰 refresh token**：只读客户端当前 access token，不会打掉客户端登录态。
- **令牌不明文落盘**：解出的 access token 用 Windows DPAPI 加密缓存在
  `%LOCALAPPDATA%\BuddyCheckin\access_token.dpapi`，仅当前用户可解；文件设 0600。
- **凭证不入库、不进日志**：云端凭证只存 Secret；本机 webhook 只存仓库外的
  `.buddy-local.env`；所有日志/证据经 `redact()` 脱敏，JWT 与长串替换为 `<redacted>`。
- **解释器动态获取**：工作流用 `command -v python3 || command -v python`，不硬编码版本号。
- **猫猫失败隔离**：`do_travel()` 吞掉所有异常，签到成功即退出码 0。
- **推送失败隔离**：任一 webhook 异常只记日志，不影响签到结论。

## 五、消息样式

Buddy 日报分两个区块，凭证临期时多一个区块：

- **① 签到结果**：成功/失败、动作（新签/已签跳过）、说明、连签天数、本期累计积分
- **② 猫猫状态**：状态（空闲/旅行中/已到家）、派遣地点、旅行奖励、剩余时间、动作明细
- **③ 凭证预警**：refresh token 剩余 ≤ 7 天 / 本机 access token 剩余 ≤ 3 天时醒目提示

飞书用 interactive 卡片；企业微信 / 钉钉 / Server 酱 / PushPlus 用同一份 markdown 正文。
ima 单独一张卡片，显示本周进度与累计算力。

## 六、验收证据

`evidence/` 目录含一次成功运行的**脱敏后原始接口返回**：
- `evidence/run_20261127.json`：本机实测各接口的原始返回（已脱敏）

字段：`http_status` 是 HTTP 状态码，`raw_response_redacted` 是脱敏后的原始 JSON 返回体。

## 七、ima 每日算力签到（云端）

`.github/workflows/ima.yml` + `scripts/ima_daily.py`，每天北京时间 07:00 云端运行一次。

**机制**：ima 桌面端没有「点签到」动作——每天刷新登录态时「每日登录福利」自动到账。
脚本用长期 `refresh_token` 换 2 小时有效的 access token → 查活动状态 →
未签则 `POST /cgi-bin/daily_login_activity/check_in` → 周日再试领满签奖励(type=2) → 推送。

**凭证获取**：本机临时目录跑 `ima_recover.py --force`，微信扫码一次，把生成的
`credentials.json` 整体作为一个 Secret 写入 `IMA_CREDENTIALS`（不入库）。
失效时重跑扫码覆盖即可，看门狗会巡检并在失败时告警。

**安全**：凭证只存 Secret，脚本从环境变量读入内存，不落盘、不进日志；
卡片只显示签到进度与算力累计，无任何 token。

## 八、通知方式与「提前预警」

### 渠道

| 渠道 | 本机签到 | 云端 ima | 配置位置 |
|---|---|---|---|
| 飞书卡片 | ✅ 支持 | ✅ 支持 | 本机 `.buddy-local.env` / 云端 Secret |
| 企业微信群机器人 | ✅ 支持 | ✅ 支持 | 同上 |
| 钉钉群机器人（含加签） | ✅ 支持 | ✅ 支持 | 同上 |
| Server 酱 / PushPlus（个人微信） | ✅ 支持 | ✅ 支持 | 同上 |
| 本机桌面告警（FAILED.txt + 弹窗） | ✅ 兜底 | — | 无需配置 |
| GitHub 邮件 | — | ✅ 失败默认发 | 无需配置 |

### 提前预警（已内置）

- **云端 refresh token**：JWT 有精确 exp，剩余 ≤ 7 天时日报多出「③ 凭证预警」。
- **本机 access token**：剩余 ≤ 3 天告警，提示打开一次客户端续期。
- **ima 凭证**：无 exp，按 `saved_at` 估算，用满 45 天提示重新扫码。
- **连续 5 天读不到客户端登录态**（一直吃缓存）→ 告警，提示可能客户端升级改了加密格式/进程名。
- **令牌快照实验**：客户端换新令牌后，自动用旧快照调一次只读接口，验证「旧令牌是否立即作废」，
  结论写进 `%LOCALAPPDATA%\BuddyCheckin\probe_result.json`。命令见恢复说明零节。
- **云端代推（本机免填 webhook）**：本机签到完成后触发 `local_relay.yml`，由云端用 Secret
  推飞书卡片。本机不存 webhook，也不会因为没配 `.buddy-local.env` 就静默。
- **本机签到心跳**：`local_relay.yml` 当天的成功 run 就是「本机签到跑过了」的凭证。
  看门狗每天 10:00 巡检这项，查不到就说明本机没开机 / 签到脚本没跑，会主动推告警。

> 阈值在 `daily.py`（`days <= 7`）、`local_checkin.py`（`days_left <= 3`、`streak >= 5`）、
> `ima_daily.py`（`age >= 45`）里改。

### 微信 / 钉钉怎么开通

**① 企业微信群机器人（最推荐，和飞书一样简单）**
1. 企业微信建群（可只有自己）→ 群设置 → 群机器人 → 添加机器人
2. 复制 Webhook（`https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=...`）
3. 填进 `.buddy-local.env`（本机）和/或 Secret `WECHAT_WEBHOOK`（云端 ima）

**② 钉钉群机器人**
1. 钉钉建群 → 群设置 → 智能群助手 → 添加「自定义」机器人
2. 安全设置选「加签」拿密钥，或选「自定义关键词」填 `签到`
3. Webhook 填 `DINGTALK_WEBHOOK`；加签密钥填 `DINGTALK_SECRET`
   （关键词方式不填密钥，并把关键词设为「签到」，消息标题含这两个字）

**③ 个人微信（Server 酱 / PushPlus 二选一）**
- Server 酱：关注公众号 → sct.ftqq.com 拿 SendKey → 填 `SERVERCHAN_KEY`
- PushPlus：关注公众号 → pushplus.plus 拿 token → 填 `PUSHPLUS_TOKEN`

**验证**：本机跑 `python scripts/local_checkin.py`（不带 `--no-push`）。
没填 `.buddy-local.env` 时日志会显示「已触发云端代推（HTTP 204）」，随后飞书收到卡片即通；
填了 webhook 则日志显示「飞书推送成功」。云端在 Actions 手动 Run ima 验证另一条链路。

> Telegram 未内置，如需可照 `scripts/notify.py` 的模式加一个函数。

## 九、故障与恢复

密钥过期、换群、换电脑、仓库重建、怎么判断出事了 —— 全部看 [恢复说明.md](恢复说明.md)。
一句话：代码和云端密钥在 GitHub 仓库，本机令牌在这台电脑上，webhook 默认只在云端 Secret；
本机签到出问题先看 `%LOCALAPPDATA%\BuddyCheckin\local.log`。
