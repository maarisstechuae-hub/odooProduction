# Odoo 18 Community — JobProof (Windows Server)

**URL:** http://185.183.55.38:8080  ·  **Database:** `live`  ·  **Login:** `admin` (change the default password after first login)

## Start / stop / restart

Double-click (they elevate themselves) or run from an Administrator console:

| Script        | Does                                                                    |
|---------------|-------------------------------------------------------------------------|
| `start.bat`   | Starts PostgreSQL → Odoo → waits until Odoo answers → nginx, then shows status |
| `stop.bat`    | Stops nginx and Odoo (PostgreSQL keeps running). `stop.bat -IncludeDatabase` stops it too |
| `restart.bat` | Restarts Odoo + nginx (use after changing custom-addons or `odoo.conf`). `-IncludeDatabase` also restarts PostgreSQL |
| `status.bat`  | Service states and HTTP checks for Odoo and nginx                       |

To **upgrade a custom module** after a code change:
```powershell
.\stop.bat
.\venv\Scripts\python.exe .\odoo18\odoo-bin -c .\odoo.conf -d live -u jobproof --stop-after-init
.\start.bat
```

## Runs permanently

Three Windows services, all **Automatic** (start at boot, without anyone logged in):

| Service             | What                          | Restart on crash                     |
|---------------------|-------------------------------|--------------------------------------|
| `postgresql-x64-16` | PostgreSQL 16, localhost only | Windows recovery (5 s / 10 s / 30 s) |
| `odoo18`            | Odoo via NSSM, 127.0.0.1:8069 | NSSM restart after 5 s + Windows recovery |
| `nginx`             | nginx 1.30.7 via NSSM, :8080  | NSSM restart after 5 s + Windows recovery |

`odoo18` depends on PostgreSQL. To re-create the service definitions and the firewall rule:
`scripts\install-services.ps1` (as Administrator). It is safe to re-run.

## Layout

| Path                         | Contents                                                          |
|------------------------------|-------------------------------------------------------------------|
| `odoo18\`                    | Odoo 18.0 source (git, shallow). Update: `git -C odoo18 pull`, then `-u all` + restart |
| `custom-addons\`             | jobproof + muk_web_* (on `addons_path`)                           |
| `venv\`                      | Python 3.12 virtualenv (`C:\Python312`) with Odoo requirements    |
| `odoo.conf`                  | Live config, contains secrets (only Administrators/SYSTEM can read it). Template: `odoo.conf.template` |
| `data\`                      | Filestore (attachments) and sessions. **Back this up with the database** |
| `logs\odoo.log`              | Odoo log, rotated daily. `logs\odoo-service.log` = service stdout |
| `nginx\odoo.conf`            | Source of `C:\nginx\conf\nginx.conf` (copy it there and restart after editing) |
| `CREDENTIALS.txt`            | PostgreSQL superuser, Odoo DB user and master passwords (Administrators only) |

## Notes

* **Port 80 is left to IIS** (Default Web Site, already on this server). nginx therefore listens on **8080**
  (firewall rule "Odoo nginx HTTP 8080"). To move to 80 later, free it from IIS, change `listen` in
  `nginx\odoo.conf`, copy it to `C:\nginx\conf\nginx.conf`, add a firewall rule and restart.
* Odoo on Windows runs in **threaded mode** (`workers = 0`): prefork workers are Unix-only.
  HTTP and the `/websocket` live channel are both served on 8069.
* `/web/database/*` (database manager) is disabled (`list_db = False`) and blocked by nginx.
* PDF reports use wkhtmltopdf 0.12.6; jobproof Word templates are converted with LibreOffice (`soffice`).
  The service PATH for both is set in the `odoo18` NSSM service (`AppEnvironmentExtra`).
* `custom-addons\jobproof\models\jobproof_document_render.py` was made Windows-compatible (`resource` /
  `preexec_fn` are POSIX-only; the LibreOffice profile URL is now built with `Path.as_uri()`).
  The behaviour on Linux is unchanged.
* HTTPS needs a domain name pointed at this server; then a certificate (e.g. win-acme) can be added to nginx.

## Backups (manual)
```powershell
$env:PGPASSWORD = '<ODOO_DB_PASS from CREDENTIALS.txt>'
& 'C:\Program Files\PostgreSQL\16\bin\pg_dump.exe' -h localhost -U odoo -Fc -f D:\backup\live.dump live
# plus copy data\filestore\live
```
