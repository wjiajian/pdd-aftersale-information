<#
.SYNOPSIS
    Windows 任务计划程序每日定时静默运行入口。
.DESCRIPTION
    - 自动确保项目内 uv 与 .venv 就绪；
    - 使用 .venv\Scripts\pythonw.exe 无控制台窗口方式拉起主程序，避免黑框遮挡前台影刀 RPA；
    - 标准输出/错误写入 logs\launcher_YYYY-MM-DD-NN.log（按日期与当日运行次数分文件，保留 14 天）。
#>
[CmdletBinding()]
param(
    [string]$SubCommand = "run",
    [string]$Dt = ""
)

$ErrorActionPreference = "Stop"

$ProjectRoot = Split-Path -Parent $PSScriptRoot
$LogsDir = Join-Path $ProjectRoot "logs"
New-Item -ItemType Directory -Force -Path $LogsDir | Out-Null

$Cutoff = (Get-Date).AddDays(-14)
Get-ChildItem -Path $LogsDir -Filter "launcher_*.log" -File -ErrorAction SilentlyContinue |
    Where-Object { $_.LastWriteTime -lt $Cutoff } |
    Remove-Item -Force -ErrorAction SilentlyContinue

$DateTag = Get-Date -Format "yyyy-MM-dd"
$MaxSeq = 0
Get-ChildItem -Path $LogsDir -Filter "launcher_$DateTag-*.log" -File -ErrorAction SilentlyContinue | ForEach-Object {
    if ($_.Name -match "^launcher_$([regex]::Escape($DateTag))-(\d+)\.log$") {
        $n = [int]$Matches[1]
        if ($n -gt $MaxSeq) { $MaxSeq = $n }
    }
}
$Seq = $MaxSeq + 1
$LogFile = $null
while ($true) {
    $Candidate = Join-Path $LogsDir ("launcher_{0}-{1:D2}.log" -f $DateTag, $Seq)
    try {
        $fs = [System.IO.File]::Open(
            $Candidate,
            [System.IO.FileMode]::CreateNew,
            [System.IO.FileAccess]::Write,
            [System.IO.FileShare]::None
        )
        $fs.Close()
        $LogFile = $Candidate
        break
    } catch [System.IO.IOException] {
        $Seq += 1
    }
}

function Write-LauncherLog([string]$Message) {
    $ts = Get-Date -Format "yyyy-MM-dd HH:mm:ss"
    Add-Content -Path $LogFile -Value "[$ts] $Message" -Encoding UTF8
}

$VenvPythonW = Join-Path $ProjectRoot ".venv\Scripts\pythonw.exe"
$BootstrapScript = Join-Path $PSScriptRoot "bootstrap.ps1"

if (-not (Test-Path -LiteralPath $VenvPythonW)) {
    Write-LauncherLog "未找到虚拟环境，先执行 bootstrap.ps1 ..."
    & powershell.exe -NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File $BootstrapScript -Frozen -Quiet *>> $LogFile
    if ($LASTEXITCODE -ne 0) {
        Write-LauncherLog "bootstrap.ps1 失败，退出码: $LASTEXITCODE"
        exit $LASTEXITCODE
    }
}

$pyArgs = @("-m", "pdd_aftersale.cli", $SubCommand)
if ($SubCommand -eq "run" -and -not [string]::IsNullOrWhiteSpace($Dt)) {
    $pyArgs += @("--dt", $Dt)
}

Write-LauncherLog "启动任务: pdd_aftersale.cli $($pyArgs -join ' ')"
$proc = Start-Process -FilePath $VenvPythonW `
    -ArgumentList $pyArgs `
    -WorkingDirectory $ProjectRoot `
    -WindowStyle Hidden `
    -Wait `
    -PassThru

Write-LauncherLog "任务结束，退出码: $($proc.ExitCode)"
exit $proc.ExitCode
