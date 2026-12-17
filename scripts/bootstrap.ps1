<#
.SYNOPSIS
    自动检测或安装 uv 到项目目录 (.tools\uv\uv.exe)，并同步 Python 3.11 虚拟环境与依赖。
.DESCRIPTION
    适用于任意 Windows 运行机（兼容 Windows PowerShell 5.1）。
    - 优先复用项目本地 .tools\uv\uv.exe 或系统 PATH 中的 uv；
    - 若均不存在，自动下载安装 uv 到 .tools\uv（不修改系统 PATH）；
    - 将 uv 托管的 Python 解释器与缓存均保存在项目 .tools 目录内，实现工作目录自包含。
#>
[CmdletBinding()]
param(
    [switch]$Frozen,
    [switch]$ForceLocalUv,
    [switch]$Quiet
)

$ErrorActionPreference = "Stop"

$ProjectRoot = Split-Path -Parent $PSScriptRoot
$ToolsDir = Join-Path $ProjectRoot ".tools"
$UvDir = Join-Path $ToolsDir "uv"
$LocalUvExe = Join-Path $UvDir "uv.exe"
$PythonInstallDir = Join-Path $ToolsDir "python"
$UvCacheDir = Join-Path $ToolsDir "uv-cache"

function Write-Info([string]$Message) {
    if (-not $Quiet) {
        Write-Host "[bootstrap] $Message"
    }
}

# 将 Python 解释器与缓存收敛在项目目录内，保持环境完全自包含
$env:UV_PYTHON_INSTALL_DIR = $PythonInstallDir
$env:UV_CACHE_DIR = $UvCacheDir
$env:UV_PYTHON_PREFERENCE = "only-managed"

function Resolve-UvCommand {
    if (Test-Path -LiteralPath $LocalUvExe) {
        return $LocalUvExe
    }
    if (-not $ForceLocalUv) {
        $sysUv = Get-Command uv -ErrorAction SilentlyContinue
        if ($sysUv -and $sysUv.Source) {
            return $sysUv.Source
        }
    }
    return $null
}

function Install-LocalUv {
    Write-Info "未检测到 uv，正在安装到项目目录: $UvDir"
    New-Item -ItemType Directory -Force -Path $UvDir | Out-Null

    [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
    $env:UV_INSTALL_DIR = $UvDir
    $env:UV_NO_MODIFY_PATH = "1"

    try {
        $installScript = Invoke-RestMethod -Uri "https://astral.sh/uv/install.ps1" -TimeoutSec 60
        Invoke-Expression $installScript
    }
    catch {
        Write-Info "官方 install.ps1 安装失败 ($($_.Exception.Message))，尝试直接下载 GitHub Release 压缩包..."
        $zipPath = Join-Path $ToolsDir "uv-x86_64-pc-windows-msvc.zip"
        $releaseUrl = "https://github.com/astral-sh/uv/releases/latest/download/uv-x86_64-pc-windows-msvc.zip"
        Invoke-WebRequest -Uri $releaseUrl -OutFile $zipPath -UseBasicParsing -TimeoutSec 120
        Expand-Archive -Path $zipPath -DestinationPath $UvDir -Force
        Remove-Item -LiteralPath $zipPath -Force -ErrorAction SilentlyContinue
    }

    if (-not (Test-Path -LiteralPath $LocalUvExe)) {
        throw "uv 自动安装失败，未找到 $LocalUvExe"
    }
    Write-Info "uv 安装完成: $LocalUvExe"
    return $LocalUvExe
}

$uvCmd = Resolve-UvCommand
if (-not $uvCmd) {
    $uvCmd = Install-LocalUv
} else {
    Write-Info "使用已有 uv: $uvCmd"
}

$uvVersion = & $uvCmd --version
Write-Info "uv 版本: $uvVersion"

Push-Location $ProjectRoot
try {
    $syncArgs = @("sync", "--python", "3.11")
    $lockFile = Join-Path $ProjectRoot "uv.lock"
    if ($Frozen -and (Test-Path -LiteralPath $lockFile)) {
        $syncArgs += "--frozen"
    }
    Write-Info "正在同步项目环境 (uv $($syncArgs -join ' '))..."
    & $uvCmd @syncArgs
    if ($LASTEXITCODE -ne 0) {
        throw "uv sync 执行失败，退出码: $LASTEXITCODE"
    }
    Write-Info "项目环境同步完成: $(Join-Path $ProjectRoot '.venv')"
}
finally {
    Pop-Location
}
