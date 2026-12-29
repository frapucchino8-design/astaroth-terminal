"""The dividend calendar of the S&P 500, the Nasdaq-100 and the Dow: what each member paid over the last sixteen months,
and its next ex-dividend date where one has been announced.

The website moves last year's payments on by a year to show the next twelve months, so it needs the days and the amounts
that were really paid. Everything goes into one row of market_indicators, 'div_calendar':

    extra = { "at": "2026-12-29",
              "d": { "KO": [["2026-09-15", 0.53], …], … },          ex-date and amount per share, oldest first
              "n": { "KO": ["2027-03-12", "2027-04-01"], … } }      the next ex-date and the day it's paid (or null)

    python update_divcal.py          # every member; two to five minutes

A company Yahoo doesn't answer for keeps what the row had. If it answers for hardly any of them, nothing is saved and the
run fails, so that a refusal by Yahoo doesn't look like a success.

The members are the same as in INDEX_DEFS in index.html: when a list changes there, change it here too.
"""
import datetime as dt
import statistics
import sys
import time
from concurrent.futures import ThreadPoolExecutor

from common import Supabase, log, now_iso

NAME = "div_calendar"
DAYS = 490          # sixteen months: a full year, and enough of the one before it to tell what is regular
CHUNK = 60
MEMBERS = """
A AAPL ABBV ABNB ABT ACGL ACN ADBE ADI ADM ADP ADSK AEE AEP AES AFL AIG AIZ AJG AKAM ALAB ALB ALGN ALL ALLE ALNY AMAT
AMCR AMD AME AMGN AMP AMT AMZN ANET AON AOS APA APD APH APO APP APTV ARE ARES ARM ASML ATO AVGO AVY AWK AXON AXP AZO
BA BAC BALL BAX BBY BDX BE BEN BF.B BG BIIB BKNG BKR BLK BMY BNY BR BRK.B BRO BSX BX BXP C CAH CARR CASY CAT CB CBOE
CBRE CCEP CCI CCL CDNS CDW CEG CF CFG CHD CHRW CHTR CI CIEN CINF CL CLX CMCSA CME CMG CMI CMS CNC CNP COF COHR COIN
COO COP COR COST CPAY CPRT CPT CRH CRL CRM CRWD CRWV CSCO CSGP CSX CTAS CTSH CVNA CVS CVX D DAL DASH DD DDOG DE DECK
DELL DG DGX DHI DHR DIS DLR DLTR DOC DOV DOW DPZ DRI DTE DUK DVA DVN DXCM EBAY ECHO ECL ED EFX EG EIX EL ELV EME EMR
EOG EQIX EQT ERIE ES ESS ETN ETR EVRG EW EXC EXE EXPD EXPE EXR F FANG FAST FCX FDS FDX FDXF FE FER FERG FFIV FICO FIS
FISV FITB FIX FLEX FOX FOXA FRT FSLR FTNT FTV GD GDDY GE GEHC GEN GEV GILD GIS GL GLW GM GNRC GOOG GOOGL GPC GPN GRMN
GS GWW HAL HAS HBAN HCA HD HIG HII HLT HON HONA HOOD HPE HPQ HRL HSIC HST HSY HUBB HUM HWM IBKR IBM ICE IDXX IEX IFF
ILMN INCY INTC INTU INVH IP IQV IR IRM ISRG IT ITW IVZ J JBHT JBL JCI JKHY JNJ JPM KDP KEY KEYS KHC KIM KKR KLAC KMB
KMI KO KR L LDOS LEN LH LHX LII LIN LITE LLY LMT LNT LOW LRCX LULU LUV LVS LYB LYV MA MAA MAR MAS MCD MCHP MCK MCO
MDLZ MDT MELI MET META MGM MKC MLM MMM MNST MO MOS MPC MPWR MRK MRNA MRSH MRVL MS MSCI MSFT MSI MSTR MTB MTD MU NBIS
NCLH NDAQ NDSN NEE NEM NFLX NI NKE NOC NOW NRG NSC NTAP NTRS NUE NVDA NVR NWS NWSA NXPI O ODFL OKE OKTA OMC ON ORCL
ORLY OTIS OXY P PANW PAYX PCAR PCG PDD PEG PEP PFE PFG PG PGR PH PHM PKG PLD PLTR PM PNC PNR PNW PODD PPG PPL PRU PSA
PSX PTC PWR PYPL Q QCOM RCL RDDT REG REGN RF RJF RKLB RL RMD ROK ROL ROP ROST RSG RTX RVTY SBAC SBUX SCHW SHOP SHW SJM
SKYD SLB SMCI SNA SNDK SNPS SO SOLV SPCX SPG SPGI SRE STE STLD STT STX STZ SW SWK SWKS SYF SYK SYY T TDG TDY TECH TEL
TER TFC TGT TJX TKO TMO TMUS TPL TPR TRGP TRI TRMB TROW TRV TSCO TSLA TSN TT TTWO TWLO TXN TXT TYL UAL UBER UDR UHS
ULTA UNH UNP UPS URI USB V VEEV VICI VLO VLTO VMC VMRK VRSK VRSN VRT VRTX VST VTR VTRS VYLR VZ WAB WAT WDAY WDC WEC
WELL WFC WM WMB WMT WRB WSM WST WTW WY WYNN XEL XOM XYL XYZ YUM ZBH ZBRA ZTS
""".split()


def yahoo(sym):
    """Class shares are BRK.B on the website but BRK-B at Yahoo."""
    return sym.replace(".", "-")


def paid(yf, syms, since):
    """{symbol: [[day, amount], …]} for the ones Yahoo answered for, also when they paid nothing."""
    out = {}
    try:
        df = yf.download(" ".join(yahoo(s) for s in syms), start=since.isoformat(), interval="1d", progress=False,
                         group_by="ticker", threads=True, auto_adjust=False, actions=True)
    except Exception as e:
        log(f"  {len(syms)} symbols failed: {str(e)[:120]}")
        return out
    if df is None or df.empty:
        return out
    for s in syms:
        try:
            col = df[yahoo(s)]
            if not len(col["Close"].dropna()):
                continue
            out[s] = [[ts.date().isoformat(), round(float(v), 6)] for ts, v in col["Dividends"].dropna().items() if float(v) > 0]
        except (KeyError, ValueError):
            continue
    return out


def due_soon(days, today):
    """Whether the next payment is close enough to have been announced: within 50 days, counting on from the last one."""
    if len(days) < 2:
        return bool(days)
    gap = statistics.median((b - a).days for a, b in zip(days, days[1:]))
    return (days[-1] - today).days + gap < 50


def day(v):
    """A date from what yfinance gives: a date, a datetime, or a list of one."""
    if isinstance(v, (list, tuple)):
        v = v[0] if v else None
    if isinstance(v, dt.datetime):
        v = v.date()
    return v if isinstance(v, dt.date) else None


def announced(yf, sym, today):
    """The next ex-date and its pay date, if there is one from today on."""
    for wait in (0, 4):
        time.sleep(wait)
        try:
            cal = yf.Ticker(yahoo(sym)).calendar or {}
        except Exception:
            continue
        ex, pay = day(cal.get("Ex-Dividend Date")), day(cal.get("Dividend Date"))
        if not ex or ex < today:
            return None
        return [ex.isoformat(), pay.isoformat() if pay and 0 <= (pay - ex).days < 150 else None]
    return False      # no answer


def main():
    import yfinance as yf
    db, today = Supabase(), dt.date.today()
    r = db.s.get(f"{db.url}/market_indicators", params={"select": "extra", "name": f"eq.{NAME}"}, timeout=60)
    old = (r.json() or [{}])[0].get("extra") or {} if r.status_code < 300 else {}
    syms, d = sorted(set(MEMBERS)), {}
    log(f"{len(syms)} companies")
    since = today - dt.timedelta(days=DAYS)
    for i in range(0, len(syms), CHUNK):
        d.update(paid(yf, syms[i:i + CHUNK], since))
        time.sleep(1.5)
    missing = [s for s in syms if s not in d]
    if missing:                                  # once more, a few at a time
        time.sleep(20)
        for i in range(0, len(missing), 15):
            d.update(paid(yf, missing[i:i + 15], since))
            time.sleep(2)
    fresh = len(d)
    if fresh < len(syms) * .6:
        sys.exit(f"FATAL: Yahoo only answered for {fresh} of {len(syms)} companies, so nothing was saved.")
    kept = 0
    for s in syms:
        if s not in d and (old.get("d") or {}).get(s) is not None:
            d[s] = old["d"][s]
            kept += 1

    soon = [s for s in syms if d.get(s) and due_soon([dt.date.fromisoformat(x[0]) for x in d[s]], today)]
    with ThreadPoolExecutor(max_workers=4) as ex:
        found = dict(zip(soon, ex.map(lambda s: announced(yf, s, today), soon)))
    n = {}
    for s in syms:
        got = found.get(s)
        was = (old.get("n") or {}).get(s)
        if got:
            n[s] = got
        elif got is not None or s not in found:      # not asked, or no answer: what was known, while it's still ahead
            if was and was[0] >= today.isoformat():
                n[s] = was
    silent = sum(1 for v in found.values() if v is False)

    payers = sum(1 for v in d.values() if v)
    row = {"name": NAME, "score": payers, "rating": today.isoformat(), "as_of": now_iso(), "updated_at": now_iso(),
           "extra": {"at": today.isoformat(), "d": d, "n": n}}
    r = db.s.post(f"{db.url}/market_indicators?on_conflict=name", json=[row],
                  headers={"Prefer": "resolution=merge-duplicates,return=minimal"}, timeout=60)
    if r.status_code >= 300:
        sys.exit(f"FATAL: couldn't save the row ({r.status_code}): {r.text[:300]}")
    log(f"Saved: {fresh} companies fresh, {kept} kept from before, {len(syms) - len(d)} without an answer. {payers} pay a dividend, "
        f"{sum(len(v) for v in d.values())} payments on record. {len(n)} with the next date announced (asked for {len(soon)}, {silent} without an answer).")


if __name__ == "__main__":
    main()
