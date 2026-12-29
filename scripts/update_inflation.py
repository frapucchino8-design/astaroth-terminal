"""Inflation for the Government bonds page under Public: how much higher prices
are than a year earlier in each of the 16 countries whose yield curves are
there, month by month, plus core inflation (without food and energy) where the
country publishes it.

Everything is keyless:

  OECD  sdmx.oecd.org — consumer prices, % change on the same month a year
        earlier. Two tables: the newer COICOP 2018 one, which Switzerland,
        Japan, Canada and most of Europe moved to in 2026, and the older
        COICOP 1999 one for everyone else and the years before that. Where
        both have a month, the newer table wins. Australia only published
        every quarter until 2025, so its earlier quarters fill in the months
        before its monthly series starts.
  BLS   api.bls.gov — the US index itself, to add the newest US month when
        the OECD hasn't caught up yet. October 2025 was never collected (the
        2025 shutdown), so a year-on-year figure for October 2026 can't be
        worked out from it and is left out rather than guessed.
  DGBAS nstatdb.dgbas.gov.tw — Taiwan, which the OECD's tables leave out: the
        consumer price index from its own statistics office. Its core rate
        leaves out fruit, vegetables and energy.

Whatever fails is kept from the last run, and the rest still saves.

Saved as one row of market_indicators (name 'inflation'), so the only setup is
migration_indicators.sql, which Fear & Greed already uses.

    python update_inflation.py
    python update_inflation.py --years 8
    python update_inflation.py --dry        # print what would be saved, save nothing

Needs SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY (not with --dry).
"""
import argparse
import csv
import datetime as dt
import io
import json
import sys
import time

import requests

_UA = "astaroth-terminal/1.0 (+https://github.com)"
OECD = "https://sdmx.oecd.org/public/rest/data/OECD.SDD.TPS,{flow},1.0/{key}"
FLOWS = ["DSD_PRICES@DF_PRICES_ALL", "DSD_PRICES_COICOP2018@DF_PRICES_C2018_ALL"]   # older first: the newer one overwrites
BLS = "https://api.bls.gov/publicAPI/v2/timeseries/data/"

# OECD country code → the region name the bonds page groups its curves by
COUNTRIES = {
    "USA": "US", "CHE": "Switzerland", "DEU": "Germany", "GBR": "UK", "JPN": "Japan",
    "FRA": "France", "ITA": "Italy", "ESP": "Spain", "NLD": "Netherlands", "CAN": "Canada",
    "AUS": "Australia", "CHN": "China", "IND": "India", "KOR": "South Korea", "BRA": "Brazil",
}
KINDS = {"_T": "all", "_TXCP01_NRG": "core"}     # all items; without food and energy
DGBAS = "https://nstatdb.dgbas.gov.tw/dgbasall/webMain.aspx?sdmx/{table}/{item}.1.1.M&startTime={start}&endTime={end}"
TAIWAN = {"all": ("A030101015", 1), "core": ("A030103015", 3)}      # table and line of each index


def log(msg):
    print(msg, file=sys.stderr, flush=True)     # stdout stays clean for --dry


def _get(url, params=None, tries=3, timeout=90):
    for i in range(tries):
        try:
            r = requests.get(url, params=params, timeout=timeout, headers={"User-Agent": _UA})
            if r.status_code == 200:
                return r
            log(f"  {r.status_code} from {url.split('/')[2]}")
            if r.status_code in (400, 404):
                return None
        except requests.RequestException as e:
            log(f"  {type(e).__name__} from {url.split('/')[2]}")
        time.sleep(5 * (i + 1))
    return None


def _month(period):
    """'2026-10' stays; '2025-Q3' becomes the quarter's last month, '2025-09'."""
    if "-Q" in period:
        y, q = period.split("-Q")
        return f"{y}-{int(q) * 3:02d}", True
    return period[:7], False


def oecd(start):
    """{region: {"all": {month: value}, "core": {...}}} from both OECD tables."""
    key = "+".join(COUNTRIES) + ".M+Q.N.CPI.PA." + "+".join(KINDS) + ".N.GY"
    out = {}
    for flow in FLOWS:
        log(f"OECD {flow.split('@')[1]} …")
        r = _get(OECD.format(flow=flow, key=key), {"startPeriod": start, "dimensionAtObservation": "AllDimensions", "format": "csvfile"})
        if r is None:
            log("  no answer — skipped.")
            continue
        monthly, quarterly, n = {}, {}, 0
        for row in csv.DictReader(io.StringIO(r.text)):
            reg, kind = COUNTRIES.get(row.get("REF_AREA")), KINDS.get(row.get("EXPENDITURE"))
            try:
                v = round(float(row.get("OBS_VALUE") or ""), 2)
            except ValueError:
                continue
            if not reg or not kind:
                continue
            m, q = _month(row.get("TIME_PERIOD") or "")
            (quarterly if q else monthly).setdefault((reg, kind), {})[m] = v
            n += 1
        for (reg, kind), pts in monthly.items():
            out.setdefault(reg, {}).setdefault(kind, {}).update(pts)
        # a quarter only fills months before that country's monthly series begins
        for (reg, kind), pts in quarterly.items():
            have = out.setdefault(reg, {}).setdefault(kind, {})
            first = min(have) if have else "9999"
            for m, v in pts.items():
                if m < first and m not in have:
                    have[m] = v
        log(f"  {n} readings.")
    return out


def bls_us(start_year):
    """US all-items and core, % on a year earlier, worked out from the BLS index."""
    out = {}
    for kind, sid in (("all", "CUUR0000SA0"), ("core", "CUUR0000SA0L1E")):
        r = _get(BLS + sid, {"startyear": start_year, "endyear": dt.date.today().year}, timeout=40)
        if r is None:
            continue
        try:
            data = r.json()["Results"]["series"][0]["data"]
        except (ValueError, KeyError, IndexError):
            continue
        idx = {}
        for x in data:
            if x.get("period", "").startswith("M") and x["period"] != "M13":
                try:
                    idx[f"{x['year']}-{x['period'][1:]}"] = float(x["value"])
                except ValueError:
                    pass          # "-": not collected
        yoy = {}
        for m, v in idx.items():
            prev = f"{int(m[:4]) - 1}{m[4:]}"
            if prev in idx:
                yoy[m] = round((v / idx[prev] - 1) * 100, 2)
        out[kind] = yoy
    return out


def taiwan(start_year):
    """All-items and core for Taiwan, % on a year earlier, worked out from the index."""
    out = {}
    for kind, (table, item) in TAIWAN.items():
        r = _get(DGBAS.format(table=table, item=item, start=f"{start_year - 1}-01", end=f"{dt.date.today():%Y-%m}"), timeout=40)
        if r is None:
            continue
        try:
            d = json.loads(r.content.decode("utf-8-sig"))["data"]
            months = [v["id"] for v in d["structure"]["dimensions"]["observation"][0]["values"]]       # "2026-M11"
            seen = next(iter(d["dataSets"][0]["series"].values()))["observations"]
            idx = {f"{m[:4]}-{int(m.split('M')[1]):02d}": float(seen[str(i)][0]) for i, m in enumerate(months)
                   if (seen.get(str(i)) or [None])[0]}
        except (ValueError, KeyError, IndexError, StopIteration, TypeError) as e:
            log(f"  Taiwan {kind}: {type(e).__name__}")
            continue
        out[kind] = {m: round((v / idx[p] - 1) * 100, 2) for m, v in idx.items()
                     for p in [f"{int(m[:4]) - 1}{m[4:]}"] if p in idx}
    return {k: v for k, v in out.items() if v}


def previous(db):
    try:
        r = db.s.get(f"{db.url}/market_indicators", params={"name": "eq.inflation", "select": "extra"}, timeout=30)
        rows = r.json() if r.status_code == 200 else []
        return (rows[0].get("extra") or {}) if rows else {}
    except (requests.RequestException, ValueError):
        return {}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--years", type=int, default=6, help="years of history to keep")
    ap.add_argument("--dry", action="store_true", help="print the result instead of saving it")
    args = ap.parse_args()
    today = dt.date.today()
    start = f"{today.year - args.years}-01"

    got = oecd(start)
    log("BLS (US) …")
    us = bls_us(today.year - 2)
    for kind, pts in us.items():
        have = got.setdefault("US", {}).setdefault(kind, {})
        last = max(have) if have else ""
        new = {m: v for m, v in pts.items() if m > last}
        have.update(new)
        if new:
            log(f"  US {kind}: added {', '.join(sorted(new))} from BLS.")

    log("DGBAS (Taiwan) …")
    tw = taiwan(today.year - args.years)
    if tw:
        got["Taiwan"] = tw

    db = None
    old = {}
    if not args.dry:
        from common import Supabase
        db = Supabase()
        old = (previous(db).get("countries") or {})

    countries = {}
    for iso, reg in {**COUNTRIES, "TWN": "Taiwan"}.items():
        series = got.get(reg) or {}
        entry = {"iso": iso}
        for kind in ("all", "core"):
            pts = series.get(kind) or {}
            if not pts:
                continue
            h = [[m, pts[m]] for m in sorted(pts) if m >= start]
            entry[kind] = {"p": h[-1][0], "v": h[-1][1], "h": h}
        if "all" not in entry:
            if reg in old:
                countries[reg] = old[reg]
                log(f"  {reg}: kept from the last run.")
            else:
                log(f"  {reg}: nothing yet.")
            continue
        entry["src"] = "DGBAS" if reg == "Taiwan" else "OECD" + (" · BLS" if reg == "US" and us else "")
        countries[reg] = entry
        log(f"  {reg}: {entry['all']['v']}% in {entry['all']['p']}" + (f", core {entry['core']['v']}%" if "core" in entry else ""))

    if not countries:
        raise SystemExit("No inflation figures came back — leaving the stored ones in place.")
    extra = {"countries": countries, "source": "OECD consumer price indices; US Bureau of Labor Statistics; Taiwan's statistics office (DGBAS)"}
    if args.dry:
        print(json.dumps(extra, separators=(",", ":")))
        return
    us_now = (countries.get("US") or {}).get("all") or next(iter(countries.values()))["all"]
    row = {"name": "inflation", "score": us_now["v"], "rating": "US" if "US" in countries else "",
           "as_of": today.isoformat() + "T12:00:00Z", "extra": extra,
           "updated_at": dt.datetime.now(dt.timezone.utc).isoformat()}
    r = db.s.post(f"{db.url}/market_indicators?on_conflict=name", json=[row], timeout=60,
                  headers={"Prefer": "resolution=merge-duplicates,return=minimal"})
    if r.status_code >= 300:
        if "market_indicators" in r.text and ("does not exist" in r.text or "schema cache" in r.text):
            raise SystemExit("The market_indicators table isn't there yet. Run supabase/migration_indicators.sql once.")
        raise SystemExit(f"Saving inflation failed ({r.status_code}): {r.text[:300]}")
    log(f"Saved inflation for {len(countries)} countries.")


if __name__ == "__main__":
    main()
