"""Money-market and Fed rates for the Rates tab under Public: the repo rates,
the Fed's corridor around them, the discount window, mortgage rates and CLOs.

Everything is keyless:

  NY Fed    markets.newyorkfed.org — SOFR, TGCR and BGCR (the repo rates),
            EFFR and OBFR (unsecured), the Fed's target range, SOFR averages,
            and the results of the Fed's own repo operations: the Standing
            Repo Facility (it lends cash) and the overnight reverse repo
            facility (it takes cash in), with their rates and how much was used.
  FRED      the discount window primary credit rate (DPCREDIT) and interest on
            reserve balances (IORB). FRED's CSV download can time out from CI,
            so both fall back to the Fed's rules: primary credit sits at the top
            of the target range, and the reverse repo rate at the bottom.
            Also Optimal Blue's daily mortgage rate indices (30-year and 15-year
            conforming, jumbo, FHA, VA), skipped when FRED is unreachable.
  Freddie   freddiemac.com — the weekly Primary Mortgage Market Survey (30-year
  Mac       and 15-year fixed), the mortgage rate most people quote.
  Yahoo     CLO ETFs through yfinance: AAA funds (JAAA, CLOA, PAAA) and BBB-B
            funds (JBBB, CLOZ). Price, distributions, and the yield they pay now
            (the last three monthly payouts, annualised, over the price).

Whatever fails is left out (or kept from the last run) and the rest still saves.

Saved as one row of market_indicators (name 'money_rates'), so no migration is
needed beyond migration_indicators.sql, which Fear & Greed already uses.

    python update_rates.py
    python update_rates.py --years 3

Needs SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY.
"""
import argparse
import csv
import datetime as dt
import io
import time

import requests

from common import Supabase, log, now_iso

_UA = "astaroth-terminal/1.0 (+https://github.com)"
NYFED = "https://markets.newyorkfed.org/api"
FRED_CSV = "https://fred.stlouisfed.org/graph/fredgraph.csv"
PMMS_CSV = "https://www.freddiemac.com/pmms/docs/PMMS_history.csv"

# Daily mortgage rates on FRED (Optimal Blue Mortgage Market Indices): key, series
MORT_FRED = [
    ("M30", "OBMMIC30YF"),        # 30-year fixed, conforming
    ("M15", "OBMMIC15YF"),        # 15-year fixed, conforming
    ("MJUMBO", "OBMMIJUMBO30YF"), # 30-year fixed, jumbo
    ("MFHA", "OBMMIFHA30YF"),     # 30-year fixed, FHA
    ("MVA", "OBMMIVA30YF"),       # 30-year fixed, VA
]

# CLO ETFs: ticker, name, the tranches they hold
CLO_ETFS = [
    ("JAAA", "Janus Henderson AAA CLO ETF", "AAA"),
    ("CLOA", "iShares AAA CLO Active ETF", "AAA"),
    ("PAAA", "PGIM AAA CLO ETF", "AAA"),
    ("JBBB", "Janus Henderson B-BBB CLO ETF", "BBB-B"),
    ("CLOZ", "Eldridge BBB-B CLO ETF", "BBB-B"),
]

# NY Fed reference rates: key, path
REF_RATES = [
    ("SOFR", "rates/secured/sofr"),
    ("TGCR", "rates/secured/tgcr"),
    ("BGCR", "rates/secured/bgcr"),
    ("EFFR", "rates/unsecured/effr"),
    ("OBFR", "rates/unsecured/obfr"),
]


def get_json(url, params=None, tries=3):
    last = "no response"
    for attempt in range(tries):
        try:
            r = requests.get(url, params=params, headers={"User-Agent": _UA, "Accept": "application/json"}, timeout=60)
            if r.status_code == 200 and r.text.strip():
                return r.json()
            last = f"HTTP {r.status_code}"
        except (requests.RequestException, ValueError) as e:
            last = e.__class__.__name__
        time.sleep(2 * (attempt + 1))
    log(f"  {url.split('/api/')[-1]}: {last}")
    return None


def ref_rate(path, start, end):
    """[{d, v, p1, p25, p75, p99, vol, lo, hi}] oldest first."""
    j = get_json(f"{NYFED}/{path}/search.json", {"startDate": start, "endDate": end})
    out = []
    for r in (j or {}).get("refRates", []):
        if r.get("percentRate") is None:
            continue
        out.append({"d": r["effectiveDate"], "v": r["percentRate"],
                    "p1": r.get("percentPercentile1"), "p25": r.get("percentPercentile25"),
                    "p75": r.get("percentPercentile75"), "p99": r.get("percentPercentile99"),
                    "vol": r.get("volumeInBillions"),
                    "lo": r.get("targetRateFrom"), "hi": r.get("targetRateTo")})
    return sorted(out, key=lambda x: x["d"])


def sofr_averages(start, end):
    j = get_json(f"{NYFED}/rates/secured/sofrai/search.json", {"startDate": start, "endDate": end})
    rows = sorted((j or {}).get("refRates", []), key=lambda r: r["effectiveDate"])
    if not rows:
        return None
    r = rows[-1]
    return {"d": r["effectiveDate"], "a30": r.get("average30day"), "a90": r.get("average90day"),
            "a180": r.get("average180day"), "index": r.get("index")}


def fed_operations(start, end):
    """The Fed's own overnight repo (Standing Repo Facility) and reverse repo, per day:
    {'repo': {d: (rate, $bn)}, 'rrp': {d: (rate, $bn)}}."""
    out = {"repo": {}, "rrp": {}}
    # The search endpoint caps how much it returns, so ask a year at a time.
    s = dt.date.fromisoformat(start)
    e = dt.date.fromisoformat(end)
    while s <= e:
        chunk_end = min(e, s + dt.timedelta(days=365))
        j = get_json(f"{NYFED}/rp/results/search.json", {"startDate": s.isoformat(), "endDate": chunk_end.isoformat()})
        for op in ((j or {}).get("repo") or {}).get("operations", []):
            if (op.get("term") or "").lower() != "overnight":
                continue
            kind = "rrp" if "reverse" in (op.get("operationType") or "").lower() else "repo"
            d = op.get("operationDate")
            amt = (op.get("totalAmtAccepted") or 0) / 1e9
            rates = [x.get("percentAwardRate") or x.get("percentOfferingRate") for x in op.get("details") or []]
            rates = [x for x in rates if x is not None]
            rate = max(rates) if rates else None
            prev = out[kind].get(d)
            # two operations a day (morning and afternoon): add the amounts up
            out[kind][d] = (rate if rate is not None else (prev[0] if prev else None), amt + (prev[1] if prev else 0))
        s = chunk_end + dt.timedelta(days=1)
        time.sleep(0.5)
    return out


def fred(series_id, start):
    """[(date, value)] from FRED's keyless CSV, or [] if it's unreachable."""
    try:
        r = requests.get(FRED_CSV, params={"id": series_id, "cosd": start}, headers={"User-Agent": _UA}, timeout=30)
    except requests.RequestException as e:
        log(f"  FRED {series_id}: {e.__class__.__name__}")
        return []
    if r.status_code != 200 or "," not in r.text:
        log(f"  FRED {series_id}: HTTP {r.status_code}")
        return []
    out = []
    for row in csv.reader(io.StringIO(r.text)):
        if len(row) < 2 or not row[0][:1].isdigit():
            continue
        try:
            out.append((row[0], float(row[1])))
        except ValueError:
            continue
    return out


def pmms(start):
    """Freddie Mac's weekly survey: {'PMMS30': [(date, v)], 'PMMS15': [...]}, oldest first."""
    try:
        r = requests.get(PMMS_CSV, headers={"User-Agent": _UA}, timeout=60)
    except requests.RequestException as e:
        log(f"  Freddie Mac: {e.__class__.__name__}")
        return {}
    if r.status_code != 200 or "," not in r.text:
        log(f"  Freddie Mac: HTTP {r.status_code}")
        return {}
    rows = csv.reader(io.StringIO(r.text))
    head = [h.strip().lower() for h in next(rows, [])]
    cols = {k: head.index(c) for k, c in (("PMMS30", "pmms30"), ("PMMS15", "pmms15")) if c in head}
    out = {k: [] for k in cols}
    for row in rows:
        try:
            m, d, y = (int(x) for x in row[0].strip().split("/"))
            day = dt.date(y, m, d).isoformat()
        except (ValueError, IndexError):
            continue
        if day < start:
            continue
        for k, i in cols.items():
            try:
                out[k].append((day, float(row[i].strip())))
            except (ValueError, IndexError):
                continue
    return {k: sorted(v) for k, v in out.items() if v}


def clo_funds(start, years):
    """CLO ETFs from Yahoo: price and yield per day, plus where they stand now."""
    import yfinance as yf

    out = []
    for sym, name, tier in CLO_ETFS:
        try:
            h = yf.Ticker(sym).history(period=f"{years + 1}y", interval="1d", auto_adjust=False)
        except Exception as e:  # yfinance raises all sorts
            log(f"  {sym}: {e.__class__.__name__}")
            continue
        if h is None or h.empty or "Close" not in h:
            log(f"  {sym}: nothing came back")
            continue
        h = h.dropna(subset=["Close"])
        days = [(i.date().isoformat(), float(c)) for i, c in h["Close"].items()]
        pays = []
        if "Dividends" in h:
            pays = [(i.date().isoformat(), float(v)) for i, v in h["Dividends"].items() if v and v > 0]
        if len(days) < 2:
            continue
        # Yield each day: the last three payouts (they pay monthly) annualised, over the price.
        ps, ys, j = [], [], 0
        for d, c in days:
            while j < len(pays) and pays[j][0] <= d:
                j += 1
            recent = pays[max(0, j - 3):j]
            if d < start:
                continue
            ps.append([d, round(c, 2)])
            if recent and c > 0:
                ys.append([d, round(sum(v for _, v in recent) / len(recent) * 12 / c * 100, 2)])
        last_d, last_c = days[-1]
        prev_c = days[-2][1]
        year_ago = (dt.date.fromisoformat(last_d) - dt.timedelta(days=365)).isoformat()
        base = next(((d, c) for d, c in days if d >= year_ago), None)
        paid_year = sum(v for d, v in pays if d > year_ago)
        tr = None
        if base and base[0] <= (dt.date.fromisoformat(year_ago) + dt.timedelta(days=10)).isoformat():
            tr = round(((last_c + sum(v for d, v in pays if d > base[0])) / base[1] - 1) * 100, 2)
        out.append({"t": sym, "n": name, "tier": tier, "d": last_d, "p": round(last_c, 3),
                    "ch": round((last_c / prev_c - 1) * 100, 3) if prev_c else None,
                    "y": ys[-1][1] if ys else None,
                    "y12": round(paid_year / last_c * 100, 3) if paid_year and last_c else None,
                    "tr1y": tr, "ps": ps, "ys": ys})
        log(f"  {sym}: {len(ps)} days, {last_c:.2f}, yield {out[-1]['y']}%.")
        time.sleep(1)
    return out


def previous(db):
    """Last run's extra, so a source that fails today doesn't wipe what we had."""
    try:
        r = db.s.get(f"{db.url}/market_indicators", params={"name": "eq.money_rates", "select": "extra"}, timeout=30)
        rows = r.json() if r.status_code == 200 else []
        return (rows[0].get("extra") or {}) if rows else {}
    except (requests.RequestException, ValueError, AttributeError):
        return {}


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--years", type=int, default=2, help="How much history to keep (default 2).")
    args = ap.parse_args()

    today = dt.datetime.now(dt.timezone.utc).date()
    start = (today - dt.timedelta(days=int(args.years * 365.25))).isoformat()
    end = today.isoformat()

    series, latest = {}, {}
    for key, path in REF_RATES:
        log(f"{key}: NY Fed …")
        rows = ref_rate(path, start, end)
        log(f"  {key}: {len(rows)} days.")
        if not rows:
            continue
        series[key] = [[r["d"], r["v"]] for r in rows]
        last = rows[-1]
        latest[key] = {k: last[k] for k in ("d", "v", "p1", "p25", "p75", "p99", "vol")}
        if key in ("SOFR", "TGCR", "BGCR"):
            series[key + "_VOL"] = [[r["d"], r["vol"]] for r in rows if r["vol"] is not None]
        if key == "EFFR":
            series["LO"] = [[r["d"], r["lo"]] for r in rows if r["lo"] is not None]
            series["HI"] = [[r["d"], r["hi"]] for r in rows if r["hi"] is not None]
            if last.get("lo") is not None:
                latest["RANGE"] = {"d": last["d"], "lo": last["lo"], "hi": last["hi"]}
        time.sleep(0.4)

    if "SOFR" not in series and "EFFR" not in series:
        raise SystemExit("Nothing came back from the NY Fed — no rates saved.")

    avg = sofr_averages((today - dt.timedelta(days=10)).isoformat(), end)

    log("Fed repo and reverse repo operations …")
    ops = fed_operations(start, end)
    for kind, key in (("repo", "SRF"), ("rrp", "RRP")):
        days = sorted(ops[kind].items())
        if not days:
            continue
        series[key] = [[d, v[0]] for d, v in days if v[0] is not None]
        series[key + "_USE"] = [[d, round(v[1], 3)] for d, v in days]
        d, (rate, amt) = days[-1]
        latest[key] = {"d": d, "v": rate, "use": round(amt, 3)}
        log(f"  {key}: {len(days)} days, latest {rate}% · ${amt:,.1f}bn.")

    # Discount window and IORB: FRED, else the Fed's rules from the target range.
    rng = {d: (lo, hi) for (d, lo), (_, hi) in zip(series.get("LO", []), series.get("HI", []))}
    for key, sid, rule in (("DW", "DPCREDIT", lambda lo, hi: hi), ("IORB", "IORB", None)):
        log(f"{key}: FRED {sid} …")
        pts = fred(sid, start)
        src = "FRED"
        if not pts and rule:
            pts = [(d, rule(lo, hi)) for d, (lo, hi) in sorted(rng.items())]
            src = "rule"
        if not pts:
            continue
        series[key] = [[d, v] for d, v in pts]
        latest[key] = {"d": pts[-1][0], "v": pts[-1][1], "src": src}
        log(f"  {key}: {len(pts)} days, latest {pts[-1][1]}% ({src}).")
    if "RRP" not in latest and "RANGE" in latest:
        latest["RRP"] = {"d": latest["RANGE"]["d"], "v": latest["RANGE"]["lo"], "use": None}

    # Mortgage rates: daily indices on FRED, and Freddie Mac's weekly survey.
    for key, sid in MORT_FRED:
        log(f"{key}: FRED {sid} …")
        pts = fred(sid, start)
        if not pts:
            if key == "M30":
                log("  FRED isn't answering — skipping the other daily mortgage series.")
                break
            continue
        series[key] = [[d, v] for d, v in pts]
        latest[key] = {"d": pts[-1][0], "v": pts[-1][1], "src": "FRED"}
        log(f"  {key}: {len(pts)} days, latest {pts[-1][1]}%.")
    log("Freddie Mac weekly mortgage survey …")
    weekly = pmms(start)
    if not weekly:
        for key, sid in (("PMMS30", "MORTGAGE30US"), ("PMMS15", "MORTGAGE15US")):
            pts = fred(sid, start)
            if pts:
                weekly[key] = pts
    for key, pts in weekly.items():
        series[key] = [[d, v] for d, v in pts]
        latest[key] = {"d": pts[-1][0], "v": pts[-1][1], "src": "Freddie Mac"}
        log(f"  {key}: {len(pts)} weeks, latest {pts[-1][1]}%.")

    db = Supabase()
    old = previous(db)
    old_series, old_latest = old.get("series") or {}, old.get("latest") or {}
    for key in [k for k, _ in MORT_FRED] + ["PMMS30", "PMMS15"]:
        if key not in series and key in old_series and key in old_latest:
            series[key], latest[key] = old_series[key], old_latest[key]
            log(f"  {key}: kept from the last run.")

    log("CLO ETFs: Yahoo Finance …")
    clo = None
    try:
        funds = clo_funds(start, args.years)
        if funds:
            clo = {"funds": funds, "src": "Yahoo Finance"}
    except Exception as e:  # never lose the rates over the CLOs
        log(f"  CLO ETFs failed: {e}")
    if not clo and old.get("clo"):
        clo = old["clo"]
        log("  CLOs: kept from the last run.")

    sofr = latest.get("SOFR") or latest.get("EFFR")
    extra = {"latest": latest, "series": series, "sofr_avg": avg, "clo": clo,
             "source": "Federal Reserve Bank of New York; FRED (St. Louis Fed); Freddie Mac; Yahoo Finance"}
    row = {"name": "money_rates", "score": sofr["v"], "rating": "SOFR" if "SOFR" in latest else "EFFR",
           "as_of": sofr["d"] + "T12:00:00Z", "extra": extra, "updated_at": now_iso()}
    r = db.s.post(f"{db.url}/market_indicators?on_conflict=name", json=[row], timeout=60,
                  headers={"Prefer": "resolution=merge-duplicates,return=minimal"})
    if r.status_code >= 300:
        if "market_indicators" in r.text and ("does not exist" in r.text or "schema cache" in r.text):
            raise SystemExit("The market_indicators table isn't there yet. Run supabase/migration_indicators.sql once.")
        raise SystemExit(f"Saving the rates failed ({r.status_code}): {r.text[:300]}")
    log(f"Saved money-market rates as of {sofr['d']}: " + ", ".join(f"{k} {v.get('v')}" for k, v in latest.items() if isinstance(v, dict) and "v" in v))


if __name__ == "__main__":
    main()
