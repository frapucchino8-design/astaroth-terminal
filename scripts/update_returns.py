"""Fill the price-change columns the Price change screener uses, and work out the Sharpe and Sortino ratios.

Price change over one, two, three and six months, since the start of the year,
and over two and three years. The 1-year figure already exists as return_1y,
written by the price scripts, so this one leaves it alone.

Everything comes from one bulk Yahoo call per chunk of tickers — weekly closes
for the last four years — so a few thousand instruments take a couple of
minutes, not hours. The end point of every window is the live `price` already in
the database, so the figures agree with what the site shows. The price changes
use the plain closes: dividends are not in them, as the site says.

The same download carries the closes with every dividend put back in, and from
those come the two ratios, over the last 52 and the last 156 full weeks:

    Sharpe  = what it made above cash ÷ how much it swung
    Sortino = what it made above cash ÷ how much it swung downwards

both per year. Cash is what short-term government paper or overnight money paid
at the time: 3-month Treasury bills for the dollar, SARON, €STR, SONIA and TONA
for the franc, euro, pound and yen. They all go into one row of
market_indicators, 'risk_ratios', which the website reads in one piece:

    extra = { "v": "SPY 35 49 84 123|…" }    ticker, then Sharpe and Sortino over
                                              one year and over three, times 100,
                                              with "-" where there is none

A run that stops early, or gets no answer for some, keeps what the row had for
the others.

    python update_returns.py
    python update_returns.py --region US --chunk 150
    python update_returns.py --stale-days 7 --deadline 1500

Run supabase/migration_returns.sql first, or every write fails on a missing
column (the script checks and says so).

Needs SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY, like the other scripts.
"""
import argparse
import csv
import datetime as dt
import io
import math
import re
import sys
import time

from common import Supabase, log, now_iso

COLUMNS = ("return_1m", "return_2m", "return_3m", "return_6m", "return_ytd",
           "return_2y", "return_3y", "returns_updated_at")

# column → how far back to look, in days. YTD is handled separately.
WINDOWS = (("return_1m", 30), ("return_2m", 61), ("return_3m", 91),
           ("return_6m", 182), ("return_2y", 730), ("return_3y", 1095))

# A close this far either side of the target date still counts. Weekly data means
# the nearest point can be a few days off; a gap larger than this (a holiday
# stretch, a halt, a listing younger than the window) leaves the figure empty
# rather than quietly measuring the wrong span.
TOLERANCE_DAYS = 12

# How much earlier than --stale-days something may already be done again
LEEWAY_HOURS = 8

# A close five times the one of the week before is, but for a handful of cases, a reverse split that Yahoo hasn't worked
# into the older closes yet. Measured across it, a share that lost everything would show +1,900 % and a Sortino of 40.
JUMP = 5

# ---- Sharpe and Sortino ----
RISK_ROW = "risk_ratios"
RISK_CLASSES = {"stock", "reit", "etf", "pref", "crypto"}
RISK_WEEKS = (52, 156)
# Something that hardly moves at all, like a fund of Treasury bills, gets no ratio: a hair's breadth of difference would
# make it 3 or -3. This is the swing in a year it has to have, as a share.
CALMEST = .0025
# which of the Swiss National Bank's monthly money-market rates stands for cash in which currency
SNB_RATES = {"CHF": "SARON", "EUR": "ESTR", "GBP": "SONIA", "JPY": "TONA"}


def yahoo_symbol(s, region="US"):
    """Class shares are BRK.B in the database but BRK-B on Yahoo. Elsewhere the letter is the exchange: SHEL.L stays."""
    return re.sub(r"^([A-Z]+)\.([A-Z])$", r"\1-\2", s) if (region or "US") == "US" else s


def check_columns(db):
    try:
        r = db.s.get(f"{db.url}/stocks", params={"select": ",".join(COLUMNS), "limit": "1"}, timeout=30)
    except Exception as e:
        sys.exit(f"Couldn't reach Supabase: {e}")
    if r.status_code >= 300:
        sys.exit("The price-change columns aren't in the database yet. Run "
                 "supabase/migration_returns.sql once in the Supabase SQL editor, then run this "
                 f"again.\nSupabase said: {r.text[:300]}")


def pick_rows(db, args):
    filters = {}
    if args.region:
        filters["region"] = f"eq.{args.region}"
    if args.asset_class:
        filters["asset_class"] = f"eq.{args.asset_class}"
    rows = db.select("symbol,region,price,asset_class,currency,returns_updated_at", filters, order="symbol")
    rows = [r for r in rows if r.get("price")]          # no price, no price change
    everything = {r["symbol"] for r in rows} if not filters else None
    if args.stale_days:
        # GitHub starts the nightly run when it has time, a few hours early or late. With a full day as the limit, a run
        # 22 hours after the last one found next to nothing to do, and every second night was lost.
        cutoff = time.time() - args.stale_days * 86400 + LEEWAY_HOURS * 3600

        def is_stale(r):
            ts = r.get("returns_updated_at")
            if not ts:
                return True
            try:
                return dt.datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp() < cutoff
            except (ValueError, AttributeError):
                return True
        rows = [r for r in rows if is_stale(r)]
    if args.limit:
        rows = rows[: args.limit]
    return rows, everything


def closes_for(yf, rows):
    """{symbol: (closes, closes with dividends put back in, whether older ones were left out)}, the closes as [(date, close)]
    oldest first. One download for the whole chunk."""
    out = {}
    ysyms = {r["symbol"]: yahoo_symbol(r["symbol"], r.get("region")) for r in rows}
    symbols = list(ysyms)
    try:
        df = yf.download(" ".join(ysyms.values()), period="4y", interval="1wk",
                         progress=False, group_by="ticker", threads=True, auto_adjust=False)
    except Exception as e:
        log(f"  download failed for {len(symbols)} tickers: {e}")
        return out
    if df is None or df.empty:
        return out
    for s in symbols:
        try:
            try:
                col = df[ysyms[s]]
            except KeyError:
                if len(symbols) > 1:
                    continue
                col = df
            raw = points(col["Close"])
            plain, full = since_jump(raw), since_jump(points(col["Adj Close"]))
        except (KeyError, ValueError):
            continue
        if len(raw) >= 2:
            out[s] = plain, full, len(plain) < len(raw)
    return out


def points(closes):
    if hasattr(closes, "columns"):          # single ticker, still a two-level frame
        closes = closes.iloc[:, 0]
    out = []
    for ts, v in closes.dropna().items():
        try:
            v = float(v)
        except (TypeError, ValueError):
            continue
        if v > 0 and v == v:
            out.append((ts.date(), v))
    return out


def since_jump(pts):
    """The closes from the last jump on: the ones before it are on another scale."""
    at = max((i for i in range(1, len(pts)) if pts[i][1] >= JUMP * pts[i - 1][1]), default=0)
    return pts[at:]


def monday(day):
    return day - dt.timedelta(days=day.weekday())


def cash_rates(yf):
    """{currency: [(first day, percent a year)] oldest first}. A currency whose rate couldn't be read is left out."""
    out = {}
    try:
        df = yf.download("^IRX", period="5y", interval="1wk", progress=False, auto_adjust=False)
        # Treasury bills are quoted as a discount on what they pay back: 3.72 really pays 3.81
        usd = [(d, 365 * v / (360 - .91 * v)) for d, v in points(df["Close"])]
        if len(usd) > 150:
            out["USD"] = usd
    except Exception as e:
        log(f"  no Treasury bill rates: {e}")
    try:
        import requests
        since = dt.date.today() - dt.timedelta(days=5 * 365)
        r = requests.get("https://data.snb.ch/api/cube/zimoma/data/csv/en", params={"fromDate": since.strftime("%Y-%m")}, timeout=60)
        r.raise_for_status()
        table = [x for x in csv.reader(io.StringIO(r.content.decode("utf-8-sig")), delimiter=";") if len(x) == 3 and re.match(r"\d{4}-\d\d$", x[0])]
        for cur, key in SNB_RATES.items():
            pts = [(dt.date(int(d[:4]), int(d[5:]), 1), float(v)) for d, k, v in table if k == key and v]
            if len(pts) > 36:
                out[cur] = sorted(pts)
    except Exception as e:
        log(f"  no rates from the Swiss National Bank: {e}")
    return out


def ratios(pts, weeks, cash, today):
    """(Sharpe, Sortino) over that many full weeks up to the last one that's over, or None if it's too young or too calm."""
    by_week = {}
    for day, v in pts:
        if monday(day) + dt.timedelta(days=5) <= today:
            by_week[monday(day)] = v
    first = monday(today - dt.timedelta(days=5)) - dt.timedelta(days=7 * weeks)
    line = [(d, by_week[d]) for d in sorted(by_week) if d >= first]
    if len(line) - 1 < weeks * .96:
        return None
    extra, at = [], 0
    for (d0, v0), (d1, v1) in zip(line, line[1:]):
        while at + 1 < len(cash) and cash[at + 1][0] <= d0:
            at += 1
        extra.append(v1 / v0 - 1 - cash[at][1] / 100 * (d1 - d0).days / 365)
    n = len(extra)
    mean = sum(extra) / n
    swing = math.sqrt(sum((x - mean) ** 2 for x in extra) / (n - 1))
    falls = math.sqrt(sum(min(x, 0) ** 2 for x in extra) / n)
    year = math.sqrt(52)
    if not math.isfinite(swing) or swing * year < CALMEST:
        return None
    sharpe = mean / swing * year
    sortino = min(99.0, mean / falls * year) if falls > 0 else 99.0
    return max(-99.0, sharpe), max(-99.0, sortino)


def risk_text(pts, cur, rates, today):
    """'35 49 84 123' for one instrument, or None when there's nothing to say about it."""
    cur = "GBP" if cur in ("GBp", "GBX") else cur if cur in SNB_RATES else "USD"
    if cur not in rates:
        return False                                    # no rate for its money today: what the row had stays
    got = [ratios(pts, w, rates[cur], today) for w in RISK_WEEKS]
    if not any(got):
        return None
    return " ".join("- -" if g is None else f"{round(g[0] * 100)} {round(g[1] * 100)}" for g in got)


def save_risk(db, new, everything, today):
    """Puts the new ratios into the row, next to the ones of the instruments this run didn't get to."""
    r = db.s.get(f"{db.url}/market_indicators", params={"select": "extra", "name": f"eq.{RISK_ROW}"}, timeout=60)
    if r.status_code >= 300:
        sys.exit(f"FATAL: couldn't read the ratios saved before ({r.status_code}), so nothing was changed: {r.text[:300]}")
    was = ((r.json() or [{}])[0].get("extra") or {}).get("v") or ""
    all_ = dict(x.split(" ", 1) for x in was.split("|") if " " in x)
    before = len(all_)
    for s, v in new.items():
        if v is False or " " in s or "|" in s:
            continue
        if v is None:
            all_.pop(s, None)
        else:
            all_[s] = v
    if everything is not None:                          # gone from the database
        all_ = {s: v for s, v in all_.items() if s in everything}
    if not all_:
        log("No ratios to save.")
        return
    friday = monday(today - dt.timedelta(days=5)) + dt.timedelta(days=4)
    row = {"name": RISK_ROW, "score": len(all_), "rating": friday.isoformat(), "as_of": now_iso(), "updated_at": now_iso(),
           "extra": {"to": friday.isoformat(), "v": "|".join(f"{s} {all_[s]}" for s in sorted(all_))}}
    r = db.s.post(f"{db.url}/market_indicators?on_conflict=name", json=[row],
                  headers={"Prefer": "resolution=merge-duplicates,return=minimal"}, timeout=60)
    if r.status_code >= 300:
        sys.exit(f"FATAL: couldn't save the ratios ({r.status_code}): {r.text[:300]}")
    log(f"Saved the Sharpe and Sortino ratios of {len(all_)} instruments up to {friday} ({before} before, {sum(1 for v in new.values() if v)} worked out now).")


def close_near(pts, target):
    """The close nearest `target`, or None when the nearest is too far away."""
    best, gap = None, None
    for day, v in pts:
        g = abs((day - target).days)
        if gap is None or g < gap:
            best, gap = v, g
    return best if gap is not None and gap <= TOLERANCE_DAYS else None


def returns_for(pts, price, today):
    """Every window as a percentage change, skipping the ones we can't measure."""
    out = {}
    for col, days in WINDOWS:
        base = close_near(pts, today - dt.timedelta(days=days))
        if base:
            out[col] = round((price / base - 1) * 100, 2)
    # Year to date: against the last close of December, within a fortnight of New Year.
    ytd_base = close_near(pts, dt.date(today.year - 1, 12, 31))
    if ytd_base:
        out["return_ytd"] = round((price / ytd_base - 1) * 100, 2)
    return out


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--region", default="", help="Only this region, e.g. US or Switzerland.")
    ap.add_argument("--asset-class", default="", help="Only this asset class, e.g. stock or etf.")
    ap.add_argument("--limit", type=int, default=0, help="Stop after this many instruments.")
    ap.add_argument("--chunk", type=int, default=120, help="Tickers per Yahoo download (default 120).")
    ap.add_argument("--deadline", type=float, default=0, help="Seconds before saving what we have and stopping.")
    ap.add_argument("--stale-days", type=int, default=0,
                    help="Only names whose returns are older than this many days (0 = all).")
    ap.add_argument("--sleep", type=float, default=1.0, help="Pause between chunks.")
    args = ap.parse_args()

    try:
        import yfinance as yf
    except ImportError:
        raise SystemExit("yfinance isn't installed. pip install -r requirements.txt")

    db = Supabase()
    check_columns(db)
    rows, everything = pick_rows(db, args)
    log(f"{len(rows)} instruments to update.")
    if not rows:
        return

    started = time.monotonic()
    today = dt.date.today()
    saved = skipped = 0
    jumped = []
    rates, risk = cash_rates(yf), {}
    log("Cash rates now: " + (", ".join(f"{c} {v[-1][1]:.2f}%" for c, v in rates.items()) or "none, so no ratios this time"))

    for i in range(0, len(rows), max(1, args.chunk)):
        if args.deadline and (time.monotonic() - started) > args.deadline:
            log(f"  deadline reached after {i}/{len(rows)}")
            break
        chunk = rows[i: i + args.chunk]
        by_symbol = closes_for(yf, chunk)
        batch = []
        for r in chunk:
            pts, full, cut = by_symbol.get(r["symbol"]) or (None, None, False)
            if not pts:
                skipped += 1
                continue
            if (r.get("asset_class") or "stock") in RISK_CLASSES:
                risk[r["symbol"]] = risk_text(full, r.get("currency"), rates, today)
            try:
                price = float(r["price"])
            except (TypeError, ValueError):
                skipped += 1
                continue
            vals = returns_for(pts, price, today)
            if cut:                                     # what an earlier run measured across the jump goes
                vals = {**dict.fromkeys([c for c, _ in WINDOWS] + ["return_ytd"]), **vals}
                jumped.append(r["symbol"])
            if not vals:
                skipped += 1
                continue
            vals.update({"symbol": r["symbol"], "region": r.get("region") or "US",
                         "returns_updated_at": now_iso()})
            batch.append(vals)
        if batch:
            db.upsert(batch)
            saved += len(batch)
        log(f"  {min(i + args.chunk, len(rows))}/{len(rows)} — {saved} saved")
        time.sleep(args.sleep)

    log(f"Saved {saved} instruments, skipped {skipped}, in {time.monotonic() - started:.0f}s.")
    if jumped:
        log(f"Closes from before a jump left out for {len(jumped)}, most likely a reverse split.")
    if risk:
        save_risk(db, risk, everything, today)
    if saved:
        log("The Price change screener on the site picks this up on the next page load.")


if __name__ == "__main__":
    main()
