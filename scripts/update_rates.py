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
            (the last three monthly payouts, annualised, over the price). The
            same for four agency MBS ETFs (MBB, VMBS, SPMB, JMBS).
  Janus     janushenderson.com — the full daily holdings of its three CLO ETFs
  Henderson (AAA, AA-A and B-BBB). Each line is one CLO tranche with its coupon
            today, par and price; the class in its name (A, B, C, D, E, F) gives
            its rating, so the tranches themselves can be averaged: the coupon,
            the spread over SOFR at their last reset, and the price, by rating.
  SPDR      ssga.com — the daily holdings of SPMB, which tracks the agency MBS
            index: the to-be-announced (TBA) trades for UMBS and Ginnie Mae
            30-year and UMBS 15-year at each coupon, so a price per coupon and
            the current coupon (the coupon that trades at 100), plus how the
            whole market's pools spread across coupons.
  FRED      also the Fed's own MBS holdings (WSHOMCB), weekly, and the 10-year
            Treasury yield (DGS10) that MBS spreads are quoted against.
  Issuers   the effective duration of each MBS fund from its own page: iShares
            (MBB, with its convexity), State Street (SPMB), Janus Henderson
            (JMBS) and Vanguard (VMBS, monthly). For the rate tester.

Today's tranche and TBA figures are appended to a running history each run, so
those charts grow a day at a time.

Whatever fails is left out (or kept from the last run) and the rest still saves.

Saved as one row of market_indicators (name 'money_rates'), so no migration is
needed beyond migration_indicators.sql, which Fear & Greed already uses.

    python update_rates.py
    python update_rates.py --years 3

Needs SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY.
"""
import argparse
import calendar
import csv
import datetime as dt
import html
import io
import json
import re
import statistics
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

# Agency MBS ETFs, for a yield history next to today's TBA prices
MBS_ETFS = [
    ("MBB", "iShares MBS ETF", "Agency"),
    ("VMBS", "Vanguard Mortgage-Backed Securities ETF", "Agency"),
    ("SPMB", "SPDR Portfolio Mortgage Backed Bond ETF", "Agency"),
    ("JMBS", "Janus Henderson Mortgage-Backed Securities ETF", "Agency"),
]
# Corporate bond ETFs: the big iShares pair, and the SPDR pair whose holdings fill the Corporate bonds page
CORP_ETFS = [
    ("LQD", "iShares iBoxx $ Investment Grade Corporate Bond ETF", "IG"),
    ("HYG", "iShares iBoxx $ High Yield Corporate Bond ETF", "HY"),
    ("SPBO", "SPDR Portfolio Corporate Bond ETF", "IG"),
    ("SPHY", "SPDR Portfolio High Yield Bond ETF", "HY"),
]
_BROWSER = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")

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


def clo_funds(start, years, etfs=None):
    """CLO (or MBS) ETFs from Yahoo: price and yield per day, plus where they stand now."""
    import yfinance as yf

    out = []
    for sym, name, tier in (etfs or CLO_ETFS):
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


def fund_facts(tickers):
    """What each fund costs, how big it is and when it started, from Yahoo. Missing fields are left out."""
    import yfinance as yf

    out = {}
    for sym in tickers:
        try:
            info = yf.Ticker(sym).info or {}
        except Exception as e:  # yfinance raises all sorts
            log(f"  {sym} facts: {e.__class__.__name__}")
            continue
        er = info.get("netExpenseRatio")             # already in percent: 0.2 is 0.20%
        if er is None and info.get("annualReportExpenseRatio") is not None:
            er = info["annualReportExpenseRatio"] * 100
        inc = info.get("fundInceptionDate")
        f = {"er": round(float(er), 3) if er is not None else None,
             "aum": round(info["totalAssets"] / 1e9, 3) if info.get("totalAssets") else None,   # billions of dollars
             "inc": dt.datetime.fromtimestamp(inc, dt.timezone.utc).date().isoformat() if isinstance(inc, (int, float)) and inc > 0 else None,
             "fam": info.get("fundFamily"), "cat": info.get("category"), "n": info.get("longName")}
        f = {k: v for k, v in f.items() if v is not None}
        if f:
            out[sym] = f
            log(f"  {sym}: {f.get('er')}% a year, ${f.get('aum')}bn, since {f.get('inc')}.")
        time.sleep(0.5)
    return out


# ---------------------------------------------------------------------------
# Effective duration of the MBS funds, from each issuer's own page: how far the
# price moves for a 1% move in rates, allowing for homeowners repaying early.
# ---------------------------------------------------------------------------
MBS_DUR_SRC = {
    "MBB": ("iShares", "https://www.ishares.com/us/products/239465/ishares-mbs-etf"),
    "SPMB": ("State Street", "https://www.ssga.com/us/en/intermediary/etfs/state-street-spdr-portfolio-mortgage-backed-bond-index-etf-spmb"),
    "JMBS": ("Janus Henderson", "https://www.janushenderson.com/en-us/advisor/product/jmbs-mortgage-backed-securities-etf/"),
    "VMBS": ("Vanguard", "https://investor.vanguard.com/vmf/api/VMBS/characteristic"),
}
_MON = {m: i for i, m in enumerate(["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"], 1)}


def _flat(page):
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", html.unescape(page)))


def _mdy(mon, day, year):
    return dt.date(int(year), _MON[mon[:3]], int(day)).isoformat()


def _dur_ishares(page):
    t = _flat(page)
    m = re.search(r"Effective Duration (\d+(?:\.\d+)?) yrs as of ([A-Z][a-z]{2}) (\d{1,2}), (\d{4})", t)
    if not m:
        return None
    out = {"dur": float(m.group(1)), "dur_d": _mdy(*m.group(2, 3, 4))}
    c = re.search(r"Convexity (-?\d+(?:\.\d+)?) as of", t)
    if c:
        out["cvx"] = float(c.group(1))
    return out


def _dur_ssga(page):
    t = _flat(page)
    i = t.find("Fund Characteristics as of")        # the fund's own figures, not its index's
    if i < 0:
        return None
    sec = t[i:t.find("Index Characteristics", i)]
    m = re.search(r"Option Adjusted Duration\b.*?(\d+(?:\.\d+)?) years", sec)
    if not m:
        return None
    d = re.match(r"Fund Characteristics as of ([A-Z][a-z]{2}) (\d{1,2}) (\d{4})", sec)
    return {"dur": float(m.group(1)), **({"dur_d": _mdy(*d.groups())} if d else {})}


def _dur_jh(page):
    t = _flat(page)
    m = re.search(r"Effective Duration \(years\) (\d+(?:\.\d+)?)", t)
    if not m:
        return None
    d = re.search(r"Portfolio Characteristics \(As of (\d\d)/(\d\d)/(\d{4})", t)
    return {"dur": float(m.group(1)), **({"dur_d": f"{d.group(3)}-{d.group(1)}-{d.group(2)}"} if d else {})}


def _dur_vanguard(page):
    f = json.loads(page)["fixedIncomeCharacteristic"]["fund"]
    m = re.match(r"(\d+(?:\.\d+)?)", f.get("averageDuration") or "")
    if not m:
        return None
    return {"dur": float(m.group(1)), **({"dur_d": f["averageDurationDate"][:10]} if f.get("averageDurationDate") else {})}


def mbs_durations():
    """Effective duration (and convexity where it's published) of each MBS fund, from its issuer."""
    read = {"MBB": _dur_ishares, "SPMB": _dur_ssga, "JMBS": _dur_jh, "VMBS": _dur_vanguard}
    out = {}
    for sym, (src, url) in MBS_DUR_SRC.items():
        try:
            r = requests.get(url, headers={"User-Agent": _BROWSER, "Accept": "text/html,application/json"}, timeout=60)
            got = read[sym](r.text) if r.status_code == 200 else None
        except Exception as e:  # a page that changed shape loses only its own fund
            log(f"  {sym} duration: {e.__class__.__name__}")
            continue
        if got and 0 < got["dur"] < 30:
            got["dur_src"] = src
            out[sym] = got
            log(f"  {sym}: effective duration {got['dur']} years" + (f", as of {got['dur_d']}" if got.get("dur_d") else "") + ".")
        else:
            log(f"  {sym} duration: not found on the page.")
        time.sleep(0.5)
    return out


# ---------------------------------------------------------------------------
# CLO tranches themselves, from Janus Henderson's daily full holdings
# ---------------------------------------------------------------------------
JH_CLO = [("JAAA", "jaaa-aaa-clo-etf"), ("AA-A", "ja-aa-a-clo-etf"), ("JBBB", "jbbb-b-bbb-clo-etf")]
JH_URL = "https://www.janushenderson.com/en-us/advisor/product/{slug}/full-holdings/"
CLO_CLASS = {"A": "AAA", "B": "AA", "C": "A", "D": "BBB", "E": "BB", "F": "B"}
CLO_ORDER = ["AAA", "AA", "A", "BBB", "BB", "B"]
_CLO_TAIL = re.compile(r",\s*(\d+(?:\.\d+)?)%,\s*(\d\d)/(\d\d)/(\d\d)\s*$")
_CLO_TOK = re.compile(r"\s{2,}([A-Z][A-Z0-9]{0,5}(?:-[A-Z0-9]+)?)(?=\s+(?:FLTG|\d)|\s*$)")
_CLO_FLT = re.compile(r"\bFLTG?\s+\d{2,4}\s+([A-F][A-Z0-9-]*)\s*$")


def _cell_num(v):
    try:
        return float(str(v).replace("$", "").replace(",", "").strip())
    except ValueError:
        return None


def _jh_table(text):
    """Rows of the full-holdings table, and the date it's as of."""
    a = text.find('id="full_holdings"')
    if a < 0:
        return [], None
    seg = text[a:text.find("</table>", a)]
    m = re.search(r"As of (\d\d/\d\d/\d{4})", seg)
    as_of = dt.datetime.strptime(m.group(1), "%m/%d/%Y").date().isoformat() if m else None
    rows = []
    for r in re.findall(r"<tr[^>]*>(.*?)</tr>", seg, re.S)[1:]:
        cs = [html.unescape(re.sub(r"<[^>]+>", "", x)).strip() for x in re.findall(r"<t[hd][^>]*>(.*?)</t[hd]>", r, re.S)]
        if len(cs) >= 10:
            rows.append(cs)
    return rows, as_of


def _clo_tranche(cs, fund):
    """One holdings line as a tranche, or None for anything that isn't a US dollar CLO tranche."""
    desc, cusip = cs[0], cs[2]
    tail = _CLO_TAIL.search(desc)
    if not tail or not cusip[:1].isdigit():          # European deals have CINS codes that start with a letter
        return None
    if re.search(r"\bDAC\b|EUROPEAN|\bEURO\b", desc, re.I):
        return None
    base = desc[:tail.start()]
    base = re.split(r"\s\d+(?:\.\d+)?%\s", base)[0]   # 'KKR CLO 35  AR 5.28444% 20-JAN-2038' -> 'KKR CLO 35  AR'
    m = _CLO_FLT.search(base) or _CLO_TOK.search(base)
    tok = m.group(1) if m else None
    if not tok or tok.startswith("FL"):
        return None
    if tok.startswith("AB") or tok.startswith("A-B"):
        rating = {"JAAA": "AAA", "AA-A": "AA"}.get(fund)    # 'AB' is cut short in some names: trust the fund
    else:
        rating = CLO_CLASS.get(tok[0])
    if not rating:
        return None
    par, cmv = _cell_num(cs[5]), _cell_num(cs[9])
    if not par or par <= 0:
        return None
    mm, dd, yy = (int(x) for x in tail.group(2, 3, 4))
    try:
        mat = dt.date(2000 + yy, mm, dd)
    except ValueError:
        return None
    deal = re.sub(r"\s+(?:LTD\.?|Ltd\.?|LLC|Inc\.?)\s*$", "", base[:m.start()].strip(" ,|")) or base.strip()
    if deal == deal.upper():
        deal = " ".join(w if len(w) <= 3 or re.fullmatch(r"[IVXLC]+|.*\d.*", w) else w.capitalize() for w in deal.split())
    return {"deal": deal[:42], "cls": tok, "rating": rating, "c": float(tail.group(1)), "par": par,
            "px": round(cmv / par * 100, 3) if cmv else None, "mat": mat, "fund": fund}


def _last_reset(mat, today):
    """The last quarterly coupon date on or before today, on the maturity's day-of-month cycle."""
    y, m = today.year, today.month
    for _ in range(5):
        if (m - mat.month) % 3 == 0:
            d = dt.date(y, m, min(mat.day, calendar.monthrange(y, m)[1]))
            if d <= today:
                return d
        m -= 1
        if m == 0:
            y, m = y - 1, 12
    return None


def _sofr_near(sofr, day):
    """Overnight SOFR in the days before a coupon fixed (two business days before the reset)."""
    lo, hi = (day - dt.timedelta(days=8)).isoformat(), (day - dt.timedelta(days=1)).isoformat()
    vals = [v for d, v in sofr if lo <= d <= hi]
    if vals:
        return sum(vals) / len(vals)
    prior = [v for d, v in sofr if d <= hi]
    return prior[-1] if prior else None


def clo_tranches(sofr):
    """Every US CLO tranche the three funds hold, averaged by rating."""
    today = dt.date.today()
    found, as_of, held = [], None, {}
    for fund, slug in JH_CLO:
        try:
            r = requests.get(JH_URL.format(slug=slug), headers={"User-Agent": _BROWSER}, timeout=60)
        except requests.RequestException as e:
            log(f"  {fund}: {e.__class__.__name__}")
            continue
        if r.status_code != 200:
            log(f"  {fund}: HTTP {r.status_code}")
            continue
        rows, d = _jh_table(r.text)
        as_of = max(as_of or "", d or "") or None
        got = [t for t in (_clo_tranche(cs, fund) for cs in rows) if t]
        held[fund] = len(got)
        log(f"  {fund}: {len(rows)} lines, {len(got)} US CLO tranches.")
        found += got
        time.sleep(1)
    if not found:
        return None
    for t in found:
        rs = _last_reset(t["mat"], today)
        ref = _sofr_near(sofr, rs) if rs else None
        t["ref"] = ref
        t["spr"] = round((t["c"] - ref) * 100, 1) if ref is not None else None
    tiers = []
    for k in CLO_ORDER:
        ts = [t for t in found if t["rating"] == k and t["spr"] is not None]
        if len(ts) < 3:
            continue
        # a name that's been cut short can land a tranche in the wrong class: drop what sits far off the rest
        med = statistics.median(t["spr"] for t in ts)
        mad = statistics.median(abs(t["spr"] - med) for t in ts) or 1
        band = max(50, med * .35, mad * 4)
        ts = [t for t in ts if abs(t["spr"] - med) <= band]
        par = sum(t["par"] for t in ts)
        w = lambda f: sum(t[f] * t["par"] for t in ts if t[f] is not None) / (sum(t["par"] for t in ts if t[f] is not None) or 1)
        sp = sorted(t["spr"] for t in ts)
        q = lambda p: sp[min(len(sp) - 1, max(0, round(p * (len(sp) - 1))))]
        top = sorted(ts, key=lambda t: -t["par"])[:8]
        tiers.append({"k": k, "n": len(ts), "par": round(par / 1e6, 1), "c": round(w("c"), 3), "spr": round(w("spr"), 1),
                      "med": round(statistics.median(sp), 1), "p10": q(.1), "p90": q(.9), "px": round(w("px"), 3),
                      "ref": round(w("ref"), 3),
                      "top": [{"n": t["deal"], "cl": t["cls"], "c": t["c"], "s": t["spr"], "px": t["px"],
                               "m": t["mat"].isoformat(), "f": t["fund"]} for t in top]})
        log(f"  {k}: {len(ts)} tranches, coupon {tiers[-1]['c']:.2f}%, SOFR + {tiers[-1]['spr']:.0f} bp, price {tiers[-1]['px']:.2f}.")
    return {"d": as_of or today.isoformat(), "tiers": tiers, "held": held, "src": "Janus Henderson (JAAA, AA-A and JBBB holdings)"} if tiers else None


# ---------------------------------------------------------------------------
# Agency MBS, from SPMB's daily holdings (it tracks the whole agency MBS index)
# ---------------------------------------------------------------------------
SPMB_URL = "https://www.ssga.com/library-content/products/fund-data/etfs/us/holdings-daily-us-en-spmb.xlsx"


def _mbs_prog(name, mat, today):
    n = name.upper()
    term = 15 if " 15 YR" in n or (mat and (mat - today).days < 365.25 * 17) else 30
    if n.startswith("GNMA"):
        return "GNMA30" if term == 30 else None
    if n.startswith(("FNMA", "FHLMC", "FED HM LN", "UMBS", "FREDDIE", "FANNIE")):
        return "UMBS30" if term == 30 else "UMBS15"
    return None


def _par_coupon(stack):
    """The coupon that would trade at 100, between the two coupons either side of par."""
    pts = sorted((c, p) for c, p, _ in stack if p)
    for (c0, p0), (c1, p1) in zip(pts, pts[1:]):
        if p0 <= 100 <= p1 and p1 > p0 and c1 - c0 <= 1.01:
            return round(c0 + (100 - p0) * (c1 - c0) / (p1 - p0), 3)
    if len(pts) >= 2:                                   # the top coupon is just under par: run the last step on a little
        (c0, p0), (c1, p1) = pts[-2], pts[-1]
        if 98.5 <= p1 < 100 and p1 > p0 and c1 - c0 <= 0.51:
            x = c1 + (100 - p1) * (c1 - c0) / (p1 - p0)
            if x - c1 <= 0.25:
                return round(x, 3)
    return None


def mbs_market():
    try:
        import openpyxl
    except ImportError:
        log("  openpyxl isn't installed: add 'openpyxl>=3.1' to scripts/requirements.txt.")
        return None
    try:
        r = requests.get(SPMB_URL, headers={"User-Agent": _BROWSER}, timeout=90)
    except requests.RequestException as e:
        log(f"  SPMB: {e.__class__.__name__}")
        return None
    if r.status_code != 200 or not r.content.startswith(b"PK"):
        log(f"  SPMB: HTTP {r.status_code}, not a spreadsheet")
        return None
    ws = openpyxl.load_workbook(io.BytesIO(r.content), read_only=True, data_only=True).active
    rows = list(ws.iter_rows(values_only=True))
    as_of, hi = None, None
    for i, row in enumerate(rows[:20]):
        cells = [str(c or "").strip() for c in row]
        for c in cells:
            m = re.search(r"As of (\d{1,2}-[A-Za-z]{3}-\d{4})", c)
            if m:
                as_of = dt.datetime.strptime(m.group(1), "%d-%b-%Y").date().isoformat()
        if cells and cells[0] == "Name":
            hi = i
            break
    if hi is None:
        log("  SPMB: no holdings table in the file")
        return None
    head = [str(c or "").strip() for c in rows[hi]]
    ix = {k: head.index(k) for k in ("Name", "Coupon", "Par Value", "Market Value", "Maturity") if k in head}
    if len(ix) < 5:
        log(f"  SPMB: columns changed ({head[:9]})")
        return None
    today = dt.date.today()
    tba, pools = {}, {}
    for row in rows[hi + 1:]:
        if not row or not row[ix["Name"]]:
            continue
        name = str(row[ix["Name"]])
        try:
            c, par, mv = float(row[ix["Coupon"]]), float(row[ix["Par Value"]]), float(row[ix["Market Value"]])
        except (TypeError, ValueError):
            continue
        if par <= 0 or mv <= 0:
            continue
        try:
            mat = dt.datetime.strptime(str(row[ix["Maturity"]]).strip(), "%m/%d/%Y").date()
        except ValueError:
            mat = None
        prog = _mbs_prog(name, mat, today)
        if not prog:
            continue
        book = tba if " TBA " in f" {name.upper()} " else pools if "POOL" in name.upper() else None
        if book is None:
            continue
        a = book.setdefault(prog, {}).setdefault(round(c, 3), [0.0, 0.0])
        a[0] += par
        a[1] += mv
    if not tba:
        log("  SPMB: no TBA lines")
        return None
    out = {"d": as_of or today.isoformat(), "src": "SPDR SPMB daily holdings", "tba": {}, "cc": {}, "pools": {}}
    for prog, by in tba.items():
        stack = [[c, round(mv / par * 100, 3), round(par / 1e6, 1)] for c, (par, mv) in sorted(by.items())]
        out["tba"][prog] = stack
        out["cc"][prog] = _par_coupon(stack)
    for prog, by in pools.items():
        tot = sum(par for par, _ in by.values()) or 1
        out["pools"][prog] = [[c, round(par / tot * 100, 2), round(mv / par * 100, 2)] for c, (par, mv) in sorted(by.items())]
        out.setdefault("wac", {})[prog] = round(sum(c * par for c, (par, _) in by.items()) / tot, 3)
    log("  SPMB: " + ", ".join(f"{p} current coupon {v}%" for p, v in out["cc"].items() if v) + f" (as of {out['d']}).")
    return out


def align_range(latest, series):
    """The target range comes with fed funds, which the NY Fed publishes a day late, so the
    day after a Fed decision it is still the old range while the reverse repo rate (the
    bottom of the range) and the standing repo rate (the top) already show the new one.
    When those two are newer and a quarter point apart, they set the range, and the
    discount window (primary credit, at the top of the range) follows. Without this the
    page measured the new rates against the old range for a day."""
    rg, rr, sr = latest.get("RANGE"), latest.get("RRP"), latest.get("SRF")
    if not rr or not sr or rr.get("v") is None or sr.get("v") is None or abs(sr["v"] - rr["v"] - 0.25) > 0.001:
        return
    d = min(rr["d"], sr["d"])
    if rg and (d <= rg["d"] or (abs(rg["lo"] - rr["v"]) < 0.001 and abs(rg["hi"] - sr["v"]) < 0.001)):
        return

    def put(key, v):
        series[key] = [p for p in series.get(key, []) if p[0] < d] + [[d, v]]

    latest["RANGE"] = {"d": d, "lo": rr["v"], "hi": sr["v"], "src": "repo ops"}
    put("LO", rr["v"])
    put("HI", sr["v"])
    dw = latest.get("DW")
    if dw and dw["d"] < d and abs(dw["v"] - sr["v"]) > 0.001:
        latest["DW"] = {"d": d, "v": sr["v"], "src": "rule"}
        put("DW", sr["v"])
    log(f"  Target range {rr['v']:.2f}-{sr['v']:.2f}% from the repo operations of {d} "
        f"(fed funds still for {rg['d'] if rg else 'no day'}).")


def _hist_add(hist, row, keep_days=800):
    """Today's row into a running [[date, ...]] history: one row a day, oldest dropped."""
    hist = [h for h in (hist or []) if h and h[0] != row[0]] + [row]
    cut = (dt.date.today() - dt.timedelta(days=keep_days)).isoformat()
    return sorted(h for h in hist if h[0] >= cut)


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
    align_range(latest, series)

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

    log("CLO tranches: Janus Henderson holdings …")
    tr = None
    try:
        tr = clo_tranches([tuple(p) for p in series.get("SOFR", [])])
    except Exception as e:
        log(f"  CLO tranches failed: {e}")
    if tr:
        if clo is None:
            clo = {}
        clo["tranches"] = tr
        clo["tr_hist"] = _hist_add((old.get("clo") or {}).get("tr_hist"),
                                   [tr["d"]] + [next((t["spr"] for t in tr["tiers"] if t["k"] == k), None) for k in CLO_ORDER])
    elif old.get("clo") and old["clo"].get("tranches"):
        clo = clo or {}
        clo["tranches"], clo["tr_hist"] = old["clo"]["tranches"], old["clo"].get("tr_hist")
        log("  CLO tranches: kept from the last run.")

    log("Agency MBS: SPMB holdings, MBS ETFs, the Fed's holdings …")
    mbs = None
    try:
        mbs = mbs_market()
    except Exception as e:
        log(f"  MBS failed: {e}")
    old_mbs = old.get("mbs") or {}
    if mbs:
        mbs["hist"] = _hist_add(old_mbs.get("hist"), [mbs["d"], mbs["cc"].get("UMBS30"), mbs["cc"].get("GNMA30"), mbs["cc"].get("UMBS15")])
    elif old_mbs.get("tba"):
        mbs = {k: v for k, v in old_mbs.items() if k not in ("funds", "fed")}
        log("  MBS: kept from the last run.")
    else:
        mbs = {}
    # the ETFs and the Fed's holdings even when the TBA file is missing
    try:
        funds = clo_funds(start, args.years, MBS_ETFS)
        mbs["funds"] = funds or old_mbs.get("funds") or []
    except Exception as e:
        log(f"  MBS ETFs failed: {e}")
        mbs["funds"] = old_mbs.get("funds") or []
    fed = fred("WSHOMCB", start)
    mbs["fed"] = [[d, round(v / 1000, 1)] for d, v in fed] if fed else old_mbs.get("fed") or []
    ust = fred("DGS10", start)                 # what MBS spreads are quoted against
    mbs["ust10"] = [[d, v] for d, v in ust] if ust else old_mbs.get("ust10") or []
    log(f"  Fed MBS holdings: {len(mbs['fed'])} weeks · 10-year Treasury: {len(mbs['ust10'])} days.")
    if not (mbs.get("tba") or mbs.get("funds")):
        mbs = None

    log("Corporate bond ETFs: Yahoo Finance …")
    try:
        corp_funds = clo_funds(start, args.years, CORP_ETFS) or old.get("corp_funds") or []
    except Exception as e:
        log(f"  Corporate bond ETFs failed: {e}")
        corp_funds = old.get("corp_funds") or []
    log("Fund facts: Yahoo Finance …")
    try:
        facts = fund_facts([t for t, _, _ in CLO_ETFS + MBS_ETFS + CORP_ETFS])
    except Exception as e:
        log(f"  Fund facts failed: {e}")
        facts = {}
    fund_info = {**(old.get("fund_info") or {}), **facts}      # keep last run's for any that didn't answer
    log("MBS fund durations: the issuers' own pages …")
    try:
        durs = mbs_durations()
    except Exception as e:
        log(f"  MBS durations failed: {e}")
        durs = {}
    old_fi = old.get("fund_info") or {}
    for sym, _, _ in MBS_ETFS:      # a fund whose page didn't answer keeps last run's duration
        d = durs.get(sym) or {k: v for k, v in (old_fi.get(sym) or {}).items() if k in ("dur", "dur_d", "dur_src", "cvx")}
        if d:
            fund_info[sym] = {**(fund_info.get(sym) or {}), **d}

    sofr = latest.get("SOFR") or latest.get("EFFR")
    extra = {"latest": latest, "series": series, "sofr_avg": avg, "clo": clo, "mbs": mbs,
             "corp_funds": corp_funds, "fund_info": fund_info,
             "source": "Federal Reserve Bank of New York; FRED (St. Louis Fed); Freddie Mac; Yahoo Finance; Janus Henderson; State Street SPDR"}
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
