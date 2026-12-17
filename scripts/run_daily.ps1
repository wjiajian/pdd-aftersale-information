<#
.SYNOPSIS
    Windows 任务计划程序每日定时静默运行入口。
.DESCRIPTION
    - 自动确保项目内 uv 与 .venv 就绪；
    - 使用 .venv\Scripts\pythonw.exe 无控制台窗口方式拉起主程序，避免黑框遮挡前台影刀 RPA；
    - 标准输出/错误写入 logs\launcher_YYYYMMDD.log。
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

$DateTag = Get-Date -Format "yyyyMMdd"
$LogFile = Join-Path $LogsDir "launcher_$DateTag.log"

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
