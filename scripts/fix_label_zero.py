#!/usr/bin/env python3
"""Herstel het juiste label (78 / 74) voor domeinen die volgens HostingIndustries
nog actief zijn.

Regel (door de gebruiker bevestigd)
-----------------------------------
Het HostingIndustries-portaal bepaalt welke domeinen actief zijn en van wie ze
zijn. Het EIGENAAR-account bepaalt het label, NIET de database waarin het
domein toevallig staat:

  - actief in HI-account 'blauwemonsters' -> label 78 (Blauwe Monsters)
  - actief in HI-account 'brandnewmedia'  -> label 74 (Brand New Media)

Belangrijk: beide linkstatus-databases bevatten domeinen van meerdere eigenaren.
Er staan dus bijv. Blauwe Monsters-domeinen IN de brandnewmedia-database. Daarom
passen we beide actieflijsten toe op BEIDE databases.

Door een storing zijn veel actieve domeinen verkeerd gelabeld geraakt:
  - labelId 0  (leeg/kapot)
  - labelId 79 ("Deleted")

Voor elk domein dat in HostingIndustries Active is, overschrijven we zowel label
0 als 79 naar het juiste eigenaarslabel (78 / 74). Domeinen die in geen van
beide HI-accounts actief zijn (echt opgezegd/deleted), of die een ander geldig
label hebben (73/75/76/77), laten we met rust.

Aanpak
------
1. Haal de actieve domeinen op uit BEIDE HI-accounts en bouw een map
   genormaliseerd-domein -> doellabel (78 of 74).
2. Loop over BEIDE databases. Per domein in `domains` dat in de map staat,
   kijken we naar de huidige `domlabels`-rijen:

     already_target : heeft eigen doellabel al, geen 0/79  -> niets doen
     fix            : heeft labelId 0 of 79 (storing)        -> wordt 78/74
     cleanup        : heeft doellabel al MAAR ook nog 0/79   -> 0/79-rijen weg
     other_only     : heeft alleen ander label (73/75/76/77) -> alleen --enforce
     no_label_row   : heeft geen label-rij                    -> alleen --enforce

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


def process_database(db_url: str, db_name: str, norm_to_target: dict[str, int],
                     commit: bool, enforce: bool) -> dict:
    session = get_source_session(db_url)
    st = {k: 0 for k in (
        "active_in_db", "already_target", "fix", "cleanup",
        "other_only", "no_label_row", "rows_updated", "rows_deleted", "enforced",
    )}
    fixed_by_target: dict[int, int] = defaultdict(int)
    sample_fix: list = []
    try:
        # --- actieve domeinen in deze db koppelen aan hun doellabel ---
        id_to_target: dict[int, int] = {}
        id_to_wp: dict[int, str] = {}
        for d in session.query(Domain.id, Domain.wp_domain).all():
            if not d.wp_domain:
                continue
            target = norm_to_target.get(normalize_domain(d.wp_domain))
            if target is not None:
                id_to_target[d.id] = target
                id_to_wp[d.id] = d.wp_domain
        st["active_in_db"] = len(id_to_target)

        # --- huidige labels van die domeinen ophalen ---
        labels_by_dom: dict[int, list[DomLabel]] = defaultdict(list)
        ids = list(id_to_target)
        for chunk in _chunks(ids, 1000):
            for row in session.query(DomLabel).filter(DomLabel.domId.in_(chunk)).all():
                labels_by_dom[row.domId].append(row)

        for did in ids:
            target = id_to_target[did]
            rows = labels_by_dom.get(did, [])
            labs = {r.labelId for r in rows}
            restorable_rows = [r for r in rows if r.labelId in RESTORABLE_LABEL_IDS]
            has_target = target in labs

            if has_target and not restorable_rows:
                st["already_target"] += 1
                continue

            if restorable_rows:
                if has_target:
                    # doellabel staat er al -> stale 0/79-rijen verwijderen
                    st["cleanup"] += 1
                    for r in restorable_rows:
                        session.delete(r)
                        st["rows_deleted"] += 1
                else:
                    # eerste kapotte rij naar het juiste label; overige weg
                    st["fix"] += 1
                    restorable_rows[0].labelId = target
                    st["rows_updated"] += 1
                    fixed_by_target[target] += 1
                    for extra in restorable_rows[1:]:
                        session.delete(extra)
                        st["rows_deleted"] += 1
                    if len(sample_fix) < 15:
                        sample_fix.append((did, id_to_wp.get(did), sorted(labs), target))
                continue

            # Geen doellabel en geen 0/79: ander label, of helemaal geen label-rij.
            if not rows:
                st["no_label_row"] += 1
                if enforce:
                    session.add(DomLabel(labelId=target, domId=did))
                    st["enforced"] += 1
            else:
                st["other_only"] += 1
                if enforce:
                    session.add(DomLabel(labelId=target, domId=did))
                    st["enforced"] += 1

        # --- rapport ---
        logger.info("[%s] actieve (HI) domeinen in deze db: %d", db_name, st["active_in_db"])
        logger.info("[%s] indeling -> al goed=%d, te herstellen (0/79)=%d "
                    "(naar 78=%d, naar 74=%d), opschonen=%d, ander label=%d, geen label-rij=%d",
                    db_name, st["already_target"], st["fix"],
                    fixed_by_target.get(78, 0), fixed_by_target.get(74, 0),
                    st["cleanup"], st["other_only"], st["no_label_row"])
        if sample_fix:
            logger.info("[%s] voorbeelden te herstellen (domId, wp_domain, huidige labels, ->doel): %s",
                        db_name, sample_fix[:8])

        will_write = st["rows_updated"] + st["rows_deleted"] + st["enforced"]
        if commit and will_write:
            session.commit()
            logger.info("[%s] COMMIT: %d labels gezet (78=%d, 74=%d), %d stale 0/79-rijen verwijderd%s",
                        db_name, st["rows_updated"], fixed_by_target.get(78, 0),
                        fixed_by_target.get(74, 0), st["rows_deleted"],
                        f", {st['enforced']} label toegevoegd (enforce)" if enforce else "")
        else:
            session.rollback()
            logger.info("[%s] DRY-RUN: niets weggeschreven (zou: %d labels zetten, "
                        "%d stale 0/79-rijen verwijderen%s)",
                        db_name, st["rows_updated"], st["rows_deleted"],
                        f", {st['enforced']} enforce-toevoegingen" if enforce else "")
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()
    st["fixed_by_target"] = dict(fixed_by_target)
    return st


def main() -> int:
    parser = argparse.ArgumentParser(description="Herstel/zet label 78/74 voor actieve domeinen")
    parser.add_argument("--commit", action="store_true",
                        help="Schrijf wijzigingen echt weg (zonder = dry-run)")
    parser.add_argument("--enforce", action="store_true",
                        help="Neem ook actieve domeinen mee zonder 0/79 (voegt label toe)")
    args = parser.parse_args()

    s = get_settings()

    # --- 1. actieve domeinen + doellabel per HI-account ophalen ---
    accounts = [
        (78, "Blauwe Monsters", s.hi_account1_username, s.hi_account1_password, s.hi_account1_name),
        (74, "Brand New Media", s.hi_account2_username, s.hi_account2_password, s.hi_account2_name),
    ]
    norm_to_target: dict[str, int] = {}
    conflicts: list[tuple[str, int, int]] = []

    mode = "LIVE (commit)" if args.commit else "DRY-RUN"
    if args.enforce:
        mode += " +enforce"
    logger.info("=== Label-herstel gestart — modus: %s ===", mode)

    for target, company, user, pwd, name in accounts:
        if not user:
            logger.warning("HI-account '%s' niet geconfigureerd, overgeslagen", company)
            continue
        logger.info("──────────────────────────────────────────────")
        logger.info("Actieve domeinen ophalen: %s (doel-label %d)", company, target)
        active = fetch_active_domains(user, pwd, name, s.hi_request_timeout, s.hi_max_retries)
        for n in active:
            if n in norm_to_target and norm_to_target[n] != target:
                conflicts.append((n, norm_to_target[n], target))
            else:
                norm_to_target.setdefault(n, target)

    if conflicts:
        logger.warning("LET OP: %d domeinen actief in beide HI-accounts (eerste/78 wint): %s",
                       len(conflicts), conflicts[:10])
    logger.info("Totaal unieke actieve domeinen (beide accounts): %d", len(norm_to_target))

    if not norm_to_target:
        logger.error("Geen actieve domeinen opgehaald — gestopt (controleer HI-login/IP-toegang).")
        return 1

    # --- 2. beide databases verwerken ---
    databases = [
        (s.source_db1_name, s._db_url(s.source_db1_host, s.source_db1_port, s.source_db1_name,
                                      s.source_db1_user, s.source_db1_password)),
        (s.source_db2_name, s._db_url(s.source_db2_host, s.source_db2_port, s.source_db2_name,
                                      s.source_db2_user, s.source_db2_password)),
    ]

    overall: list[tuple[str, dict]] = []
    for db_name, db_url in databases:
        if not db_name:
            continue
        logger.info("──────────────────────────────────────────────")
        logger.info("Verwerk database: %s", db_name)
        st = process_database(db_url, db_name, norm_to_target, args.commit, args.enforce)
        overall.append((db_name, st))

    logger.info("══════════════ SAMENVATTING (%s) ══════════════", mode)
    for db_name, st in overall:
        fbt = st.get("fixed_by_target", {})
        logger.info(
            "%s: actief-in-db=%d | al goed=%d | herstellen(0/79)=%d (->78=%d, ->74=%d) | "
            "opschonen=%d | ander-label=%d, geen-label=%d || wegschrijven: %d updates, %d deletes",
            db_name, st.get("active_in_db", 0), st.get("already_target", 0),
            st.get("fix", 0), fbt.get(78, 0), fbt.get(74, 0), st.get("cleanup", 0),
            st.get("other_only", 0), st.get("no_label_row", 0),
            st.get("rows_updated", 0), st.get("rows_deleted", 0),
        )
    if not args.commit:
        logger.info("Dit was een DRY-RUN. Draai met --commit (evt. --enforce) om weg te schrijven.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
