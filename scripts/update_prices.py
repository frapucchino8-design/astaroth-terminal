"""Quick price refresh, every 15 minutes during market hours.

Stocks:  Yahoo's screener returns up to 250 quotes per request, so every US and Swiss
         share is refreshed in about 30 requests.
ETFs and futures: 200 quotes per request, with quotes() from update_etfs.py. One request
         per fund (which is what yf.download does) is what Yahoo refuses.

Only price fields are touched; the nightly jobs still fill in P/E, growth, margins,
expense ratios and so on. Nothing is added either: which shares exist is up to update_us.py
and update_ch.py. This script once added 268 Swiss listings that update_ch.py leaves out on
purpose (foreign companies, not in francs, no market value). Yahoo quotes are free but usually about 15 minutes delayed.
"""
import time

import yfinance as yf
from yfinance import EquityQuery

from common import Supabase, log, now_iso, num
from update_etfs import quotes
from update_fundamentals import Yahoo

# Main US exchanges on Yahoo: Nasdaq (3 tiers), NYSE, NYSE American, NYSE Arca, Cboe BZX. No OTC.
US_EXCHANGES = ["NMS", "NGM", "NCM", "NYQ", "ASE", "PCX", "BTS"]


def raw(v):
    """Yahoo sometimes wraps numbers as {"raw": 1.2, "fmt": "1.20"}."""
    return v.get("raw") if isinstance(v, dict) else v


def screen_all(query, label):
    """Every share the query covers, 250 per page and by ticker. By market value, shares of equal
    value change places between two pages: one comes twice and another one not at all."""
    quotes, offset, lost = [], 0, 0
    while offset < 12000 and lost < 2:
        page = None
        for attempt in range(3):
            try:
                page = yf.screen(query, offset=offset, size=250, sortField="ticker", sortAsc=True) or {}
                break
            except Exception as e:
                log(f"  {label}: request failed ({e}); retrying")
                time.sleep(10 * (attempt + 1))
        if page is None:                                   # one page lost is no reason to drop the rest
            lost, offset = lost + 1, offset + 250
            continue
        batch = page.get("quotes") or []
        quotes += batch
        if len(batch) < 250:
            break
        offset += 250
        time.sleep(0.5)
    log(f"{label}: {len(quotes)} quotes from Yahoo" + (f", {lost} pages without an answer." if lost else "."))
    return quotes


def clean(row):
    """Leave out missing values, so a gap in Yahoo's data never wipes a value we already have."""
    return {k: v for k, v in row.items() if v is not None}


def fx_to_usd(currency):
    if currency == "USD":
        return 1.0
    try:
        return float(yf.Ticker(f"{currency}USD=X").history(period="5d")["Close"].dropna().iloc[-1])
    except Exception:
        return None


def fund_prices(symbols):
    """ETFs and futures, 200 per request."""
    now, rows = now_iso(), []
    found, _ = quotes(Yahoo(), symbols)
    for sym, q in sorted(found.items()):
        price = num(raw(q.get("regularMarketPrice")))
        if price:
            rows.append(clean({"symbol": sym, "price": price,
                               "change_pct": num(raw(q.get("regularMarketChangePercent")), digits=3),
                               "high_52w": num(raw(q.get("fiftyTwoWeekHigh"))), "low_52w": num(raw(q.get("fiftyTwoWeekLow"))),
                               "quote_updated_at": now}))
    log(f"Funds and futures: {len(rows)} of {len(symbols)} prices.")
    return rows


def main():
    db = Supabase()
    try:
        existing = {r["symbol"]: (r.get("asset_class") or "stock") for r in db.select("symbol,region,asset_class")}
    except RuntimeError:
        log("No asset_class column yet — run supabase/setup-update.sql. Falling back to stocks only.")
        existing = {r["symbol"]: "stock" for r in db.select("symbol,region")}
    log(f"{len(existing)} instruments in the database.")
    now = now_iso()

    us = screen_all(EquityQuery("and", [EquityQuery("eq", ["region", "us"]),
                                        EquityQuery("is-in", ["exchange", *US_EXCHANGES])]), "US")
    ch = screen_all(EquityQuery("and", [EquityQuery("eq", ["region", "ch"]),
                                        EquityQuery("is-in", ["exchange", "EBS"])]), "Switzerland")
    chf_usd = fx_to_usd("CHF")

    rows = []
    for q in us:
        sym = (q.get("symbol") or "").replace("-", ".")   # Yahoo BRK-B = Finnhub BRK.B
        price = num(raw(q.get("regularMarketPrice")))
        if existing.get(sym) not in ("stock", "reit") or not price:
            continue                                       # the nightly job decides which US stocks exist
        cap = num(raw(q.get("marketCap")))
        rows.append(clean({"symbol": sym, "region": "US", "price": price,
                           "change_pct": num(raw(q.get("regularMarketChangePercent")), digits=3),
                           "market_cap_usd_b": round(cap / 1e9, 3) if cap else None,
                           "high_52w": num(raw(q.get("fiftyTwoWeekHigh"))), "low_52w": num(raw(q.get("fiftyTwoWeekLow"))),
                           "quote_updated_at": now}))
    for q in ch:
        sym = q.get("symbol") or ""
        price = num(raw(q.get("regularMarketPrice")))
        if existing.get(sym) not in ("stock", "reit") or not price:
            continue                                       # update_ch.py decides which Swiss shares exist
        cap = num(raw(q.get("marketCap")))
        cur = q.get("currency") or "CHF"
        rate = chf_usd if cur == "CHF" else fx_to_usd(cur)
        rows.append(clean({"symbol": sym, "region": "Switzerland", "price": price,
                           "change_pct": num(raw(q.get("regularMarketChangePercent")), digits=3),
                           "market_cap_usd_b": round(cap * rate / 1e9, 3) if cap and rate else None,
                           "high_52w": num(raw(q.get("fiftyTwoWeekHigh"))), "low_52w": num(raw(q.get("fiftyTwoWeekLow"))),
                           "quote_updated_at": now}))

    # Futures by their Yahoo name only (ES=F): a Eurex code like FVS is some other share at Yahoo.
    funds = [s for s, ac in existing.items() if ac == "etf" or (ac == "future" and s.endswith("=F"))]
    if funds:
        rows += fund_prices(funds)

    if not rows:
        raise SystemExit("Yahoo returned no usable quotes, so nothing was updated.")
    rows = list({r["symbol"]: r for r in rows}.values())   # the database refuses the same share twice in one go
    db.upsert(rows)
    log(f"Updated prices for {len(rows)} of {len(existing)} instruments.")


if __name__ == "__main__":
    main()
