"""Consumer debt under Public: how much US households owe, how much of it is late,
what they expect, and what the banks lending it see.

Everything is keyless:

  NY Fed    newyorkfed.org/microeconomics/hhdc: the Quarterly Report on Household Debt and
            Credit (a sample of Equifax credit reports): balances by kind of loan, the share
            90 or more days late, the share that newly became late, by age and by state, and
            new foreclosures and bankruptcies.
  NY Fed    the yearly file with every state, out each February for the end of the year
            before: the share 90 or more days late and the dollars owed a person, for
            cards, cars, student loans and mortgages.
  NY Fed    the Survey of Consumer Expectations, monthly: the chance people give themselves
            of missing a minimum debt payment in the next three months, by age and income;
            the chance of losing their job; and whether credit will get harder to get.
  FRED      the Federal Reserve's figures from the banks: delinquency and charge-off rates on
            card and consumer loans, the senior loan officer survey (are banks tightening?),
            card, car and personal loan rates, and debt payments as a share of income.

Saved as one row of market_indicators (name 'consumer_credit'), so the only setup is
migration_indicators.sql, which Fear & Greed already uses. A part that doesn't come back
keeps what was saved last time.

    python update_consumer.py
    python update_consumer.py --dry      # print what would be saved, save nothing

Needs SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY (not with --dry).
"""
import argparse
import datetime as dt
import io
import json
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from concurrent.futures import ThreadPoolExecutor
from xml.etree import ElementTree as ET

_PLAIN = "data-reader/1.0 (+https://github.com)"      # FRED leaves clients posing as a browser, or giving no link, hanging
_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
       "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")
NYFED = "https://www.newyorkfed.org"
HHDC = NYFED + "/microeconomics/hhdc"
HHDC_FILE = NYFED + "/medialibrary/interactives/householdcredit/data/xls/hhd_c_report_{y}q{q}.xlsx"
AREA_FILE = NYFED + "/medialibrary/interactives/householdcredit/data/xls/area_report_by_year.xlsx"
SCE_FILE = NYFED + "/medialibrary/interactives/sce/sce/downloads/data/frbny-sce-data.xlsx"
FRED_CSV = "https://fred.stlouisfed.org/graph/fredgraph.csv?id="

# the report's names for each kind of loan → ours
KIND = {"mortgage": "mort", "he revolving": "heloc", "heloc": "heloc", "auto loan": "auto", "auto": "auto", "auto loans": "auto",
        "credit card": "card", "cc": "card", "student loan": "stud", "student loans": "stud", "other": "oth", "total": "all", "all": "all"}
KINDS = ["mort", "heloc", "auto", "card", "stud", "oth", "all"]
# the yearly state file: our name → its sheet of dollars owed a person; the same with _delinq is the share 90 or more days late
AREA = {"card": "creditcard", "auto": "auto", "stud": "studentloan", "mort": "mortgage"}
STATES = ("AK AL AR AZ CA CO CT DC DE FL GA HI IA ID IL IN KS KY LA MA MD ME MI MN MO MS MT NC ND NE NH NJ NM NV NY OH OK OR PA RI "
          "SC SD TN TX UT VA VT WA WI WV WY").split()
# FRED series: our name → (its id, how often, first year kept)
FRED = {
    "co_card": ("CORCCACBS", "q", 1991), "dq_card": ("DRCCLACBS", "q", 1991), "dq_cons": ("DRCLACBS", "q", 1991), "co_cons": ("CORCACBS", "q", 1991),
    "std_card": ("DRTSCLCC", "s", 1996), "std_oth": ("STDSOTHCONS", "s", 2011), "std_auto": ("STDSAUTO", "s", 2011),
    "apr_card": ("TERMCBCCALLNS", "m", 1994), "apr_auto": ("TERMCBAUTO48NS", "m", 1994), "apr_pers": ("TERMCBPER24NS", "m", 1994),
    "dsr": ("TDSP", "q", 1991),
}


def log(msg):
    print(msg, file=sys.stderr, flush=True)     # stdout stays clean for --dry


def get(url, tries=3, timeout=60, ua=_UA):
    last = "no response"
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": ua, "Accept": "*/*"})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read()
        except urllib.error.HTTPError as e:
            last = f"HTTP {e.code}"
            if e.code in (403, 404):
                break
        except (OSError, ValueError) as e:
            last = type(e).__name__
        time.sleep(3 * (i + 1))
    log(f"  {url.split('//')[-1][:100]}: {last}")
    return None


def num(v):
    try:
        f = float(v)
        return f if f == f else None
    except (TypeError, ValueError):
        return None


def rnd(v, d=2):
    v = num(v)
    return None if v is None else round(v, d)


# ------------------------------------------------------------ reading .xlsx --
_N = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
_R = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id"


class Book:
    """Just enough of an .xlsx reader: each sheet as rows of numbers and text."""

    def __init__(self, raw):
        self.z = zipfile.ZipFile(io.BytesIO(raw))
        self.text = []
        if "xl/sharedStrings.xml" in self.z.namelist():
            for si in ET.fromstring(self.z.read("xl/sharedStrings.xml")).iter(_N + "si"):
                self.text.append("".join(t.text or "" for t in si.iter(_N + "t")))
        rel = {r.get("Id"): r.get("Target") for r in ET.fromstring(self.z.read("xl/_rels/workbook.xml.rels"))}
        self.sheets = {s.get("name"): rel[s.get(_R)] for s in ET.fromstring(self.z.read("xl/workbook.xml")).iter(_N + "sheet")}

    def rows(self, name):
        p = self.sheets[name].lstrip("/")
        out = []
        for r in ET.fromstring(self.z.read(p if p.startswith("xl/") else "xl/" + p)).iter(_N + "row"):
            row = []
            for c in r.iter(_N + "c"):
                i = 0
                for ch in c.get("r") or "":
                    if not ch.isalpha():
                        break
                    i = i * 26 + ord(ch.upper()) - 64
                while len(row) < i:
                    row.append(None)
                v, t = c.find(_N + "v"), c.get("t")
                if t == "inlineStr":
                    row[i - 1] = "".join(x.text or "" for x in c.iter(_N + "t"))
                elif v is not None and v.text is not None:
                    row[i - 1] = self.text[int(v.text)] if t == "s" else num(v.text) if num(v.text) is not None else v.text
            if any(x not in (None, "") for x in row):
                out.append(row)
        return out


def quarter(v):
    """'26:Q3', or the date the report sometimes has there instead → '2026-09-30'."""
    m = re.match(r"\s*(\d\d):Q([1-4])", str(v or ""))
    if m:
        y, q = int(m.group(1)), int(m.group(2))
        y += 1900 if y > 90 else 2000
    elif isinstance(v, float) and 30000 < v < 80000:
        d = dt.date(1899, 12, 30) + dt.timedelta(days=int(v))
        y, q = d.year, (d.month + 2) // 3
    else:
        return None
    return f"{y}-{('03-31', '06-30', '09-30', '12-31')[q - 1]}"


def table(rows):
    """A sheet's column names, and {quarter: its values by column}."""
    first = next((i for i, r in enumerate(rows) if quarter(r[0] if r else None)), None)
    if not first:
        return [], {}
    head = [str(x).strip().lower() if x not in (None, "") else None for x in rows[first - 1]]
    head[0] = None
    out = {}
    for r in rows[first:]:
        q = quarter(r[0])
        if q:
            out[q] = {h: num(r[i]) for i, h in enumerate(head) if h and i < len(r) and num(r[i]) is not None}
    return [h for h in head if h], out


# ------------------------------------------------------- the household report --
def report_url():
    """The newest report's spreadsheet, as its page links it; failing that, by its usual name."""
    page = get(HHDC)
    hits = re.findall(r"hhd_c_report_(\d{4})q([1-4])\.xlsx", (page or b"").decode("utf-8", "replace"), re.I)
    out = [HHDC_FILE.format(y=y, q=q) for y, q in sorted(set(hits), reverse=True)[:1]]
    d = dt.date.today()
    y, q = d.year, (d.month + 2) // 3
    for _ in range(3):
        q -= 1
        if not q:
            y, q = y - 1, 4
        u = HHDC_FILE.format(y=y, q=q)
        if u not in out:
            out.append(u)
    return out


def household():
    raw = None
    for u in report_url():
        raw = get(u)
        if raw and raw[:2] == b"PK":
            log(f"Household debt report: {u.rsplit('/', 1)[-1]}")
            break
    if not raw or raw[:2] != b"PK":
        return None
    b = Book(raw)
    # by its title: the page numbers move when the report gains or loses a chart
    sheets = {}
    for n in b.sheets:
        if "data" in n.lower():
            rows = b.rows(n)
            if rows:
                t = next((str(x) for x in rows[0] if x), "")
                sheets[" ".join(t.replace("*", " ").lower().split())] = rows

    def find(start):
        return next((r for t, r in sheets.items() if t.startswith(start)), None)

    def by_kind(start, d):
        _, T = table(find(start) or [])
        return {q: {KIND[h]: round(v, d) for h, v in row.items() if h in KIND} for q, row in T.items()}

    bal, late = by_kind("total debt balance and its composition", 4), by_kind("percent of balance 90+ days delinquent by loan type", 2)
    flow, early = by_kind("new seriously delinquent", 2), by_kind("new delinquent", 2)
    _, bk = table(find("number of consumers with new foreclosures") or [])
    qs = sorted(q for q in bal if q in late)
    if len(qs) < 60 or any(k not in bal[qs[-1]] or k not in late[qs[-1]] for k in KINDS):
        log("  The report doesn't look like it used to.")
        return None
    col = lambda T, k: [T.get(q, {}).get(k) for q in qs]
    out = {"q": qs, **{n: {k: col(T, k) for k in KINDS} for n, T in (("bal", bal), ("late", late), ("flow", flow), ("early", early))},
           "fc": [rnd(bk.get(q, {}).get("foreclosure"), 1) for q in qs], "bk": [rnd(bk.get(q, {}).get("bankruptcy"), 1) for q in qs]}

    # newly 90+ days late by age: now, a year ago and before the pandemic
    ages = {}
    for k, start in (("all", "transition into serious delinquency (90+) by age"), ("card", "transition into serious delinquency (90+) for credit cards"),
                     ("auto", "transition into serious delinquency (90+) for auto"), ("stud", "transition into serious delinquency (90+) for student"),
                     ("mort", "transition into serious delinquency (90+) for mortgages")):
        cols, T = table(find(start) or [])
        cols = [c for c in cols if re.match(r"\d\d", c)]
        if cols and qs[-1] in T:
            yr = f"{int(qs[-1][:4]) - 1}{qs[-1][4:]}"
            ages[k] = {"g": cols, "v": [[rnd(T.get(q, {}).get(c)) for c in cols] for q in (qs[-1], yr, "2019-12-31")]}
    out["age"] = ages

    # the share 90+ days late in the states the report covers
    rows = find("percent of balance 90+ days late by state") or []
    hi = next((i for i, r in enumerate(rows) if len(r) > 1 and quarter(r[1])), None)
    if hi is not None:
        at = {quarter(x): i for i, x in enumerate(rows[hi]) if quarter(x)}
        a, z = at.get(qs[-1]), at.get(f"{int(qs[-1][:4]) - 1}{qs[-1][4:]}")
        if a is not None:
            cell = lambda r, i: rnd(r[i]) if i is not None and i < len(r) else None
            out["st"] = {str(r[0]).strip(): [cell(r, a), cell(r, z)] for r in rows[hi + 1:]
                         if r and re.fullmatch(r"[A-Z]{2}|ALL", str(r[0] or "").strip()) and cell(r, a) is not None}
    return out


# ------------------------------------------------------ every state, once a year --
def area_url():
    """The yearly state file under its usual name; failing that, as the report's pages link it."""
    yield AREA_FILE
    for page in (HHDC, HHDC + "/background.html"):
        for u in re.findall(r"""href=["']([^"']*area_report[^"']*\.xlsx)""", (get(page) or b"").decode("utf-8", "replace"), re.I):
            u = urllib.parse.urljoin(page, u)
            if u != AREA_FILE and u.startswith(NYFED + "/"):
                yield u


def states():
    """The newest year in it, 'US' and the states, and for each kind of debt four lists in that
    order: the share 90+ days late, the same a year before, dollars owed a person, a year before."""
    raw = next((r for r in map(get, area_url()) if r and r[:2] == b"PK"), None)
    if not raw:
        return None
    b = Book(raw)

    def sheet(name):
        rows = b.rows(name)
        i = next((i for i, r in enumerate(rows) if str(r[0] or "").strip().lower() == "state"), None)
        if i is None:
            return {}, {}
        at = {str(h or "").strip(): j for j, h in enumerate(rows[i])}
        return ({int(h[3:]): j for h, j in at.items() if re.fullmatch(r"Q4_\d{4}", h)},
                {"US" if str(r[0]).strip() == "allUS" else str(r[0]).strip(): r for r in rows[i + 1:] if r[0]})

    late = {k: sheet(n + "_delinq") for k, n in AREA.items()}
    owed = {k: sheet(n) for k, n in AREA.items()}
    years = set.intersection(*(set(at) for T in (late, owed) for at, _ in T.values()))
    y, names = max(years, default=0), ["US"] + STATES
    out = {"y": y, "s": names}
    for k in AREA:
        out[k] = []
        for (at, row), d in ((late[k], 2), (owed[k], 0)):
            for yr in (y, y - 1):
                i = at.get(yr)
                v = [num(row[s][i]) if i is not None and s in row and i < len(row[s]) else None for s in names]
                out[k].append([None if x is None else round(x, d) if d else int(round(x)) for x in v])
    # every state there, shares in percent and debts in dollars — or better last year's than wrong ones
    if any(None in v for k in AREA for v in out[k]) or not all(1 < x < 60 for x in out["card"][0]) or not all(x > 1000 for x in out["mort"][2]):
        log("  The yearly state file doesn't look like it used to.")
        return None
    return out


# ------------------------------------------------- the survey of expectations --
def expectations():
    raw = get(SCE_FILE)
    if not raw or raw[:2] != b"PK":
        return None
    b = Book(raw)

    def sheet(name):
        rows = b.rows(name) if name in b.sheets else []
        i = next((i for i, r in enumerate(rows) if r and isinstance(r[0], float) and 201300 < r[0] < 210000), None)
        if not i:
            return [], {}
        return rows[i - 1], {f"{int(r[0]) // 100}-{int(r[0]) % 100:02d}-01": r[1:] for r in rows[i:] if r and isinstance(r[0], float)}

    _, miss = sheet("Delinquency expectations")
    if len(miss) < 24:
        log("  The expectations survey doesn't look like it used to.")
        return None
    ms = sorted(miss)
    out = {"m": ms, "miss": [rnd(miss[m][0]) for m in ms]}
    last, yr = ms[-1], f"{int(ms[-1][:4]) - 1}{ms[-1][4:]}"
    head, dem = sheet("Delinquency expectations Demo")
    if last in dem:
        cell = lambda m, i: rnd(dem[m][i]) if m in dem and i < len(dem[m]) else None
        out["dem"] = {str(h).strip(): [cell(last, i), cell(yr, i)] for i, h in enumerate(head[1:]) if h}
    # "much harder" and "somewhat harder" a year from now: columns 6 and 7, after the five about the past year
    head, cr = sheet("Credit availability")
    if len(head) >= 11 and "harder" in str(head[6]).lower() and "harder" in str(head[7]).lower():
        out["hard"] = [rnd(cr[m][5] + cr[m][6]) if m in cr and len(cr[m]) > 6 and num(cr[m][5]) is not None and num(cr[m][6]) is not None else None for m in ms]
    head, job = sheet("Job separation expectation")
    i = next((i for i, h in enumerate(head[1:]) if "losing" in str(h).lower()), None)
    if i is not None:
        out["job"] = [rnd(job[m][i]) if m in job and i < len(job[m]) else None for m in ms]
    return out


# ------------------------------------------------------------- the banks' side --
def fred(sid, freq, since):
    raw = get(FRED_CSV + sid, timeout=20, ua=_PLAIN)
    if not raw or b"observation_date" not in raw[:40]:
        return None
    out = []
    for line in raw.decode("utf-8", "replace").splitlines()[1:]:
        d, _, v = line.partition(",")
        v = num(v)
        if v is None or not re.fullmatch(r"\d{4}-\d\d-\d\d", d) or int(d[:4]) < since:
            continue
        if freq == "q":      # FRED dates a quarter by its first day; these are for its end
            d = quarter(f"{d[2:4]}:Q{(int(d[5:7]) + 2) // 3}")
        out.append([d, round(v, 2)])
    return out or None


def previous(db):
    try:
        r = db.s.get(f"{db.url}/market_indicators", params={"name": "eq.consumer_credit", "select": "extra"}, timeout=30)
        rows = r.json() if r.status_code == 200 else []
        return (rows[0].get("extra") or {}) if rows else {}
    except Exception as e:      # noqa: BLE001 — without the last run's figures it just saves what came in
        log(f"  Couldn't read the last run: {type(e).__name__}")
        return {}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry", action="store_true", help="print the result instead of saving it")
    args = ap.parse_args()

    db, old = None, {}
    if not args.dry:
        from common import Supabase
        db = Supabase()
        old = previous(db)

    parts = {}
    for name, fn in (("hh", household), ("sce", expectations), ("area", states)):
        try:
            parts[name] = fn()
        except (KeyError, IndexError, TypeError, ValueError, zipfile.BadZipFile, ET.ParseError) as e:
            log(f"  {name}: couldn't read it ({type(e).__name__}: {e})")
            parts[name] = None
    banks = {}
    with ThreadPoolExecutor(4) as pool:
        came = dict(zip(FRED, pool.map(lambda a: fred(*a), FRED.values())))
    for k in FRED:
        got = came[k] or (old.get("banks") or {}).get(k)
        if got:
            banks[k] = got
    fresh = parts["hh"] or parts["sce"]
    hh, sce = parts["hh"] or old.get("hh"), parts["sce"] or old.get("sce")
    area = max((a for a in (parts["area"], old.get("area")) if a), key=lambda a: a["y"], default=None)      # never back a year
    if not hh:
        raise SystemExit("The household debt report didn't come back — leaving the stored figures in place.")
    if not fresh:
        log("Neither New York Fed file came back: keeping their last figures.")
    log(f"Household debt to {hh['q'][-1]}, expectations to {sce['m'][-1] if sce else 'nothing'}, {len(banks)} of {len(FRED)} bank series.")
    log(f"States at the end of {area['y']}{'' if area is parts['area'] else ' (from the last run)'}: {len(area['s']) - 1} of them." if area else "No state figures yet.")

    extra = {"at": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%MZ"), "hh": hh, "sce": sce, "area": area, "banks": banks,
             "source": "New York Fed Consumer Credit Panel/Equifax; Survey of Consumer Expectations, New York Fed; Federal Reserve Board via FRED"}
    if args.dry:
        print(json.dumps(extra, separators=(",", ":")))
        return
    row = {"name": "consumer_credit", "score": hh["late"]["all"][-1], "rating": hh["q"][-1], "as_of": hh["q"][-1] + "T12:00:00Z",
           "extra": extra, "updated_at": dt.datetime.now(dt.timezone.utc).isoformat()}
    r = db.s.post(f"{db.url}/market_indicators?on_conflict=name", json=[row], timeout=60,
                  headers={"Prefer": "resolution=merge-duplicates,return=minimal"})
    if r.status_code >= 300:
        if "market_indicators" in r.text and ("does not exist" in r.text or "schema cache" in r.text):
            raise SystemExit("The market_indicators table isn't there yet. Run supabase/migration_indicators.sql once.")
        raise SystemExit(f"Saving consumer debt failed ({r.status_code}): {r.text[:300]}")
    log("Saved consumer debt.")


if __name__ == "__main__":
    main()
