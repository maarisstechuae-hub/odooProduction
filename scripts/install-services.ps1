# One-time setup: register Odoo and nginx as permanent Windows services (via NSSM)
# and open port 8080. Safe to re-run: existing services are reconfigured, not duplicated.
. "$PSScriptRoot\_common.ps1"
Assert-Admin

$Nssm   = 'C:\nssm\nssm.exe'
$Python = Join-Path $Root 'venv\Scripts\python.exe'
$OdooBin= Join-Path $Root 'odoo18\odoo-bin'
$Conf   = Join-Path $Root 'odoo.conf'
$Logs   = Join-Path $Root 'logs'
New-Item -ItemType Directory -Force $Logs | Out-Null

function Set-NssmService([string]$Name, [string]$Exe, [string]$Arguments, [string]$Dir, [string]$Display, [string]$Desc) {
    if (-not (Get-Service -Name $Name -ErrorAction SilentlyContinue)) {
        & $Nssm install $Name $Exe | Out-Null
    } else {
        & $Nssm set $Name Application $Exe | Out-Null
    }
    & $Nssm set $Name AppParameters $Arguments | Out-Null
    & $Nssm set $Name AppDirectory $Dir | Out-Null
    & $Nssm set $Name DisplayName $Display | Out-Null
    & $Nssm set $Name Description $Desc | Out-Null
    & $Nssm set $Name Start SERVICE_AUTO_START | Out-Null
    & $Nssm set $Name ObjectName LocalSystem | Out-Null
    # Permanent: restart on any exit, 5 s back-off
    & $Nssm set $Name AppExit Default Restart | Out-Null
    & $Nssm set $Name AppRestartDelay 5000 | Out-Null
    & $Nssm set $Name AppThrottle 10000 | Out-Null
    & $Nssm set $Name AppStopMethodConsole 15000 | Out-Null
    & $Nssm set $Name AppKillProcessTree 1 | Out-Null
    # Windows-level recovery as a second safety net
    sc.exe failure $Name reset= 86400 actions= restart/5000/restart/10000/restart/30000 | Out-Null
    Write-Host "  service $Name configured" -ForegroundColor Green
}

# ---- Odoo ----
Set-NssmService $OdooService $Python "`"$OdooBin`" -c `"$Conf`"" $Root `
    'Odoo 18 (live)' 'Odoo 18 Community - database live - behind nginx'
$extraPath = @(
    'C:\Program Files\wkhtmltopdf\bin',
    'C:\Program Files\LibreOffice\program',
    'C:\Program Files\PostgreSQL\16\bin',
    (Join-Path $Root 'venv\Scripts')
) -join ';'
& $Nssm set $OdooService AppEnvironmentExtra "PATH=$extraPath;%PATH%" 'PYTHONUTF8=1' 'PYTHONIOENCODING=utf-8' | Out-Null
& $Nssm set $OdooService AppStdout (Join-Path $Logs 'odoo-service.log') | Out-Null
& $Nssm set $OdooService AppStderr (Join-Path $Logs 'odoo-service.log') | Out-Null
# Rotate the stdout log at each service start only. Online rotation (AppRotateOnline=1)
# makes NSSM hang in STOP_PENDING. Odoo rotates its own odoo.log daily (logrotate=True).
& $Nssm set $OdooService AppRotateFiles 1 | Out-Null
& $Nssm set $OdooService AppRotateOnline 0 | Out-Null
& $Nssm set $OdooService AppRotateBytes 10485760 | Out-Null
& $Nssm set $OdooService DependOnService $PgService | Out-Null

# ---- nginx ----
Set-NssmService $NginxService 'C:\nginx\nginx.exe' '' 'C:\nginx' `
    'nginx (Odoo reverse proxy)' 'Public reverse proxy on port 80 for Odoo 18'
& $Nssm set $NginxService AppStdout 'C:\nginx\logs\service.log' | Out-Null
& $Nssm set $NginxService AppStderr 'C:\nginx\logs\service.log' | Out-Null

# ---- PostgreSQL: make sure it is automatic too ----
Set-Service -Name $PgService -StartupType Automatic
sc.exe failure $PgService reset= 86400 actions= restart/5000/restart/10000/restart/30000 | Out-Null

# ---- Firewall: nginx public port (80 stays with IIS on this server) ----
foreach ($r in @(,@('Odoo nginx HTTP 8080', 8080))) {
    if (-not (Get-NetFirewallRule -DisplayName $r[0] -ErrorAction SilentlyContinue)) {
        New-NetFirewallRule -DisplayName $r[0] -Direction Inbound -Protocol TCP -LocalPort $r[1] -Action Allow -Profile Any | Out-Null
    }
    Write-Host "  firewall rule '$($r[0])' (TCP $($r[1])) present" -ForegroundColor Green
}
