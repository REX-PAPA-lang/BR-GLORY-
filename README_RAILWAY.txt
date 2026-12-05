REX WEB PANEL + SOLO.PY — RAILWAY SETUP
=======================================

MAIN FILE
---------
SHANTO_CAPTURE/solo.py is the main application file.
The four HTML pages are in SHANTO_CAPTURE/templates/.
The panel API implementation is SHANTO_CAPTURE/web_panel.py.

RAILWAY START COMMAND
---------------------
The included Procfile runs:
    python SHANTO_CAPTURE/solo.py

REQUIRED RAILWAY VARIABLE
-------------------------
ADMIN_PASSWORD = REX-SHADMAN (already configured as the default)

You may override this in Railway Variables. For better security, change it to a
private password before sharing the deployment URL.

RECOMMENDED VARIABLES
---------------------
PANEL_DB_PATH = /data/panel.db
COOKIE_SECURE = 1
BOT_REGION = BD

PERSISTENT STORAGE
------------------
Attach a Railway Volume mounted at /data, then set PANEL_DB_PATH=/data/panel.db.
This keeps user registrations, password hashes, credits, coupons, notices, and sessions
across redeploys. Without a persistent volume, Railway may reset this database on redeploy.

ACCOUNT SETUP
-------------
On first start, solo.py creates SHANTO_CAPTURE/accounts.json with sample entries if it
is missing. Replace sample values with accounts you are authorized to use.
The existing bot startup behavior is preserved. For dashboard-launched squads, add
additional unused accounts from the Admin Console's account page after the service starts.
A dashboard launch requires enough unused accounts for the selected squad size.

PANEL URLS
----------
/login        User login / registration
/dashboard    User dashboard
/admin-panel  Admin login and administration
/             Admin account console (requires admin session)
/health       Railway health check

NOTES
-----
- Registration creates 12 credits; clients cannot choose their own starting credit amount.
- Admin login uses REX-SHADMAN by default. A Railway ADMIN_PASSWORD variable overrides it.
- COOKIE_SECURE should remain 1 on Railway HTTPS. Set it to 0 only for local plain-HTTP testing.
- Passwords are stored as PBKDF2-SHA256 hashes in panel.db.
- Account passwords and JWT/session tokens are deliberately excluded from browser API responses.
- User dashboard actions are limited to squads launched by that user. Admin actions require
  the admin session.
- This package has been syntax-checked and the panel routes have been smoke-tested. A full
  live game/API run still depends on valid account data and the external game services.
