#!/usr/bin/env python3
"""READ-ONLY diagnose voor het labelId-0 probleem.

Dit script schrijft NIETS weg. Het laat alleen zien hoe de tabellen `domains`
en `domlabels` op elkaar aansluiten en welk label de actieve domeinen (volgens
HostingIndustries) op dit moment in de database hebben. Hiermee bepalen we
waarom het herstel-script niets matcht.

Gebruik (op de server, in docker):
  docker compose run --rm --entrypoint python runner scripts/diagnose_labels.py
"""

from __future__ import annotations

import logging

from sqlalchemy import text

from app.clients.hostingindustries import HostingIndustriesClient
from app.clients.source_db import get_source_session
from app.config import get_settings
from app.utils.domain_normalization import normalize_domain

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger("diagnose_labels")

ACTIVE_STATUSES = {"active", "actief"}


def fetch_active(username, password, account_name, timeout, max_retries) -> set[str]:
    client = HostingIndustriesClient(username, password, account_name, timeout, max_retries)
    try:
        client.login()
        html = client.fetch_html("main.php")
        snaps = client.parse_domains(html)
        if not snaps:
            html = client.fetch_html("domains.php")
            snaps = client.parse_domains(html)
    finally:
        client.close()
    return {normalize_domain(s.full_domain) for s in snaps
            if (s.status or "").strip().lower() in ACTIVE_STATUSES}


def diagnose(db_url: str, db_name: str, active_norms: set[str]) -> None:
    s = get_source_session(db_url)
    try:
        print(f"\n================ {db_name} ================")

        # --- tabellen aanwezig? ---
        tables = [r[0] for r in s.execute(text("SHOW TABLES")).all()]
        print(f"tabellen: {', '.join(tables)}")

        # --- domains tabel ---
        dom_total = s.execute(text("SELECT COUNT(*) FROM domains")).scalar()
        dom_with_wp = s.execute(
            text("SELECT COUNT(*) FROM domains WHERE wp_domain IS NOT NULL AND wp_domain <> ''")
        ).scalar()
        print(f"\n[domains] totaal={dom_total}  met wp_domain={dom_with_wp}")
        print("[domains] voorbeelden (id, wp_domain):")
        for row in s.execute(text("SELECT id, wp_domain FROM domains LIMIT 8")).all():
            print(f"    id={row[0]!r}  wp_domain={row[1]!r}")

        # --- domlabels labelverdeling ---
        print("\n[domlabels] verdeling per labelId (top 25):")
        rows = s.execute(text(
            "SELECT labelId, COUNT(*) c, COUNT(DISTINCT domId) d "
            "FROM domlabels GROUP BY labelId ORDER BY c DESC LIMIT 25"
        )).all()
        for r in rows:
            print(f"    labelId={r[0]!r:>8}  rijen={r[1]:>6}  unieke_domId={r[2]:>6}")

        # --- labelId=0 koppeling naar domains ---
        zero_join = s.execute(text(
            "SELECT COUNT(*) FROM domlabels dl "
            "JOIN domains d ON d.id = dl.domId WHERE dl.labelId = 0"
        )).scalar()
        zero_total = s.execute(text("SELECT COUNT(*) FROM domlabels WHERE labelId = 0")).scalar()
        print(f"\n[labelId=0] rijen totaal={zero_total}  waarvan met bestaand domain={zero_join}")
        print("[labelId=0] voorbeelden (domId, bestaat_in_domains, wp_domain):")
        for r in s.execute(text(
            "SELECT dl.domId, d.id, d.wp_domain FROM domlabels dl "
            "LEFT JOIN domains d ON d.id = dl.domId WHERE dl.labelId = 0 LIMIT 12"
        )).all():
            print(f"    domId={r[0]!r}  domains.id={r[1]!r}  wp_domain={r[2]!r}")

        # --- REVERSE: wat hebben de actieve domeinen nu voor label? ---
        id_to_norm: dict[int, str] = {}
        norm_to_id: dict[str, int] = {}
        for did, wp in s.execute(text("SELECT id, wp_domain FROM domains")).all():
            if wp:
                n = normalize_domain(wp)
                id_to_norm[did] = n
                norm_to_id[n] = did

        matched_ids = [norm_to_id[n] for n in active_norms if n in norm_to_id]
        print(f"\n[REVERSE] actieve HI-domeinen={len(active_norms)}  "
              f"gevonden in domains-tabel={len(matched_ids)}")

        if matched_ids:
            # huidige labelverdeling van de actieve domeinen
            from collections import Counter
            id_list = ",".join(str(i) for i in matched_ids)
            label_rows = s.execute(text(
                f"SELECT domId, labelId FROM domlabels WHERE domId IN ({id_list})"
            )).all()
            dist = Counter(lbl for _, lbl in label_rows)
            doms_with_any_label = {d for d, _ in label_rows}
            print(f"[REVERSE] actieve domeinen met >=1 domlabels-rij: {len(doms_with_any_label)}")
            print("[REVERSE] labelverdeling van actieve domeinen:")
            for lbl, c in dist.most_common(25):
                print(f"    labelId={lbl!r:>8}  rijen={c}")
            no_label = [i for i in matched_ids if i not in doms_with_any_label]
            print(f"[REVERSE] actieve domeinen ZONDER domlabels-rij: {len(no_label)}")

        # een paar voorbeelden van actieve domeinen die NIET in domains gevonden zijn
        not_found = [n for n in list(active_norms) if n not in norm_to_id][:10]
        if not_found:
            print(f"[REVERSE] voorbeelden actieve HI-domeinen NIET in domains: {not_found}")
    finally:
        s.close()


def main() -> int:
    s = get_settings()
    jobs = [
        ("Blauwe Monsters", s.source_db1_name,
         s._db_url(s.source_db1_host, s.source_db1_port, s.source_db1_name,
                   s.source_db1_user, s.source_db1_password),
         s.hi_account1_username, s.hi_account1_password, s.hi_account1_name),
        ("Brand New Media", s.source_db2_name,
         s._db_url(s.source_db2_host, s.source_db2_port, s.source_db2_name,
                   s.source_db2_user, s.source_db2_password),
         s.hi_account2_username, s.hi_account2_password, s.hi_account2_name),
    ]
    for company, db_name, db_url, hi_u, hi_p, hi_n in jobs:
        if not db_name or not hi_u:
            continue
        active = fetch_active(hi_u, hi_p, hi_n, s.hi_request_timeout, s.hi_max_retries)
        logger.info("[%s] actieve HI-domeinen: %d", company, len(active))
        diagnose(db_url, db_name, active)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
