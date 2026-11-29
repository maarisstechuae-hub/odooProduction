# Stop nginx and Odoo. PostgreSQL keeps running unless -IncludeDatabase is given.
# The services stay set to Automatic, so they come back on the next reboot or start.ps1.
param([switch]$IncludeDatabase)
. "$PSScriptRoot\_common.ps1"
Assert-Admin
Write-Host 'Stopping Odoo stack' -ForegroundColor Cyan
Stop-AppService $NginxService
Stop-AppService $OdooService
if ($IncludeDatabase) { Stop-AppService $PgService }
