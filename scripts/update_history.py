"""Twenty years of weekly closes for the major indices and the instruments people use.

Fills the price_history table (run supabase/migration_history.sql once first).
The website reads it for the Compare block, the backtest lab, strategies and
the longer charts. Anything not in the table keeps an illustrative history on the
site, so this can grow over time.

The closes are plain ones: splits are worked in, dividends are not. The website adds
the dividends itself, so closes that already had them in would count them twice.

What it covers, in this order:
  1. the major indices (S&P 500, Nasdaq 100, Dow, Russell 2000, SMI, Euro Stoxx 50,
     DAX, FTSE 100, Nikkei 225);
  2. every symbol in someone's vault or portfolio (the held_symbols view);
  3. the largest instruments by market cap (--top, default 200).

The first run fetches the full twenty years. After that it only asks Yahoo for
the weeks since the last stored date (minus a two-week overlap, so a late
correction gets picked up). Weekly bars keep the table small: about 1,040 rows
per symbol for twenty years. When a stock splits, its stored closes are on another
scale than the new ones, so every one of them is loaded again; --full does that for
everything in the table. Nothing is ever deleted.

Any failure prints a single-line reason prefixed with "FATAL:" before exiting.
"""
import argparse
import re
import sys
import time
import traceback
from datetime import date, timedelta

import requests
import yfinance as yf

from common import Supabase, log

BENCHMARKS = ["^GSPC", "^NDX", "^DJI", "^RUT", "^SSMI", "^STOXX50E", "^GDAXI", "^FTSE", "^N225"]
YEARS = 20
OVERLAP_DAYS = 14
CHUNK = 40          # tickers per yfinance call
UPSERT = 1000       # rows per POST


# The bond yields in the same table ("US-10Y") come from update_bonds.py, not from Yahoo.
BOND = re.compile(r"-\d+[MY]$")


def die(reason):
    log("")
    log("=" * 68)
    log(f"FATAL: {reason}")
    log("=" * 68)
    sys.exit(1)


def missing_table(text):
    t = (text or "").lower()
    return "price_history" in t and ("does not exist" in t or "schema cache" in t or "pgrst205" in t or "42p01" in t)


def get_all(db, path, params):
    """Read every row of a table or view, 1000 at a time."""
    out, start = [], 0
    while True:
        r = db.s.get(f"{db.url}/{path}", params=params, timeout=60,
                     headers={"Range-Unit": "items", "Range": f"{start}-{start + 999}"})
        if r.status_code >= 300:
            raise RuntimeError(f"{path} ({r.status_code}): {r.text[:300]}")
        page = r.json()
        out.extend(page)
        if len(page) < 1000:
            return out
        start += 1000


def held_symbols(db):
    try:
        return {r["symbol"] for r in get_all(db, "held_symbols", {"select": "symbol"}) if r.get("symbol")}
    except RuntimeError as e:
        log(f"  held_symbols not readable ({str(e)[:120]}) — carrying on without it")
        return set()


def top_symbols(db, n):
    if n <= 0:
        return []
    r = db.s.get(f"{db.url}/stocks", timeout=60, params={
        "select": "symbol", "market_cap_usd_b": "not.is.null",
        "asset_class": "not.in.(preferred,future,fx)",
        "order": "market_cap_usd_b.desc", "limit": str(n)})
    if r.status_code >= 300:
        log(f"  couldn't read the largest instruments ({r.status_code}) — skipping that part")
        return []
    return [row["symbol"] for row in r.json() if row.get("symbol")]


def last_dates(db):
    """symbol -> last stored date."""
    try:
        rows = get_all(db, "price_history_last", {"select": "symbol,last_d"})
    except RuntimeError as e:
        if missing_table(str(e)) or "price_history_last" in str(e):
            die("The price_history table isn't in the database yet. Run "
                "supabase/migration_history.sql once in the Supabase SQL editor, "
                f"then run this workflow again.\nOriginal error: {str(e)[:300]}")
        raise
    return {r["symbol"]: date.fromisoformat(r["last_d"]) for r in rows if r.get("last_d")}


def yahoo_symbol(s):
    """Class shares are BRK.B in the database but BRK-B on Yahoo. (.L and .F are London and Frankfurt.)"""
    return re.sub(r"^([A-Z]+)\.([A-EG-KM-Z])$", r"\1-\2", s)


def fetch_closes(symbols, start, interval):
    """Closes at `interval` ("1wk" or "1d") from `start`, {symbol: {date: close}}, and the symbols that split since.

    auto_adjust=False gives the plain close. Without it yfinance takes every later dividend out of it.
    """
    out, split = {}, set()
    ysyms = {s: yahoo_symbol(s) for s in symbols}
    try:
        df = yf.download(" ".join(ysyms.values()), start=start.isoformat(), interval=interval,
                         progress=False, group_by="ticker", threads=True, auto_adjust=False, actions=True)
    except Exception as e:
        log(f"  download failed for {len(symbols)} tickers: {e}")
        return out, split
    if df is None or df.empty:
        return out, split
    for s in symbols:
        try:
            try:
                col = df[ysyms[s]]
            except KeyError:
                if len(symbols) > 1:
                    continue
                col = df
            closes = col["Close"]
            if hasattr(closes, "columns"):        # single ticker, still a two-level frame
                closes = closes.iloc[:, 0]
            closes = closes.dropna()
        except (KeyError, ValueError):
            continue
        pts = {}
        for ts, v in closes.items():
            v = float(v)
            if v > 0 and v == v:
                pts[ts.date()] = round(v, 6)
        if not pts:
            continue
        out[s] = pts
        try:
            splits = col["Stock Splits"]
            if hasattr(splits, "columns"):
                splits = splits.iloc[:, 0]
            if any(float(v) > 0 and float(v) != 1 for v in splits.dropna()):
                split.add(s)
        except (KeyError, ValueError):
            pass
    return out, split


def stored(db, symbol):
    """What the table has for one symbol: {date: close}."""
    rows = get_all(db, "price_history", {"select": "d,close", "symbol": f"eq.{symbol}", "order": "d"})
    return {date.fromisoformat(r["d"]): float(r["close"]) for r in rows if r.get("close") is not None}


def daily_since(days):
    """The day from which there's a close for every day (the weekly ones are seven days apart), or None."""
    days = sorted(days)
    return next((a for a, b in zip(days, days[4:]) if (b - a).days < 10), None)


def with_mondays(days):
    """Daily closes, with the Mondays without trading filled in: they get the close before them.

    The weekly bars are dated Mondays, so on such a Monday the week's last close would stay in the table.
    """
    out, order = dict(days), sorted(days)
    before = None
    for d in order:
        monday = d - timedelta(days=d.weekday())
        if before and before < monday and monday not in days:
            out[monday] = days[before]
        before = d
    return out


def load_again(db, symbols, full_start):
    """Every close of these symbols once more, the weekly and the daily ones, so that all of them are on the same scale.

    Returns the symbols that Yahoo didn't have (they keep what they had), how many rows were written, and
    {symbol: (date, before, now)} of the oldest close wherever that changed.
    """
    old = {s: stored(db, s) for s in symbols}
    since = {s: daily_since(old[s]) for s in symbols}
    first = min([full_start] + [min(o) for o in old.values() if o])
    weekly, _ = fetch_closes(symbols, first, "1wk")
    with_days = [s for s in symbols if since[s]]
    daily = {}
    if with_days:
        daily = fetch_closes(with_days, min(since[s] for s in with_days) - timedelta(days=10), "1d")[0]
    missed, rows, changed = [], [], {}
    for s in symbols:
        if s not in weekly or (since[s] and s not in daily):
            missed.append(s)
            continue
        new = dict(weekly[s])
        if since[s]:
            new.update({d: v for d, v in with_mondays(daily[s]).items() if d >= since[s]})
        both = sorted(d for d in old[s] if d in new)
        if len(both) < 0.8 * len(old[s]):          # only a part of it came: not enough to go by
            missed.append(s)
            continue
        # a stored day that Yahoo doesn't list any more moves along with the nearest one it does
        for d in old[s]:
            if d not in new:
                near = min(both, key=lambda x: abs((x - d).days))
                new[d] = round(old[s][d] * new[near] / old[s][near], 6)
        if both and abs(new[both[0]] / old[s][both[0]] - 1) > 0.002:
            changed[s] = (both[0], old[s][both[0]], new[both[0]])
        rows += [{"symbol": s, "d": d.isoformat(), "close": v} for d, v in sorted(new.items())]
    if rows:
        upsert_history(db, rows)
    return missed, len(rows), changed


def upsert_history(db, rows):
    for i in range(0, len(rows), UPSERT):
        batch = rows[i:i + UPSERT]
        r = None
        for attempt in range(5):
            try:
                r = db.s.post(f"{db.url}/price_history?on_conflict=symbol,d", json=batch, timeout=120,
                              headers={"Prefer": "resolution=merge-duplicates,return=minimal"})
            except (requests.exceptions.ReadTimeout, requests.exceptions.ConnectionError) as e:
                log(f"  upsert network error ({e.__class__.__name__}), retry {attempt + 1}/5")
                time.sleep(5 * (attempt + 1))
                continue
            if r.status_code < 500:
                break
            time.sleep(5 * (attempt + 1))
        if r is None:
            raise RuntimeError("price_history upsert failed: every attempt timed out.")
        if r.status_code >= 300:
            if missing_table(r.text):
                die("The price_history table isn't in the database yet. Run "
                    "supabase/migration_history.sql once, then run this workflow again.")
            raise RuntimeError(f"price_history upsert failed ({r.status_code}): {r.text[:400]}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--top", type=int, default=200, help="Also cover the N largest instruments (default 200, 0 = none).")
    ap.add_argument("--only", default="", help="Comma-separated symbols to (re)load, nothing else.")
    ap.add_argument("--full", action="store_true", help="Load every close in the table again, all twenty years.")
    ap.add_argument("--deadline", type=float, default=0, help="Seconds before stopping cleanly.")
    args = ap.parse_args()
    started = time.monotonic()
    out_of_time = lambda: args.deadline and (time.monotonic() - started) > args.deadline

    try:
        db = Supabase()
    except SystemExit as e:
        die(str(e) or "Supabase credentials are missing.")

    have = last_dates(db)
    held = set()
    if args.only:
        symbols = [s.strip() for s in args.only.split(",") if s.strip()]
    else:
        held = held_symbols(db)
        top = top_symbols(db, args.top)
        symbols = list(dict.fromkeys(BENCHMARKS + sorted(held) + top))
        log(f"{len(symbols)} symbols: {len(BENCHMARKS)} indices, {len(held)} held, {len(top)} largest.")

    # What has to be loaded again in full. With --full that's all that is stored, also what is no longer
    # among the largest: whatever was left out would stay on the old scale.
    again = []
    if args.full:
        if not args.only:
            symbols = list(dict.fromkeys(symbols + sorted(s for s in have if not BOND.search(s))))
        again = [s for s in symbols if s in have]

    today = date.today()
    full_start = today - timedelta(days=int(365.25 * YEARS))
    # Group by start date so one yfinance call covers many tickers.
    groups = {}
    for s in symbols:
        if s in again:
            continue
        last = have.get(s)
        start = full_start if last is None else max(full_start, last - timedelta(days=OVERLAP_DAYS))
        groups.setdefault(start, []).append(s)

    total_rows, done, empty = 0, 0, []
    for start, syms in sorted(groups.items()):
        for i in range(0, len(syms), CHUNK):
            if out_of_time():
                log(f"Deadline reached — stopping after {done} symbols. The next run carries on.")
                break
            part = syms[i:i + CHUNK]
            got, split = fetch_closes(part, start, "1wk")
            rows = []
            for s in part:
                if s not in got:
                    empty.append(s)
                elif s in split and s in have:
                    again.append(s)          # nothing is written yet, so a run that ends early finds the split again
                else:
                    rows += [{"symbol": s, "d": d.isoformat(), "close": v} for d, v in got[s].items()]
            if rows:
                upsert_history(db, rows)
            total_rows += len(rows)
            done += len(part)
            log(f"  {done}/{len(symbols)} symbols · {total_rows:,} rows written")
            time.sleep(1)

    # Everything of the ones that have to be loaded again. Yahoo sometimes leaves a few out: those are asked for once more.
    left, moved = again, {}
    for attempt in range(3):
        if not left or out_of_time():
            break
        if attempt:
            time.sleep(20)
        todo, left = left, []
        for i in range(0, len(todo), CHUNK):
            part = todo[i:i + CHUNK]
            if out_of_time():
                left += part
                continue
            missed, n, changed = load_again(db, part, full_start)
            left += missed
            moved.update(changed)
            total_rows += n
            done += len(part) - len(missed)
            log(f"  {len(part) - len(missed)} of {len(part)} loaded again in full · {total_rows:,} rows written")
            time.sleep(1)
    if again:
        log(f"Loaded again in full: {len(again) - len(left)} of {len(again)} symbols; the closes of {len(moved)} changed.")
        known = set(BENCHMARKS + (top_symbols(db, 25) if not args.only else []))
        for s in sorted(known & set(moved))[:12]:
            d, a, b = moved[s]
            log(f"    {s} on {d}: {a:,.2f} -> {b:,.2f}")
        if left:
            log(f"  Still as they were (Yahoo didn't have them, or the time was up): {len(left)}")
        if args.full and len(left) == len(again):
            die("None of the stored symbols could be loaded again, so nothing has changed. Yahoo may be "
                "blocking the runner. Try again in an hour.")

    # Daily closes for the last year, for the indices and everything people hold. The
    # weekly bars above are dated the Monday a week starts, which makes short windows
    # (a portfolio bought a few weeks ago against the S&P 500) come out flat or late.
    if not args.only and not out_of_time():
        daily_syms = [s for s in dict.fromkeys(BENCHMARKS + sorted(held)) if s not in left]
        daily_start = today - timedelta(days=400)
        daily_rows = 0
        for i in range(0, len(daily_syms), CHUNK):
            if out_of_time():
                break
            part = daily_syms[i:i + CHUNK]
            got, _ = fetch_closes(part, daily_start, "1d")
            rows = [{"symbol": s, "d": d.isoformat(), "close": v} for s in part
                    for d, v in with_mondays(got.get(s, {})).items()]
            if rows:
                upsert_history(db, rows)
            daily_rows += len(rows)
            time.sleep(1)
        log(f"Daily closes for the last year: {daily_rows:,} rows for {len(daily_syms)} symbols.")

    if empty:
        log(f"Yahoo had nothing for {len(empty)}: {', '.join(empty[:25])}{' …' if len(empty) > 25 else ''}")
    if not total_rows and not have:
        die("Nothing was written and the table is empty. Yahoo may be blocking the runner — "
            "try again in an hour.")
    log(f"Done: {total_rows:,} rows across {done} symbols in {time.monotonic() - started:.0f}s.")


if __name__ == "__main__":
    try:
        main()
    except SystemExit:
        raise
    except Exception:
        traceback.print_exc()
        die("Unhandled error above. See the traceback for the exact line.")
