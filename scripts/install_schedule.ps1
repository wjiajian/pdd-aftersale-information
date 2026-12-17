<#
.SYNOPSIS
    配置或管理 Windows 任务计划程序的每日定时抓取任务。
.DESCRIPTION
    适用于 Windows PowerShell 5.1：
    - 按「命令行参数 > 系统/用户环境变量 > .env 文件 > 默认值」优先级读取 SCHEDULE_TIME（默认 13:00，即下午 1 点）与 SCHEDULE_TASK_NAME；
    - 注册或更新当前用户交互式会话下的每日计划任务，静默调用 scripts\run_daily.ps1（后台 pythonw.exe，不抢焦点）；
    - 支持 -Status 查看任务状态、-Uninstall 移除计划任务、-DryRun 预览生效配置而不改动系统计划任务。
.EXAMPLE
    powershell -NoProfile -ExecutionPolicy Bypass -File scripts\install_schedule.ps1
.EXAMPLE
    powershell -NoProfile -ExecutionPolicy Bypass -File scripts\install_schedule.ps1 -Time 13:30
.EXAMPLE
    powershell -NoProfile -ExecutionPolicy Bypass -File scripts\install_schedule.ps1 -Status
.EXAMPLE
    powershell -NoProfile -ExecutionPolicy Bypass -File scripts\install_schedule.ps1 -Uninstall
#>
[CmdletBinding()]
param(
    [string]$Time = "",
    [string]$TaskName = "",
    [string]$EnvFile = "",
    [switch]$Uninstall,
    [switch]$Status,
    [switch]$DryRun
)

$ErrorActionPreference = "Stop"

$ProjectRoot = Split-Path -Parent $PSScriptRoot
$RunDailyScript = Join-Path $PSScriptRoot "run_daily.ps1"
if ([string]::IsNullOrWhiteSpace($EnvFile)) {
    $EnvFile = Join-Path $ProjectRoot ".env"
}

function Read-DotEnvFile([string]$Path) {
    $values = @{}
    if (-not (Test-Path -LiteralPath $Path)) {
        return $values
    }
    $lines = [System.IO.File]::ReadAllLines($Path, [System.Text.Encoding]::UTF8)
    foreach ($rawLine in $lines) {
        $line = $rawLine.Trim()
        if ([string]::IsNullOrWhiteSpace($line) -or $line.StartsWith("#")) {
            continue
        }
        if ($line.StartsWith("export ")) {
            $line = $line.Substring(7).Trim()
        }
        $eqIdx = $line.IndexOf("=")
        if ($eqIdx -le 0) {
            continue
        }
        $key = $line.Substring(0, $eqIdx).Trim()
        $val = $line.Substring($eqIdx + 1).Trim()
        if ($val.Length -ge 2 -and (($val.StartsWith('"') -and $val.EndsWith('"')) -or ($val.StartsWith("'") -and $val.EndsWith("'")))) {
            $val = $val.Substring(1, $val.Length - 2)
        } else {
            $commentIdx = $val.IndexOf(" #")
            if ($commentIdx -ge 0) {
                $val = $val.Substring(0, $commentIdx).Trim()
            }
        }
        $values[$key] = $val
    }
    return $values
}

function Resolve-ConfigValue(
    [string]$CliValue,
    [string]$EnvKey,
    [hashtable]$DotEnv,
    [string]$DefaultValue
) {
    if (-not [string]::IsNullOrWhiteSpace($CliValue)) {
        return @{ Value = $CliValue.Trim(); Source = "cli" }
    }
    $envVal = [System.Environment]::GetEnvironmentVariable($EnvKey)
    if (-not [string]::IsNullOrWhiteSpace($envVal)) {
        return @{ Value = $envVal.Trim(); Source = "env" }
    }
    if ($DotEnv.ContainsKey($EnvKey) -and -not [string]::IsNullOrWhiteSpace($DotEnv[$EnvKey])) {
        return @{ Value = $DotEnv[$EnvKey].Trim(); Source = "dotenv" }
    }
    return @{ Value = $DefaultValue; Source = "default" }
}

function Normalize-ScheduleTime([string]$RawTime) {
    $trimmed = $RawTime.Trim()
    if ($trimmed -notmatch '^([01]?\d|2[0-3]):([0-5]\d)$') {
        throw "SCHEDULE_TIME 格式错误（需为 24 小时制 HH:MM，例如 13:00），当前值: '$RawTime'"
    }
    $hour = [int]$Matches[1]
    $minute = [int]$Matches[2]
    return ("{0:D2}:{1:D2}" -f $hour, $minute)
}

if (-not (Test-Path -LiteralPath $RunDailyScript)) {
    throw "未找到每日执行入口脚本: $RunDailyScript"
}

$dotEnv = Read-DotEnvFile -Path $EnvFile
$timeResolved = Resolve-ConfigValue -CliValue $Time -EnvKey "SCHEDULE_TIME" -DotEnv $dotEnv -DefaultValue "13:00"
$nameResolved = Resolve-ConfigValue -CliValue $TaskName -EnvKey "SCHEDULE_TASK_NAME" -DotEnv $dotEnv -DefaultValue "PddAftersaleDailyScrape"

$NormalizedTime = Normalize-ScheduleTime -RawTime $timeResolved.Value
$ResolvedTaskName = $nameResolved.Value

if ($Status) {
    $existing = Get-ScheduledTask -TaskName $ResolvedTaskName -ErrorAction SilentlyContinue
    if (-not $existing) {
        Write-Host "[schedule] 尚未注册计划任务: $ResolvedTaskName"
        Write-Host "[schedule] 当前生效配置: SCHEDULE_TIME=$NormalizedTime (source=$($timeResolved.Source)), EnvFile=$EnvFile"
        exit 0
    }
    $info = Get-ScheduledTaskInfo -TaskName $ResolvedTaskName
    $triggerTimes = @($existing.Triggers | ForEach-Object { $_.StartBoundary }) -join ", "
    Write-Host "[schedule] 任务名称   : $($existing.TaskName)"
    Write-Host "[schedule] 任务状态   : $($existing.State)"
    Write-Host "[schedule] 触发配置   : $triggerTimes"
    Write-Host "[schedule] 下次运行   : $($info.NextRunTime)"
    Write-Host "[schedule] 上次运行   : $($info.LastRunTime)"
    Write-Host "[schedule] 上次退出码 : $($info.LastTaskResult)"
    exit 0
}

if ($Uninstall) {
    if ($DryRun) {
        Write-Host "[schedule] [DRY-RUN] 将移除计划任务: $ResolvedTaskName"
        exit 0
    }
    $existing = Get-ScheduledTask -TaskName $ResolvedTaskName -ErrorAction SilentlyContinue
    if (-not $existing) {
        Write-Host "[schedule] 计划任务不存在，无需移除: $ResolvedTaskName"
        exit 0
    }
    Unregister-ScheduledTask -TaskName $ResolvedTaskName -Confirm:$false
    Write-Host "[schedule] 已移除计划任务: $ResolvedTaskName"
    exit 0
}

$actionArgs = "-NoProfile -NonInteractive -ExecutionPolicy Bypass -WindowStyle Hidden -File `"$RunDailyScript`""
$currentUser = if ([string]::IsNullOrWhiteSpace($env:USERDOMAIN)) {
    $env:USERNAME
} else {
    "$($env:USERDOMAIN)\$($env:USERNAME)"
}

if ($DryRun) {
    Write-Host "[schedule] [DRY-RUN] 计划任务配置预览："
    Write-Host "  TaskName   : $ResolvedTaskName (source=$($nameResolved.Source))"
    Write-Host "  DailyTime  : $NormalizedTime (source=$($timeResolved.Source))"
    Write-Host "  EnvFile    : $EnvFile"
    Write-Host "  RunAsUser  : $currentUser (Interactive, Limited)"
    Write-Host "  WorkDir    : $ProjectRoot"
    Write-Host "  Action     : powershell.exe $actionArgs"
    exit 0
}

$triggerAt = [datetime]::ParseExact(
    $NormalizedTime,
    "HH:mm",
    [System.Globalization.CultureInfo]::InvariantCulture
)

$action = New-ScheduledTaskAction `
    -Execute "powershell.exe" `
    -Argument $actionArgs `
    -WorkingDirectory $ProjectRoot

$trigger = New-ScheduledTaskTrigger -Daily -At $triggerAt

# 必须使用 Interactive 登录类型，确保 ego-browser 可访问当前用户的浏览器 Profile 与 Cookie
$principal = New-ScheduledTaskPrincipal `
    -UserId $currentUser `
    -LogonType Interactive `
    -RunLevel Limited

$taskSettings = New-ScheduledTaskSettingsSet `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -StartWhenAvailable `
    -MultipleInstances IgnoreNew `
    -ExecutionTimeLimit (New-TimeSpan -Hours 6)

Register-ScheduledTask `
    -TaskName $ResolvedTaskName `
    -Action $action `
    -Trigger $trigger `
    -Principal $principal `
    -Settings $taskSettings `
    -Description "拼多多售后与订单商品信息每日后台抓取（由 scripts/install_schedule.ps1 生成，触发时间 $NormalizedTime）" `
    -Force | Out-Null

$registeredInfo = Get-ScheduledTaskInfo -TaskName $ResolvedTaskName
Write-Host "[schedule] 定时任务已配置完成："
Write-Host "  TaskName   : $ResolvedTaskName"
Write-Host "  DailyTime  : 每天 $NormalizedTime (source=$($timeResolved.Source))"
Write-Host "  NextRun    : $($registeredInfo.NextRunTime)"
Write-Host "  RunScript  : $RunDailyScript"
