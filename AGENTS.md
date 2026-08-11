# AGENTS.md

## Cursor Cloud specific instructions

This is a Python 3.12 project (Domain Cleanup Automation). See `README.md` for the product overview and the full CLI/command reference.

### Services & how to run them

- **Dashboard** (FastAPI, the main runnable service): `PYTHONPATH=. .venv/bin/python -m app.main dashboard` → serves on http://localhost:8088 with HTTP Basic auth (`DASHBOARD_USERNAME` / `DASHBOARD_PASSWORD`, default `admin` / `changeme`). It reads/writes only the local audit DB.
- **Tests**: `PYTHONPATH=. .venv/bin/python -m pytest tests/` — pure unit tests, no database required.
- **Pipeline / CLI commands** (`run-all`, `fetch-domains`, `check-domains`, `remediate-wordpress-failed`, `reset-failed`, etc.): these require external credentials that are NOT available in this environment (HostingIndustries scraper accounts, the source `linkstatus.nl` MySQL databases, and Mailgun). They cannot be exercised end-to-end here; only the dashboard, migrations, and unit tests are runnable locally.

### Non-obvious environment notes

- Dependencies live in a virtualenv at `.venv` (created by the update script). Always invoke tools via `.venv/bin/...` (e.g. `.venv/bin/python`, `.venv/bin/pytest`) or activate it; the system `python3` has no project deps.
- **MySQL is required for the dashboard but does NOT auto-start.** Start it before running the dashboard:
  `sudo mkdir -p /var/run/mysqld && sudo chown mysql:mysql /var/run/mysqld && sudo mysqld_safe &` then wait a few seconds and check `sudo mysqladmin ping`.
- The audit database `domain_audit` and user `domain`/`domainpass` are created in the local MySQL instance, and a gitignored `.env` points the app at `127.0.0.1:3306`. These persist in the VM snapshot. If the DB/user is missing after a reset, recreate it:
  `sudo mysql -e "CREATE DATABASE IF NOT EXISTS domain_audit; CREATE USER IF NOT EXISTS 'domain'@'localhost' IDENTIFIED BY 'domainpass'; GRANT ALL PRIVILEGES ON domain_audit.* TO 'domain'@'localhost'; FLUSH PRIVILEGES;"`
- If `.env` is missing (e.g. a fresh clone rather than the snapshot), the app falls back to defaults that point the audit DB at host `mysql_db`; create a `.env` with `AUDIT_DB_HOST=127.0.0.1`, `AUDIT_DB_NAME=domain_audit`, `AUDIT_DB_USER=domain`, `AUDIT_DB_PASSWORD=domainpass` (see `.env.example` for all keys).
- **Alembic migrations**: `alembic.ini` has a hardcoded `sqlalchemy.url` pointing at a non-local host. `alembic/env.py` overrides it with the `AUDIT_DB_URL` env var, so always run migrations with it set:
  `AUDIT_DB_URL="mysql+pymysql://domain:domainpass@127.0.0.1:3306/domain_audit" PYTHONPATH=. .venv/bin/python -m alembic upgrade head`
