#!/usr/bin/env python3
"""READ-ONLY inspectie van HostingIndustries domains.php.

Doel: ontdekken welke status domains.php echt toont per domein, zodat we
'deleted'/opgezegde domeinen niet per ongeluk als actief aanmerken. Schrijft
NIETS naar de database.

Het script:
  - logt in per account en haalt domains.php op
  - slaat de ruwe HTML op in /output (gemount op ./output)
  - print de tabelkoppen + eerste paar rijen (om de kolomvolgorde te zien)
  - print de volledige rij(en) die de zoekterm bevatten (standaard 'startup24')
  - print de verdeling van alle gevonden statussen

Gebruik (op de server, in docker):
  docker compose run --rm --entrypoint python runner scripts/inspect_portal.py
  docker compose run --rm --entrypoint python runner scripts/inspect_portal.py startup24
"""

from __future__ import annotations

import logging
import sys
from collections import Counter
from pathlib import Path

from bs4 import BeautifulSoup

from app.clients.hostingindustries import HostingIndustriesClient
from app.config import get_settings

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger("inspect_portal")


def dump(html: str, label: str, search: str) -> None:
    soup = BeautifulSoup(html, "html.parser")
    tables = soup.find_all("table")
    print(f"\n===== {label}: {len(html)} bytes, {len(tables)} <table>(s) =====")

    for ti, table in enumerate(tables):
        cls = ".".join(table.get("class", []) or [])
        tid = table.get("id", "")
        rows = table.find_all("tr")
        print(f"\n  -- table#{ti} class='{cls}' id='{tid}' rijen={len(rows)}")

        head = table.find("thead")
        if head:
            koppen = [c.get_text(strip=True) for c in head.find_all(["th", "td"])]
        elif rows:
            koppen = [c.get_text(strip=True) for c in rows[0].find_all(["th", "td"])]
        else:
            koppen = []
        if koppen:
            print(f"     koppen ({len(koppen)}): {koppen}")

        body = table.find("tbody") or table
        shown = 0
        status_counts: Counter = Counter()
        for r in body.find_all("tr"):
            cells = [c.get_text(strip=True) for c in r.find_all("td")]
            if not cells:
                continue
            if shown < 3:
                print(f"     voorbeeldrij ({len(cells)} cellen): {cells}")
                shown += 1
            # status = 3e kolom volgens huidige parser (index 2)
            if len(cells) > 2:
                status_counts[cells[2]] += 1
        if status_counts:
            print(f"     statusverdeling (kolom index 2): {dict(status_counts.most_common(15))}")

    needle = search.lower()
    hits = 0
    for r in soup.find_all("tr"):
        if needle in r.get_text(" ", strip=True).lower():
            cells = [c.get_text(strip=True) for c in r.find_all(["td", "th"])]
            print(f"\n  >> MATCH '{search}': {cells}")
            attrs = []
            for el in r.find_all(True):
                t = el.get("title")
                c = el.get("class")
                if t:
                    attrs.append(f"title={t}")
                if c:
                    attrs.append(f"class={'.'.join(c)}")
            if attrs:
                print(f"     elementen met title/class: {attrs[:25]}")
            hits += 1
    if hits == 0:
        print(f"\n  >> '{search}' NIET gevonden in {label}")


def main() -> int:
    search = sys.argv[1] if len(sys.argv) > 1 else "startup24"
    s = get_settings()
    out = Path(s.output_dir)
    out.mkdir(parents=True, exist_ok=True)

    accounts = [
        ("blauwemonsters", s.hi_account1_username, s.hi_account1_password, s.hi_account1_name),
        ("brandnewmedia", s.hi_account2_username, s.hi_account2_password, s.hi_account2_name),
    ]

    for tag, user, pwd, name in accounts:
        if not user:
            continue
        logger.info("══════════ Account: %s ══════════", name)
        client = HostingIndustriesClient(user, pwd, name, s.hi_request_timeout, s.hi_max_retries)
        try:
            client.login()
            html = client.fetch_html("domains.php")
            fname = out / f"portal_{tag}_domains.html"
            fname.write_text(html, encoding="utf-8")
            logger.info("[%s] domains.php opgeslagen in %s", name, fname)
            dump(html, f"{name}/domains.php", search)
        except Exception as exc:
            logger.warning("[%s] fout: %s", name, exc)
        finally:
            client.close()

    print("\nRuwe HTML staat in ./output op de server.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
