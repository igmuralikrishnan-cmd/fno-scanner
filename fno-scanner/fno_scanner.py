"""
F&O Momentum Scanner (NSE)
==========================
End-of-day scanner restricted to the NSE F&O stock universe.

Pipeline
  1. Load ~2 years of daily OHLCV for every F&O stock and every Nifty 500
     constituent, plus the Nifty 500 index as the benchmark.
  2. Liquidity filter: close >= Rs 50 and 20-day average traded value >= Rs 5 crore.
  3. Uptrend template: close above rising 150- and 200-day SMAs, and within
     25% of the 52-week high.
  4. RS rating: 0.40 x 3M + 0.20 x 6M + 0.20 x 9M + 0.20 x 12M return, ranked
     as a 1-99 percentile against the Nifty 500 set.
  5. Tier A: RS >= 80, within 5% of the 52-week high, no more than 5% above
     the 20-day EMA. Top ten by RS.
  6. Trade levels: buy above the recent swing high plus a buffer, stop at
     entry - 1.5 x ATR(14), targets at 1.5R and 3R.
  7. Publish: writes docs/index.html (self-contained page), docs/scan.json,
     docs/tier_a.csv and a dated copy in docs/history/.

Run:  python fno_scanner.py
Every threshold is in the SETTINGS block below.
"""
from __future__ import annotations

import argparse
import csv
import datetime as dt
import html
import io
import json
import math
import sys
import time
import webbrowser
from pathlib import Path

import numpy as np
import pandas as pd

# --------------------------------------------------------------------------
# SETTINGS
# --------------------------------------------------------------------------
HISTORY_PERIOD = "2y"          # step 1: how much daily history to pull
BENCHMARK_TICKER = "^CRSLDX"   # Nifty 500 index on Yahoo Finance

MIN_PRICE = 50.0               # step 2: Rs
MIN_AVG_VALUE_CR = 5.0         # step 2: 20-day average traded value, Rs crore
LIQUIDITY_WINDOW = 20

MA_RISING_LOOKBACK = 21        # step 3: SMA today vs SMA this many sessions ago
TEMPLATE_MAX_BELOW_HIGH = 25.0  # step 3: % below the 52-week high allowed

RS_WEIGHTS = {63: 0.40, 126: 0.20, 189: 0.20, 252: 0.20}  # step 4: sessions -> weight

TIER_A_MIN_RS = 80             # step 5
TIER_A_MAX_BELOW_HIGH = 5.0    # step 5: % below the 52-week high
TIER_A_MAX_ABOVE_EMA20 = 5.0   # step 5: % above the 20-day EMA
TOP_N = 10

SWING_LOOKBACK = 10            # step 6: swing high = highest high of last N sessions
ENTRY_BUFFER_PCT = 0.10        # step 6: buffer above the swing high, %
ATR_PERIOD = 14
STOP_ATR_MULT = 1.5
T1_R_MULT = 1.5
T2_R_MULT = 3.0

MIN_DATA_COVERAGE = 0.60       # abort (keep yesterday's page) if fewer F&O stocks load

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"

FNO_LOTS_URL = "https://nsearchives.nseindia.com/content/fo/fo_mktlots.csv"
NIFTY500_URLS = [
    "https://nsearchives.nseindia.com/content/indices/ind_nifty500list.csv",
    "https://www.niftyindices.com/IndexConstituent/ind_nifty500list.csv",
]

# Used only when the live NSE list and the local cache are both unavailable.
# Snapshot of the NSE F&O stock list as of 9 Dec 2026 (218 names).
FNO_SNAPSHOT_DATE = "2026-12-09"
FNO_SNAPSHOT = """
360ONE AMBER ANANDRATHI APLAPOLLO APOLLOHOSP ASHOKLEY ASTRAL ADANIPORTS AUBANK
ADANIPOWER ALKEM BANDHANBNK BANKINDIA BHEL BIOCON ACUTAAS BLUESTARCO BOSCHLTD
BAJFINANCE BSE CDSL CHOLAFIN BDL BHARATFORG CIPLA APARINDS ABCAPITAL CROMPTON
COCHINSHIP CUB COLPAL DELHIVERY DIVISLAB DIXON ADANIGREEN DLF DRREDDY ETERNAL
EICHERMOT FORTIS ABB GLENMARK GMRAIRPORT BAJAJFINSV GVT&D HAVELLS HDFCAMC
HEROMOTOCO GRASIM ADANIENT HAL HINDZINC ANGELONE IDFCFIRSTB BRITANNIA INDIGO
INDUSINDBK ADANIENSOL HYUNDAI ICICIBANK ICICIGI JSWENERGY KALYANKJIL KAYNES
LAURUSLABS INOXWIND LT LTF LUPIN DABUR IOC ASIANPAINT MARUTI MAXHEALTH JSWSTEEL
JUBLFOOD KOTAKBANK NAVINFLUOR NTPC ATHERENERG DMART LICHSGFIN PAGEIND PATANJALI
M&M MANKIND PAYTM PGEL AUROPHARMA AMBUJACEM MCX PIIND PNBHOUSING AXISBANK
PREMIERENE GODREJCP NAUKRI RVNL SAIL SBILIFE SBIN BANKBARODA SHRIRAMFIN SONACOMS
NYKAA SUPREMEIND SWIGGY TATAELXSI TATASTEEL TRENT PNB POLICYBZR HINDUNILVR
TVSMOTOR PRESTIGE RECLTD UNOMINDA UPL SBICARD SHREECEM BAJAJ-AUTO SOLARINDS VEDL
VOLTAS ICICILIFE SUNPHARMA ZYDUSLIFE TCS ITC TITAN BEL TORNTPHARM BHARTIARTL KEI
CAMS VMM CANBK WAAREEENER WIPRO CGPOWER COROMANDEL CUMMINSIND MARICO NATIONALUM
NESTLEIND COFORGE FEDERALBNK CONCOR NMDC OFSS ONGC GODFRYPHLP HDFCLIFE RADICO
HINDALCO TATACONSUM INDHOTEL TATAPOWER INDIANB INDUSTOWER IRFC JINDALSTEL
UNITDSPR HCLTECH KPITTECH LICI LODHA MAHABANK ENRIN MAZDOCK GODREJPROP
MOTILALOFS MUTHOOTFIN JIOFIN NBCC HDFCBANK NHPC MANAPPURAM OBEROIRLTY INFY
PERSISTENT PFC MOTHERSON PHOENIXLTD NAM-INDIA PIDILITIND KARURVYSYA KFINTECH OIL
LTM POWERGRID RBLBANK RELIANCE MPHASIS SUZLON SAGILITY TIINDIA UJJIVANSFB
POWERINDIA ULTRACEMCO UNIONBANK VBL SYRMA TECHM FORCEMOT GAIL HINDPETRO
DATAPATTNS PETRONET SRF BPCL POLYCAB SIEMENS MFSL COALINDIA YESBANK TMPV IDEA
""".split()

IST = dt.timezone(dt.timedelta(hours=5, minutes=30))


def log(msg: str) -> None:
    print(msg, flush=True)


# --------------------------------------------------------------------------
# UNIVERSE
# --------------------------------------------------------------------------
def _http_get(url: str, timeout: int = 25) -> str:
    import requests

    headers = {
        "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                       "(KHTML, like Gecko) Chrome/126.0 Safari/537.36"),
        "Accept": "text/csv,text/plain,*/*",
        "Referer": "https://www.nseindia.com/",
    }
    resp = requests.get(url, headers=headers, timeout=timeout)
    resp.raise_for_status()
    return resp.text


def parse_fno_lots(text: str) -> list[str]:
    """Stock symbols from NSE's fo_mktlots.csv (index contracts dropped)."""
    sections: list[list[str]] = []
    for row in csv.reader(io.StringIO(text)):
        if len(row) < 2:
            continue
        sym = row[1].strip().upper()
        if not sym:
            continue
        if sym == "SYMBOL":          # each block (indices, then stocks) has its own header
            sections.append([])
            continue
        if not sections:
            sections.append([])
        sections[-1].append(sym)
    if not sections:
        return []
    picked = sections[-1] if len(sections) >= 2 else [s for sec in sections for s in sec]
    seen, out = set(), []
    for s in picked:
        if "NIFTY" in s or s in seen:
            continue
        seen.add(s)
        out.append(s)
    return out


def load_fno_universe(universe_file: str | None = None) -> tuple[list[str], str]:
    """Returns (symbols, where they came from)."""
    if universe_file:
        lines = Path(universe_file).read_text(encoding="utf-8").splitlines()
        syms = [ln.strip().upper() for ln in lines if ln.strip() and not ln.startswith("#")]
        return syms, f"custom list ({Path(universe_file).name})"

    cache = DATA_DIR / "fno_universe.txt"
    try:
        syms = parse_fno_lots(_http_get(FNO_LOTS_URL))
        if len(syms) < 100:
            raise ValueError(f"only {len(syms)} symbols parsed")
        DATA_DIR.mkdir(exist_ok=True)
        today = dt.datetime.now(IST).date().isoformat()
        cache.write_text(f"# NSE F&O stocks, fetched {today}\n" + "\n".join(syms) + "\n",
                         encoding="utf-8")
        return syms, f"NSE live list ({today})"
    except Exception as exc:  # noqa: BLE001 - any failure falls back to cache
        log(f"  F&O list: live fetch failed ({type(exc).__name__}); falling back")

    if cache.exists():
        lines = cache.read_text(encoding="utf-8").splitlines()
        stamp = lines[0].split("fetched")[-1].strip() if lines and lines[0].startswith("#") else "?"
        syms = [ln.strip() for ln in lines if ln.strip() and not ln.startswith("#")]
        if syms:
            return syms, f"cached NSE list ({stamp})"
    return list(FNO_SNAPSHOT), f"built-in snapshot ({FNO_SNAPSHOT_DATE})"


def load_nifty500() -> tuple[dict[str, str], str]:
    """Returns ({symbol: industry}, source). Empty dict if nothing is available."""
    cache = DATA_DIR / "nifty500.csv"

    def parse(text: str) -> dict[str, str]:
        df = pd.read_csv(io.StringIO(text))
        df.columns = [c.strip() for c in df.columns]
        if "Symbol" not in df.columns:
            raise ValueError("no Symbol column")
        ind = df["Industry"] if "Industry" in df.columns else pd.Series([""] * len(df))
        out = {str(s).strip().upper(): str(i).strip() for s, i in zip(df["Symbol"], ind)}
        if len(out) < 400:
            raise ValueError(f"only {len(out)} constituents parsed")
        return out

    for url in NIFTY500_URLS:
        try:
            text = _http_get(url)
            members = parse(text)
            DATA_DIR.mkdir(exist_ok=True)
            cache.write_text(text, encoding="utf-8")
            return members, "live"
        except Exception as exc:  # noqa: BLE001
            log(f"  Nifty 500 list: {url.split('/')[2]} failed ({type(exc).__name__})")
    if cache.exists():
        try:
            stamp = dt.date.fromtimestamp(cache.stat().st_mtime).isoformat()
            return parse(cache.read_text(encoding="utf-8")), f"cache ({stamp})"
        except Exception as exc:  # noqa: BLE001
            log(f"  Nifty 500 list: cache unreadable ({exc})")
    return {}, "unavailable"


# --------------------------------------------------------------------------
# PRICES
# --------------------------------------------------------------------------
def to_yahoo(symbol: str) -> str:
    return symbol if symbol.startswith("^") else f"{symbol}.NS"


def _clean(frame: pd.DataFrame) -> pd.DataFrame | None:
    need = ["Open", "High", "Low", "Close", "Volume"]
    if frame is None or frame.empty or any(c not in frame.columns for c in need):
        return None
    out = frame[need].copy()
    out = out.dropna(subset=["Close", "High", "Low"])
    if out.empty:
        return None
    idx = pd.to_datetime(out.index)
    if getattr(idx, "tz", None) is not None:
        idx = idx.tz_localize(None)
    out.index = idx.normalize()
    out = out[~out.index.duplicated(keep="last")].sort_index()
    out["Volume"] = out["Volume"].fillna(0)
    return out.astype(float)


def download_prices(symbols: list[str], period: str = HISTORY_PERIOD) -> dict[str, pd.DataFrame]:
    """Daily OHLCV per symbol via Yahoo Finance. Missing symbols are simply absent."""
    import yfinance as yf

    def fetch(batch: list[str]) -> dict[str, pd.DataFrame]:
        tickers = [to_yahoo(s) for s in batch]
        raw = None
        for attempt in range(3):
            try:
                raw = yf.download(tickers, period=period, interval="1d", auto_adjust=True,
                                  group_by="ticker", threads=True, progress=False)
                if raw is not None and not raw.empty:
                    break
            except Exception as exc:  # noqa: BLE001
                log(f"    download error ({exc}); retrying")
            time.sleep(4 * (attempt + 1))
        got: dict[str, pd.DataFrame] = {}
        if raw is None or raw.empty:
            return got
        for sym, tkr in zip(batch, tickers):
            try:
                sub = raw[tkr] if isinstance(raw.columns, pd.MultiIndex) else raw
            except KeyError:
                continue
            cleaned = _clean(sub)
            if cleaned is not None:
                got[sym] = cleaned
        return got

    prices: dict[str, pd.DataFrame] = {}
    for i in range(0, len(symbols), 100):
        batch = symbols[i:i + 100]
        prices.update(fetch(batch))
        log(f"    {min(i + 100, len(symbols))}/{len(symbols)} requested, {len(prices)} loaded")
        time.sleep(1)
    missing = [s for s in symbols if s not in prices]
    if missing:
        time.sleep(5)
        prices.update(fetch(missing))
    return prices


def drop_partial_bar(prices: dict[str, pd.DataFrame], now: dt.datetime) -> bool:
    """If run before the close has settled, ignore today's incomplete bar."""
    if now.hour * 60 + now.minute >= 15 * 60 + 45:
        return False
    today = pd.Timestamp(now.date())
    dropped = False
    for sym, df in list(prices.items()):
        if len(df) and df.index[-1] == today:
            prices[sym] = df.iloc[:-1]
            dropped = True
    return dropped


# --------------------------------------------------------------------------
# CALCULATIONS
# --------------------------------------------------------------------------
def tick_size(price: float) -> float:
    """Coarser ticks at higher prices so every level is a valid order price."""
    if price < 1000:
        return 0.05
    if price < 5000:
        return 0.10
    if price < 10000:
        return 0.50
    if price < 20000:
        return 1.00
    return 5.00


def round_tick(price: float, mode: str = "nearest") -> float:
    t = tick_size(price)
    q = price / t
    n = math.ceil(q - 1e-9) if mode == "up" else math.floor(q + 1e-9) if mode == "down" else round(q)
    return round(n * t, 2)


def wilder_atr(df: pd.DataFrame, period: int = ATR_PERIOD) -> pd.Series:
    prev_close = df["Close"].shift(1)
    tr = pd.concat([df["High"] - df["Low"],
                    (df["High"] - prev_close).abs(),
                    (df["Low"] - prev_close).abs()], axis=1).max(axis=1)
    return tr.ewm(alpha=1.0 / period, adjust=False, min_periods=period).mean()


def stock_metrics(df: pd.DataFrame) -> dict | None:
    """Everything the filters need for one stock, as plain Python numbers."""
    longest = max(RS_WEIGHTS)
    if len(df) < longest + 1:
        return None
    close, high = df["Close"], df["High"]
    last = float(close.iloc[-1])
    sma150 = close.rolling(150).mean()
    sma200 = close.rolling(200).mean()
    ema20 = float(close.ewm(span=20, adjust=False).mean().iloc[-1])
    atr = float(wilder_atr(df).iloc[-1])
    high52 = float(high.iloc[-252:].max())
    avg_value_cr = float((close * df["Volume"]).iloc[-LIQUIDITY_WINDOW:].mean() / 1e7)

    rs_score = 0.0
    for sessions, weight in RS_WEIGHTS.items():
        rs_score += weight * (last / float(close.iloc[-1 - sessions]) - 1.0)

    s150, s200 = float(sma150.iloc[-1]), float(sma200.iloc[-1])
    s150_prev = float(sma150.iloc[-1 - MA_RISING_LOOKBACK])
    s200_prev = float(sma200.iloc[-1 - MA_RISING_LOOKBACK])
    if any(math.isnan(x) for x in (s150, s200, s150_prev, s200_prev, atr)) or last <= 0:
        return None

    return {
        "close": last,
        "sma150": s150,
        "sma200": s200,
        "sma150_rising": bool(s150 > s150_prev),
        "sma200_rising": bool(s200 > s200_prev),
        "ema20": ema20,
        "atr": atr,
        "high52": high52,
        "pct_below_high": float((1.0 - last / high52) * 100.0),
        "pct_above_ema20": float((last / ema20 - 1.0) * 100.0),
        "avg_value_cr": avg_value_cr,
        "rs_score": float(rs_score),
        "swing_high": float(high.iloc[-SWING_LOOKBACK:].max()),
        "last_date": df.index[-1],
    }


def rs_rating(score: float, reference_sorted: np.ndarray) -> int:
    """Percentile (1-99) of a stock's weighted return within the reference set."""
    pct = np.searchsorted(reference_sorted, score, side="right") / len(reference_sorted) * 100.0
    return int(min(99, max(1, round(float(pct)))))


def passes_liquidity(m: dict) -> bool:
    return bool(m["close"] >= MIN_PRICE and m["avg_value_cr"] >= MIN_AVG_VALUE_CR)


def passes_template(m: dict) -> bool:
    return bool(m["close"] > m["sma150"] and m["close"] > m["sma200"]
                and m["sma150_rising"] and m["sma200_rising"]
                and m["pct_below_high"] <= TEMPLATE_MAX_BELOW_HIGH)


def tier_a_misses(m: dict) -> list[str]:
    """Reasons a template-passer is not Tier A (empty list = qualifies)."""
    why = []
    if m["rs"] < TIER_A_MIN_RS:
        why.append(f"RS {m['rs']} < {TIER_A_MIN_RS}")
    if m["pct_below_high"] > TIER_A_MAX_BELOW_HIGH:
        why.append(f"{m['pct_below_high']:.1f}% below high")
    if m["pct_above_ema20"] > TIER_A_MAX_ABOVE_EMA20:
        why.append(f"{m['pct_above_ema20']:.1f}% above 20-EMA")
    return why


def trade_levels(m: dict) -> dict:
    entry = round_tick(m["swing_high"] * (1.0 + ENTRY_BUFFER_PCT / 100.0), "up")
    stop = round_tick(entry - STOP_ATR_MULT * m["atr"], "down")
    risk = entry - stop
    return {
        "entry": entry,
        "stop": stop,
        "risk_pct": round(risk / entry * 100.0, 2),
        "t1": round_tick(entry + T1_R_MULT * risk),
        "t2": round_tick(entry + T2_R_MULT * risk),
    }


def benchmark_context(df: pd.DataFrame | None) -> dict | None:
    if df is None or len(df) < 201:
        return None
    close = df["Close"]
    last = float(close.iloc[-1])
    sma200 = float(close.rolling(200).mean().iloc[-1])
    ctx = {"close": last, "sma200": sma200, "above_200": bool(last > sma200),
           "date": df.index[-1].date().isoformat()}
    if len(close) > 63:
        ctx["ret_3m"] = float((last / float(close.iloc[-64]) - 1.0) * 100.0)
    return ctx


# --------------------------------------------------------------------------
# SCAN
# --------------------------------------------------------------------------
def run_scan(universe_file: str | None = None, top_n: int = TOP_N) -> dict:
    now = dt.datetime.now(IST)

    log("1. Universe")
    fno, fno_source = load_fno_universe(universe_file)
    n500, n500_source = load_nifty500()
    log(f"   F&O stocks: {len(fno)} from {fno_source}")
    log(f"   Nifty 500 constituents: {len(n500)} ({n500_source})")

    log("   Downloading prices")
    all_symbols = list(dict.fromkeys(list(fno) + sorted(n500)))
    prices = download_prices(all_symbols + [BENCHMARK_TICKER])
    partial = drop_partial_bar(prices, now)
    if partial:
        log("   Market not yet closed: ignoring today's partial bar")
    bench = benchmark_context(prices.pop(BENCHMARK_TICKER, None))

    fno_loaded = [s for s in fno if s in prices]
    if len(fno_loaded) < MIN_DATA_COVERAGE * len(fno):
        raise RuntimeError(f"price data loaded for only {len(fno_loaded)} of {len(fno)} "
                           "F&O stocks; not publishing")

    as_of = max(prices[s].index[-1] for s in fno_loaded)
    metrics: dict[str, dict] = {}
    for sym, df in prices.items():
        m = stock_metrics(df)
        if m is None or (as_of - m["last_date"]).days > 7:   # short history or stale quote
            continue
        metrics[sym] = m

    # Step 4: RS reference set. Nifty 500 if we have it, else the F&O stocks themselves.
    ref_syms = [s for s in n500 if s in metrics]
    rs_reference = f"Nifty 500 ({len(ref_syms)} stocks)"
    if len(ref_syms) < 300:
        ref_syms = [s for s in fno if s in metrics]
        rs_reference = f"F&O universe only ({len(ref_syms)} stocks; Nifty 500 list unavailable)"
    reference = np.sort(np.array([metrics[s]["rs_score"] for s in ref_syms], dtype=float))

    scanned = [s for s in fno if s in metrics]
    for s in scanned:
        metrics[s]["rs"] = rs_rating(metrics[s]["rs_score"], reference)

    log("2. Liquidity filter")
    liquid = [s for s in scanned if passes_liquidity(metrics[s])]
    log(f"   {len(liquid)} of {len(scanned)} pass")

    log("3. Uptrend template")
    template = [s for s in liquid if passes_template(metrics[s])]
    log(f"   {len(template)} pass")

    log("4-5. RS rating and Tier A")
    qualifiers = [s for s in template if not tier_a_misses(metrics[s])]
    qualifiers.sort(key=lambda s: (-metrics[s]["rs"], metrics[s]["pct_below_high"], s))
    top = qualifiers[:top_n]
    log(f"   {len(qualifiers)} qualify, keeping top {len(top)}")

    def base_row(sym: str) -> dict:
        m = metrics[sym]
        return {
            "symbol": sym,
            "industry": n500.get(sym, ""),
            "close": round(m["close"], 2),
            "rs": int(m["rs"]),
            "pct_below_high": round(m["pct_below_high"], 2),
            "pct_above_ema20": round(m["pct_above_ema20"], 2),
            "avg_value_cr": round(m["avg_value_cr"], 1),
            "high52": round(m["high52"], 2),
            "atr": round(m["atr"], 2),
        }

    log("6. Trade levels")
    tier_a_rows = []
    for rank, sym in enumerate(top, 1):
        row = {"rank": rank, **base_row(sym), **trade_levels(metrics[sym])}
        tier_a_rows.append(row)

    template_rows = []
    for sym in sorted(template, key=lambda s: (-metrics[s]["rs"], metrics[s]["pct_below_high"], s)):
        misses = tier_a_misses(metrics[sym])
        if sym in top:
            status = "Tier A"
        elif not misses:
            status = f"Qualifies, outside top {top_n}"
        else:
            status = "; ".join(misses)
        template_rows.append({**base_row(sym), "status": status})

    return {
        "as_of": as_of.date().isoformat(),
        "generated_at": now.strftime("%Y-%m-%d %H:%M IST"),
        "partial_bar_dropped": partial,
        "universe_source": fno_source,
        "rs_reference": rs_reference,
        "benchmark": bench,
        "funnel": {
            "universe": len(fno),
            "scanned": len(scanned),
            "liquid": len(liquid),
            "template": len(template),
            "tier_a_qualifiers": len(qualifiers),
            "shown": len(top),
        },
        "not_scanned": [s for s in fno if s not in metrics],
        "settings": {
            "min_price": MIN_PRICE, "min_avg_value_cr": MIN_AVG_VALUE_CR,
            "template_max_below_high": TEMPLATE_MAX_BELOW_HIGH,
            "rs_weights": {str(k): v for k, v in RS_WEIGHTS.items()},
            "tier_a_min_rs": TIER_A_MIN_RS, "tier_a_max_below_high": TIER_A_MAX_BELOW_HIGH,
            "tier_a_max_above_ema20": TIER_A_MAX_ABOVE_EMA20, "top_n": top_n,
            "swing_lookback": SWING_LOOKBACK, "entry_buffer_pct": ENTRY_BUFFER_PCT,
            "atr_period": ATR_PERIOD, "stop_atr_mult": STOP_ATR_MULT,
            "t1_r_mult": T1_R_MULT, "t2_r_mult": T2_R_MULT,
        },
        "tier_a": tier_a_rows,
        "template": template_rows,
    }


# --------------------------------------------------------------------------
# PUBLISH
# --------------------------------------------------------------------------
PAGE_CSS = """
:root{--bg:#f6f5f1;--card:#ffffff;--ink:#1b1f1d;--muted:#66706b;--line:#e2e0d8;
--accent:#0f6b4f;--accent-soft:#e3f1eb;--warn:#a2530a;--warn-soft:#fbeedd;--stop:#a23a2c;}
@media (prefers-color-scheme:dark){:root{--bg:#121514;--card:#1a1f1d;--ink:#e9ece9;
--muted:#96a09b;--line:#2b322f;--accent:#58c79f;--accent-soft:#173328;--warn:#e6a55a;
--warn-soft:#3a2a15;--stop:#ec8575;}}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--ink);
font:15px/1.5 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif}
main{max-width:1120px;margin:0 auto;padding:28px 18px 48px}
h1{font-size:24px;margin:0 0 2px;letter-spacing:-.01em}
.sub{color:var(--muted);margin:0 0 20px}
.funnel{display:grid;grid-template-columns:repeat(5,1fr);gap:10px;margin-bottom:14px}
.step{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:12px 14px}
.step b{display:block;font-size:24px;font-variant-numeric:tabular-nums;line-height:1.2}
.step span{color:var(--muted);font-size:13px}
.step.last{border-color:var(--accent)}
.step.last b{color:var(--accent)}
.note{border-radius:10px;padding:10px 14px;margin-bottom:14px;font-size:14px;
background:var(--accent-soft)}
.note.warn{background:var(--warn-soft);color:var(--warn)}
.tabs{display:flex;gap:6px;margin:22px 0 10px}
.tabs button{font:inherit;font-weight:600;color:var(--muted);background:none;
border:1px solid var(--line);border-radius:999px;padding:6px 14px;cursor:pointer}
.tabs button[aria-selected=true]{color:var(--card);background:var(--ink);border-color:var(--ink)}
.wrap{overflow-x:auto;background:var(--card);border:1px solid var(--line);border-radius:10px}
table{border-collapse:collapse;width:100%;min-width:760px}
th,td{padding:9px 12px;text-align:right;white-space:nowrap;
border-bottom:1px solid var(--line);font-variant-numeric:tabular-nums}
th{font-size:12px;font-weight:600;color:var(--muted);text-transform:uppercase;letter-spacing:.04em}
tr:last-child td{border-bottom:0}
th.l,td.l{text-align:left}
td.sym a{color:var(--ink);font-weight:700;text-decoration:none}
td.sym a:hover{color:var(--accent);text-decoration:underline}
td.sym small{display:block;color:var(--muted);font-weight:400;font-size:12px}
td.buy{color:var(--accent);font-weight:700}
td.stop{color:var(--stop)}
td.status{text-align:left;color:var(--muted);white-space:normal;min-width:180px}
td.status.a{color:var(--accent);font-weight:600}
.rs{display:inline-block;min-width:30px;text-align:center;border-radius:6px;padding:1px 6px;
background:var(--accent-soft);color:var(--accent);font-weight:700}
.empty{padding:28px;text-align:center;color:var(--muted)}
footer{color:var(--muted);font-size:13px;margin-top:22px}
footer p{margin:0 0 6px}
@media (max-width:640px){.funnel{grid-template-columns:repeat(2,1fr)}h1{font-size:21px}}
"""

PAGE_JS = """
document.querySelectorAll('.tabs button').forEach(function(btn){
  btn.addEventListener('click',function(){
    document.querySelectorAll('.tabs button').forEach(function(b){
      b.setAttribute('aria-selected', b===btn ? 'true' : 'false');});
    document.querySelectorAll('.panel').forEach(function(p){
      p.hidden = p.id !== btn.dataset.panel;});
  });
});
"""


def _num(x: float, places: int = 2) -> str:
    return f"{x:,.{places}f}"


def _symbol_cell(row: dict) -> str:
    sym = row["symbol"]
    tv = sym.replace("&", "_").replace("-", "_")
    link = f"https://www.tradingview.com/chart/?symbol=NSE%3A{tv}"
    industry = f"<small>{html.escape(row['industry'])}</small>" if row.get("industry") else ""
    return (f'<td class="l sym"><a href="{link}" target="_blank" rel="noopener">'
            f"{html.escape(sym)}</a>{industry}</td>")


def render_page(scan: dict) -> str:
    f, s = scan["funnel"], scan["settings"]
    as_of = dt.date.fromisoformat(scan["as_of"]).strftime("%a %d %b %Y")

    steps = [
        (f["universe"], "F&amp;O stocks"),
        (f["liquid"], f"Liquid (&ge; &#8377;{s['min_price']:g}, &ge; &#8377;{s['min_avg_value_cr']:g} cr/day)"),
        (f["template"], "In an uptrend"),
        (f["tier_a_qualifiers"], "Meet Tier A"),
        (f["shown"], f"Shown (top {s['top_n']})"),
    ]
    funnel = "".join(
        f'<div class="step{" last" if i == len(steps) - 1 else ""}"><b>{n}</b><span>{label}</span></div>'
        for i, (n, label) in enumerate(steps))

    notes = []
    b = scan.get("benchmark")
    if b:
        side = "above" if b["above_200"] else "below"
        r3 = f" &middot; 3-month return {b['ret_3m']:+.1f}%" if "ret_3m" in b else ""
        cls = "note" if b["above_200"] else "note warn"
        tail = "" if b["above_200"] else " Breakouts fail more often when the benchmark is below it."
        notes.append(f'<div class="{cls}">Nifty 500 at {_num(b["close"])}, {side} its 200-day '
                     f"average ({_num(b['sma200'])}){r3}.{tail}</div>")
    if "F&O universe only" in scan["rs_reference"]:
        notes.append('<div class="note warn">The Nifty 500 constituent list could not be loaded, '
                     "so RS is ranked within the F&amp;O stocks only for this run.</div>")
    if scan["not_scanned"]:
        names = ", ".join(html.escape(x) for x in scan["not_scanned"])
        notes.append(f'<div class="note warn">Not scanned (no price data or under a year of '
                     f"history): {names}</div>")

    if scan["tier_a"]:
        body = ""
        for r in scan["tier_a"]:
            body += (f"<tr><td>{r['rank']}</td>{_symbol_cell(r)}"
                     f"<td>{_num(r['close'])}</td>"
                     f'<td><span class="rs">{r["rs"]}</span></td>'
                     f"<td>{r['pct_below_high']:.1f}%</td>"
                     f"<td>{r['pct_above_ema20']:+.1f}%</td>"
                     f'<td class="buy">{_num(r["entry"])}</td>'
                     f'<td class="stop">{_num(r["stop"])}</td>'
                     f"<td>{r['risk_pct']:.2f}%</td>"
                     f"<td>{_num(r['t1'])}</td><td>{_num(r['t2'])}</td></tr>")
        tier_table = ('<div class="wrap"><table><thead><tr><th>#</th><th class="l">Stock</th>'
                      "<th>Close</th><th>RS</th><th>Below 52w high</th><th>vs 20-EMA</th>"
                      "<th>Buy above</th><th>Stop</th><th>Risk</th><th>T1</th><th>T2</th>"
                      f"</tr></thead><tbody>{body}</tbody></table></div>")
    else:
        tier_table = ('<div class="wrap"><div class="empty">No F&amp;O stock meets the Tier A '
                      "rules today. The uptrend list shows what is closest.</div></div>")

    if scan["template"]:
        body = ""
        for r in scan["template"]:
            cls = "status a" if r["status"] == "Tier A" else "status"
            body += (f"<tr>{_symbol_cell(r)}<td>{_num(r['close'])}</td>"
                     f'<td><span class="rs">{r["rs"]}</span></td>'
                     f"<td>{r['pct_below_high']:.1f}%</td>"
                     f"<td>{r['pct_above_ema20']:+.1f}%</td>"
                     f"<td>{_num(r['avg_value_cr'], 0)}</td>"
                     f'<td class="{cls}">{html.escape(r["status"])}</td></tr>')
        template_table = ('<div class="wrap"><table><thead><tr><th class="l">Stock</th><th>Close</th>'
                          "<th>RS</th><th>Below 52w high</th><th>vs 20-EMA</th>"
                          '<th>Avg value (&#8377; cr)</th><th class="l">Tier A check</th>'
                          f"</tr></thead><tbody>{body}</tbody></table></div>")
    else:
        template_table = '<div class="wrap"><div class="empty">No F&amp;O stock passes the uptrend template today.</div></div>'

    rules = (f"Tier A: RS &ge; {s['tier_a_min_rs']}, within {s['tier_a_max_below_high']:g}% of the "
             f"52-week high, at most {s['tier_a_max_above_ema20']:g}% above the 20-day EMA. "
             f"Buy above = highest high of the last {s['swing_lookback']} sessions + "
             f"{s['entry_buffer_pct']:g}%. Stop = entry &minus; {s['stop_atr_mult']:g} &times; "
             f"ATR({s['atr_period']}). T1 and T2 = entry + {s['t1_r_mult']:g}&times; and "
             f"{s['t2_r_mult']:g}&times; the risk.")

    return f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>F&amp;O Scanner &middot; {html.escape(scan['as_of'])}</title>
<style>{PAGE_CSS}</style></head>
<body><main>
<h1>F&amp;O momentum scanner</h1>
<p class="sub">Close of {as_of} &middot; generated {html.escape(scan['generated_at'])}</p>
<div class="funnel">{funnel}</div>
{''.join(notes)}
<div class="tabs" role="tablist">
<button role="tab" aria-selected="true" data-panel="p-tier">Tier A ({f['shown']})</button>
<button role="tab" aria-selected="false" data-panel="p-template">Uptrend list ({f['template']})</button>
</div>
<section class="panel" id="p-tier">{tier_table}</section>
<section class="panel" id="p-template" hidden>{template_table}</section>
<footer>
<p>{rules}</p>
<p>RS ranked against: {html.escape(scan['rs_reference'])}. F&amp;O list: {html.escape(scan['universe_source'])}.
Prices from Yahoo Finance, adjusted for splits and dividends.</p>
<p>A rules-based screen for your own review, not a recommendation to trade.</p>
</footer>
</main><script>{PAGE_JS}</script></body></html>
"""


def publish(scan: dict, out_dir: Path) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "scan.json").write_text(json.dumps(scan, indent=2), encoding="utf-8")

    columns = ["rank", "symbol", "industry", "close", "rs", "pct_below_high", "pct_above_ema20",
               "avg_value_cr", "high52", "atr", "entry", "stop", "risk_pct", "t1", "t2"]
    table = pd.DataFrame(scan["tier_a"], columns=columns)
    table.insert(0, "as_of", scan["as_of"])
    table.to_csv(out_dir / "tier_a.csv", index=False, encoding="utf-8")
    history = out_dir / "history"
    history.mkdir(exist_ok=True)
    table.to_csv(history / f"tier_a_{scan['as_of']}.csv", index=False, encoding="utf-8")

    page = out_dir / "index.html"
    page.write_text(render_page(scan), encoding="utf-8")
    return page


def print_table(scan: dict) -> None:
    rows = scan["tier_a"]
    log("")
    log(f"Tier A as of {scan['as_of']} (RS vs {scan['rs_reference']})")
    if not rows:
        log("  No stock meets the Tier A rules today.")
        return
    log(f"  {'#':>2} {'SYMBOL':<12}{'CLOSE':>10}{'RS':>4}{'BUY ABOVE':>11}{'STOP':>10}"
        f"{'RISK%':>7}{'T1':>10}{'T2':>10}")
    for r in rows:
        log(f"  {r['rank']:>2} {r['symbol']:<12}{r['close']:>10.2f}{r['rs']:>4}{r['entry']:>11.2f}"
            f"{r['stop']:>10.2f}{r['risk_pct']:>7.2f}{r['t1']:>10.2f}{r['t2']:>10.2f}")


def main() -> int:
    ap = argparse.ArgumentParser(description="NSE F&O momentum scanner")
    ap.add_argument("--universe-file", help="text file with one NSE symbol per line "
                                            "(overrides the live F&O list)")
    ap.add_argument("--top", type=int, default=TOP_N, help="rows to keep in Tier A")
    ap.add_argument("--out", default=str(BASE_DIR / "docs"), help="output folder")
    ap.add_argument("--open", action="store_true", help="open the page when done")
    args = ap.parse_args()

    try:
        scan = run_scan(args.universe_file, args.top)
    except Exception as exc:  # noqa: BLE001
        log(f"SCAN FAILED: {exc}")
        return 1
    log("7. Publish")
    page = publish(scan, Path(args.out))
    print_table(scan)
    log(f"\nPage: {page}")
    if args.open:
        webbrowser.open(page.as_uri())
    return 0


if __name__ == "__main__":
    sys.exit(main())
