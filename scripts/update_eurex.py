"""Eurex futures: the last traded price of 17 contracts, from the exchange's own
free files.

Where the figures come from
  Prices     Deutsche Börse publishes every Eurex trade 15 minutes late, in one
             small file per minute (https://mfs.deutsche-boerse.com/DEUR-posttrade).
             No sign-up, and free only as long as nobody pays to use Astaroth: if
             the site ever charges, it needs a licence from them first. The terms
             are on that page; they were accepted on 27 December 2026.
  Contracts  Those files name a contract by its ISIN and nothing else. Which ISIN
             is which contract, and when it expires, comes from the register of the
             EU's markets regulator, renewed every Saturday (source: ESMA, FIRDS).

What it saves
  One row of `stocks` for each contract that traded since the last run: the price
  of its latest trade on the order book, for the contract that expires next, and
  the change in % against its last trade of the trading day before. A contract
  without a new trade keeps the row it has. Nothing is ever deleted.

  Its own notes, in one row of market_indicators (name 'eurex', which the site
  doesn't read): the last file it got to and the older ones it had no time for, each
  contract's last price today and the day before, and the ISINs. So each file is read
  once, and the change in % starts on the second trading day.

    python scripts/update_eurex.py              # what's new since the last run, then what that one left
    python scripts/update_eurex.py --fast       # same, without the weekly look for new ISINs
    python scripts/update_eurex.py --dry-run    # read and print, save nothing
    python scripts/update_eurex.py --probe      # one contract, step by step, save nothing

It ends with an error when the source can't be read, and normally when there was
simply nothing new. The last line of the log, SUMMARY or STOPPED, says which.
Needs SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY (not with --dry-run or --probe).
"""
import argparse
import functools
import gzip
import http.client
import io
import json
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
import zipfile
import zlib
from datetime import datetime, timedelta, timezone

_UA = "data-reader/1.0 (+https://github.com)"
MFS = "https://mfs.deutsche-boerse.com/api/"
FIRDS = "https://registers.esma.europa.eu/solr/esma_registers_firds_files/select?"

# Eurex product code -> (long name, group, currency, region).
EUREX = [
    ("fsmi", "SMI Future",                 "Equity Index", "CHF", "Switzerland"),
    ("fsmm", "SMI MID Future",             "Equity Index", "CHF", "Switzerland"),
    ("fsli", "SLI Future",                 "Equity Index", "CHF", "Switzerland"),
    ("fdax", "DAX Future",                 "Equity Index", "EUR", "Europe"),
    ("fdxm", "Mini-DAX Future",            "Equity Index", "EUR", "Europe"),
    ("fmdx", "MDAX Future",                "Equity Index", "EUR", "Europe"),
    ("ftdx", "TecDAX Future",              "Equity Index", "EUR", "Europe"),
    ("fesx", "Euro Stoxx 50 Future",       "Equity Index", "EUR", "Europe"),
    ("fstx", "Stoxx Europe 50 Future",     "Equity Index", "EUR", "Europe"),
    ("fxxp", "Stoxx Europe 600 Future",    "Equity Index", "EUR", "Europe"),
    ("fgbl", "Euro-Bund Future",           "Rates",        "EUR", "Europe"),
    ("fgbm", "Euro-Bobl Future",           "Rates",        "EUR", "Europe"),
    ("fgbs", "Euro-Schatz Future",         "Rates",        "EUR", "Europe"),
    ("fgbx", "Euro-Buxl Future",           "Rates",        "EUR", "Europe"),
    ("fbtp", "Long BTP Future",            "Rates",        "EUR", "Europe"),
    ("foat", "Long OAT Future",            "Rates",        "EUR", "Europe"),
    ("fvs",  "VSTOXX Future",              "Volatility",   "EUR", "Europe"),
]
CODES = [row[0].upper() for row in EUREX]
# Eurex no longer lists the MDAX future (FMDX). Its Mini-MDAX future (FSMX) follows the
# same index at the same price, so the FMDX row takes its price from there.
LISTED_AS = {"FMDX": "FSMX"}
product = lambda code: LISTED_AS.get(code, code)

PAUSE = 2.0                 # seconds between requests: the file service starts refusing above 30 a minute
DEFAULT_DEADLINE = 900      # seconds, some 450 files; the hourly job may take 20 minutes, the 5-minute one
                            # passes its own. GitHub often starts them hours apart, so there's a lot to catch up on
GIVE_UP_AFTER = 5           # files in a row that can't be read
_net = {"last": 0.0, "stop": float("inf"), "asked": 0, "why": "", "verbose": False}


def log(msg):
    print(f"[{datetime.now():%H:%M:%S}] {msg}", file=sys.stderr, flush=True)


def stop(msg):
    log("STOPPED: " + msg)
    sys.exit(1)


def get(url, timeout=20):
    """One download, never sooner than PAUSE after the one before. The bytes, or None
    (then _net['why'] says what came back). Stops trying when the time is up."""
    why = "out of time"
    for attempt in (1, 2, 3):
        left = _net["stop"] - time.monotonic()
        if left <= 0:
            break
        time.sleep(max(0.0, _net["last"] + PAUSE - time.monotonic()))
        _net["last"] = time.monotonic()
        _net["asked"] += 1
        wait, again = 2, attempt < 3
        try:
            req = urllib.request.Request(url, headers={"User-Agent": _UA})
            with urllib.request.urlopen(req, timeout=max(5, min(timeout, left))) as r:
                body = r.read()
            _net["why"] = ""
            if _net["verbose"]:
                log(f"    HTTP {r.status}, {len(body):,} bytes: {url[:110]}")
            return body
        except urllib.error.HTTPError as e:
            why = f"HTTP {e.code}"
            if e.code == 429:           # too many requests: give it time
                wait = 20
            elif e.code in (401, 403, 404, 410):    # not there, or refused: asking again won't help
                again = False
        except (OSError, http.client.HTTPException) as e:
            why = f"no answer ({type(getattr(e, 'reason', e)).__name__})"
        if _net["verbose"]:
            log(f"    {why}: {url[:110]}")
        if not again:
            break
        time.sleep(max(0.0, min(wait, _net["stop"] - time.monotonic())))
    _net["why"] = why
    return None


# ---------------------------------------------------------------------------
# Which ISIN is which contract
# ---------------------------------------------------------------------------
def esma_isins(have):
    """(date, {ISIN: [product, expiry]}) from ESMA's newest weekly list of futures.
    None when it has nothing newer than `have` ('2026-12-26') or can't be read."""
    ask = {"q": "file_name:FULINS_F*", "fq": "publication_date:[NOW-21DAYS TO NOW]", "sort": "publication_date desc",
           "rows": 20, "wt": "json", "fl": "publication_date,download_link"}
    want, out = {product(c) for c in CODES}, {}
    try:
        docs = json.loads(get(FIRDS + urllib.parse.urlencode(ask)) or b"{}")["response"]["docs"]
        date = docs[0]["publication_date"][:10] if docs else ""
        if not date or date <= (have or ""):
            return None
        for link in [d["download_link"] for d in docs if d["publication_date"][:10] == date]:
            with zipfile.ZipFile(io.BytesIO(get(link, timeout=60) or b"")) as z:
                for part in z.namelist():
                    with z.open(part) as f:
                        for _, el in ET.iterparse(f):
                            if not el.tag.endswith("}RefData"):
                                continue
                            got = {}
                            for x in el.iter():
                                got.setdefault(x.tag.rpartition("}")[2], []).append(x.text or "")
                            # a plain future is called 'FESX SI 20270319 CS' (cash) or '… PS' (delivered)
                            m = re.match(r"(\w+) SI (\d{4})(\d\d)(\d\d) ", got.get("FullNm", [""])[0])
                            if m and m[1] in want and "XEUR" in got["Id"]:
                                out[got["Id"][0]] = [m[1], f"{m[2]}-{m[3]}-{m[4]}"]
                            el.clear()
    except (ValueError, KeyError, zipfile.BadZipFile, zlib.error, ET.ParseError) as e:
        log(f"ESMA's list of contracts couldn't be read ({_net['why'] or type(e).__name__}).")
        return None
    log(f"ESMA's list of {date}: {len(out)} contracts in {len({p for p, _ in out.values()})} of our {len(want)} futures.")
    return (date, out) if out else None


def next_two(isins, day):
    """{product: [the ISIN that expires next, the one after it]}. What expires on `day`
    itself is left out: it stops trading around noon, and everyone has moved on by then."""
    by = {}
    for isin, (prod, expiry) in isins.items():
        if expiry > day:
            by.setdefault(prod, []).append((expiry, isin))
    return {prod: [isin for _, isin in sorted(v)[:2]] for prod, v in by.items()}


# ---------------------------------------------------------------------------
# The trades
# ---------------------------------------------------------------------------
@functools.lru_cache(maxsize=None)
def _day(hour):
    return (datetime.strptime(hour, "%Y-%m-%dT%H") + timedelta(hours=1)).strftime("%Y-%m-%d")


def day_of(at):
    """The trading day of a time in UTC. Eurex opens at 1:00 in Frankfurt, which in summer
    is 23:00 UTC the evening before; one hour on top puts every trade on its own day."""
    return _day(at[:13])


def minute_files():
    """{'2026-12-23T16_00': file name} for the one-minute files that are out by now; None if
    there's no list, or not one with the names this script knows."""
    try:
        names = json.loads(get(MFS + "DEUR-posttrade") or b"")["CurrentFiles"]
        found = {m[1]: n for n in names for m in [re.search(r"DEUR-posttrade-(\d{4}-\d\d-\d\dT\d\d_\d\d)\.json\.gz$", n)] if m}
    except (ValueError, KeyError, TypeError):
        return None
    if not found:
        return None
    out_by_now = (datetime.now(timezone.utc) - timedelta(minutes=15)).strftime("%Y-%m-%dT%H_%M")
    return {stamp: n for stamp, n in found.items() if stamp <= out_by_now}


def read_file(name, wanted, trades, cancelled):
    """Adds one minute's trades in the wanted ISINs to `trades`: {ISIN: [(time, price, id), …]}.
    Returns how many trades the file held, or None when it can't be read."""
    raw = get(MFS + "download/" + name)
    if raw is None:
        return None
    try:
        lines = (gzip.decompress(raw) if raw[:2] == b"\x1f\x8b" else raw).decode("utf-8").splitlines()
    except (OSError, EOFError, zlib.error, UnicodeDecodeError):
        _net["why"] = "damaged file"
        return None
    n = 0
    for line in lines:
        try:
            t = json.loads(line)
            isin, flags = t["instrumentIdentificationCode"], t.get("flags") or ""
        except (ValueError, KeyError, TypeError, AttributeError):
            continue
        n += 1
        if isin not in wanted:
            continue
        # flags: cancelled, corrected, or part of a package. Anything but CLOB was agreed off
        # the order book. Neither says what the contract trades at.
        if "CANC" in flags:
            cancelled.add(t.get("transactionIdentificationCode"))
        if flags or t.get("tradingSystem") != "CLOB":
            continue
        price, at = t.get("price"), t.get("tradingDateAndTime")
        if isinstance(price, (int, float)) and price > 0 and at:
            trades.setdefault(isin, []).append((at.rstrip("Z"), round(price, 4), t.get("transactionIdentificationCode")))
    return n


def take(last, trades, cancelled):
    """Brings the notes up to date: last[ISIN] = [time, price, and the same for the last trade
    of the trading day before]. Returns the ISINs for which that changed."""
    fresh = set()
    for isin, got in trades.items():
        old = last.get(isin) or [None] * 4
        pool = [(at, p) for at, p in (old[2:], old[:2]) if at] + [(at, p) for at, p, i in got if i not in cancelled]
        if not pool:
            continue
        pool.sort(key=lambda t: t[0])           # (keeps the file's order for trades at the same instant)
        new = pool[-1]
        before = [t for t in pool if day_of(t[0]) < day_of(new[0])]
        last[isin] = [*new, *(before[-1] if before else (None, None))]
        if last[isin] != old:
            fresh.add(isin)
    return fresh


def changes(last, days):
    """{ISIN: change in %} where the contract also traded on the trading day before.
    `days`: the latest trading days, oldest first."""
    before = dict(zip(days[1:], days))
    return {isin: round((t[1] / t[3] - 1) * 100, 3) for isin, t in last.items()
            if t[2] and before.get(day_of(t[0])) == day_of(t[2])}


# ---------------------------------------------------------------------------
# The script's own notes: one row of market_indicators
# ---------------------------------------------------------------------------
def load_notes(db):
    try:
        r = db.s.get(f"{db.url}/market_indicators", params={"name": "eq.eurex", "select": "extra"}, timeout=30)
        if r.status_code == 200:
            rows = r.json()
            return (rows[0].get("extra") or {}) if rows else {}
        why = f"{r.status_code}: {r.text[:200]}"
    except (OSError, ValueError) as e:
        why = type(e).__name__
    stop(f"The database didn't give back this script's notes ({why}). Nothing read, nothing saved.")


def save_notes(db, notes, count):
    row = {"name": "eurex", "score": count, "rating": notes.get("upto"), "extra": notes,
           "as_of": max((t[0] for t in notes.get("last", {}).values()), default=None), "updated_at": now_iso()}
    if row["as_of"]:
        row["as_of"] += "Z"
    r = db.s.post(f"{db.url}/market_indicators?on_conflict=name", json=[row], timeout=60,
                  headers={"Prefer": "resolution=merge-duplicates,return=minimal"})
    if r.status_code >= 300:
        stop(f"The prices are saved, but this script's notes aren't ({r.status_code}): {r.text[:200]}")


def now_iso():
    return datetime.now(timezone.utc).isoformat()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--probe", action="store_true", help="One contract, step by step. Saves nothing.")
    ap.add_argument("--probe-code", default="fsmi", help="Which contract to probe (default fsmi).")
    ap.add_argument("--dry-run", action="store_true", help="Read and print, save nothing.")
    ap.add_argument("--fast", action="store_true",
                    help="Skip the weekly look for new ISINs. For the 5-minute workflow.")
    ap.add_argument("--deadline", type=float, default=DEFAULT_DEADLINE,
                    help=f"Seconds. Stop reading after this long and save what we have (default {DEFAULT_DEADLINE}).")
    args = ap.parse_args()

    codes, started = CODES, time.monotonic()
    if args.probe:
        codes = [args.probe_code.upper()]
        if codes[0] not in CODES:
            ap.error(f"--probe-code must be one of {', '.join(CODES).lower()}")
        _net["verbose"] = True
    if args.deadline > 0:
        _net["stop"] = started + args.deadline

    db = None
    if not (args.probe or args.dry_run):
        from common import Supabase
        db = Supabase()
    notes = load_notes(db) if db else {}
    was = json.dumps(notes, sort_keys=True)
    have = {r["symbol"] for r in db.select("symbol", {"exchange": "eq.EUREX"})} if db else set(CODES)

    # which files are new
    files = minute_files()
    if files is None:
        stop(f"Deutsche Börse's file list couldn't be read ({_net['why'] or 'not the usual list'}). Nothing saved.")
    if not files:
        log("SUMMARY: 0 contracts read, 0 saved. The files of the new trading day aren't out yet.")
        return
    newest, upto = max(files), notes.get("upto") or ""
    unread = [[upto, newest]] + (notes.get("unread") or [])         # after the first file, up to the second
    todo = sorted((s for s in files if any(a < s <= b for a, b in unread)), reverse=True)
    new = sum(s > upto for s in todo)
    log(f"Newest file: {newest.replace('T', ' ').replace('_', ':')} UTC. "
        + (f"{new} new since the last run" + (f", {len(todo) - new} left over from before." if len(todo) > new else ".")
           if upto else f"{len(todo)} files on offer, none read before."))

    # which contracts to look for
    week_ago = (datetime.now(timezone.utc) - timedelta(days=7)).strftime("%Y-%m-%d")
    if not notes.get("isins") or (not args.fast and (notes.get("isins_date") or "") <= week_ago):
        got = esma_isins(notes.get("isins_date"))
        if got:
            notes["isins_date"], notes["isins"] = got
    isins = notes.get("isins")
    if not isins:
        stop("Without ESMA's list there's no telling which trade is which contract. Nothing saved.")
    pairs = next_two(isins, day_of(newest))
    front = {c: pairs[product(c)][0] for c in codes if product(c) in pairs}
    if not front:
        stop("None of these contracts is on ESMA's list any more. Nothing saved.")
    unlisted = [c for c in codes if c not in front]
    if unlisted:
        log(f"Not on ESMA's list of {notes['isins_date']}, so not traded at Eurex any more: {', '.join(unlisted)}.")

    # read them, newest first, until every contract has a price; the rest is for the next run
    wanted = {isin for c in front for isin in pairs[product(c)]}
    trades, cancelled, done, total, failed, in_a_row, why, rest = {}, set(), [], 0, 0, 0, "", ""
    has = lambda isin: any(i not in cancelled for _, _, i in trades.get(isin, []))
    for stamp in todo:
        if in_a_row >= GIVE_UP_AFTER or all(has(isin) for isin in front.values()):
            rest = stamp
            break
        n = read_file(files[stamp], wanted, trades, cancelled) if time.monotonic() < _net["stop"] else None
        if n is None and time.monotonic() >= _net["stop"]:
            rest = stamp
            log(f"Time's up at the file of {stamp.replace('T', ' ').replace('_', ':')} UTC; the older ones are for the next run.")
            break
        if n is None:
            why, failed, in_a_row = _net["why"], failed + 1, in_a_row + 1
            continue
        in_a_row, total = 0, total + n
        done.append(stamp)
    log(f"Read {len(done)} files with {total:,} trades, {sum(map(len, trades.values())):,} of them in our contracts"
        + (f"; {failed} files couldn't be read ({why})" if failed else "") + ".")
    if todo and not done:
        stop(f"None of the new files could be read ({why or 'out of time'}). Nothing saved.")

    last = notes.setdefault("last", {})
    fresh = take(last, trades, cancelled)
    seen = {day_of(at) for isin in fresh for at in (last[isin][0], last[isin][2]) if at}
    notes["days"] = sorted(seen | set(notes.get("days") or []))[-10:]
    chg = changes(last, notes["days"])
    hour_ago = (datetime.now(timezone.utc) - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M")
    rows, kept = [], []
    for code, name, group, cur, region in EUREX:
        code = code.upper()
        isin = front.get(code)
        if isin not in fresh and (code in have or isin not in last):    # (a row that got lost comes back)
            kept += [code] if code in codes else []
            continue
        at, price = last[isin][:2]
        change = chg.get(isin)
        log(f"  {code:5} {price:>10} {cur}  {'' if change is None else f'{change:+.2f}%':>7}  traded {at[:16].replace('T', ' ')} UTC, "
            f"expires {isins[isin][1]}")
        rows.append({
            "symbol": code,
            "name": name,
            "exchange": "EUREX",
            "region": region,
            "asset_class": "future",
            "currency": cur,
            "sector": group,
            "industry": group,
            "price": price,
            "change_pct": change,
            # open pages ask for rows newer than what they have, so a fresh price carries the time
            # of saving, like everywhere else; an older trade carries its own time
            "quote_updated_at": now_iso() if at > hour_ago else at + "Z",
        })

    saved = 0
    if db:
        if rows:
            db.upsert(rows)
            saved = len(rows)
        if done:
            notes["upto"] = max([upto, *done])
            notes["unread"] = [[a, min(b, rest)] for a, b in unread if a < rest and min(b, rest) >= min(files)]
        keep = {isin for two in pairs.values() for isin in two}
        notes["last"] = {isin: t for isin, t in last.items() if isin in keep}
        if json.dumps(notes, sort_keys=True) != was:
            save_notes(db, notes, len(notes["last"]))
    log(f"SUMMARY: {len(rows)} of {len(codes)} contracts read, {saved} saved{'' if db else ' (test run)'}. "
        + ("" if not kept else "Nothing new since the last run. " if not todo else f"No new trade, row left as it is: {', '.join(kept)}. ")
        + f"{_net['asked']} requests, {time.monotonic() - started:.0f} s.")
    if not db:
        print(json.dumps(rows, indent=2))


if __name__ == "__main__":
    main()
