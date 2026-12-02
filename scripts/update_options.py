"""Options and variance swaps on the major US indices, for Public > Options & swaps.

Options (yfinance / Yahoo), for the S&P 500 (SPX), Nasdaq-100 (NDX), Russell 2000
(RUT) and Dow (DJX, which is 1/100 of the Dow):

  * every expiry Yahoo lists (up to MAX_EXPIRIES), from tomorrow out to the
    longest-dated LEAPS: about 50 for the S&P 500, 40 for the Nasdaq-100
  * implied volatility worked out here from each option's bid/ask midpoint
    (Black-76 on the forward that put-call parity implies), because Yahoo's own
    figure is unreliable for index options
  * per expiry: at-the-money IV, the expected move (the at-the-money straddle),
    and call/put volume and open interest
  * 30-day at-the-money IV, the put skew (95% vs 105% strikes), the smile at about
    30 days, put/call ratios, and max pain plus open interest by strike for the
    busiest expiry in the next two months
  * a slice of the chain around the money for every expiry, saved per index
    in its own row ('option_chains_SPX' …) so the page only loads the chains
    for the index you're looking at
  * a running history of the headline numbers, one point per run

Variance swaps: the fair strike of a 30-day variance swap on an index is, in
volatility points, what CBOE's volatility index for it measures (VIX for the
S&P 500, VXN Nasdaq-100, RVX Russell 2000, VXD Dow). Their history comes from
CBOE's daily CSVs (keyless), and realized volatility from the index closes, so the
page can show what each 30-day swap actually paid.

Saved as rows of market_indicators: 'index_options', 'index_vol' and one
'option_chains_<index>' per index. No migration beyond migration_indicators.sql.

Bid and ask go to zero once the market closes, so run this while it's open; the
workflow runs at 19:40 UTC on weekdays.

    python update_options.py
    python update_options.py --only SPX

Needs SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY.
"""
import argparse
import csv
import datetime as dt
import io
import math
import time
from zoneinfo import ZoneInfo

import requests
import yfinance as yf

from common import Supabase, log, now_iso

ET = ZoneInfo("America/New_York")
_UA = "astaroth-terminal/1.0 (+https://github.com)"

# key, Yahoo options symbol, Yahoo symbol for the daily closes, name, CBOE vol index
INDICES = [
    ("SPX", "^SPX", "^GSPC", "S&P 500", "VIX"),
    ("NDX", "^NDX", "^NDX", "Nasdaq-100", "VXN"),
    ("RUT", "^RUT", "^RUT", "Russell 2000", "RVX"),
    ("DJX", "^DJX", "^DJI", "Dow Jones (DJX)", "VXD"),
]
MAX_EXPIRIES = 70        # expiries read per index, nearest first (SPX lists about 50)
CHAIN_ROWS = 50          # strikes kept around the money in each chain slice
HISTORY_KEEP = 520       # runs of headline numbers kept per index
VOL_SERIES = ["VIX", "VXN", "RVX", "VXD", "VIX9D", "VIX3M", "VIX6M", "VIX1Y", "SKEW", "VVIX"]
CBOE_CSV = "https://cdn.cboe.com/api/global/us_indices/daily_prices/{t}_History.csv"


def fnum(v, nd=None):
    """A plain float (or None) from anything pandas hands back."""
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    if math.isnan(f) or math.isinf(f):
        return None
    return round(f, nd) if nd is not None else f


def ncdf(x):
    return 0.5 * (1 + math.erf(x / math.sqrt(2)))


def b76(F, K, T, r, s, call):
    df = math.exp(-r * T)
    if s <= 0 or T <= 0:
        return df * max(0.0, (F - K) if call else (K - F))
    sd = s * math.sqrt(T)
    d1 = (math.log(F / K) + 0.5 * sd * sd) / sd
    d2 = d1 - sd
    return df * (F * ncdf(d1) - K * ncdf(d2)) if call else df * (K * ncdf(-d2) - F * ncdf(-d1))


def implied_vol(price, F, K, T, r, call):
    if price is None or price <= 0 or T <= 0 or F <= 0 or K <= 0:
        return None
    intrinsic = math.exp(-r * T) * max(0.0, (F - K) if call else (K - F))
    if price <= intrinsic + 1e-9:
        return None
    lo, hi = 1e-4, 5.0
    if b76(F, K, T, r, hi, call) < price:
        return None
    for _ in range(70):
        mid = (lo + hi) / 2
        if b76(F, K, T, r, mid, call) > price:
            hi = mid
        else:
            lo = mid
    return (lo + hi) / 2


def interp(pts, x):
    """Linear interpolation in sorted [(x, y)] — None outside the range."""
    for (x0, y0), (x1, y1) in zip(pts, pts[1:]):
        if x0 <= x <= x1:
            return y0 if x1 == x0 else y0 + (y1 - y0) * (x - x0) / (x1 - x0)
    return None


def side_rows(df, now):
    """{strike: dict} for one side of a chain, with a usable price where there is one."""
    out = {}
    for rec in df.to_dict("records"):
        k = fnum(rec.get("strike"))
        if k is None:
            continue
        bid, ask, last = fnum(rec.get("bid")), fnum(rec.get("ask")), fnum(rec.get("lastPrice"))
        mid = None
        if bid and ask and ask >= bid > 0:
            mid = (bid + ask) / 2
        elif last and last > 0:
            # after the close bid/ask are zero: a recent trade is the next best thing
            ltd = rec.get("lastTradeDate")
            try:
                age = (now - ltd.to_pydatetime()).days if ltd is not None else 99
            except Exception:
                age = 99
            if age <= 4:
                mid = last
        out[k] = {"bid": bid, "ask": ask, "last": last, "mid": mid,
                  "oi": int(fnum(rec.get("openInterest")) or 0), "vol": int(fnum(rec.get("volume")) or 0)}
    return out


def expiry_time(exp):
    """Options stop trading at 4pm New York time on the expiry date."""
    d = dt.date.fromisoformat(exp)
    return dt.datetime(d.year, d.month, d.day, 16, 0, tzinfo=ET)


def pick_expiries(exps, today):
    """Every listed expiry from tomorrow on, nearest first, up to MAX_EXPIRIES."""
    out = []
    for e in exps:
        try:
            d = (dt.date.fromisoformat(e) - today).days
        except ValueError:
            continue
        if d >= 1:
            out.append((d, e))
    return [e for _d, e in sorted(out)[:MAX_EXPIRIES]]


def analyse_expiry(chain, exp, spot, r, now):
    T = max((expiry_time(exp) - now).total_seconds() / (365.25 * 86400), 0.5 / 365)
    dte = (dt.date.fromisoformat(exp) - now.astimezone(ET).date()).days
    calls, puts = side_rows(chain.calls, now), side_rows(chain.puts, now)
    strikes = sorted(set(calls) | set(puts))
    if not strikes:
        return None
    # the forward, from put-call parity at the strike where call and put are closest
    both = [k for k in strikes if k in calls and k in puts and calls[k]["mid"] and puts[k]["mid"]]
    if both:
        k0 = min(both, key=lambda k: abs(calls[k]["mid"] - puts[k]["mid"]))
        F = k0 + math.exp(r * T) * (calls[k0]["mid"] - puts[k0]["mid"])
    else:
        F = spot * math.exp(r * T)
    if not F or F <= 0:
        return None
    # IVs: each side separately (for the chain), and the out-of-the-money side for the smile
    smile = []
    for k in strikes:
        c, p = calls.get(k), puts.get(k)
        civ = implied_vol(c["mid"], F, k, T, r, True) if c else None
        piv = implied_vol(p["mid"], F, k, T, r, False) if p else None
        if c is not None:
            c["iv"] = civ
        if p is not None:
            p["iv"] = piv
        otm = civ if k >= F else piv
        if otm is not None and 0.01 < otm < 3:
            smile.append((k, otm))
    atm = interp(smile, F)
    # expected move: the straddle at the strike nearest the index
    ks = min(both, key=lambda k: abs(k - spot)) if both else None
    straddle = (calls[ks]["mid"] + puts[ks]["mid"]) if ks is not None else None
    # max pain: the price at expiry that leaves option holders with the least
    oi_k = [k for k in strikes if (calls.get(k, {}).get("oi") or 0) + (puts.get(k, {}).get("oi") or 0) > 0]
    pain = None
    if oi_k:
        def payout(s):
            return sum((calls.get(k, {}).get("oi") or 0) * max(0, s - k) + (puts.get(k, {}).get("oi") or 0) * max(0, k - s) for k in oi_k)
        pain = min(oi_k, key=payout)
    skew = None
    if smile:
        lo, hi = interp(smile, 0.95 * F), interp(smile, 1.05 * F)
        if lo is not None and hi is not None:
            skew = (lo - hi) * 100
    return {
        "d": exp, "dte": dte, "T": T, "F": F, "atm": atm, "skew": skew,
        "straddle": straddle, "move_pct": straddle / spot * 100 if straddle else None,
        "call_oi": sum(c["oi"] for c in calls.values()), "put_oi": sum(p["oi"] for p in puts.values()),
        "call_vol": sum(c["vol"] for c in calls.values()), "put_vol": sum(p["vol"] for p in puts.values()),
        "max_pain": pain, "_calls": calls, "_puts": puts, "_smile": smile,
    }


def chain_slice(e, n=CHAIN_ROWS):
    ks = sorted(set(e["_calls"]) | set(e["_puts"]), key=lambda k: abs(k - e["F"]))[:n]
    rows = []
    for k in sorted(ks):
        c, p = e["_calls"].get(k) or {}, e["_puts"].get(k) or {}
        rows.append([k, fnum(c.get("bid"), 2), fnum(c.get("ask"), 2), fnum(c.get("last"), 2),
                     fnum(c["iv"] * 100, 2) if c.get("iv") else None, c.get("oi"), c.get("vol"),
                     fnum(p.get("bid"), 2), fnum(p.get("ask"), 2), fnum(p.get("last"), 2),
                     fnum(p["iv"] * 100, 2) if p.get("iv") else None, p.get("oi"), p.get("vol")])
    return {"d": e["d"], "dte": e["dte"], "F": fnum(e["F"], 2), "rows": rows}


def one_index(key, osym, name, r, now):
    tk = yf.Ticker(osym)
    try:
        exps = list(tk.options)
    except Exception as e:
        log(f"  {key}: no expiries ({e.__class__.__name__})")
        return None
    chosen = pick_expiries(exps, now.astimezone(ET).date())
    log(f"  {key}: {len(exps)} expiries listed, using {len(chosen)}")
    spot, ex = None, []
    for exp in chosen:
        try:
            ch = tk.option_chain(exp)
        except Exception as err:
            log(f"    {exp}: {err.__class__.__name__}")
            continue
        spot = spot or fnum((getattr(ch, "underlying", None) or {}).get("regularMarketPrice"))
        if not spot:
            continue
        a = analyse_expiry(ch, exp, spot, r, now)
        if a:
            ex.append(a)
        time.sleep(0.35)
    if not ex or not spot:
        return None
    # 30-day ATM IV and skew, interpolated in total variance between the expiries around 30 days
    tv = [(e["T"], e["atm"] ** 2 * e["T"]) for e in ex if e["atm"]]
    t30 = 30 / 365.25
    atm30 = None
    v = interp(tv, t30)
    if v is not None and v > 0:
        atm30 = math.sqrt(v / t30) * 100
    sk = [(e["dte"], e["skew"]) for e in ex if e["skew"] is not None]
    skew30 = interp(sk, 30) if sk else None
    near = [e for e in ex if e["dte"] <= 62]
    pcr_oi = sum(e["put_oi"] for e in near) / max(1, sum(e["call_oi"] for e in near)) if near else None
    pcr_vol = sum(e["put_vol"] for e in near) / max(1, sum(e["call_vol"] for e in near)) if near else None
    m30 = min(ex, key=lambda e: abs(e["dte"] - 30))
    busiest = max(near or ex, key=lambda e: e["call_oi"] + e["put_oi"])
    lo, hi = spot * 0.88, spot * 1.12
    oi_rows = [[k, (busiest["_calls"].get(k) or {}).get("oi") or 0, (busiest["_puts"].get(k) or {}).get("oi") or 0]
               for k in sorted(set(busiest["_calls"]) | set(busiest["_puts"])) if lo <= k <= hi]
    oi_rows = [x for x in oi_rows if x[1] or x[2]]
    smile = [[fnum(k / m30["F"] * 100, 2), fnum(s * 100, 2), k] for k, s in m30["_smile"] if 0.8 <= k / m30["F"] <= 1.15]
    if len(smile) > 60:
        step = len(smile) / 60
        smile = [smile[int(i * step)] for i in range(60)]
    picks = []
    for target in (7, 30, 91):
        e = min(ex, key=lambda x: abs(x["dte"] - target))
        if e not in picks:
            picks.append(e)
    return {
        "key": key, "name": name, "spot": fnum(spot, 2), "as_of": now.isoformat(),
        "atm30": fnum(atm30, 2), "skew30": fnum(skew30, 2), "pcr_oi": fnum(pcr_oi, 3), "pcr_vol": fnum(pcr_vol, 3),
        "expiries": [{"d": e["d"], "dte": e["dte"], "atm": fnum(e["atm"] * 100, 2) if e["atm"] else None,
                      "skew": fnum(e["skew"], 2), "move": fnum(e["straddle"], 2), "move_pct": fnum(e["move_pct"], 2),
                      "call_oi": e["call_oi"], "put_oi": e["put_oi"], "call_vol": e["call_vol"], "put_vol": e["put_vol"],
                      "max_pain": e["max_pain"], "F": fnum(e["F"], 2)} for e in ex],
        "smile": {"d": m30["d"], "dte": m30["dte"], "pts": smile},
        "oi": {"d": busiest["d"], "dte": busiest["dte"], "max_pain": busiest["max_pain"], "rows": oi_rows},
        "chains": [chain_slice(e) for e in picks],     # three, for pages that predate the per-index rows
        "_all_chains": [chain_slice(e) for e in ex],
    }


def cboe_series(t, start):
    try:
        r = requests.get(CBOE_CSV.format(t=t), headers={"User-Agent": _UA}, timeout=40)
    except requests.RequestException as e:
        log(f"  {t}: {e.__class__.__name__}")
        return []
    if r.status_code != 200 or "DATE" not in r.text[:40].upper():
        log(f"  {t}: HTTP {r.status_code}")
        return []
    rows = list(csv.reader(io.StringIO(r.text)))
    head = [h.strip().upper() for h in rows[0]]
    col = head.index("CLOSE") if "CLOSE" in head else 1
    out = []
    for row in rows[1:]:
        try:
            d = dt.datetime.strptime(row[0].strip(), "%m/%d/%Y").date().isoformat()
            v = float(row[col])
        except (ValueError, IndexError):
            continue
        if d >= start and v > 0:
            out.append([d, round(v, 2)])
    return out


def yahoo_closes(sym, period="3y"):
    try:
        h = yf.Ticker(sym).history(period=period, interval="1d", auto_adjust=False)
    except Exception as e:
        log(f"  {sym}: {e.__class__.__name__}")
        return []
    return [[i.date().isoformat(), fnum(c, 4)] for i, c in zip(h.index, h["Close"]) if fnum(c)]


def realized(closes, n=21):
    """Rolling n-day realized volatility (annualized, %), dated at the end of each window."""
    out = []
    rets = [math.log(closes[i][1] / closes[i - 1][1]) for i in range(1, len(closes))]
    for i in range(n, len(rets) + 1):
        w = rets[i - n:i]
        out.append([closes[i][0], round(math.sqrt(252 / n * sum(x * x for x in w)) * 100, 2)])
    return out


def previous(db, name):
    try:
        r = db.s.get(f"{db.url}/market_indicators", params={"name": f"eq.{name}", "select": "extra"}, timeout=30)
        if r.status_code == 200 and r.text.strip().startswith("["):
            rows = r.json()
            return (rows[0].get("extra") or {}) if rows else {}
    except Exception:
        pass
    return {}


def save(db, row):
    r = db.s.post(f"{db.url}/market_indicators?on_conflict=name", json=[row], timeout=90,
                  headers={"Prefer": "resolution=merge-duplicates,return=minimal"})
    if r.status_code >= 300:
        if "market_indicators" in r.text and ("does not exist" in r.text or "schema cache" in r.text):
            raise SystemExit("The market_indicators table isn't there yet. Run supabase/migration_indicators.sql once.")
        raise SystemExit(f"Saving {row['name']} failed ({r.status_code}): {r.text[:300]}")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--only", default="", help="Just one index: SPX, NDX, RUT or DJX.")
    args = ap.parse_args()
    db = Supabase()
    now = dt.datetime.now(dt.timezone.utc)
    today = now.date().isoformat()

    # the risk-free rate for the option maths: the 13-week T-bill yield
    irx = yahoo_closes("^IRX", "1mo")
    r = (irx[-1][1] / 100) if irx else 0.04
    log(f"Risk-free rate (13-week T-bill): {r * 100:.2f}%")

    # ---- options ----
    prev = previous(db, "index_options")
    hist = prev.get("history") or {}
    indices = dict(prev.get("indices") or {})
    for key, osym, _csym, name, _vix in INDICES:
        if args.only and key != args.only.upper():
            continue
        log(f"{key}: option chains …")
        res = one_index(key, osym, name, r, now)
        if not res:
            log(f"  {key}: nothing usable — keeping the last run's numbers.")
            continue
        all_chains = res.pop("_all_chains")
        save(db, {"name": f"option_chains_{key}", "score": len(all_chains), "rating": f"{key} option chains",
                  "as_of": now.isoformat(), "updated_at": now_iso(),
                  "extra": {"key": key, "spot": res["spot"], "chains": all_chains}})
        log(f"  {key}: saved {len(all_chains)} chains")
        indices[key] = res
        h = [x for x in hist.get(key, []) if x.get("d") != today]
        h.append({"d": today, "spot": res["spot"], "atm30": res["atm30"], "skew30": res["skew30"],
                  "pcr_oi": res["pcr_oi"], "pcr_vol": res["pcr_vol"]})
        hist[key] = h[-HISTORY_KEEP:]
        log(f"  {key}: spot {res['spot']}, 30-day ATM IV {res['atm30']}%, put/call OI {res['pcr_oi']}")
    if not indices:
        raise SystemExit("No option data came back from Yahoo — nothing saved.")
    spx = indices.get("SPX") or next(iter(indices.values()))
    save(db, {"name": "index_options", "score": spx.get("atm30"), "rating": "SPX 30-day ATM IV",
              "as_of": now.isoformat(), "updated_at": now_iso(),
              "extra": {"indices": indices, "history": hist, "rate": round(r * 100, 3),
                        "source": "Yahoo Finance option chains; implied volatility computed with Black-76"}})
    log("Saved index_options.")

    # ---- variance swaps: CBOE's vol indices against realized volatility ----
    start = (now.date() - dt.timedelta(days=760)).isoformat()
    series = {}
    for t in VOL_SERIES:
        pts = cboe_series(t, start)
        if not pts:
            ys = "^" + t
            pts = [p for p in yahoo_closes(ys) if p[0] >= start]
            if pts:
                log(f"  {t}: from Yahoo instead")
        if pts:
            series[t] = pts
        time.sleep(0.3)
    log("Vol indices: " + ", ".join(f"{k} {len(v)}" for k, v in series.items()))
    swaps, rv_series, latest = {}, {}, {}
    for key, _osym, csym, name, vix in INDICES:
        closes = yahoo_closes(csym)
        if len(closes) < 60:
            continue
        rv = realized(closes)
        rv_series[key] = [p for p in rv if p[0] >= start]
        vol = {d: v for d, v in series.get(vix, [])}
        # each finished 30-day swap: struck at the vol index 21 trading days before it ended
        days = [c[0] for c in closes]
        rvd = {d: v for d, v in rv}
        done = []
        for i in range(21, len(days)):
            k = vol.get(days[i - 21])
            if k and days[i] in rvd and days[i] >= start:
                done.append([days[i], k, rvd[days[i]], days[i - 21]])
        swaps[key] = done[-260:]          # the last year of finished swaps
        cur = series.get(vix, [[None, None]])[-1]
        latest[key] = {"name": name, "index": vix, "d": cur[0], "strike": cur[1], "rv": rv[-1][1] if rv else None,
                       "last": done[-1] if done else None}
        log(f"  {key}: {vix} {cur[1]} vs realized {latest[key]['rv']}")
    save(db, {"name": "index_vol", "score": (latest.get("SPX") or {}).get("strike"), "rating": "VIX",
              "as_of": now.isoformat(), "updated_at": now_iso(),
              "extra": {"series": series, "realized": rv_series, "swaps": swaps, "latest": latest,
                        "source": "Cboe volatility indices; realized volatility from Yahoo index closes"}})
    log("Saved index_vol.")


if __name__ == "__main__":
    main()
