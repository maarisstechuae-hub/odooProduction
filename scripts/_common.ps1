# Shared settings for the Odoo management scripts.
$ErrorActionPreference = 'Stop'

$Root        = Split-Path -Parent $PSScriptRoot          # ...\jobproof\odoo
$PgService   = 'postgresql-x64-16'
$OdooService = 'odoo18'
$NginxService= 'nginx'
$OdooLog     = Join-Path $Root 'logs\odoo.log'

function Assert-Admin {
    $id = [Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()
    if (-not $id.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
        throw 'Run this script as Administrator (or use the .bat file, which elevates itself).'
    }
}

function Wait-ServiceState([string]$Name, [string]$State, [int]$TimeoutSec = 90) {
    $svc = Get-Service -Name $Name
    $svc.WaitForStatus($State, [TimeSpan]::FromSeconds($TimeoutSec))
}

function Start-AppService([string]$Name) {
    $svc = Get-Service -Name $Name
    if ($svc.Status -eq 'Running') { Write-Host "  $Name already running" -ForegroundColor DarkGray; return }
    Write-Host "  starting $Name ..." -NoNewline
    Start-Service -Name $Name -WarningAction SilentlyContinue
    Wait-ServiceState $Name 'Running'
    Write-Host ' running' -ForegroundColor Green
}

function Stop-AppService([string]$Name) {
    $svc = Get-Service -Name $Name
    if ($svc.Status -eq 'Stopped') { Write-Host "  $Name already stopped" -ForegroundColor DarkGray; return }
    Write-Host "  stopping $Name ..." -NoNewline
    Stop-Service -Name $Name -Force -WarningAction SilentlyContinue
    Wait-ServiceState $Name 'Stopped'
    Write-Host ' stopped' -ForegroundColor Yellow
}

function Wait-OdooHealthy([int]$TimeoutSec = 120) {
    Write-Host '  waiting for Odoo to answer ...' -NoNewline
    $deadline = (Get-Date).AddSeconds($TimeoutSec)
    while ((Get-Date) -lt $deadline) {
        try {
            $r = Invoke-WebRequest -UseBasicParsing -Uri 'http://127.0.0.1:8069/web/health' -TimeoutSec 5
            if ($r.StatusCode -eq 200) { Write-Host ' OK' -ForegroundColor Green; return $true }
        } catch { }
        Start-Sleep -Seconds 2
    }
    Write-Host " no answer after $TimeoutSec s - check $OdooLog" -ForegroundColor Red
    return $false
}
