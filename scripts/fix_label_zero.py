#!/usr/bin/env python3
"""Herstel het juiste label (78 / 74) voor domeinen die volgens HostingIndustries
nog actief zijn.

Regel (door de gebruiker bevestigd)
-----------------------------------
Het HostingIndustries-portaal bepaalt welke domeinen actief zijn. Die domeinen
zoeken we op in de Linkstatus-database en zetten we op het juiste label:

  - Blauwe Monsters  -> database linkstatus_blauwemonsters -> labelId 78
  - Brand New Media  -> database linkstatus_brandnewmedia  -> labelId 74

Door een storing zijn veel ACTIEVE domeinen verkeerd gelabeld geraakt:
  - labelId 0  (leeg/kapot)
  - labelId 79 ("Deleted")

Voor elk domein dat in HostingIndustries Active is, overschrijven we daarom
zowel label 0 als label 79 naar het juiste bedrijfslabel (78 / 74). Domeinen
die in HI NIET actief zijn (echt opgezegd/deleted) blijven met rust en houden
hun label 79.

Aanpak (REVERSE matching)
-------------------------
We werken vanuit de actieve HI-domeinen naar de database. Per actief domein dat
in de `domains`-tabel bestaat, kijken we naar de huidige `domlabels`-rijen:

  - already_target : heeft het juiste label al, geen 0/79  -> niets doen
  - fix            : heeft labelId 0 of 79 (storing)        -> wordt 78/74
  - cleanup        : heeft al 78/74 MAAR ook nog 0/79       -> 0/79-rijen weg
  - other_only     : heeft alleen een ander label (bv. 76)  -> alleen --enforce
  - no_label_row   : heeft geen label-rij                    -> alleen --enforce

Orphan-rijen (domlabels.domId zonder bestaand domein) laten we altijd met rust.

Veiligheid
----------
Standaard = DRY-RUN (schrijft niets). Pas met --commit worden wijzigingen
weggeschreven.

  --commit            voert het herstel uit
  --enforce           neemt OOK other_only / no_label_row mee (voegt het label
                      toe; raakt bestaande labels als 76 niet aan)

Gebruik (op de server, in docker):
  docker compose build runner
  docker compose run --rm --entrypoint python runner scripts/fix_label_zero.py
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

# Labels die door de storing fout staan op actieve domeinen en hersteld moeten
# worden: 0 (leeg/kapot) en 79 ("Deleted").
RESTORABLE_LABEL_IDS = {0, 79}
ACTIVE_STATUSES = {"active", "actief"}
CANCELLED_MARKERS = ("opgezegd", "cancel", "geannuleerd", "deleted", "verwijderd")


def is_restorable(status: str) -> bool:
    """Actief én niet opgezegd, uitsluitend op basis van de status-tekst."""
    status_l = (status or "").strip().lower()
    if any(marker in status_l for marker in CANCELLED_MARKERS):
        return False
    return status_l in ACTIVE_STATUSES


def _chunks(seq, size):
    for i in range(0, len(seq), size):
        yield seq[i:i + size]


def fetch_active_domains(username: str, password: str, account_name: str,
                         timeout: int, max_retries: int) -> set[str]:
    """Login bij HostingIndustries en geef de set genormaliseerde actieve domeinen terug."""
    client = HostingIndustriesClient(
        username=username, password=password, account_name=account_name,
        timeout=timeout, max_retries=max_retries,
    )
    try:
        client.login()
        html = client.fetch_html("main.php")
        snapshots = client.parse_domains(html)
        if not snapshots:
            logger.info("[%s] main.php zonder domeinentabel, val terug op domains.php", account_name)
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
                     active_norms: set[str], commit: bool, enforce: bool) -> dict:
    session = get_source_session(db_url)
    st = {k: 0 for k in (
        "active_hi", "active_in_db", "not_in_db", "already_target",
        "fix", "cleanup", "other_only", "no_label_row",
        "rows_updated", "rows_deleted", "enforced",
    )}
    st["active_hi"] = len(active_norms)
    sample_fix: list = []
    sample_other: list = []
    sample_missing: list = []
    try:
        # --- domains-tabel inlezen, genormaliseerd ---
        norm_to_ids: dict[str, list[int]] = defaultdict(list)
        id_to_wp: dict[int, str] = {}
        for d in session.query(Domain.id, Domain.wp_domain).all():
            if d.wp_domain:
                norm_to_ids[normalize_domain(d.wp_domain)].append(d.id)
                id_to_wp[d.id] = d.wp_domain

        # --- actieve HI-domeinen koppelen aan domein-id's ---
        active_ids: set[int] = set()
        for n in active_norms:
            ids = norm_to_ids.get(n)
            if ids:
                active_ids.update(ids)
            else:
                st["not_in_db"] += 1
                if len(sample_missing) < 15:
                    sample_missing.append(n)
        st["active_in_db"] = len(active_ids)

        # --- huidige labels van die domeinen ophalen ---
        labels_by_dom: dict[int, list[DomLabel]] = defaultdict(list)
        active_id_list = list(active_ids)
        for chunk in _chunks(active_id_list, 1000):
            for row in session.query(DomLabel).filter(DomLabel.domId.in_(chunk)).all():
                labels_by_dom[row.domId].append(row)

        for did in active_id_list:
            rows = labels_by_dom.get(did, [])
            labs = {r.labelId for r in rows}
            restorable_rows = [r for r in rows if r.labelId in RESTORABLE_LABEL_IDS]
            has_target = target_label_id in labs

            if has_target and not restorable_rows:
                # al goed, niets te doen
                st["already_target"] += 1
                continue

            if restorable_rows:
                # Domein is actief maar draagt label 0 en/of 79 (storingsschade).
                if has_target:
                    # juiste label staat er al -> stale 0/79-rijen verwijderen
                    st["cleanup"] += 1
                    for r in restorable_rows:
                        session.delete(r)
                        st["rows_deleted"] += 1
                else:
                    # eerste kapotte rij naar het juiste label; overige weg
                    st["fix"] += 1
                    restorable_rows[0].labelId = target_label_id
                    st["rows_updated"] += 1
                    for extra in restorable_rows[1:]:
                        session.delete(extra)
                        st["rows_deleted"] += 1
                    if len(sample_fix) < 15:
                        sample_fix.append((did, id_to_wp.get(did), sorted(labs)))
                continue

            # Geen target en geen 0/79: ander label, of helemaal geen label-rij.
            if not rows:
                st["no_label_row"] += 1
                if enforce:
                    session.add(DomLabel(labelId=target_label_id, domId=did))
                    st["enforced"] += 1
            else:
                st["other_only"] += 1
                if len(sample_other) < 15:
                    sample_other.append((did, id_to_wp.get(did), sorted(labs)))
                if enforce:
                    session.add(DomLabel(labelId=target_label_id, domId=did))
                    st["enforced"] += 1

        # --- rapport ---
        logger.info("[%s] actieve HI-domeinen gevonden in domains: %d (niet in db: %d)",
                    db_name, st["active_in_db"], st["not_in_db"])
        logger.info("[%s] indeling -> al goed=%d, te herstellen (0/79)=%d, "
                    "opschonen (target+0/79)=%d, ander label=%d, geen label-rij=%d",
                    db_name, st["already_target"], st["fix"], st["cleanup"],
                    st["other_only"], st["no_label_row"])
        if sample_fix:
            logger.info("[%s] voorbeelden te herstellen (domId, wp_domain, huidige labels): %s",
                        db_name, sample_fix[:8])
        if sample_other:
            logger.info("[%s] voorbeelden ander-label (domId, wp_domain, labels): %s", db_name, sample_other[:8])
        if sample_missing:
            logger.info("[%s] voorbeelden actief-maar-niet-in-db: %s", db_name, sample_missing[:8])

        will_write = st["rows_updated"] + st["rows_deleted"] + st["enforced"]
        if commit and will_write:
            session.commit()
            logger.info("[%s] COMMIT: %d labels gezet op %d, %d stale 0/79-rijen verwijderd%s",
                        db_name, st["rows_updated"], target_label_id, st["rows_deleted"],
                        f", {st['enforced']} label toegevoegd (enforce)" if enforce else "")
        else:
            session.rollback()
            logger.info("[%s] DRY-RUN: niets weggeschreven (zou: %d labels zetten op %d, "
                        "%d stale 0/79-rijen verwijderen%s)",
                        db_name, st["rows_updated"], target_label_id, st["rows_deleted"],
                        f", {st['enforced']} enforce-toevoegingen" if enforce else "")
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()
    return st


def main() -> int:
    parser = argparse.ArgumentParser(description="Herstel/zet label 78/74 voor actieve domeinen")
    parser.add_argument("--commit", action="store_true",
                        help="Schrijf wijzigingen echt weg (zonder = dry-run)")
    parser.add_argument("--enforce", action="store_true",
                        help="Neem ook actieve domeinen mee zonder labelId0 (voegt label toe)")
    args = parser.parse_args()

    s = get_settings()
    jobs = [
        {"company": "Blauwe Monsters", "db_name": s.source_db1_name,
         "db_url": s._db_url(s.source_db1_host, s.source_db1_port, s.source_db1_name,
                             s.source_db1_user, s.source_db1_password),
         "hi_username": s.hi_account1_username, "hi_password": s.hi_account1_password,
         "hi_name": s.hi_account1_name, "target_label_id": 78},
        {"company": "Brand New Media", "db_name": s.source_db2_name,
         "db_url": s._db_url(s.source_db2_host, s.source_db2_port, s.source_db2_name,
                             s.source_db2_user, s.source_db2_password),
         "hi_username": s.hi_account2_username, "hi_password": s.hi_account2_password,
         "hi_name": s.hi_account2_name, "target_label_id": 74},
    ]

    mode = "LIVE (commit)" if args.commit else "DRY-RUN"
    if args.enforce:
        mode += " +enforce"
    logger.info("=== Label-herstel gestart — modus: %s ===", mode)

    overall: list[tuple[str, dict]] = []
    for job in jobs:
        if not job["db_name"] or not job["hi_username"]:
            logger.warning("Job '%s' overgeslagen: niet geconfigureerd", job["company"])
            continue
        logger.info("──────────────────────────────────────────────")
        logger.info("Verwerk: %s  (db=%s, doel-label=%d)",
                    job["company"], job["db_name"], job["target_label_id"])
        active = fetch_active_domains(job["hi_username"], job["hi_password"], job["hi_name"],
                                      s.hi_request_timeout, s.hi_max_retries)
        if not active:
            logger.warning("[%s] Geen actieve domeinen bij HostingIndustries — overgeslagen.",
                           job["company"])
            overall.append((job["company"], {}))
            continue
        st = process_database(job["db_url"], job["db_name"], job["target_label_id"],
                              active, args.commit, args.enforce)
        overall.append((job["company"], st))

    logger.info("══════════════ SAMENVATTING (%s) ══════════════", mode)
    for company, st in overall:
        logger.info(
            "%s: actief-in-db=%d | al goed=%d | herstellen(0/79)=%d | opschonen=%d | "
            "ander-label=%d, geen-label=%d (enforce zou +%d zetten) | niet-in-db=%d || "
            "wegschrijven: %d updates, %d deletes",
            company, st.get("active_in_db", 0), st.get("already_target", 0),
            st.get("fix", 0), st.get("cleanup", 0),
            st.get("other_only", 0), st.get("no_label_row", 0),
            st.get("other_only", 0) + st.get("no_label_row", 0), st.get("not_in_db", 0),
            st.get("rows_updated", 0), st.get("rows_deleted", 0),
        )
    if not args.commit:
        logger.info("Dit was een DRY-RUN. Draai met --commit (evt. --enforce) om weg te schrijven.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
