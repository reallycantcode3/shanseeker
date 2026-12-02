"""Refresh lib/moc_letf.json (S&P 500 leveraged / inverse fund sizes for the /moc leveraged-fund estimate).
ProShares (SSO, UPRO, SH, SDS, SPXU): assets from the free historical NAV file, newest row.
Direxion (SPXL, SPXS): shares outstanding from the holdings file x last price (Bullflow lastTradePrice).
A fund that fails keeps its old number; the file is only rewritten if at least one fund updated.
Runs weekdays 08:30 ET (scheduled task ShanSeeker_MOC_LETF_0830). Usage: python refresh_letf.py [--dry]"""
from __future__ import annotations

import csv
import io
import json
import os
import re
import sys
import urllib.request
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
F = HERE / "lib" / "moc_letf.json"
UA = {"User-Agent": "Mozilla/5.0"}
PROSHARES = "https://accounts.profunds.com/etfdata/ByFund/%s-historical_nav.csv"
DIREXION = "https://www.direxion.com/holdings/%s.csv"


def fetch(url: str) -> str:
    return urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=30).read().decode("utf-8", "ignore")


def proshares(t: str) -> tuple[float, str] | None:
    rows = list(csv.DictReader(io.StringIO(fetch(PROSHARES % t))))
    if not rows:
        return None
    r = rows[0]
    return float(r["Assets Under Management"]) / 1e6, datetime.strptime(r["Date"], "%m/%d/%Y").strftime("%Y-%m-%d")


def last_price(t: str) -> float:
    bdir = HERE.parent / "Bullflow Switch"
    sys.path.insert(0, str(bdir))
    cwd = os.getcwd()
    os.chdir(bdir)
    try:
        import bullflow as bf
        return float(bf.last_price(t)[0])
    finally:
        os.chdir(cwd)


def direxion(t: str) -> tuple[float, str] | None:
    txt = fetch(DIREXION % t)
    m = re.search(r"Shares Outstanding:\s*\"?([\d,\.]+)", txt)
    d = re.search(r"(\d{1,2}/\d{1,2}/\d{4})", txt)
    if not m:
        return None
    sh = float(m.group(1).replace(",", ""))
    asof = datetime.strptime(d.group(1), "%m/%d/%Y").strftime("%Y-%m-%d") if d else datetime.now().strftime("%Y-%m-%d")
    return sh * last_price(t) / 1e6, asof


def main() -> int:
    data = json.loads(F.read_text(encoding="utf-8"))
    changed, dates = 0, []
    for f in data["funds"]:
        t = f["ticker"]
        try:
            got = direxion(t) if t in ("SPXL", "SPXS") else proshares(t)
        except Exception as e:
            print(t, "failed:", type(e).__name__)
            continue
        if got and got[0] > 0:
            print("%-5s %8.0f -> %8.0f $M (%s)" % (t, f["aum_usd_m"], got[0], got[1]))
            f["aum_usd_m"] = round(got[0])
            dates.append(got[1])
            changed += 1
    if changed and "--dry" not in sys.argv:
        data["asof"] = max(dates)
        data["source"] = "refresh_letf.py: ProShares NAV files + Direxion holdings x last price"
        F.write_text(json.dumps(data, indent=1) + "\n", encoding="utf-8")
    print("updated %d of %d" % (changed, len(data["funds"])))
    return 0 if changed else 1


if __name__ == "__main__":
    sys.exit(main())
