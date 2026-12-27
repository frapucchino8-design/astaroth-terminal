"""Banks under Public: each listed US bank's regulatory filing (the quarterly
call report), matched to its stock, plus what the deposit caps are measured
against. Feeds the Banks page and its buyout simulator.

Everything is keyless, from the FDIC's BankFind API (api.fdic.gov/banks):

  financials   every insured bank's call report, quarter by quarter: assets,
               deposits (insured and uninsured), loans by kind, securities at
               cost and at fair value, FHLB advances, regulatory capital and
               risk-weighted assets, the capital ratios, margins and losses.
  institutions which banks belong to which holding company, their charter,
               state and primary regulator.
  sod          Summary of Deposits: every branch's deposits each June, so a
               bank's deposits by state and each state's total.

A holding company with several banks (Wintrust, Schwab, Morgan Stanley …) is
added up across all of them. Amounts are saved in $ millions.

Saved as one row of market_indicators (name 'banks'), so the only setup is
migration_indicators.sql, which Fear & Greed already uses. If a bank's figures
don't come back, its last saved ones are kept.

    python update_banks.py
    python update_banks.py --quarters 8     # how many quarters of ratio history
    python update_banks.py --dry            # print what would be saved, save nothing

Needs SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY (not with --dry).
"""
import argparse
import datetime as dt
import json
import sys
import time

import requests

_UA = "data-reader/1.0 (+https://github.com)"
API = "https://api.fdic.gov/banks/"

# Ticker → FDIC certificate of the holding company's lead bank. The other banks
# under the same holding company are found and added in by themselves.
TICKERS = {
    "JPM": 628, "BAC": 3510, "C": 7213, "WFC": 3511, "GS": 33124, "USB": 6548, "COF": 4297, "PNC": 6384,
    "TFC": 9846, "MS": 32992, "STT": 14, "BK": 639, "FITB": 6672, "HBAN": 6560, "SCHW": 57450, "FCNCA": 11063,
    "CFG": 57957, "MTB": 588, "AXP": 27471, "ALLY": 57803, "KEY": 17534, "NTRS": 913, "RF": 12368, "PNFP": 35583,
    "SYF": 27314, "WAL": 57512, "ZION": 2270, "FLG": 32541, "EWBC": 31628, "FHN": 4977, "ONB": 3832, "UMBF": 8273,
    "SSB": 33555, "VLY": 9396, "COLB": 17266, "SOFI": 26881, "BPOP": 34968, "CFR": 5510, "PB": 16835, "BOKF": 4214,
    "FNB": 7888, "ASB": 5296, "RJF": 33893, "OZK": 110, "HWC": 12441, "AUB": 34589, "BANC": 24045, "FULT": 7551,
    "CBSH": 24998, "BKU": 58979, "UBSI": 22858, "GBCI": 30788, "TCBI": 34383, "EBC": 32773, "AX": 35546, "SLM": 58177,
    "ABCB": 20504, "WSBC": 803, "RNST": 12437, "CUBI": 34444, "WAFD": 28088, "PFS": 12010, "FIBK": 1105,
    "CATY": 18503, "INDB": 9712, "SFNC": 3890, "HOMB": 11241, "BOH": 18053, "FHB": 17985, "OCFC": 28359, "FFBC": 6600,
    "TOWN": 35095, "WSFS": 17838, "SBCF": 131, "FRME": 4365, "CVBF": 21716, "FBP": 30387, "HOPE": 26610, "TRMK": 4988,
    "SF": 57311, "BUSE": 16450, "SFBS": 57993, "BANR": 28489, "EFSC": 27237, "CLBK": 28834, "CBU": 6989, "NWBI": 28178,
    "FBK": 8663, "LOB": 58665, "NBTB": 7230, "FFIN": 3066, "NIC": 57038, "CNOB": 57919, "BANF": 27476, "NBHC": 59052,
    "PRK": 6653, "FCF": 7468, "OFG": 31469, "WTFC": 33935, "SYBT": 258, "OBK": 12614, "TCBK": 21943, "STBA": 11124,
    "BY": 20624, "IBOC": 19629, "CFFN": 27981, "PEBO": 6544, "MCB": 34699, "EGBN": 34742, "TBBK": 35444, "SRCE": 9087,
    "FMBH": 3705, "TMP": 609, "BFST": 58228, "SBSI": 18297, "UVSP": 7759, "HFWA": 29012, "PGC": 11035, "GABC": 17393,
    "CCNE": 13876, "HAFC": 24170, "PFBC": 33539, "KRNY": 28765, "TFIN": 23498, "EQBK": 25858, "CPF": 17308,
    "CASH": 30776, "LKFN": 13102, "MPB": 9889, "FMNB": 6540, "RBCAA": 23627, "CAC": 4255, "CTBI": 2720, "MSBI": 1040,
    "TCBX": 58716, "OSBC": 3603, "CHCO": 17735, "HBT": 20369, "HBNC": 4360, "WASH": 23623, "MBWM": 34598, "TRST": 31945,
    "FISI": 659, "SHBI": 4832, "SMBK": 58463, "AMTB": 22953, "FBNC": 15019, "BHRB": 11578, "TFSL": 30012,
}

# call report items, in $ thousands unless they end in a ratio
FIELDS = ("CERT,REPDTE,ASSET,DEP,DEPDOM,DEPINS,DEPUNINS,COREDEP,BRO,EQTOT,EQPP,INTAN,INTANGW,LNLSNET,LNLSRES,"
          "LNRECONS,LNRENROT,LNRENROW,LNREMULT,LNRERES,LNCI,LNCON,LNCRCD,SC,SCHA,SCHF,SCAF,SCAA,CHBAL,OTHBFHLB,"
          "FREPP,SUBND,RBCT1C,RBCT1J,RBC,RWAJ,RWAJT,IDT1CER,RBC1RWAJ,RBCRWAJ,RBC1AAJ,NIMY,INTINCY,INTEXPY,ROA,ROE,"
          "EEFFR,NTLNLSR,NCLNLSR,NETINC,NIM,NONIX,NONII,EQCDIV,ERNAST,NUMEMP,OFFDOM")
FLOWS = ("NETINC", "NIM", "NONIX", "NONII", "EQCDIV")       # year to date in the call report: annualised below
REG = {"OCC": "OCC", "FED": "Fed", "FDIC": "FDIC"}


def log(msg):
    print(msg, file=sys.stderr, flush=True)     # stdout stays clean for --dry


def _get(path, params, tries=3, timeout=90):
    for i in range(tries):
        try:
            r = requests.get(API + path, params={**params, "format": "json"}, timeout=timeout, headers={"User-Agent": _UA})
            if r.status_code == 200:
                return r.json()
            log(f"  {r.status_code} from {path}")
            if r.status_code in (400, 404):
                return None
        except (requests.RequestException, ValueError) as e:
            log(f"  {type(e).__name__} from {path}")
        time.sleep(4 * (i + 1))
    return None


def _rows(path, params, page=10000):
    """Every row of a query, a page at a time."""
    out, off = [], 0
    while True:
        d = _get(path, {**params, "limit": page, "offset": off})
        if not d:
            return out if out else None
        got = [x["data"] for x in d.get("data", [])]
        out += got
        total = (d.get("meta") or {}).get("total") or 0
        off += len(got)
        if not got or off >= total:
            return out


def _chunks(xs, n):
    xs = list(xs)
    for i in range(0, len(xs), n):
        yield xs[i:i + n]


def _or(field, vals):
    return f"{field}:(" + " OR ".join(str(v) for v in vals) + ")"


def num(v):
    try:
        f = float(v)
        return f if f == f else None
    except (TypeError, ValueError):
        return None


def quarters_back(q, n):
    """'20260930' and the n-1 quarter-ends before it, oldest first."""
    y, m = int(q[:4]), int(q[4:6])
    out = []
    for _ in range(n):
        d = {3: 31, 6: 30, 9: 30, 12: 31}[m]
        out.append(f"{y}{m:02d}{d}")
        m -= 3
        if m <= 0:
            m += 12
            y -= 1
    return out[::-1]


def short_name(s):
    """'JPMorgan Chase Bank, National Association' → 'JPMorgan Chase Bank'."""
    s = (s or "").strip()
    for cut in (", National Association", " National Association", ", N.A.", " N.A.", ", SSB", ", FSB", ", Inc."):
        if s.endswith(cut):
            s = s[: -len(cut)]
    return " ".join(s.split())


def combine(rows):
    """One bank's figures from the call reports of all its banks in one quarter."""
    S = lambda k: sum(num(r.get(k)) or 0 for r in rows)
    has = lambda k: any(num(r.get(k)) is not None for r in rows)
    months = int(rows[0]["REPDTE"][4:6])
    ann = 12 / months
    ea = S("ERNAST") or S("ASSET")
    wavg = lambda k, w="ERNAST": (sum((num(r.get(k)) or 0) * (num(r.get(w)) or 0) for r in rows if num(r.get(k)) is not None)
                                  / max(1, sum(num(r.get(w)) or 0 for r in rows if num(r.get(k)) is not None))) if has(k) else None
    # leverage-ratio assets aren't published, but tier 1 / the leverage ratio gives them back
    lev_a = sum((num(r.get("RBCT1J")) or 0) / (num(r.get("RBC1AAJ")) / 100) for r in rows if (num(r.get("RBC1AAJ")) or 0) > 0)
    rwa, rwat = S("RWAJ"), S("RWAJT")
    m = lambda k: round(S(k) / 1000, 1)                      # $ thousands → $ millions
    o = {
        "a": m("ASSET"), "dep": m("DEP"), "depd": m("DEPDOM"), "ins": m("DEPINS"), "unins": m("DEPUNINS"), "core": m("COREDEP"),
        "bro": m("BRO"), "eq": m("EQTOT"), "pref": m("EQPP"), "intan": m("INTAN"), "gw": m("INTANGW"),
        "ln": m("LNLSNET"), "all": m("LNLSRES"), "con": m("LNRECONS"), "nrnoo": m("LNRENROT"), "nroo": m("LNRENROW"),
        "mf": m("LNREMULT"), "res": m("LNRERES"), "ci": m("LNCI"), "cons": m("LNCON"), "card": m("LNCRCD"),
        "sc": m("SC"), "htm": m("SCHA"), "htmf": m("SCHF"), "afs": m("SCAA"), "afsf": m("SCAF"), "cash": m("CHBAL"),
        "fhlb": m("OTHBFHLB"), "repo": m("FREPP"), "sub": m("SUBND"),
        "cet1": m("RBCT1C"), "t1": m("RBCT1J"), "tc": m("RBC"), "rwa": round(rwa / 1000, 1), "leva": round(lev_a / 1000, 1),
        "ni": round(S("NETINC") * ann / 1000, 1), "nii": round(S("NIM") * ann / 1000, 1), "nonix": round(S("NONIX") * ann / 1000, 1),
        "nonii": round(S("NONII") * ann / 1000, 1), "divs": round(S("EQCDIV") * ann / 1000, 1),
        "emp": int(S("NUMEMP")), "off": int(S("OFFDOM")),
    }
    # the ratios: straight from the filing for one bank, worked out from the sums for several
    if len(rows) == 1:
        r = rows[0]
        rr = {"r_cet1": num(r.get("IDT1CER")), "r_t1": num(r.get("RBC1RWAJ")), "r_tc": num(r.get("RBCRWAJ")), "r_lev": num(r.get("RBC1AAJ")),
              "nim": num(r.get("NIMY")), "yea": num(r.get("INTINCY")), "cof": num(r.get("INTEXPY")), "roa": num(r.get("ROA")),
              "roe": num(r.get("ROE")), "eff": num(r.get("EEFFR")), "nco": num(r.get("NTLNLSR")), "ncl": num(r.get("NCLNLSR"))}
    else:
        rr = {"r_cet1": S("RBCT1C") / rwa * 100 if rwa else None, "r_t1": S("RBCT1J") / rwa * 100 if rwa else None,
              "r_tc": S("RBC") / rwat * 100 if rwat else None, "r_lev": S("RBCT1J") / lev_a * 100 if lev_a else None,
              "nim": wavg("NIMY"), "yea": wavg("INTINCY"), "cof": wavg("INTEXPY"), "roa": wavg("ROA", "ASSET"), "roe": wavg("ROE", "EQTOT"),
              "eff": wavg("EEFFR", "NONIX"), "nco": wavg("NTLNLSR", "LNLSNET"), "ncl": wavg("NCLNLSR", "LNLSNET")}
    for k, v in rr.items():
        o[k] = round(v, 2) if v is not None else None
    if not rwa:     # a community bank on the simple leverage ratio files no risk-weighted figures
        o["r_cet1"] = o["r_t1"] = o["r_tc"] = None
    return o


def previous(db):
    try:
        r = db.s.get(f"{db.url}/market_indicators", params={"name": "eq.banks", "select": "extra"}, timeout=30)
        rows = r.json() if r.status_code == 200 else []
        return (rows[0].get("extra") or {}) if rows else {}
    except (requests.RequestException, ValueError):
        return {}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--quarters", type=int, default=8, help="quarters of ratio history to keep")
    ap.add_argument("--dry", action="store_true", help="print the result instead of saving it")
    args = ap.parse_args()

    # the newest quarter the FDIC has, from the biggest bank
    d = _get("financials", {"filters": "CERT:628", "fields": "REPDTE", "sort_by": "REPDTE", "sort_order": "DESC", "limit": 1})
    if not d or not d.get("data"):
        raise SystemExit("The FDIC API didn't answer — leaving the stored banks in place.")
    q = d["data"][0]["data"]["REPDTE"]
    qs = quarters_back(q, max(2, args.quarters))
    log(f"Newest call reports: {q}.")

    # which banks are still there, and the holding company each belongs to
    lead = {}
    for ch in _chunks(set(TICKERS.values()), 60):
        for x in _rows("institutions", {"filters": _or("CERT", ch), "fields": "CERT,NAME,NAMEHCR,RSSDHCR,STALP,REGAGNT,BKCLASS,ACTIVE"}) or []:
            lead[int(x["CERT"])] = x
    hcs = {int(x["RSSDHCR"]) for x in lead.values() if x.get("ACTIVE") == 1 and num(x.get("RSSDHCR"))}
    sibs = {}
    for ch in _chunks(hcs, 60):
        for x in _rows("institutions", {"filters": _or("RSSDHCR", ch) + " AND ACTIVE:1", "fields": "CERT,NAME,RSSDHCR"}) or []:
            sibs.setdefault(int(x["RSSDHCR"]), []).append(int(x["CERT"]))
    group = {}
    for t, c in TICKERS.items():
        x = lead.get(c)
        if not x or x.get("ACTIVE") != 1:
            log(f"  {t}: certificate {c} is no longer active (merged or closed) — skipped.")
            continue
        hc = int(num(x.get("RSSDHCR")) or 0)
        group[t] = sorted(set(sibs.get(hc, []) + [c])) if hc else [c]

    # the call reports, every bank, every quarter wanted
    certs = sorted({c for cs in group.values() for c in cs})
    fin = {}
    log(f"Call reports for {len(certs)} banks under {len(group)} tickers …")
    for ch in _chunks(certs, 50):
        got = _rows("financials", {"filters": _or("CERT", ch) + f" AND REPDTE:[{qs[0]} TO {qs[-1]}]", "fields": FIELDS})
        for x in got or []:
            fin.setdefault(int(x["CERT"]), {})[x["REPDTE"]] = x

    # deposits by state, from the latest Summary of Deposits
    d = _get("sod", {"filters": "CERT:628", "fields": "YEAR", "sort_by": "YEAR", "sort_order": "DESC", "limit": 1})
    sod_y = int(d["data"][0]["data"]["YEAR"]) if d and d.get("data") else None
    by_state = {}
    if sod_y:
        log(f"Summary of Deposits {sod_y} …")
        for ch in _chunks(certs, 40):
            for x in _rows("sod", {"filters": _or("CERT", ch) + f" AND YEAR:{sod_y}", "fields": "CERT,STALPBR,DEPSUMBR"}) or []:
                st, v = x.get("STALPBR"), num(x.get("DEPSUMBR"))
                if st and v:
                    by_state.setdefault(int(x["CERT"]), {})
                    by_state[int(x["CERT"])][st] = by_state[int(x["CERT"])].get(st, 0) + v
    st_tot = {}
    if sod_y:
        d = _get("sod", {"filters": f"YEAR:{sod_y}", "agg_by": "STALPBR", "agg_sum_fields": "DEPSUMBR", "agg_limit": 100})
        for x in (d or {}).get("data", []):
            x = x["data"]
            if x.get("STALPBR"):
                st_tot[x["STALPBR"]] = round(num(x.get("sum_DEPSUMBR")) / 1000, 1)
    d = _get("financials", {"filters": f"REPDTE:{q}", "agg_by": "REPDTE", "agg_sum_fields": "DEPDOM,DEP,ASSET", "agg_limit": 5})
    us = {}
    if d and d.get("data"):
        x = d["data"][0]["data"]
        us = {"depd": round(num(x["sum_DEPDOM"]) / 1000, 1), "dep": round(num(x["sum_DEP"]) / 1000, 1),
              "a": round(num(x["sum_ASSET"]) / 1000, 1), "n": int(x["count"])}

    db, old = None, {}
    if not args.dry:
        from common import Supabase
        db = Supabase()
        old = previous(db).get("banks") or {}

    banks = {}
    for t, cs in group.items():
        x = lead[TICKERS[t]]
        now = [fin[c][q] for c in cs if q in fin.get(c, {})]
        if not now or not any(num(r.get("ASSET")) for r in now):
            if t in old:
                banks[t] = old[t]
                log(f"  {t}: no {q} filing — kept from the last run.")
            else:
                log(f"  {t}: no {q} filing yet.")
            continue
        o = combine(now)
        o.update({"n": short_name(x.get("NAME")), "hc": (x.get("NAMEHCR") or "").strip(), "st": x.get("STALP"),
                  "reg": REG.get(x.get("REGAGNT"), x.get("REGAGNT")), "cls": x.get("BKCLASS"), "nb": len(now), "cert": TICKERS[t]})
        # ratio history: CET1, leverage, margin and the uninsured share of deposits
        h = []
        for qq in qs:
            rs = [fin[c][qq] for c in cs if qq in fin.get(c, {})]
            if rs and any(num(r.get("ASSET")) for r in rs):
                c2 = combine(rs)
                h.append([f"{qq[:4]}-{qq[4:6]}", c2["r_cet1"], c2["r_lev"], c2["nim"],
                          round(c2["unins"] / (c2["ins"] + c2["unins"]) * 100, 1) if c2["ins"] + c2["unins"] > 0 else None])
        o["h"] = h
        stx = {}
        for c in cs:
            for st, v in by_state.get(c, {}).items():
                stx[st] = stx.get(st, 0) + v
        tot = sum(stx.values())
        # its states, biggest first: every one with at least 1% of its branch deposits, up to 15
        o["sts"] = [[st, round(v / 1000, 1)] for st, v in sorted(stx.items(), key=lambda kv: -kv[1]) if tot and v / tot >= .01][:15]
        banks[t] = o
    for t in old:
        if t not in banks and t in TICKERS:
            banks[t] = old[t]
    if not banks:
        raise SystemExit("No bank figures came back — leaving the stored ones in place.")
    log(f"{len(banks)} banks, {q}.")

    extra = {"q": f"{q[:4]}-{q[4:6]}-{q[6:]}", "sod": sod_y, "us": us, "st": st_tot, "banks": banks,
             "source": "FDIC BankFind: call reports, institutions and the Summary of Deposits"}
    if args.dry:
        print(json.dumps(extra, separators=(",", ":")))
        return
    row = {"name": "banks", "score": len(banks), "rating": extra["q"], "as_of": extra["q"] + "T12:00:00Z", "extra": extra,
           "updated_at": dt.datetime.now(dt.timezone.utc).isoformat()}
    r = db.s.post(f"{db.url}/market_indicators?on_conflict=name", json=[row], timeout=60,
                  headers={"Prefer": "resolution=merge-duplicates,return=minimal"})
    if r.status_code >= 300:
        if "market_indicators" in r.text and ("does not exist" in r.text or "schema cache" in r.text):
            raise SystemExit("The market_indicators table isn't there yet. Run supabase/migration_indicators.sql once.")
        raise SystemExit(f"Saving banks failed ({r.status_code}): {r.text[:300]}")
    log(f"Saved {len(banks)} banks.")


if __name__ == "__main__":
    main()
