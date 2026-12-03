#requires -Version 7.0
<#
.SYNOPSIS
  Keeps the reverse ssh tunnel to the Docker host alive (loop with backoff).

.DESCRIPTION
  Runs `ssh -N -R 127.0.0.1:<RemotePort>:127.0.0.1:<LocalPort> <SshHost>` and
  reconnects with exponential backoff when it exits. Started by the scheduled
  task created by install-llm-tunnel.ps1. A named mutex keeps a single loop
  per user session. It only manages the ssh process: it never starts, stops
  or restarts LiteLLM, and it does not need admin rights.
#>
[CmdletBinding()]
param(
    [string]$SshHost = $(if ($env:OPENBB_DEPLOY_HOST) { $env:OPENBB_DEPLOY_HOST } else { 'openbb-host' }),
    [int]$RemotePort = 14000,
    [int]$LocalPort = 4000,
    [int]$MinBackoffSeconds = 5,
    [int]$MaxBackoffSeconds = 120
)

$ErrorActionPreference = 'Stop'
$logDir = Join-Path $env:LOCALAPPDATA 'OpenBB'
$logFile = Join-Path $logDir 'llm-tunnel.log'
New-Item -ItemType Directory -Force -Path $logDir | Out-Null

function Write-TunnelLog {
    param([string]$Message)
    if ((Test-Path $logFile) -and (Get-Item $logFile).Length -gt 1MB) {
        Move-Item -Force $logFile "$logFile.old"
    }
    '{0:s} {1}' -f (Get-Date), $Message | Add-Content -Path $logFile -Encoding utf8
}

$created = $false
$mutex = [System.Threading.Mutex]::new($true, 'Local\OpenBBLlmTunnel', [ref]$created)
if (-not $created) {
    Write-TunnelLog 'another tunnel loop is already running; exiting'
    return
}

$ssh = (Get-Command ssh.exe -ErrorAction SilentlyContinue).Source
if (-not $ssh) {
    Write-TunnelLog 'ssh.exe not found on PATH'
    $mutex.ReleaseMutex()
    exit 1
}

$sshArgs = @(
    '-N'
    '-o', 'ExitOnForwardFailure=yes'
    '-o', 'ServerAliveInterval=30'
    '-o', 'ServerAliveCountMax=3'
    '-o', 'BatchMode=yes'
    '-R', "127.0.0.1:${RemotePort}:127.0.0.1:${LocalPort}"
    $SshHost
)

$backoff = $MinBackoffSeconds
try {
    while ($true) {
        $started = Get-Date
        Write-TunnelLog "starting: ssh -R 127.0.0.1:${RemotePort}:127.0.0.1:${LocalPort} $SshHost"
        $proc = Start-Process -FilePath $ssh -ArgumentList $sshArgs -WindowStyle Hidden -PassThru
        $proc.WaitForExit()
        $ranFor = ((Get-Date) - $started).TotalSeconds
        Write-TunnelLog ("ssh exited code={0} after {1:n0}s" -f $proc.ExitCode, $ranFor)
        # A connection that lived a while resets the backoff.
        if ($ranFor -ge 60) { $backoff = $MinBackoffSeconds }
        Write-TunnelLog "reconnecting in ${backoff}s"
        Start-Sleep -Seconds $backoff
        $backoff = [Math]::Min($backoff * 2, $MaxBackoffSeconds)
    }
}
finally {
    $mutex.ReleaseMutex()
}
