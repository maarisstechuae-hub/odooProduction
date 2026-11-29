# Show service state and whether Odoo answers directly and through nginx.
. "$PSScriptRoot\_common.ps1"
Write-Host ''
Get-Service $PgService, $OdooService, $NginxService |
    Select-Object Name, Status, StartType | Format-Table -AutoSize | Out-Host

foreach ($t in @(@('Odoo  (127.0.0.1:8069)', 'http://127.0.0.1:8069/web/health'),
                 @('nginx (port 8080)    ', 'http://127.0.0.1:8080/web/health'))) {
    try {
        $r = Invoke-WebRequest -UseBasicParsing -Uri $t[1] -TimeoutSec 5
        Write-Host "  $($t[0]) : HTTP $($r.StatusCode)" -ForegroundColor Green
    } catch {
        Write-Host "  $($t[0]) : DOWN ($($_.Exception.Message))" -ForegroundColor Red
    }
}
Write-Host "  Odoo log: $OdooLog"
