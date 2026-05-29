#!/usr/bin/env python3
"""Herstel domeinen die door een storing labelId 0 hebben gekregen.

Achtergrond
-----------
Door een storing hebben veel rijen in de `domlabels`-tabel het verkeerde label
gekregen: labelId 0. Dit script zet het juiste label terug, maar ALLEEN voor
domeinen die volgens HostingIndustries (main.php) nog actief en niet opgezegd
zijn.

Mapping:
  - Brand New Media   -> database linkstatus_brandnewmedia  -> labelId 74
  - Blauwe Monsters   -> database linkstatus_blauwemonsters -> labelId 78

Veilig draaien
--------------
Standaard draait dit script in DRY-RUN: het toont alleen wat het ZOU doen en
schrijft niets weg. Pas met de vlag --commit worden de wijzigingen echt
doorgevoerd.

Gebruik (op de server, in docker):
  # 1. (eenmalig) image opnieuw bouwen zodat dit script erin zit
  docker compose build runner

  # 2. eerst een dry-run om het overzicht te controleren
  docker compose run --rm --entrypoint python runner scripts/fix_label_zero.py

  # 3. echt herstellen
  docker compose run --rm --entrypoint python runner scripts/fix_label_zero.py --commit
"""

from __future__ import annotations

import argparse
import logging
import sys
from collections import defaultdict

from app.clients.hostingindustries import HostingIndustriesClient
from app.clients.source_db import Domain, DomLabel, get_source_session
from app.config import get_settings
from app.utils.domain_normalization import normalize_domain

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger("fix_label_zero")

# Het kapotte label dat hersteld moet worden.
BROKEN_LABEL_ID = 0

# Statussen die als "actief" gelden (case-insensitive).
ACTIVE_STATUSES = {"active", "actief"}

# Tekenreeksen die wijzen op een opgezegd/geannuleerd domein -> NIET herstellen.
CANCELLED_MARKERS = ("opgezegd", "cancel", "geannuleerd", "deleted", "verwijderd")


def is_restorable(status: str) -> bool:
    """Een domein mag hersteld worden als het actief is EN niet opgezegd.

    We kijken uitsluitend naar de status-tekst zelf. Opgezegde domeinen krijgen
    bij HostingIndustries een eigen status; de overige (Expiry, Quarantaine,
    Moving Away, ...) gelden niet als actief en worden dus overgeslagen.
    """
    status_l = (status or "").strip().lower()
    if any(marker in status_l for marker in CANCELLED_MARKERS):
        return False
    return status_l in ACTIVE_STATUSES


def fetch_active_domains(username: str, password: str, account_name: str,
                         timeout: int, max_retries: int) -> set[str]:
    """Login bij HostingIndustries en geef de set genormaliseerde, actieve domeinen terug."""
    client = HostingIndustriesClient(
        username=username,
        password=password,
        account_name=account_name,
        timeout=timeout,
        max_retries=max_retries,
    )
    try:
        client.login()
        # De gebruiker verwijst expliciet naar main.php; val terug op domains.php
        # als main.php geen domeinentabel bevat.
        html = client.fetch_html("main.php")
        snapshots = client.parse_domains(html)
        if not snapshots:
            logger.info("[%s] main.php bevatte geen domeinentabel, val terug op domains.php", account_name)
            html = client.fetch_html("domains.php")
            snapshots = client.parse_domains(html)
    finally:
        client.close()

    status_counts: dict[str, int] = defaultdict(int)
    active: set[str] = set()
    for snap in snapshots:
        status_counts[(snap.status or "").strip() or "(leeg)"] += 1
        if is_restorable(snap.status):
            active.add(normalize_domain(snap.full_domain))

    logger.info("[%s] HostingIndustries: %d domeinen totaal", account_name, len(snapshots))
    logger.info("[%s] statusverdeling: %s", account_name,
                ", ".join(f"{k}={v}" for k, v in sorted(status_counts.items())))
    logger.info("[%s] actief & niet opgezegd: %d", account_name, len(active))
    return active


def process_database(db_url: str, db_name: str, target_label_id: int,
                     active_norms: set[str], commit: bool) -> dict:
    """Herstel labelId 0 -> target_label_id voor actieve domeinen in deze database."""
    session = get_source_session(db_url)
    stats = {"broken_rows": 0, "fixed": 0, "skipped_inactive": 0,
             "skipped_no_domain": 0, "skipped_already_labeled": 0}
    try:
        id_to_norm: dict[int, str] = {}
        for d in session.query(Domain).all():
            if d.wp_domain:
                id_to_norm[d.id] = normalize_domain(d.wp_domain)

        broken_rows = session.query(DomLabel).filter(DomLabel.labelId == BROKEN_LABEL_ID).all()
        stats["broken_rows"] = len(broken_rows)

        # Domeinen die het juiste label al ergens hebben -> niet nog een keer toevoegen.
        already_target = {
            r.domId for r in session.query(DomLabel.domId)
            .filter(DomLabel.labelId == target_label_id).all()
        }

        broken_by_dom: dict[int, list[DomLabel]] = defaultdict(list)
        for row in broken_rows:
            broken_by_dom[row.domId].append(row)

        logger.info("[%s] domlabels met labelId=0: %d rijen (%d unieke domeinen)",
                    db_name, len(broken_rows), len(broken_by_dom))

        for dom_id, rows in broken_by_dom.items():
            norm = id_to_norm.get(dom_id)
            if not norm:
                stats["skipped_no_domain"] += 1
                continue
            if norm not in active_norms:
                stats["skipped_inactive"] += 1
                continue
            if dom_id in already_target:
                stats["skipped_already_labeled"] += 1
                continue

            # Eén rij per domein herstellen naar het juiste label.
            target_row = rows[0]
            logger.info("[%s] herstel domId=%s (%s): labelId 0 -> %d%s",
                        db_name, dom_id, norm, target_label_id,
                        "" if commit else "  [DRY-RUN]")
            target_row.labelId = target_label_id
            stats["fixed"] += 1

        if commit and stats["fixed"] > 0:
            session.commit()
            logger.info("[%s] COMMIT: %d rijen bijgewerkt", db_name, stats["fixed"])
        else:
            session.rollback()
            if not commit:
                logger.info("[%s] DRY-RUN: niets weggeschreven (%d zouden worden hersteld)",
                            db_name, stats["fixed"])
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()
    return stats


def main() -> int:
    parser = argparse.ArgumentParser(description="Herstel domlabels met labelId 0")
    parser.add_argument("--commit", action="store_true",
                        help="Schrijf de wijzigingen echt weg (zonder deze vlag = dry-run)")
    args = parser.parse_args()

    s = get_settings()

    jobs = [
        {
            "company": "Blauwe Monsters",
            "db_name": s.source_db1_name,
            "db_url": s._db_url(s.source_db1_host, s.source_db1_port,
                                s.source_db1_name, s.source_db1_user, s.source_db1_password),
            "hi_username": s.hi_account1_username,
            "hi_password": s.hi_account1_password,
            "hi_name": s.hi_account1_name,
            "target_label_id": 78,
        },
        {
            "company": "Brand New Media",
            "db_name": s.source_db2_name,
            "db_url": s._db_url(s.source_db2_host, s.source_db2_port,
                                s.source_db2_name, s.source_db2_user, s.source_db2_password),
            "hi_username": s.hi_account2_username,
            "hi_password": s.hi_account2_password,
            "hi_name": s.hi_account2_name,
            "target_label_id": 74,
        },
    ]

    mode = "LIVE (commit)" if args.commit else "DRY-RUN"
    logger.info("=== Label-0 herstel gestart — modus: %s ===", mode)

    overall: list[tuple[str, dict]] = []
    for job in jobs:
        if not job["db_name"] or not job["hi_username"]:
            logger.warning("Job '%s' overgeslagen: database of HI-account niet geconfigureerd",
                           job["company"])
            continue

        logger.info("──────────────────────────────────────────────")
        logger.info("Verwerk: %s  (db=%s, doel-label=%d)",
                    job["company"], job["db_name"], job["target_label_id"])

        active = fetch_active_domains(
            job["hi_username"], job["hi_password"], job["hi_name"],
            s.hi_request_timeout, s.hi_max_retries,
        )
        if not active:
            logger.warning("[%s] Geen actieve domeinen gevonden bij HostingIndustries — "
                           "geen herstel uitgevoerd (controleer login/IP-toegang).", job["company"])
            overall.append((job["company"], {"fixed": 0}))
            continue

        stats = process_database(
            job["db_url"], job["db_name"], job["target_label_id"], active, args.commit,
        )
        overall.append((job["company"], stats))

    logger.info("══════════════ SAMENVATTING (%s) ══════════════", mode)
    total_fixed = 0
    for company, stats in overall:
        total_fixed += stats.get("fixed", 0)
        logger.info(
            "%s: %d %s | overgeslagen: %d niet-actief, %d geen domein, %d al gelabeld | %d kapotte rijen totaal",
            company,
            stats.get("fixed", 0),
            "hersteld" if args.commit else "te herstellen",
            stats.get("skipped_inactive", 0),
            stats.get("skipped_no_domain", 0),
            stats.get("skipped_already_labeled", 0),
            stats.get("broken_rows", 0),
        )
    logger.info("Totaal %s: %d", "hersteld" if args.commit else "te herstellen", total_fixed)
    if not args.commit:
        logger.info("Dit was een DRY-RUN. Draai opnieuw met --commit om echt te herstellen.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
