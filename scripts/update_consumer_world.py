"""Consumer debt outside the US, for the country picker under Public > Consumer debt.

What households in Switzerland, the UK, Canada, Germany, France, Italy, Spain, the
Netherlands and Brazil owe by kind of debt, how much of it goes bad, what new loans cost,
who falls behind and what households expect. And for some forty countries: household debt
against the size of the economy, and debt payments against income.

Everything is official and keyless:

  Switzerland   Swiss National Bank (data.snb.ch): household loans, published mortgage rates,
                consumer sentiment. Federal Statistical Office: late payments by group, payment
                orders by canton, bankruptcies (found through opendata.swiss).
  UK            Bank of England (iadb): lending, write-offs, quoted rates; its mortgage lenders'
                return (MLAR). Insolvency Service: insolvencies by month, by age and by region.
  Canada        Statistics Canada (table 36-10-0639): household credit. Bank of Canada (valet):
                arrears by kind of loan, rates, lending conditions, survey of expectations.
  Euro area     European Central Bank, through DBnomics, which republishes it (the ECB's own server is
                slow and is only the fallback): loans, rates, bad loans, bank lending survey.
                Eurostat: people behind on payments, consumer survey.
  Brazil        Banco Central do Brasil (sgs): loans, late loans, rates, debt payments.
  Everywhere    Bank for International Settlements: household debt as a share of GDP, debt
                payments as a share of income.

Saved as one row of market_indicators (name 'consumer_world'), next to update_consumer.py's
row for the US. A part that doesn't come back keeps what was saved last time.

    python update_consumer_world.py
    python update_consumer_world.py --dry      # print what would be saved, save nothing

Needs SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY (not with --dry).
"""
import argparse
import csv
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

_UA = "data-reader/1.0 (+https://github.com)"
SINCE = "2003-01"      # the US report starts in 2003 too

SNB = "https://data.snb.ch/api/cube/{}/data/csv/en{}"
ODS = "https://ckan.opendata.swiss/api/3/action/package_search?rows=20&fq=organization:bundesamt-fur-statistik-bfs&q="
PX = "https://www.pxweb.bfs.admin.ch/api/v1/de/px-x-0102010000_101/px-x-0102010000_101.px"
BOE = ("https://www.bankofengland.co.uk/boeapps/database/_iadb-fromshowcolumns.asp?csv.x=yes&Datefrom=01/Jan/{}&Dateto=now"
       "&SeriesCodes={}&CSVF=TN&UsingCodes=Y&VPD=Y&VFD=N")
MLAR = "https://www.bankofengland.co.uk/-/media/boe/files/statistics/mortgage-lenders-and-administrators/mlar-longrun-summary.xlsx"
GOVUK = "https://www.gov.uk/api/content"
STATCAN = "https://www150.statcan.gc.ca/t1/wds/rest/getDataFromCubePidCoordAndLatestNPeriods"
VALET = "https://www.bankofcanada.ca/valet/observations/group/{}/json?start_date={}"
DBN = "https://api.db.nomics.world/v22/series?observations=1&limit=1000&series_ids={}"
ECB = "https://data-api.ecb.europa.eu/service/data/{}?format=csvdata"
EUROSTAT = "https://ec.europa.eu/eurostat/api/dissemination/statistics/1.0/data/{}?format=JSON&lang=EN&{}"
SGS = "https://api.bcb.gov.br/dados/serie/bcdata.sgs.{}/dados?formato=json&dataInicial=01/01/{}"
BIS = "https://data.bis.org/static/bulk/{}_csv_flat.zip"

EURO = {"DE": "Germany", "FR": "France", "IT": "Italy", "ES": "Spain", "NL": "Netherlands"}


def log(msg):
    print(msg, file=sys.stderr, flush=True)     # stdout stays clean for --dry


def get(url, data=None, tries=3, timeout=60):
    last = "no response"
    for i in range(tries):
        try:
            head = {"User-Agent": _UA, "Accept": "*/*"}
            if data is not None:
                head["Content-Type"] = "application/json"
            with urllib.request.urlopen(urllib.request.Request(url, data=data, headers=head), timeout=timeout) as r:
                return r.read()
        except urllib.error.HTTPError as e:
            last = f"HTTP {e.code}"
            if e.code in (400, 401, 403, 404):
                break
        except (OSError, ValueError) as e:
            last = type(e).__name__
        time.sleep(2 * (i + 1))
    log(f"  {url.split('//')[-1][:110]}: {last}")
    return None


def get_json(url, data=None, **kw):
    raw = get(url, data, **kw)
    if raw is None:
        return None
    try:
        return json.loads(raw)
    except ValueError:
        log(f"  {url.split('//')[-1][:110]}: not JSON")
        return None


def num(v):
    try:
        f = float(str(v).replace(",", "."))
        return f if f == f else None
    except (TypeError, ValueError):
        return None


def rnd(v, d=2):
    v = num(v)
    return None if v is None else round(v, d)


def back(ym, months):
    y, m = int(ym[:4]), int(ym[5:7]) - 1 - months
    return f"{y + m // 12:04d}-{m % 12 + 1:02d}"


# ---------------------------------------------------------------- shaping ----
def block(kinds, since=SINCE, d=2, need=None):
    """{'kind': {'YYYY-MM': value}} → {'t': [months], 'k': {'kind': [values]}}: the ends of the quarters,
    the newest month and the same month a year before (years, for yearly figures)."""
    kinds = {k: {t: v for t, v in s.items() if v is not None and t >= since[:len(t)]} for k, s in kinds.items() if s}
    kinds = {k: s for k, s in kinds.items() if s}
    if not kinds or (need and need not in kinds):
        return None
    every = sorted({t for s in kinds.values() for t in s})
    if len(every[-1]) > 4:
        ends = {max(s) for s in kinds.values()}
        keep = ends | {back(t, 12) for t in ends}
        every = [t for t in every if t in keep or int(t[5:7]) % 3 == 0]
    return {"t": every, "k": {k: [rnd(s.get(t), d) for t in every] for k, s in kinds.items()}}


def total(*parts):
    """the sum of several series, for the months every one of them has"""
    parts = [p for p in parts if p]
    if not parts:
        return {}
    return {t: sum(p[t] for p in parts) for t in set.intersection(*(set(p) for p in parts))}


def less(whole, *parts):
    return {t: v - sum(p.get(t, 0) for p in parts) for t, v in (whole or {}).items() if all(t in p for p in parts)}


def yearly(s, breaks=()):
    """the change over twelve months in %, left out where the series was counted differently in between"""
    return {t: (v / s[back(t, 12)] - 1) * 100 for t, v in (s or {}).items() if s.get(back(t, 12)) and not any(back(t, 12) < b <= t for b in breaks)}


def quarters(s):
    """monthly counts added up to quarters, whole ones only"""
    return {t: s[t] + s[back(t, 1)] + s[back(t, 2)] for t in s or {} if t[5:7] in ("03", "06", "09", "12") and back(t, 1) in s and back(t, 2) in s}


def growth(kinds):
    return block({k: yearly(s) for k, s in kinds.items() if s}, d=1)


def scale(s, by):
    return {t: v * by for t, v in (s or {}).items() if v is not None}


# ------------------------------------------------------------ reading .xlsx --
_N = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
_R = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id"


def sheets(raw):
    """Just enough of an .xlsx reader: {sheet: [rows of cells]}, blanks as None, rows and columns from 0."""
    z = zipfile.ZipFile(io.BytesIO(raw))
    text = []
    if "xl/sharedStrings.xml" in z.namelist():
        text = ["".join(t.text or "" for t in si.iter(_N + "t")) for si in ET.fromstring(z.read("xl/sharedStrings.xml")).iter(_N + "si")]
    rel = {r.get("Id"): r.get("Target").lstrip("/") for r in ET.fromstring(z.read("xl/_rels/workbook.xml.rels"))}
    out = {}
    for s in ET.fromstring(z.read("xl/workbook.xml")).iter(_N + "sheet"):
        p, rows = rel[s.get(_R)], []
        for r in ET.fromstring(z.read(p if p.startswith("xl/") else "xl/" + p)).iter(_N + "row"):
            while len(rows) < int(r.get("r") or len(rows) + 1) - 1:
                rows.append([])
            row = []
            for c in r.iter(_N + "c"):
                i = 0
                for ch in re.match(r"[A-Z]*", c.get("r") or "").group():
                    i = i * 26 + ord(ch) - 64
                while len(row) < i:
                    row.append(None)
                v, t = c.find(_N + "v"), c.get("t")
                if t == "inlineStr":
                    row[i - 1] = "".join(x.text or "" for x in c.iter(_N + "t"))
                elif v is not None and v.text is not None:
                    row[i - 1] = text[int(v.text)] if t == "s" else num(v.text) if num(v.text) is not None else v.text
            rows.append(row)
        out[s.get("name")] = rows
    return out


def cell(rows, r, c):
    return rows[r][c] if 0 <= r < len(rows) and 0 <= c < len(rows[r]) else None


def label(row):
    return re.sub(r"\s+", " ", str(row[0]).replace("\xa0", " ")).strip() if row and row[0] is not None else ""


# ------------------------------------------------------------- Switzerland ----
def snb(cube, query=""):
    """{the codes joined by '.': {'YYYY-MM': value}}"""
    raw, out = get(SNB.format(cube, query)), {}
    if raw is None:
        return out
    on = False
    for row in csv.reader(io.StringIO(raw.decode("utf-8-sig")), delimiter=";"):
        if row and row[0] == "Date":
            on = True
        elif on and len(row) > 2 and num(row[-1]) is not None:
            t = row[0]
            if "-Q" in t:
                t = f"{t[:4]}-{int(t[-1]) * 3:02d}"
            out.setdefault(".".join(row[1:-1]), {})[t] = num(row[-1])
    return out


def ods_file(query, title):
    """the newest table of the Federal Statistical Office with this German title"""
    d = get_json(ODS + urllib.parse.quote_plus(query))
    best = None
    for p in ((d or {}).get("result") or {}).get("results", []):
        t = p.get("title")
        t = t.get("de") if isinstance(t, dict) else t
        if (t or "").strip().lower() == title.lower():
            u = [r.get("download_url") or r.get("url") or "" for r in p.get("resources", [])]
            u = [x for x in u if x.endswith("/master")]
            if u and (best is None or str(p.get("issued")) > best[0]):
                best = (str(p.get("issued")), u[0])
    raw = get(best[1]) if best else None
    return sheets(raw) if raw else None


# the office's tables come in German, French or Italian, whichever was uploaded last
CANTON = {"ZH": "zürich|zurich|zurigo", "BE": "bern|berne|berna", "LU": "luzern|lucerne|lucerna", "UR": "uri", "SZ": "schwyz|schwytz|svitto",
          "OW": "obwalden|obwald|obvaldo", "NW": "nidwalden|nidwald|nidvaldo", "GL": "glarus|glaris|glarona", "ZG": "zug|zoug|zugo",
          "FR": "freiburg|fribourg|friburgo", "SO": "solothurn|soleure|soletta", "BS": "basel-stadt|bâle-ville|basilea città|basilea-città",
          "BL": "basel-landschaft|bâle-campagne|basilea campagna|basilea-campagna", "SH": "schaffhausen|schaffhouse|sciaffusa",
          "AR": r"appenzell a\.? ?rh\.?|appenzell ausserrhoden|appenzell rhodes-extérieures|appenzello esterno",
          "AI": r"appenzell i\.? ?rh\.?|appenzell innerrhoden|appenzell rhodes-intérieures|appenzello interno",
          "SG": r"st\. ?gallen|saint-gall|st-gall|san gallo", "GR": "graubünden|grisons|grigioni", "AG": "aargau|argovie|argovia",
          "TG": "thurgau|thurgovie|turgovia", "TI": "tessin|ticino", "VD": "waadt|vaud", "VS": "wallis|valais|vallese",
          "NE": "neuenburg|neuchâtel", "GE": "genf|genève|ginevra", "JU": "jura|giura"}
# residents at the end of 2025, for the day the population table doesn't answer
PEOPLE = {"ZH": 1632918, "BE": 1076127, "LU": 441500, "UR": 38581, "SZ": 170072, "OW": 39879, "NW": 45664, "GL": 42451, "ZG": 135018, "FR": 350918,
          "SO": 291583, "BS": 204157, "BL": 303872, "SH": 90087, "AR": 57221, "AI": 16890, "SG": 544040, "GR": 207400, "AG": 743768, "TG": 302806, "TI": 359783,
          "VD": 863650, "VS": 376113, "NE": 180365, "GE": 537084, "JU": 75178}


def canton_of(name):
    n = re.sub(r"\s*\d*\)$", "", name.strip()).strip().lower()
    return next((k for k, v in CANTON.items() if re.fullmatch(v, n)), None)


def people():
    """permanent residents by canton, the newest year"""
    meta = get_json(PX)
    if not meta:
        return {}
    code = {v["code"]: v for v in meta["variables"]}
    place = next(k for k in code if k.startswith("Kanton"))
    year = max(code["Jahr"]["values"])
    total_of = {k: v["values"][0] for k, v in code.items() if k not in ("Jahr", place)}      # the first of each is the total
    q = {"query": [{"code": "Jahr", "selection": {"filter": "item", "values": [year]}},
                   {"code": place, "selection": {"filter": "item", "values": [v for v in code[place]["values"] if v in CANTON]}}]
         + [{"code": k, "selection": {"filter": "item", "values": [v]}} for k, v in total_of.items()], "response": {"format": "json-stat2"}}
    d = get_json(PX, json.dumps(q).encode())
    if not d:
        return {}
    ids = d["dimension"][place]["category"]["index"]
    ids = sorted(ids, key=ids.get) if isinstance(ids, dict) else ids
    return {k: v for k, v in zip(ids, d["value"]) if v}


def swiss_late(books):
    """the share of people whose household fell behind, by kind of bill and by group"""
    years = sorted(y for y in books if re.fullmatch(r"\d{4}", y))[-12:]
    cols = {"all": 1, "two": 3, "home": 9, "bills": 15, "loans": 21, "health": 35, "tax": 41}
    whole = r"population totale|gesamtbevölkerung|gesamte bevölkerung|bevölkerung insgesamt|popolazione totale"
    kinds, got = {k: {} for k in cols}, {}
    for y in years:
        rows = books[y]
        r = next((i for i, x in enumerate(rows) if re.match(whole, label(x).lower())), None)
        if r is None:
            continue
        got[y] = (rows, r)
        for k, c in cols.items():
            kinds[k][y] = num(cell(rows, r, c))
    if not got:
        return None
    last = max(got)
    was = str(int(last) - 1)

    def row(rows, pat, nth=0):
        hit = [i for i, x in enumerate(rows) if re.search(pat, label(x).lower())]
        return hit[nth] if len(hit) > nth else None

    # (our key, how the row is called in French, German or Italian, which of the matches)
    want = {
        "age": [("18-24", r"^18.24\b", 0), ("25-49", r"^25.49\b", 0), ("50-64", r"^50.64\b", 0), ("65-74", r"^65.74\b", 0), ("75+", r"^75\b", 0)],
        "home": [("Single parents", r"^ménages monoparentaux$|alleinerzieh|einelternhaush|^famiglie monoparentali$|^economie domestiche monoparentali$", 0),
                 ("Living alone, under 65", r"^(personnes seules|alleinlebende|einzelpersonen|persone sole).*65", 0),
                 ("Couples with children", r"^(couples avec enfants|paare mit kind|coppie con figli)", 0),
                 ("Couples, no children", r"^(couples sans enfants|paare ohne kind|coppie senza figli)", 0),
                 ("Living alone, 65+", r"^(personnes seules|alleinlebende|einzelpersonen|persone sole).*65", 1)],
        "own": [("Rent their home", r"^(locataire|mieter|locatari|inquilin)", 0), ("Own their home", r"^(propriétaire|eigentümer|proprietari)", 0)],
        "inc": [("Lowest fifth", r"\(1(er|re|\.|°|º)?.{0,3}quintil", 0), ("Second fifth", r"\(2(e|\.|°|º)?.{0,3}quintil", 0), ("Middle fifth", r"\(3(e|\.|°|º)?.{0,3}quintil", 0),
                ("Fourth fifth", r"\(4(e|\.|°|º)?.{0,3}quintil", 0), ("Highest fifth", r"\(5(e|\.|°|º)?.{0,3}quintil", 0)],
        "area": [("French-speaking", r"^(suisse romande|französische schweiz|westschweiz|svizzera francese)", 0), ("Italian-speaking", r"^(suisse italienne|italienische schweiz|svizzera italiana)", 0),
                 ("German-speaking", r"^(suisse alémanique|deutsche|deutschsprachige|svizzera tedesca)", 0)]}
    who = {}
    for g, items in want.items():
        rows_out = []
        for name, pat, nth in items:
            now = row(got[last][0], pat, nth)
            if now is None:
                continue
            old = row(got[was][0], pat, nth) if was in got else None
            v = rnd(cell(got[last][0], now, 1), 1)
            if v is not None:
                rows_out.append([name, v, rnd(cell(got[was][0], old, 1), 1) if old is not None else None])
        if rows_out:
            who[g] = rows_out
    return {"late": block(kinds, "2000", 1, "all"), "who": {"y": last, "g": who}}


def switzerland():
    with ThreadPoolExecutor(6) as pool:
        f = {k: pool.submit(snb, c) for k, c in (("owe", "frsekgevehupq"), ("rate", "zikrepro"), ("say", "concon"))}
        bank = pool.submit(snb, "bakredsekbm", "?dimSel=D0(AV1),D1(T0),D2(F),D3(AA)&fromDate=2002-01")      # every loan by banks to households, monthly
        late = pool.submit(ods_file, "Zahlungsrückstände", "Zahlungsrückstände, nach verschiedenen soziodemografischen Merkmalen")
        orders = pool.submit(ods_file, "Zahlungsbefehle", "Zahlungsbefehle nach Kanton")
        bust = pool.submit(ods_file, "Konkursverfahren", "Konkursverfahren")
        cases = pool.submit(ods_file, "Betreibungsverfahren", "Betreibungsverfahren")
        folk = pool.submit(people)
        owe, rate, say = (f[k].result() for k in ("owe", "rate", "say"))
        bank = next(iter(bank.result().values()), {})
        late, orders, bust, cases, folk = (x.result() for x in (late, orders, bust, cases, folk))
    out = {"cur": "CHF"}
    m, k, o = (scale(owe.get(c), .001) for c in ("HYP", "KON", "UKR"))
    out["bal"] = block({"mort": m, "cons": k, "oth": o, "all": total(m, k, o)}, need="all") if m else None
    # In the first half of 2026 about CHF 15bn of mortgages were moved to other loans and more consumer loans came in, so the kinds have no
    # growth across that seam. The whole didn't change with it: its growth comes from the banks' monthly figures.
    seam = ("2026-03", "2026-06")
    out["grow"] = block({"all": yearly(bank), "mort": yearly(m, seam), "cons": yearly(k, seam), "oth": yearly(o, seam)}, d=1, need="all")
    # the middle one of the rates the banks publish
    out["rate"] = block({"mort": rate.get("05Q.50"), "fix10": rate.get("05Q.10"), "saron": rate.get("05Q.SARJ03")}, "2008-01", need="mort")
    out["say"] = block({"fin": say.get("EL"), "job": say.get("SA"), "mood": say.get("NIK")}, d=1, need="fin")
    if late:
        out.update(swiss_late(late) or {})
    if orders:
        rows = next(iter(orders.values()))
        head = next(i for i, x in enumerate(rows) if sum(1 for v in x if num(v) and 1990 < num(v) < 2100) > 3)
        years = {int(num(v)): c for c, v in enumerate(rows[head]) if num(v) and 1990 < num(v) < 2100}
        y = max(years)
        n, all_of = {}, {}
        for x in rows[head + 1:]:
            name = canton_of(label(x))
            if name and num(cell([x], 0, years[y])):
                n[name] = [num(cell([x], 0, years[z])) if z in years else None for z in (y, y - 1)]
            elif re.match(r"(total|totale)\b", label(x).lower()):
                all_of = {str(z): rnd((num(cell([x], 0, c)) or 0) / 1e6, 3) for z, c in years.items()}
        folk = folk or PEOPLE
        if len(n) == 26 and all(c in folk for c in n):
            every = sum(folk[c] for c in n)
            out["map"] = {"y": str(y), "v": {c: [rnd(a / folk[c] * 100, 1), rnd(b / folk[c] * 100, 1) if b else None] for c, (a, b) in n.items()},
                          "all": [rnd(sum(a for a, _ in n.values()) / every * 100, 1), rnd(sum(b or 0 for _, b in n.values()) / every * 100, 1)]}
        out["bust"] = {"orders": all_of}
    if bust:
        rows = next(iter(bust.values()))
        head = next(i for i, x in enumerate(rows) if sum(1 for v in x if num(v) and 1990 < num(v) < 2100) > 3)
        at = next((x for x in rows if "191" in label(x)), None)      # article 191: a private person asking for it
        if at:
            out.setdefault("bust", {})["pers"] = {str(int(num(v))): num(at[c]) for c, v in enumerate(rows[head]) if num(v) and c < len(at) and num(at[c]) is not None}
    out["bust"] = block(out.get("bust") or {}, "2010", 3)
    if cases:
        rows = next(iter(cases.values()))
        val = [num(cell([x], 0, 1)) for x in rows if num(cell([x], 0, 1)) is not None]
        head = next((num(v) for x in rows[:5] for v in x[1:] if num(v) and 1990 < num(v) < 2100), None)
        find = lambda pat: next((num(cell([x], 0, 1)) for x in rows if re.search(pat, label(x).lower())), None)
        wages = find(r"einkommenspfänd|saisies de revenus|pignoramenti di reddito")
        firms = find(r"juristische|personnes? morales?|person[ae] giuridic")
        lost = find(r"gesamte verluste|pertes totales|totale di tutte le perdite|total der verluste|gesamtverlust")
        if val and head:
            out["cases"] = {"y": str(int(head)), "n": val[1] if val[0] == head else val[0], "wages": wages, "firms": firms, "lost": rnd((lost or 0) / 1e9, 2) or None}
    return out


# ---------------------------------------------------------------------- UK ----
MON = {m: i + 1 for i, m in enumerate("Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split())}


def boe(codes, since=2002):
    raw = get(BOE.format(since, ",".join(codes)))
    rows = list(csv.reader(io.StringIO(raw.decode("utf-8-sig")))) if raw else []
    out = {c: {} for c in codes}
    if len(rows) < 2 or rows[0][0] != "DATE":
        return out
    for r in rows[1:]:
        if len(r) < 2 or not r[0].strip():
            continue
        day, mon, year = r[0].split()
        for c, v in zip(rows[0][1:], r[1:]):
            if num(v) is not None and c in out:
                out[c][f"{year}-{MON[mon[:3]]:02d}"] = num(v)
    return out


def written_off(lost, owed):
    """twelve months of write-offs against what was owed on average"""
    out, q = {}, sorted(lost)
    for i in range(3, len(q)):
        four = q[i - 3:i + 1]
        if back(four[-1], 9) != four[0]:
            continue
        o = [owed[t] for t in four if t in owed]
        if len(o) == 4:
            out[q[i]] = sum(lost[t] for t in four) / (sum(o) / 4) * 100
    return out


def govuk_files(path):
    d = get_json(GOVUK + path) or {}
    return [(a.get("title") or "", a.get("url") or "") for a in (d.get("details") or {}).get("attachments", [])]


def uk_groups():
    """insolvencies per 10,000 adults, by region and by age, for the last two years"""
    y = dt.date.today().year
    for year in (y - 1, y - 2):
        files = govuk_files(f"/government/statistics/individual-insolvencies-by-location-age-and-gender-england-and-wales-{year}")
        loc = next((u for t, u in files if u.endswith(".xlsx") and "by Location, England" in t), None)
        age = next((u for t, u in files if u.endswith(".xlsx") and "by Age and Gender" in t and "Location" not in t), None)
        if loc and age:
            break
    else:
        return {}
    raws = [get(loc), get(age)]
    if not all(raws):
        return {}
    L, A = (sheets(r) for r in raws)
    rows, out = L["Table_1b"], {"y": str(year)}
    head = next(i for i, x in enumerate(rows) if x and x[0] == "Code")
    col = {str(v).split(".")[0]: c for c, v in enumerate(rows[head]) if v is not None}
    now, was = col[str(year)], col[str(year - 1)]
    code = {"E12000001": "NE", "E12000002": "NW", "E12000003": "YH", "E12000004": "EM", "E12000005": "WM", "E12000006": "EE",
            "E12000007": "LDN", "E12000008": "SE", "E12000009": "SW", "W92000004": "WAL", "K04000001": "all"}
    v = {code[x[0]]: [rnd(x[now], 1), rnd(x[was], 1)] for x in rows[head + 1:] if x and x[0] in code}
    out["all"], out["v"] = v.pop("all", None), v
    rows = A["Table_1b"]
    head = next(i for i, x in enumerate(rows) if x and x[0] == "Code")
    names = [str(x) for x in rows[head]]
    ages = [c for c, n in enumerate(names) if re.match(r"\d\d", n)]
    by = {str(x[3]).split(".")[0]: x for x in rows[head + 1:] if x and x[0] == "K04000001"}
    a, b = by.get(str(year)), by.get(str(year - 1)) or []
    out["age"] = [[names[c], rnd(a[c], 1), rnd(cell([b], 0, c), 1)] for c in ages] if a else None
    return out


def uk_insolvency():
    d = get_json(GOVUK + "/government/collections/individual-insolvency-statistics-releases") or {}
    docs = [x["base_path"] for x in (d.get("links") or {}).get("documents", []) if re.search(r"/individual-insolvenc(ies|y-statistics)-[a-z]+-\d{4}$", x.get("base_path", ""))]
    full = "january february march april may june july august september october november december".split()
    when = lambda p: (int(p[-4:]), full.index(p.split("-")[-2])) if p.split("-")[-2] in full else (0, 0)
    for path in sorted(docs, key=when, reverse=True)[:2]:
        u = next((u for t, u in govuk_files(path) if u.endswith(".csv") and t.lower().startswith("long-run")), None)
        raw = get(u) if u else None
        if raw:
            break
    else:
        return None
    s = {"ind": {}, "bk": {}, "dro": {}, "iva": {}, "breath": {}}
    name = {"ind": "EW_total_individuals_SA", "bk": "EW_bankruptcy_SA", "dro": "EW_DRO_SA", "iva": "EW_IVA_SA", "breath": "EW_total_breathing_space_NSA"}
    rate = None
    for r in csv.DictReader(io.StringIO(raw.decode("utf-8-sig"))):
        t = r["period"][:7]
        for k, c in name.items():
            v = num(r.get(c))
            if v is not None:
                s[k][t] = v / 1000
        rate = num(r.get("EW_individual_rate_per_10000")) or rate
    out = block({k: quarters(v) for k, v in s.items()}, d=2, need="ind")
    if out:
        last = max(s["ind"])
        out["now"] = {"t": last, **{k: [rnd(v.get(last), 3), rnd(v.get(back(last, 12)), 3)] for k, v in s.items() if last in v}}
        out["rate"] = rnd(rate, 1)
    return out


def uk():
    owe = ["LPMVTXK", "LPMBI2O", "LPMVZRJ"]
    off = ["RPQTFHD", "RPQTFHE", "RPQTFHF", "RPQTFHG"]
    cost = ["IUMBV34", "IUMCCTL", "IUMHPTL", "IUMODTL", "IUMBV42"]
    with ThreadPoolExecutor(6) as pool:
        a, b, c = (pool.submit(boe, x) for x in (owe, off, cost))
        groups, ins, mlar = pool.submit(uk_groups), pool.submit(uk_insolvency), pool.submit(get, MLAR)
        a, b, c, groups, ins, mlar = (x.result() for x in (a, b, c, groups, ins, mlar))
    m, cons, card = (scale(a[k], .001) for k in owe)
    rest = less(cons, card)
    every = total(m, cons)
    owed = {"mort": m, "card": card, "cons": rest, "all": every}
    out = {"cur": "GBP", "bal": block(owed, need="all") if every else None, "grow": growth(owed)}
    lost = {k: scale(b[x], .001) for k, x in (("mort", "RPQTFHD"), ("card", "RPQTFHE"), ("cons", "RPQTFHF"), ("all", "RPQTFHG"))}
    out["late"] = block({k: written_off(lost[k], o) for k, o in (("mort", m), ("card", card), ("cons", rest), ("all", every))}, need="card")
    out["rate"] = block({"mort": c["IUMBV34"], "card": c["IUMCCTL"], "cons": c["IUMHPTL"], "od": c["IUMODTL"], "fix5": c["IUMBV42"]}, need="card")
    if mlar:
        rows = sheets(mlar)["Summary 3"]
        head = next(i for i, x in enumerate(rows) if sum(1 for v in x if str(v) in ("Q1", "Q2", "Q3", "Q4")) > 8)
        line = next(x for x in rows if any(str(v).startswith("Balances as per cent") for v in x if v))
        y, s = None, {}
        for c_, q in enumerate(rows[head]):
            v = num(cell(rows, head - 1, c_))
            y = int(v) if v and 1990 < v < 2100 else y
            if y and str(q) in ("Q1", "Q2", "Q3", "Q4") and num(cell([line], 0, c_)) is not None:
                s[f"{y}-{int(q[1]) * 3:02d}"] = num(line[c_])
        out["arr"] = block({"mort": s})
    out["map"] = {k: groups[k] for k in ("y", "v", "all")} if groups.get("v") else None
    out["who"] = {"y": groups["y"], "g": {"age": groups["age"]}} if groups.get("age") else None
    out["bust"] = ins
    return out


# ------------------------------------------------------------------ Canada ----
def statcan(items):
    ask = [{"productId": 36100639, "coordinate": f"1.1.{i}.0.0.0.0.0.0.0", "latestN": 290} for i in items.values()]
    d = get_json(STATCAN, json.dumps(ask).encode()) or []
    by = {}
    for x in d:
        o = x.get("object") if x.get("status") == "SUCCESS" else None
        if o:
            by[int(o["coordinate"].split(".")[2])] = {p["refPer"][:7]: p["value"] / 1000 for p in o["vectorDataPoint"] if p.get("value") is not None}
    return {k: by.get(i, {}) for k, i in items.items()}


def valet(group, since="2003-01-01"):
    d = get_json(VALET.format(group, since)) or {}
    out = {}
    for o in d.get("observations", []):
        for k, v in o.items():
            if k != "d" and num((v or {}).get("v")) is not None:
                out.setdefault(k, {})[o["d"][:7]] = num(v["v"])
    return out


def four(s, skip=0):
    """the average of four quarters: groups of a survey jump around from one to the next"""
    q = sorted(s)
    q = q[len(q) - 4 - skip:len(q) - skip] if len(q) >= 4 + skip else []
    return rnd(sum(s[t] for t in q) / 4, 1) if q else None


def canada():
    with ThreadPoolExecutor(8) as pool:
        owe = pool.submit(statcan, {"all": 33, "mort": 17, "heloc": 41, "card": 4, "auto": 44, "loc": 6})
        v = {k: pool.submit(valet, g) for k, g in (("late", "FVI_HOUSEHOLD_CREDIT_PERFORMANCE"), ("cost", "A4_RATES_CONSUMER"), ("mrate", "A4_RATES_MORTGAGES"),
                                                   ("strict", "slos_household_lending"), ("miss", "CES_C14_DEMOGRAPHICS"), ("job", "CES_C4"), ("card", "FVI_HOUSEHOLD"))}
        owe = owe.result()
        v = {k: x.result() for k, x in v.items()}
    parts = [owe[k] for k in ("mort", "heloc", "card", "auto", "loc")]
    owe["oth"] = less(owe["all"], *parts)
    out = {"cur": "CAD", "bal": block(owe, need="all") if all(parts) and owe["all"] else None, "grow": growth(owe)}
    q = v["late"]
    # quarters come dated by their first month; the balance they belong to is the end of it
    end = lambda s: {back(t, -2) if t[5:7] in ("01", "04", "07", "10") else t: x for t, x in (s or {}).items()}
    out["late"] = block({"all": end(q.get("FVI_FIN_STRESS")), "mort": end(q.get("FVI_LOANS_ARR_MTG")), "heloc": end(q.get("FVI_LOANS_ARR_HELOC")), "card": end(q.get("FVI_LOANS_ARR_CC")),
                         "auto": end(q.get("FVI_LOANS_ARR_AUTO")), "loc": end(q.get("FVI_LOANS_ARR_LOC")), "oth": end(q.get("FVI_LOANS_ARR_INSTALL"))}, need="card")
    r, m = v["cost"], v["mrate"]
    out["rate"] = block({"mort": m.get("V122667781"), "heloc": r.get("V122667806"), "card": r.get("V122667812"), "auto": r.get("V122667805"), "loc": r.get("V122667807"),
                         "oth": r.get("V122667804")}, need="card")
    out["strict"] = block({"mort": end(v["strict"].get("SLOS_ML_LEND")), "cons": end(v["strict"].get("SLOS_NML_LEND"))}, d=1)
    s = v["miss"]
    out["say"] = block({"miss": end(s.get("CES_C14_MISS_DEBT")), "job": end(v["job"].get("CES_C4_LOSE_JOB"))}, need="miss")
    grp = {"age": [("18-24", "CES_C14A_MISS_DEBT_Y"), ("25-54", "CES_C14A_MISS_DEBT_P"), ("55+", "CES_C14A_MISS_DEBT_S")],
           "inc": [("Under $40k", "CES_C14C_MISS_DEBT_L"), ("$40-100k", "CES_C14C_MISS_DEBT_M"), ("Over $100k", "CES_C14C_MISS_DEBT_H")],
           "own": [("Rent their home", "CES_C14G_MISS_DEBT_R"), ("Own their home", "CES_C14G_MISS_DEBT_OH")],
           "area": [("Saskatchewan", "CES_C14E_MISS_DEBT_SK"), ("Alberta", "CES_C14E_MISS_DEBT_AB"), ("Ontario", "CES_C14E_MISS_DEBT_ON"), ("Manitoba", "CES_C14E_MISS_DEBT_MB"),
                    ("Atlantic provinces", "CES_C14E_MISS_DEBT_AT"), ("Quebec", "CES_C14E_MISS_DEBT_QC"), ("British Columbia", "CES_C14E_MISS_DEBT_BC")]}
    g = {k: [[n, four(s.get(c, {})), four(s.get(c, {}), 4)] for n, c in L if four(s.get(c, {})) is not None] for k, L in grp.items()}
    if any(g.values()):
        out["who"] = {"y": max(end(s["CES_C14_MISS_DEBT"])), "g": {k: x for k, x in g.items() if x}}
    c = v["card"]
    out["use"] = block({"util": end(c.get("FVI_CC_AVG_UTILIZATION_RATE_ALLBORROWERS")), "full": end(c.get("FVI_CC_UTILIZATION_RATE_ABOVE80_ALLBORROWERS")),
                        "late30": end(c.get("FVI_CC_DLQ_RATE_30DAYPLUS_ALLBORROWERS"))}, need="util")
    return out


# --------------------------------------------------------------- euro area ----
def month_of(p):
    return p if len(p) == 7 and "Q" not in p else f"{p[:4]}-{int(p[-1]) * 3:02d}"


def ecb(keys):
    """{key: {'YYYY-MM': value}} for many series at once"""
    out, keys = {}, list(keys)
    for i in range(0, len(keys), 20):
        some = keys[i:i + 20]
        d = get_json(DBN.format(",".join("ECB/" + k for k in some)), timeout=60)
        for s in ((d or {}).get("series") or {}).get("docs", []):
            out[f"{s['dataset_code']}/{s['series_code']}"] = {month_of(p): num(v) for p, v in zip(s["period"], s["value"]) if num(v) is not None}
        time.sleep(1)
    if not out:      # the same from the ECB itself, one by one: only what the page can't do without
        for k in keys:
            if k.startswith(("BSI", "SUP")) and ".SII." not in k:
                raw = get(ECB.format(k), tries=1, timeout=45)
                for r in csv.DictReader(io.StringIO(raw.decode("utf-8-sig"))) if raw else []:
                    if num(r.get("OBS_VALUE")) is not None:
                        out.setdefault(k, {})[month_of(r["TIME_PERIOD"])] = num(r["OBS_VALUE"])
    return out


def euro_keys(c):
    k = {}
    for kind, item in (("mort", "A22"), ("cons", "A21"), ("oth", "A23")):
        k["bal", kind] = f"BSI/M.{c}.N.A.{item}.A.1.U2.2250.Z01.E"
    for kind, item in (("all", "A20"), ("mort", "A22"), ("cons", "A21"), ("oth", "A23")):
        k["grow", kind] = f"BSI/M.{c}.N.A.{item}.A.I.U2.2250.Z01.A"
    for kind, item in (("all", "I7005"), ("mort", "I7006"), ("cons", "I7007")):
        k["late", kind] = f"SUP/Q.{c}.W0.S14.{item}._T.ALL._Z._Z._Z.PCT.C"
        k["late2", kind] = f"SUP/Q.{c}.W0.S14.{item}._T.SII._Z._Z._Z.PCT.C"
    k["rate", "mort"] = f"MIR/M.{c}.B.A2C.AM.R.A.2250.EUR.N"
    k["rate", "cons"] = f"MIR/M.{c}.B.A2B.A.R.A.2250.EUR.N"
    k["rate2", "cons"] = f"MIR/M.{c}.B.A2N.AM.R.A.2250.EUR.N"      # consumer and other loans together, where that's all there is
    k["rate", "oth"] = f"MIR/M.{c}.B.A2D.A.R.A.2250.EUR.N"
    k["rate", "od"] = f"MIR/M.{c}.B.A2Z1.A.R.A.2250.EUR.N"
    k["rate", "card"] = f"MIR/M.{c}.B.A2Z3.A.R.A.2250.EUR.N"
    k["strict", "mort"] = f"BLS/Q.{c}.ALL.Z.H.H.B3.ST.S.FNET"
    k["strict", "cons"] = f"BLS/Q.{c}.ALL.Z.H.C.B3.ST.S.FNET"
    return k


def estat(d):
    """a Eurostat answer as a function: f(geo='DE', time='2025', …) → value"""
    ids, size, val = d["id"], d["size"], d["value"]
    idx = {k: d["dimension"][k]["category"]["index"] for k in ids}

    def f(**want):
        p = 0
        for i, n in zip(ids, size):
            k = want.get(i)
            if k is None:
                k = next(iter(idx[i]))
            if k not in idx[i]:
                return None
            p = p * n + idx[i][k]
        return val.get(str(p)) if isinstance(val, dict) else val[p]
    f.idx = idx
    return f


def euro():
    keys = {(c, *k): key for c in EURO for k, key in euro_keys(c).items()}
    geo = "&".join("geo=" + c for c in EURO)
    kinds = {"any": "ilc_mdes05", "home": "ilc_mdes06", "bills": "ilc_mdes07", "loans": "ilc_mdes08"}
    with ThreadPoolExecutor(6) as pool:
        came = pool.submit(ecb, keys.values())
        arr = {k: pool.submit(get_json, EUROSTAT.format(t, geo + "&sinceTimePeriod=2015")) for k, t in kinds.items()}
        mood = pool.submit(get_json, EUROSTAT.format("ei_bsco_m", geo + "&s_adj=SA&sinceTimePeriod=2003-01&indic=BS-FS-NY&indic=BS-UE-NY&indic=BS-CSMCI"))
        came = came.result()
        arr = {k: x.result() for k, x in arr.items()}
        mood = mood.result()
    got = {c: {k[1:]: came.get(key) for k, key in keys.items() if k[0] == c} for c in EURO}
    for g in got.values():      # a country that doesn't publish every bank together: its big ones
        for kind in ("all", "mort", "cons"):
            g["late", kind] = g["late", kind] or g["late2", kind]
        for n in ("rate", "late"):      # series that ended years ago, or that a country fills with zeros
            end = max((max(s) for k, s in g.items() if k[0] == n and s), default="")
            for k, s in list(g.items()):
                if k[0] == n and s and (max(s) < back(end, 14) or not any(s[t] for t in sorted(s)[-12:])):
                    g[k] = None
        g["rate", "cons"] = g["rate", "cons"] or g["rate2", "cons"]
    arr = {k: estat(d) for k, d in arr.items() if d and d.get("value")}
    mood = estat(mood) if mood and mood.get("value") else None
    out = {}
    for c in EURO:
        g = got[c]
        of = lambda n: {k[1]: s for k, s in g.items() if k[0] == n and s}
        bal = {k: scale(s, .001) for k, s in of("bal").items()}
        one = {"cur": "EUR", "bal": block({**bal, "all": total(*bal.values())}, need="all") if len(bal) == 3 else None,
               "grow": block(of("grow"), d=1, need="all"), "late": block(of("late"), need="all"), "rate": block(of("rate"), need="mort"), "strict": block(of("strict"), d=1)}
        if mood:
            times = list(mood.idx["time"])
            one["say"] = block({k: {t: mood(indic=i, geo=c, time=t, s_adj="SA") for t in times} for k, i in (("fin", "BS-FS-NY"), ("job", "BS-UE-NY"), ("mood", "BS-CSMCI"))}, d=1, need="fin")
        a = arr.get("any")
        if a:
            years = [t for t in a.idx["time"] if a(geo=c, time=t, hhcomp="TOTAL", rskpovth="TOTAL") is not None]
            if years:
                y, was = years[-1], str(int(years[-1]) - 1)
                pair = lambda f, **w: [rnd(f(geo=c, time=t, **w), 1) for t in (y, was)]
                home = [("Single parents", "A1_DCH"), ("Living alone, under 65", "A1_LT65"), ("Couples, 3+ children", "A2_DCH_GE3"), ("Couples, 2 children", "A2_DCH2"),
                        ("Couples, no children", "A2_2LT65"), ("Living alone, 65+", "A1_GE65")]
                who = {"home": [[n, *pair(a, hhcomp=h, rskpovth="TOTAL")] for n, h in home],
                       "bill": [[n, *pair(arr[k], hhcomp="TOTAL", rskpovth="TOTAL")] for n, k in (("Power, water or heating", "bills"), ("Rent or mortgage", "home"), ("Loans and instalments", "loans")) if k in arr],
                       "inc": [[n, *pair(a, hhcomp="TOTAL", rskpovth=r)] for n, r in (("Below the poverty line", "B_60"), ("Above it", "A_60"))]}
                who = {k: [r for r in L if r[1] is not None] for k, L in who.items()}
                one["who"] = {"y": y, "g": {k: L for k, L in who.items() if L}, "all": pair(a, hhcomp="TOTAL", rskpovth="TOTAL")}
        out[c] = one
    return out


# ------------------------------------------------------------------ Brazil ----
def sgs(code, since=2007):
    d = get_json(SGS.format(code, since), timeout=40)
    out = {}
    for r in d if isinstance(d, list) else []:
        if num(r.get("valor")) is not None:
            out[f"{r['data'][6:10]}-{r['data'][3:5]}"] = num(r["valor"])
    return out


def brazil():
    want = {"bal": {"all": 20541, "mort": 20612, "card": 20590, "auto": 20581, "wage": 20579, "pers": 20574, "farm": 20609},
            "late": {"all": 21084, "mort": 21151, "card": 21129, "auto": 21121, "wage": 21119, "pers": 21114, "farm": 21148},
            "rate": {"all": 20716, "mort": 20774, "card": 22022, "auto": 20749, "wage": 20747, "pers": 20742, "farm": 20771, "od": 20741},
            "inc": {"pay": 29034, "owe": 29037}}
    with ThreadPoolExecutor(5) as pool:
        got = {(a, k): pool.submit(sgs, c) for a, L in want.items() for k, c in L.items()}
        got = {k: x.result() for k, x in got.items()}
    of = lambda n: {k[1]: s for k, s in got.items() if k[0] == n and s}
    bal = {k: scale(s, .001) for k, s in of("bal").items()}
    if "all" in bal and len(bal) == 7:
        bal["oth"] = less(bal["all"], *(s for k, s in bal.items() if k != "all"))
    return {"cur": "BRL", "bal": block(bal, need="all"), "grow": growth(bal), "late": block(of("late"), need="all"), "rate": block(of("rate"), d=1, need="card"), "inc": block(of("inc"), d=1, need="pay")}


# ------------------------------------------------------------- every country --
def bis(name, pick):
    """{country: {'YYYY-MM': value}} from one of the BIS's bulk files"""
    raw = get(BIS.format(name), timeout=120)
    if raw is None:
        return {}
    z = zipfile.ZipFile(io.BytesIO(raw))
    rows = csv.reader(io.TextIOWrapper(z.open(z.namelist()[0]), encoding="utf-8-sig"))
    head = [h.split(":")[0] for h in next(rows)]
    ix = {h: i for i, h in enumerate(head)}
    out = {}
    for x in rows:
        if not pick(lambda k: x[ix[k]] if k in ix else ""):
            continue
        v, t = num(x[ix["OBS_VALUE"]]), x[ix["TIME_PERIOD"]]
        if v is not None and "Q" in t:
            out.setdefault(x[ix["BORROWERS_CTY"]][:2], {})[f"{t[:4]}-{int(t[-1]) * 3:02d}"] = v
    return out


def side():
    with ThreadPoolExecutor(2) as pool:
        a = pool.submit(bis, "WS_TC", lambda g: g("TC_BORROWERS")[:1] == "H" and g("UNIT_TYPE")[:3] == "770" and g("VALUATION")[:1] == "M" and g("TC_ADJUST")[:1] == "A")
        b = pool.submit(bis, "WS_DSR", lambda g: g("DSR_BORROWERS")[:1] == "H")
        a, b = a.result(), b.result()
    if len(a) < 20:
        return None
    a = {k: s for k, s in a.items() if k.isalpha() and k != "XM"}      # digits are groups of countries
    last = max(t for s in a.values() for t in s)
    keep = sorted({t for s in a.values() for t in s if t >= "2005" and (t[5:] == last[5:])})      # the same quarter of every year
    row = lambda S: {k: [rnd(s.get(t), 1) for t in keep] for k, s in sorted(S.items()) if s.get(last) is not None}
    return {"t": keep, "gdp": row(a), "dsr": row(b)}


# --------------------------------------------------------------------- main ----
def previous(db):
    try:
        r = db.s.get(f"{db.url}/market_indicators", params={"name": "eq.consumer_world", "select": "extra"}, timeout=30)
        rows = r.json() if r.status_code == 200 else []
        return (rows[0].get("extra") or {}) if rows else {}
    except (OSError, ValueError, AttributeError, KeyError, IndexError):
        return {}


def newest(b):
    return b["t"][-1] if isinstance(b, dict) and b.get("t") else ""


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry", action="store_true", help="print the result instead of saving it")
    args = ap.parse_args()

    db, old = None, {}
    if not args.dry:
        from common import Supabase
        db = Supabase()
        old = previous(db)

    def attempt(name, fn):
        try:
            return fn()
        except (KeyError, IndexError, TypeError, ValueError, StopIteration, AttributeError, zipfile.BadZipFile, ET.ParseError) as e:
            log(f"  {name}: couldn't read it ({type(e).__name__}: {e})")
            return None

    with ThreadPoolExecutor(6) as pool:
        jobs = {n: pool.submit(attempt, n, f) for n, f in (("CH", switzerland), ("GB", uk), ("CA", canada), ("euro", euro), ("BR", brazil), ("side", side))}
        got = {n: j.result() for n, j in jobs.items()}
    lands = {"CH": got["CH"], "GB": got["GB"], "CA": got["CA"], **(got["euro"] or {c: None for c in EURO}), "BR": got["BR"]}

    out, fresh = {}, 0
    for c, d in lands.items():
        was, d = (old.get("c") or {}).get(c) or {}, d or {}
        one = {k: v for k, v in d.items() if v}
        fresh += bool(one.get("bal"))
        for k, v in was.items():      # what didn't come back, or came back older
            if not one.get(k) or newest(one[k]) < newest(v):
                one[k] = v
        if one.get("bal"):
            out[c] = one
        log(f"  {c}: " + (", ".join(f"{k} {newest(v) or v.get('y', '')}" for k, v in one.items() if isinstance(v, dict)) or "nothing"))
    beside = got["side"] or old.get("side")
    if not out or not fresh:
        raise SystemExit("No country's household debt came back — leaving the stored figures in place.")
    log(f"{len(out)} countries, {fresh} of them fresh; {len(beside['gdp']) if beside else 0} side by side.")

    extra = {"at": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%MZ"), "side": beside, "c": out}
    if args.dry:
        print(json.dumps(extra, separators=(",", ":")))
        return
    now = dt.datetime.now(dt.timezone.utc).isoformat()
    row = {"name": "consumer_world", "score": len(out), "rating": max(newest(x["bal"]) for x in out.values()), "as_of": now, "extra": extra, "updated_at": now}
    r = db.s.post(f"{db.url}/market_indicators?on_conflict=name", json=[row], timeout=60,
                  headers={"Prefer": "resolution=merge-duplicates,return=minimal"})
    if r.status_code >= 300:
        if "market_indicators" in r.text and ("does not exist" in r.text or "schema cache" in r.text):
            raise SystemExit("The market_indicators table isn't there yet. Run supabase/migration_indicators.sql once.")
        raise SystemExit(f"Saving consumer debt failed ({r.status_code}): {r.text[:300]}")
    log("Saved consumer debt for the other countries.")


if __name__ == "__main__":
    main()
