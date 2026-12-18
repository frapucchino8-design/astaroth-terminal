"""Certificate of deposit rates for the CD rates block under Public > Rates.

From the FDIC's national rates, published once a month on FRED. They are public
domain and need no key:

  NDR{n}MCD   the national average a bank pays on an n-month CD (1, 3, 6, 12,
              24, 36, 48 and 60 months), for deposits under $100,000
  TY{n}MCD    the Treasury yield for the same length, which the FDIC sets its
              rate caps against
  SNDR        the national average on savings accounts
  MMNDR       the national average on money market deposit accounts

The national average weights every bank by its deposits, so the big branch
banks that pay very little pull it down. Online banks usually pay far more.

The FDIC's monthly series start in April 2021. Whatever FRED doesn't answer
today keeps last run's numbers, and the rest still saves.

Saved as one row of market_indicators (name 'cd_rates'), so no migration is
needed beyond migration_indicators.sql, which Fear & Greed already uses.

    python update_cd_rates.py

Needs SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY.
"""
import csv
import io
import time

import requests

from common import Supabase, log, now_iso

_UA = "astaroth-terminal/1.0 (+https://github.com)"
FRED_CSV = "https://fred.stlouisfed.org/graph/fredgraph.csv"
START = "2021-01-01"
TERMS = [1, 3, 6, 12, 24, 36, 48, 60]      # months

# key in the saved row → FRED series
SERIES = [(f"CD{m}", f"NDR{m}MCD") for m in TERMS] + [(f"TY{m}", f"TY{m}MCD") for m in TERMS] + [
    ("SAV", "SNDR"),
    ("MM", "MMNDR"),
]


def fred(series_id, start, tries=3):
    """[(date, value)] from FRED's keyless CSV, or [] if it's unreachable."""
    for attempt in range(tries):
        try:
            r = requests.get(FRED_CSV, params={"id": series_id, "cosd": start}, headers={"User-Agent": _UA}, timeout=30)
        except requests.RequestException as e:
            log(f"  FRED {series_id}: {e.__class__.__name__}")
            time.sleep(2 + attempt * 3)
            continue
        if r.status_code != 200 or "," not in r.text:
            log(f"  FRED {series_id}: HTTP {r.status_code}")
            time.sleep(2 + attempt * 3)
            continue
        out = []
        for row in csv.reader(io.StringIO(r.text)):
            if len(row) < 2 or not row[0][:1].isdigit():
                continue
            try:
                out.append((row[0], float(row[1])))
            except ValueError:
                continue      # "." marks a month with no number
        return out
    return []


def previous(db):
    """Last run's extra, so a series FRED doesn't answer today keeps what we had."""
    try:
        r = db.s.get(f"{db.url}/market_indicators", params={"name": "eq.cd_rates", "select": "extra"}, timeout=30)
        rows = r.json() if r.status_code == 200 else []
        return (rows[0].get("extra") or {}) if rows else {}
    except (requests.RequestException, ValueError, AttributeError, IndexError):
        return {}


def main():
    db = Supabase()
    old = (previous(db).get("series")) or {}

    log("FDIC national CD, savings and money market rates, and the Treasury at each length (FRED) …")
    series, kept = {}, []
    for key, sid in SERIES:
        pts = fred(sid, START)
        if pts:
            series[key] = [[d, round(v, 3)] for d, v in pts]
        elif old.get(key):
            series[key] = old[key]
            kept.append(sid)
        time.sleep(0.4)      # be gentle with FRED
    if kept:
        log(f"  Kept last run's numbers for {', '.join(kept)}")

    if not any(k.startswith("CD") for k in series):
        raise SystemExit("FRED didn't answer for any CD rate and there was nothing saved before. Try again later.")

    latest = {k: {"d": v[-1][0], "v": v[-1][1]} for k, v in series.items() if v}
    as_of = max(x["d"] for x in latest.values())
    head = latest.get("CD12") or next(x for k, x in latest.items() if k.startswith("CD"))
    extra = {"latest": latest, "series": series, "terms": TERMS,
             "source": "FDIC national rates and rate caps, via FRED (Federal Reserve Bank of St. Louis)"}
    row = {"name": "cd_rates", "score": head["v"], "rating": "CD12",
           "as_of": as_of + "T12:00:00Z", "extra": extra, "updated_at": now_iso()}
    r = db.s.post(f"{db.url}/market_indicators?on_conflict=name", json=[row], timeout=60,
                  headers={"Prefer": "resolution=merge-duplicates,return=minimal"})
    if r.status_code >= 300:
        if "market_indicators" in r.text and ("does not exist" in r.text or "schema cache" in r.text):
            raise SystemExit("The market_indicators table isn't there yet. Run supabase/migration_indicators.sql once.")
        raise SystemExit(f"Saving the CD rates failed ({r.status_code}): {r.text[:300]}")
    log(f"Saved CD rates for {as_of}: " + ", ".join(f"{m}m {latest[f'CD{m}']['v']:.2f}%" for m in TERMS if f"CD{m}" in latest)
        + (f"; savings {latest['SAV']['v']:.2f}%" if "SAV" in latest else "")
        + (f"; money market {latest['MM']['v']:.2f}%" if "MM" in latest else ""))


if __name__ == "__main__":
    main()
