# Start PostgreSQL, Odoo and nginx (in that order).
. "$PSScriptRoot\_common.ps1"
Assert-Admin
Write-Host 'Starting Odoo stack' -ForegroundColor Cyan
Start-AppService $PgService
Start-AppService $OdooService
$null = Wait-OdooHealthy
Start-AppService $NginxService
& "$PSScriptRoot\status.ps1"
