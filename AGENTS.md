# AGENTS.md

## Cursor Cloud specific instructions

This is a Python 3.12 project (Domain Cleanup Automation). See `README.md` for the product overview and the full CLI/command reference.

### Services & how to run them

- **Dashboard** (FastAPI, the main runnable service): `PYTHONPATH=. .venv/bin/python -m app.main dashboard` serves on http://localhost:8088 with HTTP Basic auth (`DASHBOARD_USERNAME` / `DASHBOARD_PASSWORD`, default `admin` / `changeme`). It reads/writes only the local audit DB. The environment's start command normally launches it on boot, so check whether it is already running before starting another instance.
- **Tests**: `PYTHONPATH=. .venv/bin/python -m pytest tests/` — pure unit tests, no database required.
- **Pipeline / CLI commands** (`run-all`, `fetch-domains`, `check-domains`, `remediate-wordpress-failed`, `reset-failed`, etc.): these require external credentials that are NOT available in this environment (HostingIndustries scraper accounts, the source `linkstatus.nl` MySQL databases, and Mailgun). They cannot be exercised end-to-end here; only the dashboard, migrations, and unit tests are runnable locally.

### Non-obvious environment notes

- Dependencies live in a virtualenv at `.venv`. Always invoke tools via `.venv/bin/...` (e.g. `.venv/bin/python`, `.venv/bin/pytest`); the system `python3` has no project deps.
- **MySQL** hosts the local audit DB (`domain_audit`, user `domain` / `domainpass`, dev-only credentials). The environment's install/start scripts bring it up automatically. If it is down, restart it with:
  `sudo mkdir -p /var/run/mysqld && sudo chown mysql:mysql /var/run/mysqld && sudo find /var/lib/mysql -type f -exec touch -a -m {} + && sudo service mysql start`
- **Overlayfs quirk**: the VM root is an overlay whose lower layer breaks InnoDB's `O_DIRECT` probe (`close()` returns EINVAL, MySQL exits with "Operating system error number 22"). Two workarounds are required and already in place: `innodb_flush_method = fsync` in `/etc/mysql/mysql.conf.d/zz-cloud-overlayfs.cnf`, and the `touch` of all `/var/lib/mysql` files (forces copy-up to the writable layer) before starting MySQL on each boot.
- A gitignored `.env` points the audit DB at `127.0.0.1:3306`. If it is missing, recreate it from `.env.example` and set `AUDIT_DB_HOST=127.0.0.1`, `AUDIT_DB_USER=domain`, `AUDIT_DB_PASSWORD=domainpass`, `OUTPUT_DIR=./output`.
- **Alembic migrations**: `alembic.ini` has a hardcoded `sqlalchemy.url` pointing at a non-local host. `alembic/env.py` overrides it with the `AUDIT_DB_URL` env var, so always run migrations with it set:
  `AUDIT_DB_URL="mysql+pymysql://domain:domainpass@127.0.0.1:3306/domain_audit" PYTHONPATH=. .venv/bin/python -m alembic upgrade head`
