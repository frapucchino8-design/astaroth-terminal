"""Every other line of shares a US company has listed: its share classes (GOOG and
GOOGL, BRK.A and BRK.B), preferreds, exchange-traded notes, warrants, units and rights.

Saved on each company's row as stocks.share_lines, so the stock pop-up can list
them under "Other shares". The pop-up asks for live prices itself.

The source is Nasdaq Trader's symbol directory, the official list of everything
listed on Nasdaq, NYSE, NYSE American, NYSE Arca and Cboe. It is updated every
trading day and needs no API key.

How the lines are put together:
  * Nasdaq names each line "Issuer - what it is" ("Strategy Inc - 8.00% Series A
    Perpetual Strike Preferred Stock"), so lines with the same issuer belong together.
    That is how STRK, STRF, STRD and STRC end up beside MSTR.
  * NYSE and the others share a root ticker and mark the line with a suffix:
    BAC$L (BAC-L) is a preferred, OXY+ a warrant, AAC= a unit, AIIA^ a right and
    BRK.A a share class.
  * Some have a ticker of their own or trade on another exchange than the common stock:
    Duke Energy's notes are DUKB, Prospect Capital's preferred is on the NYSE and its
    stock on Nasdaq. Those join the one company with common stock that has their name.

Run supabase/migration_share_lines.sql first. It adds the share_lines column.

    python scripts/update_share_lines.py               # write
    python scripts/update_share_lines.py --dry-run     # print a few companies, write nothing
    python scripts/update_share_lines.py --dry-run --from DIR   # read the two files from DIR

Needs SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY, like the other scripts.
"""
import argparse
import json
import os
import re
import sys

BASE = "https://www.nasdaqtrader.com/dynamic/SymDir/"
FILES = ("nasdaqlisted.txt", "otherlisted.txt")
UA = "Mozilla/5.0 (compatible; share-lines-updater)"

# Kinds, in the order the pop-up lists them.
KINDS = ("class", "pref", "note", "warrant", "unit", "right")
FRACTIONS = {
    "half": "1/2", "third": "1/3", "fourth": "1/4", "quarter": "1/4", "fifth": "1/5",
    "sixth": "1/6", "seventh": "1/7", "eighth": "1/8", "ninth": "1/9", "tenth": "1/10",
    "twentieth": "1/20", "fiftieth": "1/50",
}


# Words that start the description part of a name, so "Lennar Corporation Class A
# Common Stock" and "Lennar Corporation Class B" share "Lennar Corporation" and no more.
DESC_START = re.compile(r"^(class|series|common|ordinary|new|depositary|american|warrants?|units?|rights?|"
                        r"redeemable|non|perp|pfd|preferred|\d)", re.I)


# Where a full name stops being the company and starts saying what the line is
WHAT = re.compile(r"[\s,]+(?:\$?\d{1,2}(?:\.\d+| \d/\d{1,2})?\s*%|common\b|ordinary\b|class [a-z]\b|(?:20\d\d )?series\b|american dep|deposit[ao]ry|"
                  r"preferred|pfd|perp|limited partner|units?\b|warrants?\b|rights?\b|redeemable|non[- ]|fixed|float|variable|cumulative|"
                  r"convertible|mandatory|trust pref|shares of|subordinate|new common|each\b|closed end|(?:junior |senior )?(?:sub|notes?\b)).*$", re.I)
# A preferred whose ticker starts like somebody else's: El Paso belongs to Kinder Morgan now, and EP is Empire Petroleum
OWNER = {"EP-C": "KMI"}
LEGAL = re.compile(r"\b(incorporated|inc|corporation|corp|company|co|limited|ltd|plc|l p|lp|llc|the|new$)\b")


def log(msg):
    print(msg, flush=True)


def fetch(name, folder=None):
    if folder:
        with open(os.path.join(folder, name), encoding="utf-8", errors="replace") as f:
            return f.read()
    import requests
    for attempt in range(3):
        try:
            r = requests.get(BASE + name, headers={"User-Agent": UA}, timeout=60)
            if r.ok and len(r.text) > 100_000:
                return r.text
            log(f"  {name}: HTTP {r.status_code}, {len(r.text)} bytes")
        except requests.RequestException as e:
            log(f"  {name}: {e}")
    raise SystemExit(f"Couldn't download {name} from Nasdaq Trader. Nothing was changed.")


def rows_of(text):
    lines = [ln for ln in text.splitlines() if ln and "|" in ln and not ln.startswith("File Creation Time")]
    head = lines[0].split("|")
    return [dict(zip(head, ln.split("|"))) for ln in lines[1:]]


def clean(s):
    return re.sub(r"\s+", " ", (s or "").replace(" ", " ")).strip()


def norm_issuer(s):
    s = s.lower().replace("&", " and ")
    s = re.sub(r"[^a-z0-9 ]+", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def company_of(name):
    """'Duke Energy Corporation 5.625% Junior Subordinated Debentures due 2078' -> 'duke energy'."""
    name = WHAT.sub("", re.sub(r"\([^)]*\)", " ", name))
    return re.sub(r"\s+", " ", LEGAL.sub(" ", norm_issuer(name))).strip()


def kind_of(desc, suffix=""):
    """What a line is, from the exchange's suffix first and its description second."""
    d = desc.lower()
    if suffix.startswith("="):
        return "unit"
    if suffix.startswith("^"):
        return "right"
    if suffix.startswith("+"):
        return "warrant"
    if suffix.startswith("-"):
        return "note" if re.search(r"\bnotes?\b|debenture", d) and "preferred" not in d else "pref"
    if suffix.startswith("."):
        return "pref" if re.search(r"preferred|\bpfd\b", d) else "class"
    if re.match(r"(redeemable )?units?\b", d) or re.search(r"\bunits?, each consisting", d):
        return "unit"
    if re.match(r"(redeemable )?rights?\b", d) or re.search(r"\brights?, each", d):
        return "right"
    if re.search(r"\bwarrants?\b", d) and not re.search(r"common|ordinary", d.split("warrant")[0]):
        return "warrant"
    if "american depositary" in d and not re.search(r"preferred|pfd", d):
        return "class"
    if re.search(r"preferred|\bpfd\b|\bprfd\b|depositary sh", d):
        return "pref"
    if re.search(r"\bnotes?\b|debenture|\bbonds?\b|\bdue (19|20)\d\d\b", d):
        return "note"
    return "class"


def coupon_of(d):
    m = re.search(r"(\d{1,2}(?:\.\d{1,4})?)(?: (\d)/(\d{1,2}))?\s*%", d)
    if not m:
        return ""
    v = float(m.group(1)) + (int(m.group(2)) / int(m.group(3)) if m.group(2) else 0)      # (also "5 1/2%")
    return f"{v:.3f}".rstrip("0").rstrip(".") + "%" if v != int(v) else f"{v:.2f}%"


def frac(word):
    word = word.lower().strip()
    if word in ("one", "a", "1"):
        return "1"
    m = re.match(r"one[- ](\w+)", word)
    if m and m.group(1) in FRACTIONS:
        return FRACTIONS[m.group(1)]
    m = re.match(r"(\d+/\d+)", word)
    return m.group(1) if m else ""


def label_of(kind, desc, suffix=""):
    """A short name for the line, e.g. "6.00% Series GG preferred, non-cumulative"."""
    d = clean(desc)
    low = d.lower()
    if kind == "class":
        m = re.search(r"\bclass ([a-z])\b", low)
        if m:
            out = f"Class {m.group(1).upper()}"
        elif suffix.startswith(".") and len(suffix) == 2:
            out = f"Class {suffix[1]}"
        elif "american depositary" in low:
            out = "American depositary shares"
        elif "ordinary" in low:
            out = "Ordinary shares"
        elif "capital stock" in low:
            out = "Capital stock"
        else:
            out = "Common stock"
        if re.search(r"non[- ]?voting|no voting", low):
            out += ", no vote"
        elif "limited voting" in low:
            out += ", limited vote"
        elif "subordinate voting" in low:
            out += ", subordinate vote"
        return out
    if kind == "pref" and suffix.startswith("."):
        return f"Class {suffix[1:]} preferred shares"      # Petrobras's PBR.A
    if kind == "pref":
        bits = [coupon_of(low)]
        nick = re.search(r"(?i:perpetual) ([A-Z][A-Za-z]+) (?i:preferred)", d)
        if nick and nick.group(1).lower() not in ("cumulative", "redeemable", "convertible", "preferred", "non", "pfd"):
            bits.append(f"“{nick.group(1)}”")
        ser = re.search(r"\bseries ([a-z0-9]{1,4})\b", low)
        ser = ser.group(1).upper() if ser else (suffix[1:] if suffix.startswith("-") and len(suffix) > 1 else "")
        if ser:
            bits.append(f"Series {ser}")
        bits.append("preferred")
        extra = []
        if "mandatory conv" in low:
            extra.append("mandatory convertible")
        elif re.search(r"\bconv(ertible)?\b", low):
            extra.append("convertible")
        if re.search(r"rate reset", low):
            extra.append("rate resets")
        elif re.search(r"fixed[- ]to[- ]float|fixed[/ ]floating", low):
            extra.append("fixed-to-floating")
        elif re.search(r"floating|variable rate|adjustable", low):
            extra.append("floating rate")
        if re.search(r"non[-\s]*cumulative", low):
            extra.append("non-cumulative")
        elif "cumulative" in low:
            extra.append("cumulative")
        out = " ".join(b for b in bits if b)
        return out[0].upper() + out[1:] + (", " + ", ".join(extra) if extra else "")
    if kind == "note":
        due = re.search(r"\bdue (?:[a-z]+ (?:\d{1,2}, )?)?((?:19|20)\d\d)\b", low)
        what = "subordinated notes" if "subordinated" in low else "debentures" if "debenture" in low else "notes"
        out = " ".join(b for b in (coupon_of(low), what, f"due {due.group(1)}" if due else "") if b)
        return out[0].upper() + out[1:]
    if kind == "warrant":
        px = re.search(r"exercise price of \$\s?(\d+(?:\.\d+)?)", low)
        out = "Warrant"
        if px:
            out += f", buys a share at ${float(px.group(1)):.2f}"
        return out
    if kind == "unit":
        m = re.search(r"consisting of ([\w/-]+) (?:class [a-z] )?(?:ordinary share|share|common)", low)
        parts = ["1 share" if not m or frac(m.group(1)) in ("1", "") else f"{frac(m.group(1))} share"]
        for word, thing in re.findall(r"(?:and|plus) ([\w/-]+)(?: \(\d+/\d+\))?(?: of one)? (?:redeemable |transferable )*(warrant|right)", low):
            f = frac(word)
            parts.append(f"{f} {thing}" if f else thing)
        return "Unit: " + " + ".join(parts) if len(parts) > 1 else "Unit"
    if kind == "right":
        m = re.search(r"receive ([\w/-]+)(?: \((\d+/\d+)\))?(?: of one)? (?:class [a-z] )?(?:ordinary share|share)", low)
        f = (m.group(2) or frac(m.group(1))) if m else ""
        return f"Right to {f} of a share" if f and f != "1" else "Right to a share" if f == "1" else "Right"
    return d[:60]


def yahoo_of(nq_sym):
    """NYSE-style symbol (BAC-L, OXY+, AAC=, AIIA^, BRK.A) in Yahoo's spelling."""
    m = re.match(r"^([A-Z]+)(.*)$", nq_sym)
    root, suf = m.group(1), m.group(2)
    if not suf:
        return root
    if suf.startswith("-"):
        return f"{root}-P{suf[1:]}"
    if suf.startswith("."):
        return f"{root}-{suf[1:]}"
    if suf.startswith("+"):
        return f"{root}-WT{suf[1:]}"
    if suf.startswith("="):
        return f"{root}-UN"
    if suf.startswith("^"):
        return f"{root}-RI"
    return nq_sym


def build(nasdaq_txt, other_txt):
    """{group key: [line, ...]} for every company with two or more lines."""
    groups, named = {}, {}                      # named: what each group's company is called

    for r in rows_of(nasdaq_txt):
        sym = clean(r.get("Symbol"))
        if not sym or r.get("ETF") == "Y" or r.get("Test Issue") == "Y" or not re.match(r"^[A-Z]{1,6}$", sym):
            continue
        name = clean(r.get("Security Name"))
        issuer, desc = (name.split(" - ", 1) + [""])[:2] if " - " in name else (name, "")
        k = kind_of(desc)
        named["Q:" + norm_issuer(issuer)] = company_of(issuer)
        groups.setdefault("Q:" + norm_issuer(issuer), []).append({
            "t": sym, "y": sym, "k": k, "n": label_of(k, desc), "f": clean(desc)[:220], "x": "NASDAQ",
        })

    other = [r for r in rows_of(other_txt) if r.get("ETF") != "Y" and r.get("Test Issue") != "Y"]
    exch = {"A": "NYSE American", "N": "NYSE", "P": "NYSE Arca", "Z": "Cboe", "V": "IEX"}
    by_root = {}
    for r in other:
        nq = clean(r.get("NASDAQ Symbol"))
        m = re.match(r"^([A-Z]+)([-.+=^].*)?$", nq)
        if not m:
            continue
        by_root.setdefault(OWNER.get(nq) or m.group(1), []).append((r, m.group(2) or ""))
    for root, lines in by_root.items():
        names = [clean(r.get("Security Name")) for r, _ in lines]
        named["O:" + root] = company_of(names[0])
        # what the lines share at the front is the issuer; the rest says what each one is
        words = [n.split(" ") for n in names]
        cut = 0 if len(lines) > 1 else len(WHAT.sub("", names[0]).split(" "))
        while (len(lines) > 1 and all(len(w) > cut for w in words) and len({w[cut].lower() for w in words}) == 1
               and not DESC_START.match(words[0][cut])):
            cut += 1
        for (r, suf), w in zip(lines, words):
            desc = " ".join(w[cut:]) or " ".join(w)
            k = kind_of(desc, suf)
            act, ysym = clean(r.get("ACT Symbol")), yahoo_of(clean(r.get("NASDAQ Symbol")))
            show = act if k == "class" else ysym
            groups.setdefault("O:" + root, []).append({
                "t": show, "y": ysym, "k": k, "n": label_of(k, desc, suf),
                "f": clean(desc)[:220], "x": exch.get(r.get("Exchange"), "NYSE"),
            })

    # A family without common stock joins the company of the same name, if there is exactly one.
    # Going by "8.5%", "Series B" or "due 2060", so that a fund with "Preferred" in its name isn't taken for one.
    stock = {}
    for key, lines in groups.items():
        if any(x["k"] == "class" for x in lines):
            stock.setdefault(named[key], []).append(key)
    for key in [k for k in groups if k not in {x for v in stock.values() for x in v}]:
        home = stock.get(named[key]) if named[key] else None
        if home and len(home) == 1 and all(re.search(r"%|\bseries\b|\bdue\b|warrant|right", x["f"], re.I) for x in groups[key]):
            groups[home[0]] += groups.pop(key)

    out = {}
    for key, lines in groups.items():
        if len(lines) < 2:
            continue
        lines.sort(key=lambda x: (KINDS.index(x["k"]), x["t"]))
        out[key] = lines
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true", help="Print a few companies and write nothing.")
    ap.add_argument("--from", dest="folder", help="Read nasdaqlisted.txt and otherlisted.txt from this folder.")
    args = ap.parse_args()

    nasdaq_txt, other_txt = (fetch(n, args.folder) for n in FILES)
    groups = build(nasdaq_txt, other_txt)
    n_lines = sum(len(v) for v in groups.values())
    log(f"{len(groups)} companies have more than one listed line ({n_lines} lines in all).")
    if len(groups) < 300:
        raise SystemExit("That is far fewer than usual (about 1,000), so the files look incomplete. Nothing was changed.")

    if args.dry_run:
        for sym in ("MSTR", "GOOG", "BRK.A", "BAC", "OXY", "AAC", "ASST", "AGNC", "HEI", "LEN"):
            for g in groups.values():
                if any(x["t"] == sym or x["y"] == sym for x in g):
                    log(f"\n{sym}:")
                    for x in g:
                        log(f"  {x['t']:<9} {x['y']:<9} {x['k']:<8} {x['n']}")
                    break
        kinds = {}
        for g in groups.values():
            for x in g:
                kinds[x["k"]] = kinds.get(x["k"], 0) + 1
        log("\nLines by kind: " + ", ".join(f"{k}={kinds.get(k, 0)}" for k in KINDS))
        return

    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    from common import Supabase
    db = Supabase()
    probe = db.s.get(f"{db.url}/stocks", params={"select": "symbol,share_lines", "limit": "1"}, timeout=30)
    if probe.status_code >= 300:
        try:
            why = probe.json().get("message") or probe.text
        except ValueError:
            why = probe.text
        raise SystemExit(f"The database said: {str(why)[:200]} (HTTP {probe.status_code}).\n"
                         "If that is about share_lines, run migration_share_lines.sql once in the Supabase SQL "
                         "editor, then run this workflow again.")

    have = {r["symbol"] for r in db.select("symbol", {})}
    rows = {}
    for g in groups.values():
        # each line is matched to the database by any of its spellings (BRK.B, BRK-B; BAC-PL)
        for x in g:
            for cand in (x["t"], x["y"], x["t"].replace(".", "-"), x["y"].replace("-", ".")):
                if cand in have:
                    x["db"] = cand
                    break
        for x in g:
            if "db" in x:
                rows[x["db"]] = [{**{k: v for k, v in y.items() if k != "db"}, **({"t": y["db"]} if "db" in y else {})} for y in g]
    log(f"{len(rows)} of them are in the stocks table.")

    payload = [{"symbol": s, "share_lines": v} for s, v in rows.items()]
    old = {r["symbol"] for r in db.select("symbol", {"share_lines": "not.is.null"})}
    payload += [{"symbol": s, "share_lines": None} for s in sorted(old - set(rows))]
    for i in range(0, len(payload), 500):
        db.upsert(payload[i:i + 500])
    log(f"Saved {len(rows)} companies' lines; cleared {len(old - set(rows))} that no longer have any.")


if __name__ == "__main__":
    main()
