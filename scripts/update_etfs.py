"""US and Swiss ETFs, discovered from the exchange listing rather than hand-listed.

Finnhub lists roughly 6,600 ETPs on the main US exchanges, and many of them are dead: hundreds
do a few thousand dollars a day. A fund is taken when it trades at least MIN_DOLLAR_VOL a day or
has at least MIN_ASSETS in it. The built-in lists below are always taken, and a fund that is
already stored is always kept up to date.

Two steps:
  1. The figures (price, fee, yield, P/E, size ...). Yahoo answers for 200 funds per request, so
     every run refreshes all of them, in about a minute.
  2. The details (category, beta, description), one request per fund: new funds first, then the
     ones read longest ago. A run stops at its deadline and the next one carries on.

Step 1 used to take one request per fund too, and Yahoo refused most of them. In December 2026
that left thousands of funds out. Don't go back to it.

A fund is never removed because Yahoo didn't answer, only when it is off the exchange's list or
hasn't traded for a month.

    python scripts/update_etfs.py                  # the usual run
    python scripts/update_etfs.py --all            # every listed fund, however small
    python scripts/update_etfs.py --limit 30       # a quick look
    python scripts/update_etfs.py --dry-run        # read everything, write nothing

Yahoo is unofficial: fine for a personal project, not for a paid public site.
"""
import argparse
import re
import time

import requests

from common import Supabase, env, log, now_iso, num, to_usd
from update_fundamentals import Yahoo, g        # asks for a new key when Yahoo refuses the old one

FINNHUB = "https://finnhub.io/api/v1"
# The venues an ETF actually lists on: Finnhub's codes, and Yahoo's codes with the name to show.
VENUES = {"ARCX", "BATS", "XNAS", "XNYS", "XASE"}
EXCHANGES = {"PCX": "NYSE Arca", "BTS": "Cboe BZX", "NGM": "NASDAQ", "NMS": "NASDAQ", "NCM": "NASDAQ",
             "NYQ": "NYSE", "ASE": "NYSE American", "EBS": "SIX"}
ETP_TYPES = {"ETP", "ETF"}          # Finnhub says ETP; ETF is accepted in case that changes
MIN_DOLLAR_VOL = 250_000            # average $ traded a day
MIN_ASSETS = 50_000_000             # money in the fund
DETAIL_DAYS = 5                     # category, beta and description are read again after this long
DEAD_DAYS = 30                      # no trade for this long: it's gone
# Delete rails, same idea as update_us.py: a bad listing must not empty the table.
MAX_DROP_FRACTION = 0.10
MIN_DROP_ALLOWED = 40

# Always included, however little they trade.
US_ETFS = """
SPY VOO IVV VTI QQQ QQQM SPLG DIA IWM MDY VTV VUG VV MGK MGV IWF IWD IWR IJS IJT IJR IJH ITOT RSP
VEA VXUS VWO IEFA IEMG EFA EEM VEU VNQI SCHE SCHF SCHX SCHA SCHG SCHV VBR VXF SCHD VYM VIG DVY NOBL
HDV SPHD SDY FDL DGRO DGRW VPU VDC VDE VOX VCR VFH VIS VAW VHT VGT MTUM USMV SPLV QUAL
XLF XLE XLK XLV XLI XLY XLP XLU XLB XLRE XLC
SMH SOXX XSD KRE KBE XHB ITB XME GDX GDXJ SIL TAN LIT URA ICLN KWEB CQQQ
VNQ SCHH REM MORT PFF PGX PGF PFFA
AGG BND BNDX VTIP TIP VGSH VGIT VGLT GOVT SHY IEF TLT IEI BIL SGOV SCHO SCHP SCHZ
LQD VCIT VCSH HYG JNK EMB PCY EMLC VWOB
GLD IAU SLV PPLT PALL CPER WOOD USO UNG BNO DBO DBA DBC CORN WEAT SOYB CANE SGG JO
JEPI JEPQ DIVO QYLD RYLD XYLD AMLP MLPX AMZA
ARKK ARKQ ARKG ARKW ARKF ARKX FXI MCHI EWJ EWG EWU EWC EWA EWY EWT EWW EWZ INDA EWH EWS EWL EZU EPOL
TQQQ SQQQ UPRO SOXL FAS FAZ SPXL SPXS TNA TZA SDS SSO QID QLD
VXX UVXY SVIX UVIX
SHV SHYG USFR TBLL FLOT FLRN
""".split()

# Swiss listings, with the currency Yahoo gives the fund's size in. That is the fund's own
# currency, not the one it trades in on SIX.
CH_ETFS = {
    "CHSPI.SW": "CHF", "CSSMI.SW": "CHF", "CHDVD.SW": "CHF", "SMICHA.SW": "CHF", "SPICHA.SW": "CHF",
    "SMMCHA.SW": "CHF", "CSBGC0.SW": "CHF", "CSBGC3.SW": "CHF",
    "VEUR.SW": "EUR",
    "WRDUSA.SW": "USD", "IWRD.SW": "USD", "VWRL.SW": "USD", "VUSA.SW": "USD", "CSSPX.SW": "USD", "CSPXJ.SW": "USD",
    "XMME.SW": "USD", "CSBGU3.SW": "USD", "CSBGU7.SW": "USD", "CBND.SW": "USD",
}


# ---------------------------------------------------------------------------
# The group a fund is shown under on the page
# ---------------------------------------------------------------------------
# Yahoo sorts funds into about a hundred categories; the page has these eight groups.
GROUPS = [
    ("Other", r"^Trading|Allocation|Target-Date|Outcome|^Equity Hedged|Long-Short|Neutral|Macro|Overlay|Currency$|Trend|"
              r"^Digital|strategy|Event"),
    ("Bonds", r"Bond|Muni|Government|Bank Loan|Target Maturity|Fixed Income|Money Market|Convertible"),
    ("Commodity", r"^Commodit"),
    ("Dividend", r"Derivative Income|Preferred"),
    ("Thematic", r"^Equity Digital"),
    ("Sector", r"^(?:Technology|Financial|Health|Utilities|Industrials|Consumer|Communications|Natural Resources|"
               r"Infrastructure|Miscellaneous Sector|Energy)|Equity Energy|Precious Metals|Real Estate"),
    ("International", r"^Foreign|Emerging|Europe|Pacific|Asia|Japan|China|India|Latin America|Region|^Global|^World"),
    ("Broad market", r"^(?:Large|Mid-Cap|Small)"),
]
# Without a category the name decides. It also tells a dividend or theme fund from a plain one.
INCOME = r"dividend|\bincome\b|high yield|aristocrat|covered call|buywrite|premium yield|yield premium|yield ?boost|payers"
THEME = (r"innovat|robot|cyber|cloud|blockchain|\bcrypto|clean|\bai\b|a\.i\.|artificial|genom|\bspace\b|metaverse|fintech|"
         r"lithium|batter|solar|uranium|nuclear|quantum|drone|hydrogen|cannabis|esports|video gam|disrupt|next gen|"
         r"electric vehic|autonomous|internet|thematic|megatrend|\bwater\b|data cent|digital|electrification|rare earth")
NAMES = [
    ("Other", r"\d\s?[x\u00d7](?![a-z])|leveraged|inverse|\bbull\b|\bbear\b|\bshort\b(?!.*(?:term|duration|treasur|bond))|"
              r"buffer|volatility|\bvix\b|bitcoin|ether|solana|grayscale|hedge"),
    ("Bonds", r"bond|treasur|municipal|\bmuni\b|corporate|\bcredit\b|aggregate|fixed income|\bclos?\b|t-bill|\bbills?\b|"
              r"\bloan|mortgage|floating rate|tips\b|debt"),
    ("Commodity", r"(?:\bgold\b|\bsilver\b|copper|platinum|palladium)(?!.*\bmin(?:er|ing))|commodit|crude|"
                  r"\boil\b(?! ?& ?gas| equip| serv)|natural gas"),
    ("Dividend", INCOME),
    ("Thematic", THEME),
    ("Broad market", r"\bqqq\b|dow jones industrial"),
    ("Sector", r"sector|energy|financ|\bbank|health|biotech|pharma|medical|tech|utilit|industrial|staples|discretionary|"
               r"consumer|semiconductor|real estate|\breit|materials|miner|mining|metals|infrastructure|insurance|aerospace|"
               r"defense|homebuild|retail|transport|software|oil"),
    ("International", r"international|emerging|developed|world|europe|euro\b|japan|china|india|korea|brazil|taiwan|asia|"
                      r"pacific|latin|global|ex-?us|ex u\.s|foreign|germany|kingdom|canada|australia|mexico"),
    ("Broad market", r"s&p|total|russell|nasdaq|\bdow\b|msci|\bcore\b|market|large|mid.?cap|small.?cap|equity|\b500\b|"
                     r"growth|value|\bsmi\b|\bspi\b"),
]


def group_of(name, category=None):
    name = (name or "").lower()
    group = next((label for label, rx in GROUPS if re.search(rx, category or "")), None)
    if group is None:
        return next((label for label, rx in NAMES if re.search(rx, name)), "Other")
    if group in ("Broad market", "International") and re.search(INCOME, name):
        return "Dividend"
    if group in ("Broad market", "Sector") and re.search(THEME, name):
        return "Thematic"
    return group


# ---------------------------------------------------------------------------
# Reading
# ---------------------------------------------------------------------------
def discover_us(key):
    """The symbol of every ETP on the main US exchanges, from the Finnhub listing."""
    if not key:
        log("  no FINNHUB_API_KEY, so no new funds this time")
        return set()
    try:
        r = requests.get(f"{FINNHUB}/stock/symbol", params={"exchange": "US"},
                         headers={"X-Finnhub-Token": key}, timeout=60)
    except requests.RequestException as e:
        log(f"  couldn't reach Finnhub ({e.__class__.__name__}), so no new funds this time")
        return set()
    if not r.ok:
        log(f"  Finnhub listing HTTP {r.status_code}, so no new funds this time")
        return set()
    try:
        listing = r.json()
    except ValueError:
        log("  Finnhub listing wasn't JSON, so no new funds this time")
        return set()
    found = {x["symbol"] for x in listing
             if x.get("symbol") and x.get("type") in ETP_TYPES and x.get("mic") in VENUES}
    log(f"  Finnhub lists {len(listing)} US symbols; {len(found)} are ETPs on the main exchanges.")
    if len(found) < 500:
        log(f"  only {len(found)} ETPs found, which looks wrong, so the listing isn't used this time.")
        return set()
    return found


def _ask(yahoo, part):
    """One request for up to a few hundred quotes. None means Yahoo gave no answer."""
    for attempt in range(4):
        if attempt:
            time.sleep(5 * attempt)
        if yahoo.crumb is None and not yahoo._bootstrap():
            continue
        try:
            r = yahoo.s.get(f"https://query{1 + attempt % 2}.finance.yahoo.com/v7/finance/quote",
                            params={"symbols": ",".join(part), "crumb": yahoo.crumb}, timeout=30)
            if r.status_code == 200:
                result = (r.json().get("quoteResponse") or {}).get("result") or []
                if result or len(part) < 20:        # nothing at all for a long list isn't an answer
                    return result
        except (requests.RequestException, ValueError):
            continue
        if r.status_code in (401, 403):             # the key no longer counts: start over with a new one
            yahoo.s.cookies.clear()
            yahoo.crumb = None
    return None


def quotes(yahoo, symbols, size=200):
    """Yahoo's quotes for any number of symbols: {symbol: quote}, and the set of symbols it gave no
    answer for. A symbol Yahoo doesn't know is in neither, and the two must not be mixed up."""
    symbols = sorted(set(symbols))
    found, silent, misses = {}, set(), 0
    for i in range(0, len(symbols), size):
        part = symbols[i:i + size]
        answer = _ask(yahoo, part) if misses < 3 else None      # three in a row: it won't answer today
        if answer is None:
            silent.update(part)
            misses += 1
            continue
        misses = 0
        found.update({q["symbol"]: q for q in answer if q.get("symbol") in part})
        time.sleep(0.5)
    if silent:
        log(f"  Yahoo gave no answer for {len(silent)} of {len(symbols)} symbols.")
    return found, silent


# ---------------------------------------------------------------------------
# Rows
# ---------------------------------------------------------------------------
def figures(sym, q, old):
    """Step 1. What Yahoo leaves out isn't written, so a gap there never wipes a figure."""
    name = q.get("longName") or q.get("shortName") or sym
    fee = num(q.get("netExpenseRatio"))             # already in percent: 0.03 is 0.03%
    if fee == 0 and re.search(r"\bETNs?\b|MicroSectors", name):
        fee = None                                  # notes do charge a fee, Yahoo just doesn't have it
    assets = num(q.get("netAssets"))
    rate = to_usd(CH_ETFS.get(sym, "USD")) if assets else None
    row = {
        "symbol": sym,
        "name": name,
        "exchange": EXCHANGES.get(q.get("exchange")),
        "region": "Switzerland" if sym.endswith(".SW") else "US",
        "asset_class": "etf",
        "currency": q.get("currency"),
        "price": num(q.get("regularMarketPrice")),
        "change_pct": num(q.get("regularMarketChangePercent"), digits=3),
        "market_cap_usd_b": round(assets * rate / 1e9, 3) if assets and rate else None,
        "pe": num(q.get("trailingPE"), digits=2),
        "dividend_yield": num(q.get("dividendYield"), digits=3),
        "return_1y": num(q.get("fiftyTwoWeekChangePercent"), digits=2) or None,     # exactly 0 means unknown
        "expense_ratio": fee,
        "high_52w": num(q.get("fiftyTwoWeekHigh")),
        "low_52w": num(q.get("fiftyTwoWeekLow")),
        "quote_updated_at": now_iso(),
    }
    if (old or {}).get("sector") in (None, "", "Fund"):
        row["sector"] = group_of(name, (old or {}).get("industry"))
    return {k: v for k, v in row.items() if v is not None}


def details(sym, name, res):
    """Step 2, from the fund's own page at Yahoo."""
    stats = res.get("defaultKeyStatistics") or {}
    category = stats.get("category") or None
    beta = g(stats, "beta3Year")
    if beta is not None and (abs(beta) > 10 or (beta == 0 and category != "Ultrashort Bond")):
        beta = None                                 # 0 stands for "younger than three years"
    about = ((res.get("assetProfile") or {}).get("longBusinessSummary") or "").strip()
    if len(about) > 800:
        about = about[:800].rsplit(". ", 1)[0].rstrip(".") + "."
    return {
        "symbol": sym,
        "sector": group_of(name, category),
        "industry": category,
        "summary": about or None,
        "beta": beta,
        "fundamentals_updated_at": now_iso(),
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=0, help="Only this many funds (for testing).")
    ap.add_argument("--all", action="store_true", help="Take every listed fund, however small.")
    ap.add_argument("--min-volume", type=float, default=MIN_DOLLAR_VOL,
                    help=f"Average daily dollar volume to qualify (default {MIN_DOLLAR_VOL:,}).")
    ap.add_argument("--deadline", type=float, default=3000, help="Seconds before saving what we have and stopping.")
    ap.add_argument("--dry-run", action="store_true", help="Read everything, write nothing.")
    ap.add_argument("--no-delete", action="store_true", help="Never remove anything.")
    args = ap.parse_args()
    started = time.monotonic()

    db = None if args.dry_run else Supabase()
    stored = {} if args.dry_run else {
        r["symbol"]: r for r in db.select("symbol,sector,industry,fundamentals_updated_at", {"asset_class": "eq.etf"})}

    # 1. The figures of every fund -------------------------------------------
    log("Working out the ETF universe ...")
    listed = discover_us(env("FINNHUB_API_KEY", ""))
    builtin = set(US_ETFS) | set(CH_ETFS)
    asked = sorted(listed | builtin | set(stored))
    if args.limit:
        asked = asked[:args.limit]
    log(f"{len(asked)} funds to look up ({len(listed)} listed, {len(builtin)} built in, {len(stored)} already stored).")
    yahoo = Yahoo()
    found, silent = quotes(yahoo, asked)

    rows, dead, small = [], set(), 0
    for sym, q in sorted(found.items()):
        price = num(q.get("regularMarketPrice"))
        if not price or q.get("quoteType") not in (None, "ETF", "MUTUALFUND"):
            continue
        if time.time() - (q.get("regularMarketTime") or time.time()) > DEAD_DAYS * 86400:
            dead.add(sym)
            continue
        traded = price * (q.get("averageDailyVolume3Month") or 0)
        if not (args.all or sym in stored or sym in builtin or traded >= args.min_volume
                or (q.get("netAssets") or 0) >= MIN_ASSETS):
            small += 1
            continue
        rows.append(figures(sym, q, stored.get(sym)))
    if not args.dry_run:
        db.upsert(rows)
    new = sum(1 for r in rows if r["symbol"] not in stored)
    log(f"{'Would store' if args.dry_run else 'Stored'} the figures of {len(rows)} funds, {new} of them new. "
        f"Left out: {small} tiny ones, {len(dead)} that no longer trade.")
    if silent:
        log(f"  {len(silent)} funds stay as they are until Yahoo answers for them.")
    for r in rows:                                  # a few to check the log against
        if r["symbol"] in ("VOO", "QQQ", "TLT", "JEPI", "GLD", "CHDVD.SW"):
            log(f"  {r['symbol']}: {r['price']} {r.get('currency')}, fee {r.get('expense_ratio')}%, "
                f"yield {r.get('dividend_yield')}%, P/E {r.get('pe')}, ${r.get('market_cap_usd_b')}bn")

    # 2. Their details, new funds first, then the oldest ----------------------
    names = {r["symbol"]: r["name"] for r in rows}
    due_before = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(time.time() - DETAIL_DAYS * 86400))

    def last_read(sym):
        old = stored.get(sym) or {}
        return "" if old.get("sector") in (None, "", "Fund") else old.get("fundamentals_updated_at") or ""

    due = sorted((s for s in names if last_read(s) < due_before), key=lambda s: (last_read(s), s))
    log(f"{len(due)} of them are due for their details.")
    batch, done, misses = [], 0, 0
    for i, sym in enumerate(due, 1):
        if time.monotonic() - started > args.deadline:
            log(f"  deadline reached after {i - 1}/{len(due)}; the next run carries on.")
            break
        res = yahoo.summary(sym)
        if res is None:
            misses += 1
            if misses >= 25:
                log(f"  25 funds in a row without an answer, so Yahoo is refusing; stopping after {i}/{len(due)}.")
                break
            continue
        misses = 0
        batch.append(details(sym, names[sym], res))
        done += 1
        if len(batch) >= 50:
            if not args.dry_run:
                db.upsert(batch)
            batch = []
        if i % 250 == 0:
            log(f"  details: {i}/{len(due)}")
        time.sleep(0.4)
    if batch and not args.dry_run:
        db.upsert(batch)
    log(f"{'Would store' if args.dry_run else 'Stored'} the details of {done} funds.")

    # 3. Housekeeping --------------------------------------------------------
    # Only funds that are off the listing or no longer trade. Never the ones Yahoo gave no answer
    # for, nor the ones that went quiet. Capped, so a bad listing can't clear the table.
    if not (args.dry_run or args.limit or args.no_delete):
        if listed:
            remove_gone(db, stored, keep=listed | builtin | set(names) | silent, dead=dead)
        else:
            log("Housekeeping skipped: the listing wasn't available, so there is nothing to compare against.")

    # A green check must mean the data arrived.
    if len(silent) > len(asked) / 2:
        raise SystemExit(f"Yahoo gave no answer for {len(silent)} of {len(asked)} funds. What it did answer is saved.")


def remove_gone(db, stored, keep, dead):
    gone = {s for s in stored if s in dead or s not in keep}
    if not gone:
        return
    some = ", ".join(sorted(gone)[:20]) + (" ..." if len(gone) > 20 else "")
    cap = max(MIN_DROP_ALLOWED, int(len(stored) * MAX_DROP_FRACTION))
    if len(gone) > cap:
        log("=" * 68)
        log(f"REFUSING TO DELETE: {len(gone)} of {len(stored)} stored ETFs are off the listing or no longer trade "
            f"(the limit for one run is {cap}).")
        log(f"A few of them: {some}")
        log("Nothing was deleted.")
        log("=" * 68)
        return
    db.delete_symbols(gone)
    log(f"Removed {len(gone)} ETFs that are off the listing or no longer trade: {some}")


if __name__ == "__main__":
    main()
