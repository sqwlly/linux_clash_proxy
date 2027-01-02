<#
.SYNOPSIS
Windows + Clash Verge (Rev) 全自动一键安装与自启脚本。

.DESCRIPTION
无需手动复制脚本、无需手动改配置，一键完成：
1. 自动将本项目 (cproxy) 安装到当前 Python 环境；
2. 自动定位本机 Clash Verge (Rev) 目录，将全局扩展脚本直接注入 `profiles\Script.js` 并在 `profiles.yaml` 中自动挂载；
3. 自动读取 Clash Verge 的 `external-controller`、`secret` 与 `mixed-port` 生成旁路配置；
4. 自动注册 Windows 登录无黑框后台自启（支持计划任务 + 启动文件夹双回退，无需管理员权限也能成功）并立即拉起守护进程；
5. 立即执行一次首轮状态巡检。
#>

param(
    [string]$Controller = "",
    [string]$Secret = "",
    [int]$MixedPort = 0,
    [string]$VergeDir = "",
    [switch]$SkipPipInstall,
    [switch]$NoTui,
    [switch]$NoKeepalive,
    [switch]$Uninstall
)

$ErrorActionPreference = "Stop"
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
$OutputEncoding = [System.Text.UTF8Encoding]::new($false)
$env:PYTHONIOENCODING = "utf-8"
$TaskName = "cproxy-verge-daemon"
$StartupDir = [Environment]::GetFolderPath("Startup")
$StartupVbs = Join-Path $StartupDir "$TaskName.vbs"
$StartupLnk = Join-Path $StartupDir "$TaskName.lnk"
$RepoRoot = Split-Path -Parent (Split-Path -Parent $PSScriptRoot)

function Stop-ExistingVergeDaemon {
    Stop-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
    Get-CimInstance Win32_Process -Filter "Name LIKE 'python%.exe' OR Name = 'cproxy-daemon.exe'" -ErrorAction SilentlyContinue |
        Where-Object { $_.CommandLine -match "cproxy\.cli\s+verge\s+daemon" } |
        ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
    Start-Sleep -Milliseconds 500
}

function Assert-NativeSuccess([string]$Step) {
    if ($LASTEXITCODE -ne 0) {
        throw "$Step 失败，退出码: $LASTEXITCODE"
    }
}

if ($Uninstall) {
    Write-Host "[1/3] 正在停止运行中的旁路守护进程..." -ForegroundColor Cyan
    Stop-ExistingVergeDaemon
    Write-Host "[2/3] 正在移除计划任务、开机启动项与守护进程副本..." -ForegroundColor Cyan
    Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false -ErrorAction SilentlyContinue
    if (Test-Path $StartupVbs) {
        Remove-Item $StartupVbs -Force -ErrorAction SilentlyContinue
    }
    if (Test-Path $StartupLnk) {
        Remove-Item $StartupLnk -Force -ErrorAction SilentlyContinue
    }
    $PyForUninstall = Get-Command python.exe -ErrorAction SilentlyContinue
    if (-not $PyForUninstall) {
        $PyForUninstall = Get-Command py.exe -ErrorAction SilentlyContinue
    }
    if ($PyForUninstall) {
        try {
            $PyExePath = & $PyForUninstall.Source -c "import sys; print(sys.executable)" 2>$null
            if ($PyExePath) {
                $DaemonCopy = Join-Path (Split-Path -Parent $PyExePath.Trim()) "cproxy-daemon.exe"
                if (Test-Path $DaemonCopy) {
                    Remove-Item $DaemonCopy -Force -ErrorAction SilentlyContinue
                }
            }
        } catch {
            # 忽略卸载清理时的非致命错误
        }
    }
    $DaemonCmd = Get-Command cproxy-daemon.exe -ErrorAction SilentlyContinue
    if ($DaemonCmd -and (Test-Path $DaemonCmd.Source)) {
        Remove-Item $DaemonCmd.Source -Force -ErrorAction SilentlyContinue
    }
    Write-Host "[3/3] 已完成卸载: $TaskName" -ForegroundColor Green
    exit 0
}

# 1. 检测 Python 环境
$PyCmd = Get-Command python.exe -ErrorAction SilentlyContinue
if (-not $PyCmd) {
    $PyCmd = Get-Command py.exe -ErrorAction SilentlyContinue
}
if (-not $PyCmd) {
    Write-Error "未检测到 Python (>=3.11)，请先安装 Python 并勾选 Add Python to PATH。"
    exit 1
}
$PythonInfo = & $PyCmd.Source -c "import json,sys; print(json.dumps({'executable':sys.executable,'version':list(sys.version_info[:2])}))"
Assert-NativeSuccess "Python 环境检测"
$PythonInfo = $PythonInfo | ConvertFrom-Json
if ($PythonInfo.version[0] -lt 3 -or ($PythonInfo.version[0] -eq 3 -and $PythonInfo.version[1] -lt 11)) {
    throw "cproxy 需要 Python >= 3.11，当前为 $($PythonInfo.version -join '.')"
}
$PythonExe = $PythonInfo.executable
$PythonDir = Split-Path -Parent $PythonExe
$PythonwCandidate = Join-Path $PythonDir "pythonw.exe"
$HasPythonw = $false
if (Test-Path $PythonwCandidate) {
    $PythonwExe = $PythonwCandidate
    $HasPythonw = $true
} else {
    $PwCmd = Get-Command pythonw.exe -ErrorAction SilentlyContinue
    if ($PwCmd) {
        $PythonwExe = $PwCmd.Source
        $HasPythonw = $true
    } else {
        $PythonwExe = $PythonExe
        Write-Warning "未找到 pythonw.exe，将回退到隐藏窗口启动方式以避免登录弹窗。"
    }
}

# 2. 自动安装 cproxy 包（默认包含 [keepalive,tui] 与 Linux install.sh 对齐，可用 -NoKeepalive / -NoTui 跳过）
if (-not $SkipPipInstall -and (Test-Path (Join-Path $RepoRoot "pyproject.toml"))) {
    $Extras = @()
    if (-not $NoKeepalive) { $Extras += "keepalive" }
    if (-not $NoTui) { $Extras += "tui" }
    $InstallSpec = if ($Extras.Count -gt 0) { "${RepoRoot}[$($Extras -join ',')]" } else { $RepoRoot }
    Write-Host "==> [1/4] 正在安装 cproxy Python 包 ($InstallSpec)..." -ForegroundColor Cyan
    & $PythonExe -m pip install --upgrade --upgrade-strategy only-if-needed $InstallSpec
    Assert-NativeSuccess "cproxy 安装"
} else {
    Write-Host "==> [1/4] 跳过 pip 安装，使用现有 cproxy 环境..." -ForegroundColor Cyan
}

# 3. 一键注入 Clash Verge 全局扩展脚本 + 生成旁路配置（Secret 通过环境变量传递，避免进进程命令行日志）
Write-Host "==> [2/4] 正在自动对接 Clash Verge 并注入全局扩展脚本..." -ForegroundColor Cyan
$InstallArgs = @("-m", "cproxy.cli", "verge", "install")
if ($Controller) { $InstallArgs += @("--controller", $Controller) }
if ($MixedPort -gt 0) { $InstallArgs += @("--mixed-port", "$MixedPort") }
if ($VergeDir) { $InstallArgs += @("--verge-dir", $VergeDir) }
$PrevSecretEnv = $env:CPROXY_VERGE_SECRET
try {
    if ($Secret) { $env:CPROXY_VERGE_SECRET = $Secret }
    & $PythonExe @InstallArgs
    Assert-NativeSuccess "Clash Verge 旁路集成"
} finally {
    if ($null -eq $PrevSecretEnv) {
        Remove-Item Env:CPROXY_VERGE_SECRET -ErrorAction SilentlyContinue
    } else {
        $env:CPROXY_VERGE_SECRET = $PrevSecretEnv
    }
}

# 4. 注册开机自启并立即拉起后台无窗口守护进程
Write-Host "==> [3/4] 正在注册后台常驻守护进程 ($TaskName)..." -ForegroundColor Cyan
Stop-ExistingVergeDaemon
$DaemonExe = Join-Path $PythonDir "cproxy-daemon.exe"
$PythonwInSameDir = ($HasPythonw -and ((Split-Path -Parent $PythonwExe) -ieq $PythonDir))
if ($PythonwInSameDir) {
    try {
        # 对比哈希确保 Python 升级后不会遗留旧 DLL 绑定的失效副本
        $NeedCopy = -not (Test-Path $DaemonExe)
        if (-not $NeedCopy) {
            $SrcHash = (Get-FileHash -Algorithm SHA256 -Path $PythonwExe).Hash
            $DstHash = (Get-FileHash -Algorithm SHA256 -Path $DaemonExe).Hash
            $NeedCopy = ($SrcHash -ne $DstHash)
        }
        if ($NeedCopy) {
            Copy-Item -Path $PythonwExe -Destination $DaemonExe -Force -ErrorAction Stop
        }
    } catch [System.UnauthorizedAccessException] {
        Write-Warning "无权写入 $PythonDir，将直接使用 $PythonwExe 运行后台守护进程。"
        $DaemonExe = $PythonwExe
    } catch {
        Write-Warning "无法创建守护进程副本 $DaemonExe（$($_.Exception.Message)），将直接使用 $PythonwExe。"
        $DaemonExe = $PythonwExe
    }
} else {
    $DaemonExe = $PythonwExe
    if ($HasPythonw) {
        Write-Warning "pythonw.exe ($PythonwExe) 与当前 Python ($PythonDir) 不在同一目录，跳过复制 cproxy-daemon.exe。"
    }
}

$RegisteredTaskOk = $false
try {
    if (-not $HasPythonw) {
        Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false -ErrorAction SilentlyContinue
        throw "缺少 pythonw.exe，跳过交互式计划任务注册并改用隐藏窗口回退路径"
    }
    $Action = New-ScheduledTaskAction -Execute $DaemonExe -Argument "-m cproxy.cli verge daemon"
    $Trigger = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME
    $Settings = New-ScheduledTaskSettingsSet `
        -AllowStartIfOnBatteries `
        -DontStopIfGoingOnBatteries `
        -ExecutionTimeLimit ([TimeSpan]::Zero) `
        -RestartCount 999 `
        -RestartInterval (New-TimeSpan -Minutes 1)
    Register-ScheduledTask -TaskName $TaskName -Action $Action -Trigger $Trigger -Settings $Settings -Force -ErrorAction Stop | Out-Null
    Start-ScheduledTask -TaskName $TaskName -ErrorAction Stop
    $RegisteredTaskOk = $true
    if (Test-Path $StartupVbs) {
        Remove-Item $StartupVbs -Force -ErrorAction SilentlyContinue
    }
    if (Test-Path $StartupLnk) {
        Remove-Item $StartupLnk -Force -ErrorAction SilentlyContinue
    }
    Write-Host "    已注册并启动 Windows 计划任务: $TaskName" -ForegroundColor Green
} catch {
    # 非管理员权限下回退到用户 Startup 原生快捷方式 (.lnk)，避免依赖 Win11 24H2+ 逐步弃用的 VBScript (.vbs)
    if (Test-Path $StartupVbs) {
        Remove-Item $StartupVbs -Force -ErrorAction SilentlyContinue
    }
    $WshShell = New-Object -ComObject WScript.Shell
    $Shortcut = $WshShell.CreateShortcut($StartupLnk)
    $Shortcut.TargetPath = $DaemonExe
    $Shortcut.Arguments = "-m cproxy.cli verge daemon"
    $Shortcut.WorkingDirectory = $PythonDir
    $Shortcut.WindowStyle = 7
    $Shortcut.Save()
    Start-Process -FilePath $DaemonExe -ArgumentList "-m cproxy.cli verge daemon" -WindowStyle Hidden
    Write-Host "    已写入用户登录自启快捷方式并拉起后台守护进程: $StartupLnk" -ForegroundColor Green
}

# 5. 执行一次初始状态检查与调度健康核验
Write-Host "==> [4/4] 正在验证与 Clash Verge 内核的调度健康状态..." -ForegroundColor Cyan
& $PythonExe -m cproxy.cli verge once --no-rebalance
Assert-NativeSuccess "首轮 AI 看护"
$StatusReady = $false
for ($Attempt = 0; $Attempt -lt 15; $Attempt++) {
    & $PythonExe -m cproxy.cli verge status | Out-Null
    if ($LASTEXITCODE -eq 0) {
        $StatusReady = $true
        break
    }
    Start-Sleep -Seconds 2
}
& $PythonExe -m cproxy.cli verge status
if (-not $StatusReady) {
    Write-Host "提示：30 秒内 Verge 状态尚未完全就绪，请在 Clash Verge 中点一次「订阅 -> 刷新」，然后运行 'cproxy verge status' 复核。" -ForegroundColor Yellow
}

Write-Host ""
Write-Host "==============================================================" -ForegroundColor Green
Write-Host "  Windows + Clash Verge 调度机制一键部署完成！" -ForegroundColor Green
Write-Host "  提示：若上方提示未挂载策略组，请在 Clash Verge 中点一次「订阅 -> 刷新」" -ForegroundColor Yellow
Write-Host "        刷新后可随时运行 'cproxy verge' 查看调度健康状态。" -ForegroundColor Yellow
Write-Host "==============================================================" -ForegroundColor Green
