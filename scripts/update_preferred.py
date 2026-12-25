"""US preferred shares: every one that's listed, with its price, yield and terms.

Preferred shares sit between bonds and ordinary equity: a dividend set as a rate on a
face value (par, usually $25 in the US), and usually no vote. The screener treats them
as their own asset class, so "Preferred" appears beside Stocks and ETFs.

Which ones there are comes from Nasdaq Trader's symbol directory, the official list of
everything listed on Nasdaq, NYSE, NYSE American, NYSE Arca and Cboe. It's the same list
update_share_lines.py reads, and this borrows that script's reading of it, so both files
have to be in the same folder. New issues show up by themselves and called ones go.

Prices, the 52-week range, the past year's return and the dividends come from Yahoo
through yfinance, a hundred symbols per request, so all of them take a few minutes.

What the exchange's description doesn't say outright is worked out:
  * the rate is read out of the description, which carries it for about three in four
    ("6.900% Series C Fixed-to-Floating Rate ..."). For a fixed one that doesn't, it is
    what it pays in a year on its face value
  * the face value is what a year of payments and the rate come to, and otherwise what
    its price has been close to. It stays empty when neither settles it
  * the yield is the rate on the face value. For those whose rate moves it's the last
    payment times the payments in a year: Dynex's 6.9% Series C pays 9.7% by now. One that
    has stopped paying yields 0

Strategy's STRK, STRF, STRD and STRC, Strive's SATA and the two old DuPont ones are in
NAMED with their terms written out: they have $100 of face value and can trade far from it.

Run supabase/migration_fundamentals.sql first — it adds par_value, coupon_pct
and callable.

    python scripts/update_preferred.py                 # all of them
    python scripts/update_preferred.py --limit 20      # a quick look
    python scripts/update_preferred.py --dry-run       # fetch and print, write nothing

Needs SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY, like the other scripts.
"""
import argparse
import logging
import re
import statistics
import time
from datetime import timedelta

from common import Supabase, log, now_iso, num
from update_share_lines import FILES, clean, coupon_of, fetch, kind_of, label_of, norm_issuer, rows_of, yahoo_of

#     symbol: (name, par, coupon %, or None when the rate is set anew every month)
NAMED = {
    "SATA": ("Strive Variable Rate Series A Perpetual Preferred", 100.0, None),
    "STRC": ("Strategy Variable Rate Series A Perpetual Stretch Preferred", 100.0, None),
    "STRD": ("Strategy 10.00% Series A Perpetual Stride Preferred", 100.0, 10.0),
    "STRF": ("Strategy 10.00% Series A Perpetual Strife Preferred", 100.0, 10.0),
    "STRK": ("Strategy 8.00% Series A Perpetual Strike Preferred", 100.0, 8.0),
    "CTA-PA": ("EIDP (formerly DuPont) $3.50 preferred", 100.0, 3.5),
    "CTA-PB": ("EIDP (formerly DuPont) $4.50 preferred", 100.0, 4.5),
}

# There are about 470. Far fewer means the list didn't come through whole.
FEWEST = 300
FACE_VALUES = (10.0, 20.0, 25.0, 50.0, 100.0, 1000.0)

# Every US preferred can be called back sooner or later, except these three of PG&E's and
# some that can be swapped for common stock (those are left open unless it's written down)
NEVER_CALLED = {"PCG-PA", "PCG-PB", "PCG-PC"}
# One whose ticker starts like somebody else's: El Paso belongs to Kinder Morgan now, and EP is Empire Petroleum
OWNER = {"EP-PC": "KMI"}

# Where a full name stops being the company and starts saying what the line is
TERMS = re.compile(r"[\s,]+(?:\$?\d{1,2}(?:\.\d+)?\s*%|\$\d|ser(?:ies|\.)?\s|deposit[ao]ry\b|dep\.? sh|preferred|pfd|perp(?:etual)?\b|trust pref|"
                   r"fixed|float|variable rate|cumulative|non[-\s]*cum|(?:mandator\w+ )?convertible|class [a-z]\b|corts\b|"
                   r"common\b|ordinary\b|limited partner|american dep|shares of|units?\b).*$", re.I)
COMPANY_FORM = re.compile(r"[\s,]+(?:incorporated|inc|corporation|corp|company|co|limited|ltd|plc|l\.?p|llc)\.?$", re.I)
# Preferred-share funds, foreign shares that are preferred only in name, and common stock
NOT_ONE = re.compile(r"american depositary|global depositary|\badr\b|\bads\b|ordinary shares|common (?:stock|shares|units)", re.I)
MOVES = re.compile(r"float|fltg|variable|adjustable|reset", re.I)
CONVERTS = re.compile(r"\bconv(?:ertible)?\b", re.I)
# The company's own row says what sector it's in. This is for the few that have none, by a word in the
# name; the rest of those are banks, insurers and funds.
SECTORS = (("Real Estate", r"real estate|realty|property|income trust"), ("Energy", r"energy|gaslog|seapeak"),
           ("Utilities", r"renewable|infrastructure|entergy|sce trust|peco"), ("Industrials", r"triton"),
           ("Materials", r"eidp"), ("Consumer Staples", r"\bchs\b"))


def short_issuer(name):
    """'Dynex Capital, Inc.' -> 'Dynex Capital', 'Alphabet Inc-Cl A' -> 'Alphabet'."""
    name = re.sub(r"\s*\((?:the|reit)\)|[-,\s]+(?:class|cl)\.?\s*[a-z]\b.*$", "", clean(name), flags=re.I)
    return re.sub(r"\s*&$", " & Co", COMPANY_FORM.sub("", name)).strip(" ,")


def plain(text):
    """Rates written with a fraction as a decimal: '8 3/8%' -> '8.375%'."""
    return re.sub(r"(\d{1,2}) (\d)/(\d{1,2})(?=\s*%)", lambda m: str(int(m[1]) + int(m[2]) / int(m[3])), clean(text))


def listed(nasdaq_txt, other_txt):
    """{Yahoo symbol: what the exchange says about it} for every listed preferred."""
    found, commons, by_name = {}, {}, {}
    real = lambda r: r.get("ETF") != "Y" and r.get("Test Issue") != "Y"
    company = lambda text: norm_issuer(short_issuer(TERMS.sub("", text)))

    def common(key, sym, text):
        commons.setdefault(key, sym)
        by_name.setdefault(company(text), set()).add(commons[key])

    for r in filter(real, rows_of(nasdaq_txt)):
        sym, full = clean(r.get("Symbol")), plain(r.get("Security Name"))
        if not re.match(r"^[A-Z]{1,6}$", sym):
            continue
        issuer, desc = (full.split(" - ", 1) + [""])[:2]
        key, kind = "Q:" + norm_issuer(issuer), kind_of(desc)
        if kind == "class":
            common(key, sym, issuer)
        elif kind == "pref" and not NOT_ONE.search(desc):
            found[sym] = {"key": key, "issuer": issuer, "desc": desc, "suffix": "", "exchange": "NASDAQ"}

    for r in filter(real, rows_of(other_txt)):
        nq, full = clean(r.get("NASDAQ Symbol")), plain(r.get("Security Name"))
        m = re.match(r"^([A-Z]+)([-.+=^].*)?$", nq)
        if not m:
            continue
        root, suffix = m.group(1), m.group(2) or ""
        kind = kind_of(full, suffix)
        if kind == "class" and suffix[:1] in ("", "."):
            common("O:" + root, r.get("ACT Symbol") or root, full)
        if kind != "pref" or suffix.startswith("."):       # (Petrobras's PBR.A is in the stock list)
            continue
        if not suffix and (NOT_ONE.search(full) or not re.search(r"%|\bseries\b", full, re.I)):
            continue
        issuer = TERMS.sub("", full)
        found[yahoo_of(nq)] = {"key": "O:" + root, "issuer": issuer, "desc": full[len(issuer):].strip(" ,"), "suffix": suffix,
                               "exchange": "NYSE American" if r.get("Exchange") == "A" else "NYSE"}

    # Whose they are. Some trade on another exchange than the common stock or have a ticker of
    # their own (Prospect Capital's PSEC-PA, BitMine's BMNP): those go by the company's name.
    for sym, x in found.items():
        same = by_name.get(company(x["issuer"]), ())
        x["common"] = OWNER.get(sym) or commons.get(x["key"]) or (next(iter(same)) if len(same) == 1 else None)
    return found


def bars_of(data, sym):
    """One symbol's days as plain tuples, oldest first: (day, high, low, close, dividend)."""
    try:
        frame = data[sym]
    except KeyError:
        frame = data                    # (a request for a single symbol)
    try:
        paid = frame["Dividends"] if "Dividends" in frame else [0] * len(frame["Close"])
        days = zip(frame.index, frame["High"], frame["Low"], frame["Close"], paid)
        rows = [(d.date(), num(h), num(lo), num(c), num(p, digits=6) or 0) for d, h, lo, c, p in days]
    except KeyError:
        return []
    return [b for b in rows if b[3] or b[4]]


def history(yf, symbols, out_of_time, pause, chunk=100):
    """Two years of days for every symbol. The ones that come back empty get a second go."""
    out = {}
    for size, todo in ((chunk, list(symbols)), (25, None)):
        todo = [s for s in symbols if s not in out] if todo is None else todo
        for i in range(0, len(todo), size):
            if out_of_time():
                log(f"  deadline reached with {len(out)}/{len(symbols)}")
                return out
            part = todo[i:i + size]
            try:
                data = yf.download(part, period="2y", interval="1d", group_by="ticker", actions=True,
                                   auto_adjust=False, threads=True, progress=False)
            except Exception as e:
                log(f"  batch failed: {str(e)[:80]}")
                time.sleep(5)
                continue
            for sym in part:
                bars = bars_of(data, sym)
                if any(b[3] for b in bars):
                    out[sym] = bars
            log(f"  {len(out)}/{len(symbols)}")
            time.sleep(pause)
    return out


def payments(bars, today):
    """What a year of payments comes to, by the latest one and by the usual one; has it stopped; are they all the same."""
    paid = [(b[0], b[4]) for b in bars if b[4] > 0]
    if len(paid) < 2:
        return None, None, bool(paid) and (today - paid[0][0]).days > 400, False
    gap = statistics.median((b[0] - a[0]).days for a, b in zip(paid, paid[1:]))
    per = min((12, 4, 2, 1), key=lambda n: abs(365 / n - gap))
    last = [p for _, p in paid[-5:]]
    return (last[-1] * per, statistics.median_low(last) * per, (today - paid[-1][0]).days > 1.75 * 365 / per,
            len(last) > 2 and max(last[-4:]) <= min(last[-4:]) * 1.01)


def face_value(yearly, coupon, top, moves):
    """From a year of payments and the rate; else from the highest price of the past two years."""
    if yearly and coupon:
        x = yearly / coupon * 100
        near = min(FACE_VALUES, key=lambda v: abs(x / v - 1))
        # (one that no longer pays the rate in its name can come out at 50 when it's 25)
        if abs(x / near - 1) < 0.03 and (not moves or top / 1.4 <= near <= 25):
            return near
    for low, high, value in ((15, 32, 25.0), (40, 65, 50.0), (75, 140, 100.0), (600, 1600, 1000.0)):
        if low <= top <= high:
            return value
    return None


def fixed_rate(yearly, par):
    """A rate worked out from the payments, if it comes to one that's really used (eighths or twentieths of a percent)."""
    x = yearly / par * 100
    near = min((round(x * 8) / 8, round(x * 20) / 20), key=lambda v: abs(v - x))
    return round(near, 3) if 1 <= near <= 20 and abs(near - x) < 0.021 else None


def row_of(sym, x, bars, last_day, parent):
    closes = [b for b in bars if b[3]]
    day, price = closes[-1][0], closes[-1][3]
    year = [b for b in closes if (last_day - b[0]).days <= 366]
    known, text = NAMED.get(sym), x["desc"]
    said = coupon_of(text.lower())
    coupon = known[2] if known else float(said[:-1]) if said else None

    latest, usual, stopped, steady = payments(bars, last_day)
    moves = bool(MOVES.search(text)) or not (coupon or steady)      # floats, or is reset every few years
    yearly = latest if moves else usual                 # (a fixed one's latest can be several at once, paid late)
    par = known[1] if known else face_value(yearly, coupon, max(b[1] or b[3] for b in closes), moves)
    if not known and not coupon and not moves and steady and par:
        coupon = fixed_rate(yearly, par)

    at_rate = coupon / 100 * par if coupon and par else None
    # what it really pays, unless that comes to the rate, which is more exact than rounded payments
    paid = yearly if yearly and (moves or steady or not at_rate) and not (at_rate and abs(yearly / at_rate - 1) < 0.02) else None
    a_year = 0 if stopped else paid or at_rate
    dy = round(a_year / price * 100, 3) if a_year is not None else None
    if dy and dy > 15 and not yearly:
        dy = None                       # nothing on record, and at that price it may well have stopped

    ago = next((b[3] for b in reversed(closes) if b[0] <= last_day - timedelta(days=365)), None)
    label = label_of("pref", text, x["suffix"]).split(",")[0]
    label = re.sub(r"^Preferred", "preferred", label)
    if coupon and not said:
        label = f"{coupon_of(f'{coupon}%')} {label}"
    issuer = short_issuer(x["issuer"] if sym in OWNER else (parent or {}).get("name") or x["issuer"])
    guess = next((sector for sector, words in SECTORS if re.search(words, x["issuer"], re.I)), "Financials")
    return {
        "symbol": sym,
        "name": known[0] if known else f"{issuer} {label}",
        "exchange": x["exchange"],
        "region": "US",
        "asset_class": "pref",
        "sector": (parent or {}).get("sector") or guess,
        "currency": "USD",
        "industry": (parent or {}).get("industry") or "Preferred stock",
        "summary": text[:800] or None,
        "price": price,
        # the last trade can be days old: then nothing has moved today
        "change_pct": round((price / closes[-2][3] - 1) * 100, 3) if len(closes) > 1 and day == last_day else None,
        "dividend_yield": dy if dy is not None and dy < 100 else None,
        "return_1y": round((price / ago - 1) * 100, 2) if ago else None,
        "high_52w": max(b[1] or b[3] for b in year) if len(year) > 4 else None,
        "low_52w": min(b[2] or b[3] for b in year) if len(year) > 4 else None,
        "par_value": par,
        "coupon_pct": coupon,
        "callable": "No" if sym in NEVER_CALLED or re.search(r"\bnon[- ]?(?:callable|redeemable)\b", text, re.I)
                    else "Yes" if re.search(r"redeemable|callable", text, re.I) or not CONVERTS.search(text) else None,
        "quote_updated_at": now_iso(),
        "fundamentals_updated_at": now_iso(),
    }


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--limit", type=int, default=0, help="Only this many.")
    ap.add_argument("--sleep", type=float, default=1.0, help="Pause between requests.")
    ap.add_argument("--dry-run", action="store_true", help="Fetch and print; write nothing.")
    ap.add_argument("--deadline", type=float, default=0, help="Seconds before saving what we have and stopping.")
    ap.add_argument("--from", dest="folder", help="Read nasdaqlisted.txt and otherlisted.txt from this folder.")
    args = ap.parse_args()

    try:
        import yfinance as yf
    except ImportError:
        raise SystemExit("yfinance isn't installed. pip install -r scripts/requirements.txt")
    # it prints a line of its own for every symbol Yahoo doesn't know; those are counted below
    logging.getLogger("yfinance").setLevel(logging.CRITICAL)

    started = time.monotonic()
    out_of_time = lambda: bool(args.deadline) and (time.monotonic() - started) > args.deadline

    texts = [fetch(n, args.folder) for n in FILES]
    listing = listed(*texts)
    log(f"{len(listing)} preferreds are listed, from {len({x['key'] for x in listing.values()})} issuers.")
    # what isn't on the list goes at the end, so it has to be whole: its last line is the date it was made
    if len(listing) < FEWEST or not all("File Creation Time" in t[-200:] for t in texts):
        raise SystemExit("The exchange's list looks incomplete (there are usually about 470). Nothing was changed.")

    db = None if args.dry_run else Supabase()
    have = {r["symbol"]: r for r in db.select("symbol,name,sector,industry,asset_class", {"region": "eq.US"})} if db else {}
    row = lambda sym: have.get(sym) or have.get(sym.replace(".", "-")) or have.get(sym.replace("-", ".")) if sym else None
    # one that the nightly job keeps as a stock stays one, or the two would overwrite each other
    stocks = {s for s in listing if s not in NAMED and (row(s) or {}).get("asset_class") not in (None, "pref")}
    if stocks:
        log(f"Left alone, already in the stock list: {' '.join(sorted(stocks))}")

    symbols = sorted(set(listing) - stocks)
    symbols = symbols[: args.limit] if args.limit else symbols
    bars = history(yf, symbols, out_of_time, args.sleep)
    if not bars:
        raise SystemExit("Yahoo returned no prices, so nothing was changed.")
    last_day = max(b[-1][0] for b in bars.values())
    rows = [row_of(s, listing[s], bars[s], last_day, row(listing[s]["common"])) for s in symbols if s in bars]

    if args.dry_run:
        for r in rows:
            log(f"  {r['symbol']:<9}{r['name'][:58]:<60}{r['price']:>9.2f}  par {r['par_value']}  rate {r['coupon_pct']}  "
                f"yield {r['dividend_yield']}  1y {r['return_1y']}  {r['low_52w']}-{r['high_52w']}  call {r['callable']}")
    else:
        db.upsert(rows)
    log(f"{'Would write' if args.dry_run else 'Wrote'} {len(rows)} preferreds.")
    missing = [s for s in symbols if s not in bars]
    if missing:
        log(f"Yahoo had no prices for {len(missing)} of them: {' '.join(missing)}")

    # Called or delisted: out, going by the exchange's list and not by what Yahoo happened to answer.
    # Only on a full run.
    if not args.dry_run and not args.limit:
        gone = db.delete_asset_class("pref", set(listing) - stocks)
        if gone:
            log(f"Removed {gone} that are no longer listed.")


if __name__ == "__main__":
    main()
