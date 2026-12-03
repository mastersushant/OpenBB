#requires -Version 7.0
<#
.SYNOPSIS
  Installs (or removes / reports) the per-user "OpenBB LLM tunnel" task.

.DESCRIPTION
  The Docker host reaches LiteLLM (loopback-only on this PC) through a reverse
  ssh tunnel: <docker-host> 127.0.0.1:<RemotePort> -> this PC 127.0.0.1:<LocalPort>.
  This script registers a per-user Scheduled Task that runs run-llm-tunnel.ps1
  hidden at logon and every 5 minutes (never starting a second instance while
  one runs). No admin rights are needed. It never starts, stops or restarts
  LiteLLM. Log: %LOCALAPPDATA%\OpenBB\llm-tunnel.log

.EXAMPLE
  pwsh -File install-llm-tunnel.ps1
  pwsh -File install-llm-tunnel.ps1 -Status
  pwsh -File install-llm-tunnel.ps1 -Uninstall
#>
[CmdletBinding(DefaultParameterSetName = 'Install')]
param(
    [Parameter(ParameterSetName = 'Install')][string]$SshHost = $(if ($env:OPENBB_DEPLOY_HOST) { $env:OPENBB_DEPLOY_HOST } else { 'openbb-host' }),
    [Parameter(ParameterSetName = 'Install')][int]$RemotePort = 14000,
    [Parameter(ParameterSetName = 'Install')][int]$LocalPort = 4000,
    [Parameter(ParameterSetName = 'Uninstall')][switch]$Uninstall,
    [Parameter(ParameterSetName = 'Status')][switch]$Status
)

$ErrorActionPreference = 'Stop'
$taskName = 'OpenBB LLM tunnel'
$logFile = Join-Path $env:LOCALAPPDATA 'OpenBB\llm-tunnel.log'
$forwardPattern = '-R 127\.0\.0\.1:\d+:127\.0\.0\.1:\d+'

function Get-TunnelTask {
    Get-ScheduledTask -TaskName $taskName -ErrorAction SilentlyContinue
}

# The tunnel's own ssh client, matched by its -R loopback forward (never LiteLLM).
function Get-TunnelSsh {
    Get-CimInstance Win32_Process -Filter "Name = 'ssh.exe'" |
        Where-Object { $_.CommandLine -match $forwardPattern }
}

if ($Status) {
    $task = Get-TunnelTask
    if (-not $task) {
        Write-Host "Task '$taskName' is not installed."
        exit 1
    }
    $info = Get-ScheduledTaskInfo -TaskName $taskName
    Write-Host "Task '$taskName': state=$($task.State) lastRun=$($info.LastRunTime) lastResult=$($info.LastTaskResult)"
    $running = @(Get-TunnelSsh)
    if ($running.Count -gt 0) {
        Write-Host "Tunnel ssh process: running (PID $($running.ProcessId -join ','))"
    } else {
        Write-Host 'Tunnel ssh process: not running'
    }
    if (Test-Path $logFile) {
        Write-Host "Last log lines ($logFile):"
        Get-Content $logFile -Tail 5
    }
    exit 0
}

if ($Uninstall) {
    if (Get-TunnelTask) {
        Stop-ScheduledTask -TaskName $taskName -ErrorAction SilentlyContinue
        Unregister-ScheduledTask -TaskName $taskName -Confirm:$false
        Write-Host "Removed task '$taskName'."
    } else {
        Write-Host "Task '$taskName' is not installed."
    }
    Get-TunnelSsh | ForEach-Object {
        Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue
    }
    exit 0
}

$runner = Join-Path $PSScriptRoot 'run-llm-tunnel.ps1'
if (-not (Test-Path $runner)) { throw "Missing $runner" }
$pwsh = (Get-Command pwsh.exe).Source
$arguments = '-NoProfile -NonInteractive -WindowStyle Hidden -ExecutionPolicy Bypass ' +
    "-File `"$runner`" -SshHost `"$SshHost`" -RemotePort $RemotePort -LocalPort $LocalPort"

$action = New-ScheduledTaskAction -Execute $pwsh -Argument $arguments
$user = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name
$logon = New-ScheduledTaskTrigger -AtLogOn -User $user
$repeat = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) `
    -RepetitionInterval (New-TimeSpan -Minutes 5)
$settings = New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew -StartWhenAvailable `
    -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
    -ExecutionTimeLimit ([TimeSpan]::Zero) -Hidden
$principal = New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive -RunLevel Limited

Register-ScheduledTask -TaskName $taskName -Action $action -Trigger @($logon, $repeat) `
    -Settings $settings -Principal $principal -Force `
    -Description 'Reverse ssh tunnel exposing local LiteLLM to the OpenBB Docker host (loopback only).' |
    Out-Null
Start-ScheduledTask -TaskName $taskName
Write-Host "Installed task '$taskName' (host=$SshHost, remote 127.0.0.1:$RemotePort -> local 127.0.0.1:$LocalPort)."
Write-Host "Log: $logFile. Check with: pwsh -File `"$PSCommandPath`" -Status"
