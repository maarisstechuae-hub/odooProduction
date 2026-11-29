# Restart Odoo and nginx (e.g. after changing custom-addons code or odoo.conf).
# -IncludeDatabase also restarts PostgreSQL.
param([switch]$IncludeDatabase)
. "$PSScriptRoot\_common.ps1"
Assert-Admin
Write-Host 'Restarting Odoo stack' -ForegroundColor Cyan
Stop-AppService $NginxService
Stop-AppService $OdooService
if ($IncludeDatabase) { Stop-AppService $PgService }
Start-AppService $PgService
Start-AppService $OdooService
$null = Wait-OdooHealthy
Start-AppService $NginxService
& "$PSScriptRoot\status.ps1"
