"""The Fed's balance sheet day by day, for Public > Fed, and the next FOMC decision,
for the countdown in the top bar.

Everything is keyless:

  NY Fed    markets.newyorkfed.org: the Fed's securities (SOMA) each Wednesday by kind
            (bills, notes and bonds, TIPS, FRNs, MBS, CMBS, agency debt); every outright
            operation, Treasury or agency MBS, bought or sold, with the amount; and the
            daily repo (the Standing Repo Facility: the Fed lends cash for a night) and
            overnight reverse repo (the Fed takes cash in for a night). Also the
            effective fed funds rate and the target range.
  Treasury  fiscaldata.treasury.gov: the Daily Treasury Statement's closing balance of
            the Treasury General Account, the government's own account at the Fed.
            Money in it is out of the banking system.
  Fed       federalreserve.gov: the weekly H.4.1 release (total assets, reserve balances,
            the Treasury's account, currency in circulation) and the FOMC calendar; and
            the dot plot of every Summary of Economic Projections since 2021 (Figure 2 of
            the projection tables: each participant's projected rate, anonymous).
  FRED      the long history of total assets (WALCL), reserve balances (WRESBAL) and the
            M2 money supply (M2SL). FRED can time out from CI; the H.4.1 pages fill in
            the weeks it misses, a few per run, and what was saved before is kept.
  Yahoo     30-day fed funds futures (ZQ), for what the market expects at each meeting,
            worked out the way CME's FedWatch does.

Two rows of market_indicators: 'fed_balance' (the page) and 'fomc' (small, for the
countdown that every page shows). No migration beyond migration_indicators.sql.

    python update_fed.py
    python update_fed.py --dry-run --out fed.json     # write the JSON, save nothing

Needs SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY (not for --dry-run).
"""
import argparse
import calendar
import csv
import datetime as dt
import html
import io
import json
import re
import time

import requests

try:
    from common import Supabase, log, now_iso
except ImportError:          # on its own, e.g. --dry-run on a laptop
    Supabase = None

    def log(msg):
        print(msg, flush=True)

    def now_iso():
        return dt.datetime.now(dt.timezone.utc).isoformat()

_UA = "astaroth-terminal/1.0 (+https://github.com)"
_BROWSER = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")
NYFED = "https://markets.newyorkfed.org/api"
FRED_CSV = "https://fred.stlouisfed.org/graph/fredgraph.csv"
DTS = "https://api.fiscaldata.treasury.gov/services/api/fiscal_service/v1/accounting/dts/operating_cash_balance"
H41 = "https://www.federalreserve.gov/releases/h41"
FOMC_CAL = "https://www.federalreserve.gov/monetarypolicy/fomccalendars.htm"
YAHOO = "https://query1.finance.yahoo.com/v8/finance/chart/"
SOMA_COLS = ["bills", "notesbonds", "tips", "frn", "mbs", "cmbs", "agencies"]
MONTH_CODE = "FGHJKMNQUVXZ"   # futures month letters, January to December
MONTHS = {m.lower(): i for i, m in enumerate(calendar.month_name) if m}
MONTHS.update({m.lower(): i for i, m in enumerate(calendar.month_abbr) if m})


def get(url, params=None, tries=3, browser=False, timeout=60):
    last = "no response"
    for attempt in range(tries):
        try:
            r = requests.get(url, params=params, timeout=timeout,
                             headers={"User-Agent": _BROWSER if browser else _UA, "Accept": "*/*"})
            if r.status_code == 200 and r.text.strip():
                return r
            last = f"HTTP {r.status_code}"
            if r.status_code == 404:
                break
        except requests.RequestException as e:
            last = e.__class__.__name__
        time.sleep(2 * (attempt + 1))
    log(f"  {url.split('//')[-1][:90]}: {last}")
    return None


def get_json(url, params=None, tries=3):
    r = get(url, params, tries)
    try:
        return r.json() if r else None
    except ValueError:
        return None


def num(v):
    try:
        x = float(str(v).replace(",", ""))
        return x if x == x else None
    except (TypeError, ValueError):
        return None


# ---------------------------------------------------------------- NY Fed ----
def soma_weekly(since):
    """[[wednesday, bills, notes&bonds, tips, frn, mbs, cmbs, agencies]] in $bn, oldest first."""
    j = get_json(f"{NYFED}/soma/summary.json")
    out = []
    for r in ((j or {}).get("soma") or {}).get("summary") or []:
        d = r.get("asOfDate")
        if not d or d < since:
            continue
        out.append([d] + [round((num(r.get(k)) or 0) / 1e9, 2) for k in SOMA_COLS])
    return sorted(out)


def _chunks(start, end, days):
    s, e = dt.date.fromisoformat(start), dt.date.fromisoformat(end)
    while s <= e:
        c = min(e, s + dt.timedelta(days=days))
        yield s.isoformat(), c.isoformat()
        s = c + dt.timedelta(days=1)


def _tsy_kind(t):
    t = t.lower()
    return "tips" if "tips" in t else "frn" if "frn" in t else "bills" if "bill" in t else "coupons"


def operations(start, end):
    """Every outright purchase and sale, newest first:
    {d, s (settles), k (bills/coupons/tips/frn/mbs), dir (P/S), amt $bn, sub $bn offered, t (its name), rng}."""
    out = []
    for a, b in _chunks(start, end, 180):
        j = get_json(f"{NYFED}/tsy/all/results/summary/search.json", {"startDate": a, "endDate": b})
        for op in ((j or {}).get("treasury") or {}).get("auctions") or []:
            amt = num(op.get("totalParAmtAccepted"))
            if not amt or (op.get("auctionStatus") or "").lower() != "results":
                continue
            t = op.get("operationType") or ""
            rng = " to ".join(x for x in (op.get("maturityRangeStart"), op.get("maturityRangeEnd")) if x)
            out.append({"d": op.get("operationDate"), "s": op.get("settlementDate"), "k": _tsy_kind(t),
                        "dir": "S" if (op.get("operationDirection") == "S" or "sale" in t.lower()) else "P",
                        "amt": round(amt / 1e9, 3), "sub": round((num(op.get("totalParAmtSubmitted")) or 0) / 1e9, 3),
                        "t": t, "rng": rng})
        j = get_json(f"{NYFED}/ambs/all/results/summary/search.json", {"startDate": a, "endDate": b})
        for op in ((j or {}).get("ambs") or {}).get("auctions") or []:
            t = op.get("operationType") or ""
            tl = t.lower()
            if (op.get("auctionStatus") or "").lower() != "results" or not ("purchase" in tl or "sale" in tl):
                continue          # dollar rolls and coupon swaps don't change what it holds
            # a pool sale counts what's still owed on the pools (current face); a TBA trade its par
            amt = num(op.get("totalAcceptedCurrFace")) or num(op.get("totalAmtAcceptedPar")) or num(op.get("totalAcceptedOrigFace"))
            if not amt:
                continue
            sub = num(op.get("totalSubmittedCurrFace")) or num(op.get("totalAmtSubmittedPar")) or num(op.get("totalSubmittedOrigFace")) or 0
            out.append({"d": op.get("operationDate"), "s": op.get("settlementDate"), "k": "mbs",
                        "dir": "S" if (op.get("operationDirection") == "S" or "sale" in tl) else "P",
                        "amt": round(amt / 1e9, 3), "sub": round(sub / 1e9, 3), "t": t, "rng": ""})
        time.sleep(0.4)
    seen, uniq = set(), []
    for o in sorted(out, key=lambda o: (o["d"] or "", o["t"]), reverse=True):
        key = (o["d"], o["t"], o["amt"])
        if key not in seen:
            seen.add(key)
            uniq.append(o)
    return uniq


def repo_daily(start, end):
    """Per day, $bn: {'srf': the Fed's repo (it lends cash), 'rrp': overnight reverse repo (it takes cash)}."""
    srf, rrp = {}, {}
    for a, b in _chunks(start, end, 365):
        j = get_json(f"{NYFED}/rp/results/search.json", {"startDate": a, "endDate": b})
        for op in ((j or {}).get("repo") or {}).get("operations") or []:
            d = op.get("operationDate")
            amt = (num(op.get("totalAmtAccepted")) or 0) / 1e9
            if not d:
                continue
            if "reverse" in (op.get("operationType") or "").lower():
                if (op.get("term") or "").lower() == "overnight":
                    rrp[d] = rrp.get(d, 0) + amt
            else:
                srf[d] = srf.get(d, 0) + amt     # morning and afternoon operations add up
        time.sleep(0.4)
    as_list = lambda m: [[d, round(v, 3)] for d, v in sorted(m.items())]
    return as_list(srf), as_list(rrp)


def effr_and_target(days=120):
    """[(date, effr, target low, target high)] oldest first."""
    end = dt.date.today()
    j = get_json(f"{NYFED}/rates/unsecured/effr/search.json",
                 {"startDate": (end - dt.timedelta(days=days)).isoformat(), "endDate": end.isoformat()})
    out = []
    for r in (j or {}).get("refRates") or []:
        if r.get("percentRate") is None:
            continue
        out.append((r["effectiveDate"], r["percentRate"], num(r.get("targetRateFrom")), num(r.get("targetRateTo"))))
    return sorted(out)


# -------------------------------------------------------------- Treasury ----
def tga_daily(start):
    """[[date, $bn]] the Treasury General Account at the end of each day."""
    out = {}
    page = 1
    while page < 20:
        j = get_json(DTS, {"filter": f"record_date:gte:{start}", "sort": "record_date",
                           "page[size]": 10000, "page[number]": page,
                           "fields": "record_date,account_type,open_today_bal,close_today_bal"})
        rows = (j or {}).get("data") or []
        for r in rows:
            t = (r.get("account_type") or "").lower()
            # from late 2021 the closing balance has its own line (its figure sits in the
            # "opening" column); before that it's the Federal Reserve Account's closing column
            if "closing balance" in t and ("tga" in t or "general account" in t):
                v = num(r.get("open_today_bal")) if num(r.get("close_today_bal")) is None else num(r.get("close_today_bal"))
            elif t.startswith("federal reserve account"):
                v = num(r.get("close_today_bal"))
            else:
                continue
            if v is not None:
                out[r["record_date"]] = round(v / 1000, 2)
        meta = (j or {}).get("meta") or {}
        if not rows or page >= (meta.get("total-pages") or 1):
            break
        page += 1
    return [[d, v] for d, v in sorted(out.items())]


# ------------------------------------------------------------------- FRED ----
def fred(series_id, start):
    """[(date, value)] from FRED's keyless CSV, or [] if it's unreachable."""
    r = get(FRED_CSV, {"id": series_id, "cosd": start}, tries=2, timeout=40)
    if not r or "," not in r.text:
        return []
    out = []
    for row in csv.reader(io.StringIO(r.text)):
        if len(row) >= 2 and row[0][:1].isdigit():
            v = num(row[1])
            if v is not None:
                out.append((row[0], v))
    return out


# ------------------------------------------------------------------ H.4.1 ----
def _h41_text(page):
    t = re.sub(r"(?is)<(script|style)[^>]*>.*?</\1>", " ", page)
    t = html.unescape(re.sub(r"<[^>]+>", " | ", t))
    return re.sub(r"(\|\s*)+", "| ", re.sub(r"\s+", " ", t))


def _h41_row(txt, label, nth=0):
    """The figures on the nth line starting with label, footnote markers dropped."""
    hits = [m.end() for m in re.finditer(re.escape(label) + r"\s*\|", txt)]
    if len(hits) <= nth:
        return []
    toks = [x.strip() for x in txt[hits[nth]:hits[nth] + 400].split("|")]
    vals = []
    for i, x in enumerate(toks):
        if re.search(r"[A-Za-z]", x):
            break
        if x in ("+", "-", ""):
            continue
        if re.fullmatch(r"\(\d+\)", x):
            continue
        if not vals and re.fullmatch(r"\d{1,2}", x) and i + 1 < len(toks) and re.search(r"\d", " ".join(toks[i + 1:i + 3])):
            continue          # a footnote number before the first figure
        v = num(x)
        if v is not None:
            vals.append(v)
    return vals


def h41_parse(page):
    """The week's figures, $bn: Wednesday level unless it says avg."""
    txt = _h41_text(page)
    m = re.search(r"Wednesday \| (\w{3})\w* (\d{1,2}), (\d{4})", txt)
    if not m:
        return None
    d = dt.date(int(m.group(3)), MONTHS[m.group(1).lower()], int(m.group(2))).isoformat()
    out = {"d": d}
    ta = _h41_row(txt, "Total assets")
    if ta:
        out["assets"] = round(ta[0] / 1000, 2)
    rb = _h41_row(txt, "Reserve balances with Federal Reserve Banks")
    if len(rb) >= 4:
        out["res_avg"], out["res"] = round(rb[0] / 1000, 2), round(rb[3] / 1000, 2)
    for key, label in (("tga", "U.S. Treasury, General Account"), ("soma", "Securities held outright"),
                       ("cur", "Currency in circulation")):
        v = _h41_row(txt, label)
        if len(v) >= 4:
            out[key] = round(v[3] / 1000, 2)
    return out if "assets" in out else None


def h41_current():
    r = get(f"{H41}/current/h41.htm", browser=True)
    return h41_parse(r.text) if r else None


def h41_week(wed):
    """An older week from the release archive. It comes out the day after, or around a holiday."""
    w = dt.date.fromisoformat(wed)
    for off in (1, 2, 0, 3):
        r = get(f"{H41}/{(w + dt.timedelta(days=off)).strftime('%Y%m%d')}/", tries=1, browser=True, timeout=40)
        if r:
            p = h41_parse(r.text)
            if p and p["d"] == wed:
                return p
    return None


# ------------------------------------------------------------------- FOMC ----
def fomc_calendar():
    """[{'d1', 'd2' (the decision), 'sep' (with projections)}] for this year and next."""
    r = get(FOMC_CAL, browser=True)
    if not r:
        return []
    page, out = r.text, []
    this = dt.date.today().year
    for y in (this, this + 1):
        i = page.find(f">{y} FOMC Meetings<")
        if i < 0:
            continue
        j = page.find("FOMC Meetings<", i + 30)
        seg = page[i:j if j > 0 else i + 60000]
        for mon, days in re.findall(r'fomc-meeting__month[^>]*>\s*(?:<strong>)?\s*([^<]+?)\s*(?:</strong>)?\s*</div>\s*'
                                    r'<div[^>]*fomc-meeting__date[^>]*>\s*([^<]+?)\s*<', seg, re.S):
            mons = [MONTHS.get(x.strip().lower()[:3]) for x in re.split(r"[/-]", mon)]
            nums = [int(x) for x in re.findall(r"\d+", days)]
            if not mons or not mons[0] or not nums or "unscheduled" in days.lower() or "notation" in days.lower():
                continue
            m1 = mons[0]
            m2 = mons[-1] if len(mons) > 1 and mons[-1] else m1
            if len(nums) == 1:
                nums = nums * 2
            try:
                d1 = dt.date(y, m1, nums[0])
                d2 = dt.date(y + (1 if m2 < m1 else 0), m2, nums[1])
            except ValueError:
                continue
            out.append({"d1": d1.isoformat(), "d2": d2.isoformat(), "sep": "*" in days})
    return sorted(out, key=lambda m: m["d2"])


# ------------------------------------------------------------- dot plot ----
SEP_PAGE = "https://www.federalreserve.gov/monetarypolicy/fomcprojtabl{}.htm"


def sep_dates():
    """The days of every Summary of Economic Projections the calendar links to, oldest first."""
    r = get(FOMC_CAL, browser=True)
    if not r:
        return []
    return sorted({f"{d[:4]}-{d[4:6]}-{d[6:]}" for d in re.findall(r"fomcprojtabl(\d{8})\.htm", r.text)})


def sep_dots(day):
    """The dot plot of one SEP: {'d', 'cols': ['2026', …, 'Longer run'], 'dots': [[[rate, count], …] per column]}.
    From Figure 2 of the projection tables: how many participants put the midpoint of the
    target range at each level, at the end of each year and over the longer run. The dots are
    anonymous; the Fed doesn't say whose is whose."""
    r = get(SEP_PAGE.format(day.replace("-", "")), browser=True)
    if not r:
        return None
    page = r.text
    i = page.find("Figure 2.")
    j = page.find("<table", i) if i >= 0 else -1
    k = page.find("</table>", j) if j >= 0 else -1
    if k < 0:
        log(f"  SEP {day}: no Figure 2 table")
        return None
    tab = page[j:k]
    head = re.search(r"<thead>(.*?)</thead>", tab, re.S)
    cols = [html.unescape(re.sub(r"<[^>]+>", "", c)).strip()
            for c in re.findall(r"<th[^>]*>(.*?)</th>", head.group(1), re.S)][1:] if head else []
    if not cols:
        return None
    dots = [[] for _ in cols]
    for row in re.findall(r"<tr[^>]*>(.*?)</tr>", tab.split("</thead>", 1)[-1], re.S):
        stub = re.search(r"<th[^>]*>(.*?)</th>", row, re.S)
        rate = num(re.sub(r"<[^>]+>", "", stub.group(1))) if stub else None
        if rate is None:
            continue
        cells = re.findall(r"<td[^>]*>(.*?)</td>", row, re.S)
        for c, cell in enumerate(cells[:len(cols)]):
            n = num(html.unescape(re.sub(r"<[^>]+>", "", cell)).strip())
            if n:
                dots[c].append([rate, int(n)])
    dots = [sorted(d, reverse=True) for d in dots]
    if not any(dots):
        return None
    return {"d": day, "cols": cols, "dots": dots}


def dot_plots(old, keep=24):
    """Every SEP's dot plot, newest first. Ones saved before are kept; only new ones are fetched."""
    have = {p["d"]: p for p in (old or []) if p and p.get("d") and p.get("dots")}
    for day in sep_dates()[-keep:]:
        if day in have or day > dt.date.today().isoformat():
            continue
        p = sep_dots(day)
        if p:
            have[day] = p
            log(f"  SEP {day}: {sum(n for _, n in p['dots'][0])} participants, columns {', '.join(p['cols'])}")
        time.sleep(0.5)
    return sorted(have.values(), key=lambda p: p["d"], reverse=True)[:keep]


def zq_price(month_date):
    """The last price of the fed funds future for that month, or None."""
    sym = f"ZQ{MONTH_CODE[month_date.month - 1]}{month_date.year % 100:02d}.CBT"
    r = get(YAHOO + sym, {"range": "5d", "interval": "1d"}, tries=2, browser=True, timeout=30)
    try:
        meta = r.json()["chart"]["result"][0]["meta"] if r else None
    except (ValueError, KeyError, IndexError, TypeError):
        meta = None
    p = meta and num(meta.get("regularMarketPrice"))
    return (sym, p) if p and 80 < p < 101 else (sym, None)


def _add_month(d, n=1):
    y, m = divmod(d.month - 1 + n, 12)
    return dt.date(d.year + y, m + 1, 1)


def expectations(meetings, effr, lo, hi, today):
    """For each coming meeting: the rate futures price in after it, and the odds of each
    target range at the next one. FedWatch's method: a month's future settles on the
    average rate that month, so the part after the meeting gives the new rate."""
    coming = [m for m in meetings if m["d2"] >= today.isoformat()][:8]
    if not coming or effr is None:
        return [], {}
    months = {}
    for m in coming:
        d = dt.date.fromisoformat(m["d2"])
        for k in (d.replace(day=1), _add_month(d)):
            if k not in months:
                months[k] = zq_price(k)
                time.sleep(0.3)
    meet_months = {dt.date.fromisoformat(m["d2"]).replace(day=1) for m in coming}
    prices = {k: v[1] for k, v in months.items()}
    out, pre = [], effr
    for m in coming:
        d = dt.date.fromisoformat(m["d2"])
        mo, nxt = d.replace(day=1), _add_month(d)
        n = calendar.monthrange(d.year, d.month)[1]
        before, after = d.day, n - d.day        # the new rate starts the day after the decision
        post = None
        if after / n < .25 and prices.get(nxt) and nxt not in meet_months:
            post = 100 - prices[nxt]           # late in the month: the next month is all at the new rate
        elif prices.get(mo) and after > 0:
            post = ((100 - prices[mo]) * n - pre * before) / after
        if post is None:
            break
        out.append({"d": m["d2"], "rate": round(post, 3), "chg": round(post - effr, 3), "step": round(post - pre, 3)})
        pre = post
    odds = {}
    if out and lo is not None and hi is not None:
        # moves from today's range, in quarter points, at the next meeting
        x = out[0]["chg"] / .25
        k = int(x // 1)
        frac = x - k
        for steps, p in ((k, 1 - frac), (k + 1, frac)):
            if p >= .005:
                odds[str(steps)] = round(p, 3)
    futs = {v[0]: v[1] for v in months.values() if v[1]}
    return out, {"odds": odds, "futures": futs}


def last_decision(meetings, rates):
    """The latest meeting the target range is known on both sides of."""
    past = [m for m in meetings if m["d2"] < dt.date.today().isoformat()]
    for m in reversed(past):
        before = [r for r in rates if r[0] <= m["d2"]]
        after = [r for r in rates if r[0] > m["d2"]]
        if before and after and before[-1][2] is not None and after[0][2] is not None:
            return {"d": m["d2"], "from": [before[-1][2], before[-1][3]], "to": [after[0][2], after[0][3]]}
    return None


# --------------------------------------------------------------- saving ----
def previous(db, name):
    try:
        r = db.s.get(f"{db.url}/market_indicators", params={"name": f"eq.{name}", "select": "extra"}, timeout=30)
        rows = r.json() if r.status_code == 200 else []
        return (rows[0].get("extra") or {}) if rows else {}
    except (requests.RequestException, ValueError, AttributeError):
        return {}


def merge_series(old, new):
    m = {d: v for d, v in (old or [])}
    m.update({d: v for d, v in (new or [])})
    return [[d, v] for d, v in sorted(m.items())]


def save(db, row):
    r = db.s.post(f"{db.url}/market_indicators?on_conflict=name", json=[row], timeout=90,
                  headers={"Prefer": "resolution=merge-duplicates,return=minimal"})
    if r.status_code >= 300:
        if "market_indicators" in r.text and ("does not exist" in r.text or "schema cache" in r.text):
            raise SystemExit("The market_indicators table isn't there yet. Run supabase/migration_indicators.sql once.")
        raise SystemExit(f"Saving {row['name']} failed ({r.status_code}): {r.text[:300]}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--since", default="2020-01-01", help="first day of the daily series")
    ap.add_argument("--weekly-since", default="2007-01-01", help="first week of the holdings and total assets")
    ap.add_argument("--ops-days", type=int, default=730, help="days of purchases and sales to keep")
    ap.add_argument("--backfill", type=int, default=12, help="H.4.1 weeks to fetch when FRED misses them")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--out", help="also write the two rows here as JSON")
    a = ap.parse_args()

    today = dt.date.today()
    db = None if a.dry_run or Supabase is None else Supabase()
    prev = previous(db, "fed_balance") if db else {}
    if a.out and not db:
        try:
            prev = json.load(open(a.out)).get("fed_balance", {})
        except (OSError, ValueError):
            prev = {}

    log("SOMA holdings…")
    soma = soma_weekly(a.weekly_since) or (prev.get("soma") or {}).get("rows") or []
    log(f"  {len(soma)} weeks")
    log("Purchases and sales…")
    ops = operations((today - dt.timedelta(days=a.ops_days)).isoformat(), today.isoformat())
    if not ops:
        ops = prev.get("ops") or []
    log(f"  {len(ops)} operations")
    log("Repo and reverse repo…")
    srf, rrp = repo_daily(a.since, today.isoformat())
    srf, rrp = merge_series(prev.get("srf"), srf), merge_series(prev.get("rrp"), rrp)
    log(f"  {len(srf)} days repo, {len(rrp)} days reverse repo")
    log("Treasury General Account…")
    tga = merge_series(prev.get("tga"), tga_daily(a.since))
    log(f"  {len(tga)} days")

    log("Total assets, reserves and M2 (FRED)…")
    assets = merge_series(prev.get("assets"), [[d, round(v / 1000, 2)] for d, v in fred("WALCL", a.weekly_since)])
    reserves = merge_series(prev.get("reserves"), [[d, round(v / 1000, 2)] for d, v in fred("WRESBAL", a.weekly_since)])
    m2 = merge_series(prev.get("m2"), [[d, round(v, 1)] for d, v in fred("M2SL", "2000-01-01")])
    log(f"  {len(assets)} weeks of assets, {len(reserves)} of reserves, {len(m2)} months of M2")

    log("H.4.1…")
    h41 = h41_current() or prev.get("h41")
    weeks = {d for d, _ in assets}
    if h41:
        assets = merge_series(assets, [[h41["d"], h41["assets"]]])
        if h41.get("res_avg") is not None:
            reserves = merge_series(reserves, [[h41["d"], h41["res_avg"]]])
        weeks.add(h41["d"])
        # weeks FRED didn't give, newest first, a few per run
        missing, w = [], dt.date.fromisoformat(h41["d"])
        while len(missing) < a.backfill and w.isoformat() >= max(a.since, "2020-01-01"):
            w -= dt.timedelta(days=7)
            if w.isoformat() not in weeks:
                missing.append(w.isoformat())
        for wed in missing:
            p = h41_week(wed)
            if p:
                assets = merge_series(assets, [[p["d"], p["assets"]]])
                if p.get("res_avg") is not None:
                    reserves = merge_series(reserves, [[p["d"], p["res_avg"]]])
            time.sleep(0.5)
        if missing:
            log(f"  filled {sum(1 for d in missing if d in {x for x, _ in assets})} of {len(missing)} missing weeks from the archive")
        log(f"  week of {h41['d']}: total assets ${h41['assets']:,.0f}bn")

    log("FOMC calendar and futures…")
    meetings = fomc_calendar() or (prev.get("fomc_meetings") or [])
    rates = effr_and_target()
    effr = rates[-1][1] if rates else None
    lo, hi = (rates[-1][2], rates[-1][3]) if rates else (None, None)
    exp, extra_fut = expectations(meetings, effr, lo, hi, today)
    fomc = {"meetings": meetings, "effr": effr, "effr_d": rates[-1][0] if rates else None,
            "target": [lo, hi], "exp": exp, "odds": extra_fut.get("odds", {}), "futures": extra_fut.get("futures", {}),
            "last": last_decision(meetings, rates), "at": now_iso(),
            "source": "Federal Reserve Board (FOMC calendar); Federal Reserve Bank of New York (EFFR); CME 30-day fed funds futures via Yahoo Finance"}
    nxt = next((m for m in meetings if m["d2"] >= today.isoformat()), None)
    log(f"  {len(meetings)} meetings, next {nxt and nxt['d2']}, odds {fomc['odds']}")

    log("Dot plots (Summary of Economic Projections)…")
    prev_fomc = previous(db, "fomc") if db else {}
    if a.out and not db:
        try:
            prev_fomc = json.load(open(a.out)).get("fomc", {})
        except (OSError, ValueError):
            prev_fomc = {}
    fomc["dots"] = dot_plots(prev_fomc.get("dots"))
    fomc["source"] += "; Federal Reserve Board (Summary of Economic Projections, Figure 2)"
    log(f"  {len(fomc['dots'])} releases, newest {fomc['dots'][0]['d'] if fomc['dots'] else None}")

    latest = assets[-1] if assets else None
    fed = {"soma": {"cols": SOMA_COLS, "rows": soma}, "ops": ops, "srf": srf, "rrp": rrp, "tga": tga,
           "assets": assets, "reserves": reserves, "m2": m2, "h41": h41, "fomc_meetings": meetings,
           "source": "Federal Reserve Bank of New York (SOMA, operations, repo); U.S. Treasury Daily Treasury Statement; "
                     "Federal Reserve Board H.4.1; FRED (St. Louis Fed)"}
    rows = [
        {"name": "fed_balance", "score": latest[1] if latest else None, "rating": "Total assets $bn",
         "as_of": (max(x for x in [latest and latest[0], tga and tga[-1][0], rrp and rrp[-1][0]] if x)) + "T12:00:00Z",
         "extra": fed, "updated_at": now_iso()},
        {"name": "fomc", "score": effr, "rating": f"{lo}-{hi}" if lo is not None else None,
         "as_of": (fomc["effr_d"] or today.isoformat()) + "T12:00:00Z", "extra": fomc, "updated_at": now_iso()},
    ]
    if a.out:
        with open(a.out, "w") as f:
            json.dump({"fed_balance": fed, "fomc": fomc}, f, separators=(",", ":"))
        log(f"Wrote {a.out}")
    if db:
        for row in rows:
            save(db, row)
        log(f"Saved the Fed's balance sheet (total assets ${latest[1]:,.0f}bn on {latest[0]}) and the FOMC odds." if latest
            else "Saved the Fed rows.")


if __name__ == "__main__":
    main()
