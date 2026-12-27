#!/usr/bin/env python3
"""
Coinbase Scanner + Paper Trader (prototype)
===========================================
Scans established coins listed on Coinbase. For brand-new tokens on
decentralized exchanges, use dex_scanner.py instead.

What it does, in plain terms:
  1. Every few minutes it downloads free public market data from Coinbase
     (prices and hourly volume for every coin you can trade in USD) and
     CoinGecko (market cap and "trending" coins).
  2. It looks for two things: VOLUME SPIKES (a coin suddenly trading much more
     than usual) and NEW LISTINGS (coins Coinbase added in the last week).
  3. It gives each coin a SETUP SCORE from 0 to 100. The score is a checklist
     of simple rules, and the dashboard shows exactly which rules added or
     removed points. It is NOT a probability and NOT a promise of profit.
  4. When a coin scores high enough, a PAPER trader "buys" it with fake money
     (starting at $100), including realistic fees, and later sells it at a
     take-profit, a stop-loss or a time limit. Over time this tells you how
     often high scores actually worked, which is the only honest way to
     measure the "likelihood" of a trade working.

It never places real trades and needs no API keys or account access.

Run it:   python3 coinbase_scanner.py          (then open http://localhost:8764)
Test it:  python3 coinbase_scanner.py --once   (one scan, prints the top coins, exits)

Only the Python standard library is used, so there is nothing to install.
"""

import argparse
import csv
import json
import math
import os
import ssl
import statistics
import sys
import threading
import time
import urllib.error
import urllib.request
import webbrowser
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

# --------------------------------------------------------------------------
# Settings. Change these freely; they are explained in README.md.
# --------------------------------------------------------------------------
CONFIG = {
    "quote_currency": "USD",          # only scan coins you can buy with USD
    "scan_every_minutes": 5,          # how often to rescan the whole market
    "coingecko_every_minutes": 15,    # CoinGecko's free tier allows ~5 calls/min
    "coinbase_requests_per_second": 5,  # Coinbase's public limit is ~10/s
    "max_products": 500,              # safety cap on how many coins to scan

    # Fees. Check your real rate in Coinbase Advanced > Fees. The default is
    # the US entry-tier taker fee reported in late 2026. The simple "Buy"
    # button in the Coinbase app usually costs MORE than this.
    "fee_pct_per_side": 0.9,

    # Paper trading rules
    "signal_score": 60,               # paper-buy when score is at least this
    "paper_start_balance": 100.0,     # fake dollars
    "paper_trade_size_pct": 25,       # % of the paper balance per trade
    "paper_max_open": 3,              # never hold more than this many at once
    "take_profit_pct": 8.0,           # sell when up this much
    "stop_loss_pct": 4.0,             # sell when down this much
    "max_hold_hours": 48,             # sell anyway after this long
    "cooldown_hours": 12,             # don't re-buy the same coin right away

    "port": 8764,
}

STABLECOINS = {
    "USDT", "USDC", "DAI", "PYUSD", "EURC", "GUSD", "PAX", "USDP", "USDS",
    "RLUSD", "FDUSD", "TUSD", "USD1", "BUSD", "LUSD", "GYEN", "CBETH_PEG",
}

HERE = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(HERE, "data", "coinbase")
KNOWN_FILE = os.path.join(DATA_DIR, "known_products.json")
PAPER_FILE = os.path.join(DATA_DIR, "paper_account.json")
SIGNALS_FILE = os.path.join(DATA_DIR, "signals_log.csv")

COINBASE = "https://api.exchange.coinbase.com"
COINGECKO = "https://api.coingecko.com/api/v3"
USER_AGENT = "crypto-scanner-prototype/0.1"

NEW_LISTING_DAYS = 7


# --------------------------------------------------------------------------
# Small helpers
# --------------------------------------------------------------------------
def now_ts():
    return time.time()


def iso(ts):
    if ts is None:
        return None
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()


def log(msg):
    print(f"[{datetime.now().strftime('%H:%M:%S')}] {msg}", flush=True)


def load_json(path, default):
    try:
        with open(path) as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def save_json(path, obj):
    os.makedirs(DATA_DIR, exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(obj, f, indent=2)
    os.replace(tmp, path)


def _ssl_context():
    # Some Python installs on macOS ship without root certificates. If the
    # optional "certifi" package is installed we use it; otherwise the default.
    try:
        import certifi  # type: ignore
        return ssl.create_default_context(cafile=certifi.where())
    except ImportError:
        return ssl.create_default_context()


SSL_CTX = _ssl_context()


class RateLimited(Exception):
    pass


def get_json(url, timeout=20):
    req = urllib.request.Request(
        url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"}
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=SSL_CTX) as r:
            return json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        if e.code == 429:
            raise RateLimited(url) from e
        raise
    except urllib.error.URLError as e:
        if isinstance(e.reason, ssl.SSLCertVerificationError):
            raise RuntimeError(
                "SSL certificate check failed. On a Mac with Python from "
                "python.org, run 'Install Certificates.command' in your "
                "Python folder in Applications, or run: pip3 install certifi"
            ) from e
        raise


class Throttle:
    """Keeps us under Coinbase's public rate limit."""

    def __init__(self, per_second):
        self.gap = 1.0 / per_second
        self.last = 0.0

    def wait(self):
        delta = time.time() - self.last
        if delta < self.gap:
            time.sleep(self.gap - delta)
        self.last = time.time()


# --------------------------------------------------------------------------
# Data sources
# --------------------------------------------------------------------------
def coinbase_get(path, throttle, retries=3):
    for attempt in range(retries):
        throttle.wait()
        try:
            return get_json(COINBASE + path)
        except RateLimited:
            time.sleep(2 * (attempt + 1))
    raise RateLimited(path)


def fetch_products(throttle):
    return coinbase_get("/products", throttle)


def fetch_candles(product_id, throttle):
    # 300 hourly candles = the last ~12.5 days.
    # Each candle: [time, low, high, open, close, volume(in coins)]
    return coinbase_get(f"/products/{product_id}/candles?granularity=3600", throttle)


def fetch_ticker(product_id, throttle):
    return coinbase_get(f"/products/{product_id}/ticker", throttle)


def fetch_coingecko_markets():
    """Top 500 coins by market cap, keyed by lower-case symbol."""
    out = {}
    for page in (1, 2):
        url = (
            f"{COINGECKO}/coins/markets?vs_currency=usd&order=market_cap_desc"
            f"&per_page=250&page={page}&price_change_percentage=1h,24h,7d"
        )
        data = get_json(url)
        for c in data:
            sym = (c.get("symbol") or "").lower()
            # Many coins share a symbol. Keep the biggest one (list is sorted).
            if sym and sym not in out:
                out[sym] = {
                    "id": c.get("id"),
                    "name": c.get("name"),
                    "market_cap": c.get("market_cap"),
                    "rank": c.get("market_cap_rank"),
                }
        time.sleep(13)  # stay well under the keyless ~5 calls/minute limit
    return out


def fetch_coingecko_trending():
    data = get_json(f"{COINGECKO}/search/trending")
    return {
        (c["item"].get("symbol") or "").lower()
        for c in data.get("coins", [])
        if c.get("item")
    }


# --------------------------------------------------------------------------
# Turning candles into numbers
# --------------------------------------------------------------------------
def candle_metrics(candles):
    c = sorted(candles, key=lambda x: x[0])
    if len(c) < 30:
        return None
    t_last = c[-1][0]
    price = c[-1][4]
    if not price or price <= 0:
        return None

    def close_hours_ago(h):
        target = t_last - h * 3600
        val = None
        for row in c:
            if row[0] <= target:
                val = row[4]
            else:
                break
        return val

    def pct_change(h):
        old = close_hours_ago(h)
        if old and old > 0:
            return (price / old - 1) * 100
        return None

    # USD volume per hour, with missing hours counted as zero volume.
    usd_by_hour = {row[0]: row[5] * row[4] for row in c}

    def hourly_usd(start_h, end_h):
        # hours ago, inclusive start (newer) .. exclusive end (older)
        return [usd_by_hour.get(t_last - h * 3600, 0.0) for h in range(start_h, end_h)]

    vol_24h = sum(hourly_usd(0, 24))
    recent = hourly_usd(0, 3)                 # last 3 hours (newest is partial)
    baseline = hourly_usd(3, 3 + 168)         # the 7 days before that
    recent_avg = sum(recent) / 3
    base_med = statistics.median(baseline) if baseline else 0
    if base_med <= 0:
        base_med = sum(baseline) / len(baseline) if baseline else 0
    spike = (recent_avg / base_med) if base_med > 0 else None

    closes_24 = [row[4] for row in c if row[0] > t_last - 24 * 3600]
    closes_72 = [row[4] for row in c if row[0] > t_last - 72 * 3600]
    sma24 = sum(closes_24) / len(closes_24)
    sma72 = sum(closes_72) / len(closes_72)

    last72 = [row[4] for row in c[-73:]]
    rets = [
        (last72[i] / last72[i - 1] - 1) * 100
        for i in range(1, len(last72))
        if last72[i - 1] > 0
    ]
    volatility = statistics.pstdev(rets) if len(rets) > 5 else None

    span_hours = (t_last - c[0][0]) / 3600
    is_new = len(c) < 300 and span_hours < NEW_LISTING_DAYS * 24

    return {
        "price": price,
        "t_last": t_last,
        "ret_1h": pct_change(1),
        "ret_4h": pct_change(4),
        "ret_24h": pct_change(24),
        "ret_7d": pct_change(168),
        "vol_24h": vol_24h,
        "vol_recent_hourly": recent_avg,
        "vol_baseline_hourly": base_med,
        "spike": spike,
        "sma24": sma24,
        "sma72": sma72,
        "volatility": volatility,
        "history_hours": span_hours,
        "candle_new": is_new,
    }


# --------------------------------------------------------------------------
# The Setup Score. Every point is explained so you can see WHY.
# --------------------------------------------------------------------------
def fmt_pct(x):
    return "n/a" if x is None else f"{x:+.1f}%"


def score_coin(m, cg, spread_pct, is_new, trending):
    parts = []      # things that ADD points
    penalties = []  # things that REMOVE points

    # 1. Volume surge (0-30)
    spike = m["spike"]
    if spike is None:
        pts, why = 0, "Not enough trading history to measure normal volume."
    elif spike <= 1:
        pts, why = 0, f"Volume is {spike:.1f}x normal: no surge."
    else:
        pts = min(30.0, (spike - 1) / 3 * 30)
        why = (f"Last 3 hours traded {spike:.1f}x the usual hourly volume. "
               "4x or more earns full points.")
    parts.append({"name": "Volume surge", "points": pts, "max": 30, "why": why})

    # 2. Price confirms the volume (0-20)
    r4 = m["ret_4h"]
    if r4 is None:
        pts, why = 0, "No 4-hour price change available."
    elif r4 < 0:
        pts, why = 0, (f"Price is {fmt_pct(r4)} over 4h. Heavy volume while the "
                       "price falls usually means people are selling.")
    elif r4 < 1:
        pts, why = r4 * 10, f"Price is only {fmt_pct(r4)} over 4h: weak confirmation."
    elif r4 <= 10:
        pts, why = 20, f"Price is {fmt_pct(r4)} over 4h: buyers are pushing it up."
    else:
        pts = max(0.0, 20 - (r4 - 10) * 2)
        why = f"Price already jumped {fmt_pct(r4)} in 4h: some of the move is gone."
    parts.append({"name": "Price confirms", "points": pts, "max": 20, "why": why})

    # 3. Trend (0-15)
    pts, bits = 0, []
    if m["price"] > m["sma24"]:
        pts += 7
        bits.append("above its 24h average")
    else:
        bits.append("below its 24h average")
    if m["sma24"] > m["sma72"]:
        pts += 8
        bits.append("24h average above 3-day average")
    else:
        bits.append("24h average below 3-day average")
    parts.append({"name": "Trend", "points": pts, "max": 15,
                  "why": "Price is " + ", ".join(bits) + "."})

    # 4. Liquidity (0-20): can you get in and out without losing to slippage?
    v = m["vol_24h"]
    if v < 1e5:
        pts = 0
    else:
        pts = min(20.0, (math.log10(v) - 5) / 3 * 20)
    parts.append({"name": "Liquidity", "points": pts, "max": 20,
                  "why": f"${v:,.0f} traded on Coinbase in 24h. "
                         "$100M+ earns full points; under $100k earns none."})

    # 5. Not chasing a pump (0-15)
    r24 = m["ret_24h"]
    if r24 is None:
        pts, why = 7, "No 24h change available yet."
    elif r24 <= 15:
        pts, why = 15, f"Up {fmt_pct(r24)} in 24h: not an obvious pump yet."
    elif r24 < 40:
        pts = 15 * (40 - r24) / 25
        why = f"Already {fmt_pct(r24)} in 24h: late buyers often get caught."
    else:
        pts, why = 0, f"Already {fmt_pct(r24)} in 24h: classic pump territory."
    parts.append({"name": "Not chasing", "points": pts, "max": 15, "why": why})

    # Risk penalties
    if is_new:
        penalties.append({"name": "New listing", "points": -15,
                          "why": "Listed on Coinbase in the last 7 days. New coins "
                                 "swing wildly and many fade after launch hype."})
    if cg is None:
        penalties.append({"name": "Small or unknown", "points": -10,
                          "why": "Not in CoinGecko's top 500 by market cap. Smaller "
                                 "projects carry more scam, rug-pull and delisting risk."})
    elif (cg.get("market_cap") or 0) < 50e6:
        penalties.append({"name": "Tiny market cap", "points": -10,
                          "why": f"Market cap ${cg.get('market_cap') or 0:,.0f} is under "
                                 "$50M, so a few big holders can move the price."})
    if spread_pct is not None and spread_pct > 0.5:
        penalties.append({"name": "Wide spread", "points": -10,
                          "why": f"Buy and sell prices are {spread_pct:.2f}% apart, "
                                 "which you lose immediately on entry."})
    vol = m["volatility"]
    if vol is not None and vol > 3:
        penalties.append({"name": "Very jumpy", "points": -5,
                          "why": f"Moves {vol:.1f}% per hour on average, so a "
                                 "stop-loss is easily hit by noise."})

    total = sum(p["points"] for p in parts) + sum(p["points"] for p in penalties)
    total = max(0, min(100, round(total)))
    for p in parts:
        p["points"] = round(p["points"], 1)

    if total >= 75:
        label = "Strong setup"
    elif total >= 60:
        label = "Setup"
    elif total >= 40:
        label = "Watch"
    else:
        label = "Weak"

    flags = []
    if spike is not None and spike >= 2:
        flags.append("volume_spike")
    if is_new:
        flags.append("new_listing")
    if trending:
        flags.append("trending")
    return total, label, parts, penalties, flags


def breakeven_pct(spread_pct):
    # You pay the fee twice (buy and sell) and cross the spread once.
    return 2 * CONFIG["fee_pct_per_side"] + (spread_pct or 0)


# --------------------------------------------------------------------------
# Paper trading (fake money only)
# --------------------------------------------------------------------------
class PaperAccount:
    def __init__(self):
        d = load_json(PAPER_FILE, None)
        if not d:
            d = {"cash": CONFIG["paper_start_balance"],
                 "start_balance": CONFIG["paper_start_balance"],
                 "open": [], "closed": [], "next_id": 1}
        self.d = d

    def save(self):
        save_json(PAPER_FILE, self.d)

    def _close(self, pos, price, reason, ts):
        fee_rate = CONFIG["fee_pct_per_side"] / 100
        gross = pos["qty"] * price
        fee = gross * fee_rate
        self.d["cash"] += gross - fee
        pnl = gross - fee - pos["cost"]
        pos.update({
            "exit_price": price, "exit_time": ts, "exit_reason": reason,
            "pnl": round(pnl, 4), "pnl_pct": round(pnl / pos["cost"] * 100, 2),
            "fees_paid": round(pos["entry_fee"] + fee, 4),
        })
        self.d["closed"].append(pos)
        log(f"PAPER SELL {pos['product']} @ {price:.6g} ({reason}) P&L ${pnl:+.2f}")

    def update_exits(self, candles_by_product, ts):
        still_open = []
        for pos in self.d["open"]:
            candles = candles_by_product.get(pos["product"])
            if not candles:
                still_open.append(pos)
                continue
            c = sorted(candles, key=lambda x: x[0])
            exited = False
            # Only look at hourly candles that started after we bought, so we
            # don't count highs/lows from before the entry.
            for t, low, high, _o, _cl, _v in c:
                if t < pos["entry_time"]:
                    continue
                # If both levels were touched in one hour we assume the worse
                # one (the stop) happened first. Conservative on purpose.
                if low <= pos["stop_loss"]:
                    self._close(pos, pos["stop_loss"], "stop-loss", ts)
                    exited = True
                    break
                if high >= pos["take_profit"]:
                    self._close(pos, pos["take_profit"], "take-profit", ts)
                    exited = True
                    break
            if exited:
                continue
            last = c[-1][4]
            pos["last_price"] = last
            if ts - pos["entry_time"] > CONFIG["max_hold_hours"] * 3600:
                self._close(pos, last, "time limit", ts)
            else:
                still_open.append(pos)
        self.d["open"] = still_open

    def equity(self):
        return self.d["cash"] + sum(
            p["qty"] * p.get("last_price", p["entry_price"]) for p in self.d["open"]
        )

    def maybe_open(self, rows, ts):
        held = {p["product"] for p in self.d["open"]}
        recent = {
            p["product"] for p in self.d["closed"]
            if ts - p["exit_time"] < CONFIG["cooldown_hours"] * 3600
        }
        for r in sorted(rows, key=lambda r: -r["score"]):
            if r["score"] < CONFIG["signal_score"]:
                break
            if len(self.d["open"]) >= CONFIG["paper_max_open"]:
                break
            if r["product"] in held or r["product"] in recent:
                continue
            size = min(self.d["cash"], self.equity() * CONFIG["paper_trade_size_pct"] / 100)
            if size < 5:
                break
            fee = size * CONFIG["fee_pct_per_side"] / 100
            price = r["price"]
            pos = {
                "id": self.d["next_id"], "product": r["product"], "symbol": r["symbol"],
                "entry_time": ts, "entry_price": price, "last_price": price,
                "cost": round(size, 4), "entry_fee": round(fee, 4),
                "qty": (size - fee) / price,
                "take_profit": price * (1 + CONFIG["take_profit_pct"] / 100),
                "stop_loss": price * (1 - CONFIG["stop_loss_pct"] / 100),
                "score": r["score"], "label": r["label"],
            }
            self.d["next_id"] += 1
            self.d["cash"] -= size
            self.d["open"].append(pos)
            held.add(r["product"])
            log(f"PAPER BUY  {r['product']} @ {price:.6g} score {r['score']} size ${size:.2f}")

    def summary(self):
        closed = self.d["closed"]
        wins = [p for p in closed if p["pnl"] > 0]

        def band(lo, hi):
            sel = [p for p in closed if lo <= p["score"] < hi]
            w = [p for p in sel if p["pnl"] > 0]
            return {"trades": len(sel), "wins": len(w),
                    "win_rate": (len(w) / len(sel) * 100) if sel else None,
                    "avg_pnl_pct": (sum(p["pnl_pct"] for p in sel) / len(sel)) if sel else None}

        eq = self.equity()
        return {
            "cash": round(self.d["cash"], 2),
            "equity": round(eq, 2),
            "start_balance": self.d["start_balance"],
            "total_pnl": round(eq - self.d["start_balance"], 2),
            "total_fees": round(sum(p.get("fees_paid", 0) for p in closed)
                                + sum(p["entry_fee"] for p in self.d["open"]), 2),
            "open": self.d["open"],
            "closed": closed[-30:][::-1],
            "closed_count": len(closed),
            "win_rate": (len(wins) / len(closed) * 100) if closed else None,
            "bands": {"60-74": band(60, 75), "75-100": band(75, 101)},
        }


# --------------------------------------------------------------------------
# The scanner loop
# --------------------------------------------------------------------------
STATE_LOCK = threading.Lock()
STATE = {
    "status": "starting", "progress": None, "last_scan_finished": None,
    "next_scan_at": None, "errors": [], "rows": [], "coingecko": "not loaded yet",
    "paper": None,
}


def set_state(**kw):
    with STATE_LOCK:
        STATE.update(kw)


class Scanner:
    def __init__(self):
        self.throttle = Throttle(CONFIG["coinbase_requests_per_second"])
        self.cg_markets = {}
        self.cg_trending = set()
        self.cg_loaded_at = 0
        self.known = load_json(KNOWN_FILE, {})
        self.paper = PaperAccount()
        set_state(paper=self.paper.summary())

    def refresh_coingecko(self):
        if now_ts() - self.cg_loaded_at < CONFIG["coingecko_every_minutes"] * 60:
            return
        try:
            set_state(status="Loading market caps from CoinGecko…")
            self.cg_markets = fetch_coingecko_markets()
            time.sleep(13)
            self.cg_trending = fetch_coingecko_trending()
            self.cg_loaded_at = now_ts()
            set_state(coingecko=f"loaded {len(self.cg_markets)} coins at "
                                f"{datetime.now().strftime('%H:%M')}")
        except RateLimited:
            set_state(coingecko="CoinGecko rate limit hit; using older data")
            self.cg_loaded_at = now_ts() - CONFIG["coingecko_every_minutes"] * 60 + 120
        except Exception as e:  # noqa: BLE001
            set_state(coingecko=f"CoinGecko error: {e}")
            self.cg_loaded_at = now_ts() - CONFIG["coingecko_every_minutes"] * 60 + 120

    def build_row(self, p, m, spread_pct=None):
        sym = p["base_currency"]
        cg = self.cg_markets.get(sym.lower())
        first_seen = self.known.get(p["id"], {}).get("first_seen")
        seen_new = (first_seen is not None and not self.known[p["id"]].get("baseline")
                    and now_ts() - first_seen < NEW_LISTING_DAYS * 86400)
        is_new = m["candle_new"] or seen_new
        trending = sym.lower() in self.cg_trending
        score, label, parts, penalties, flags = score_coin(m, cg, spread_pct, is_new, trending)
        row = {
            "product": p["id"], "symbol": sym,
            "name": (cg or {}).get("name") or p.get("base_name") or sym,
            "price": m["price"],
            "ret_1h": m["ret_1h"], "ret_4h": m["ret_4h"],
            "ret_24h": m["ret_24h"], "ret_7d": m["ret_7d"],
            "vol_24h": m["vol_24h"], "spike": m["spike"],
            "volatility": m["volatility"],
            "market_cap": (cg or {}).get("market_cap"),
            "rank": (cg or {}).get("rank"),
            "spread_pct": spread_pct,
            "history_hours": m["history_hours"],
            "score": score, "label": label, "parts": parts,
            "penalties": penalties, "flags": flags,
            "breakeven_pct": breakeven_pct(spread_pct),
            "limit_only": bool(p.get("limit_only")),
            "_m": m, "_p": p,
        }
        if score >= CONFIG["signal_score"]:
            row["suggestion"] = {
                "action": "Paper BUY",
                "entry": m["price"],
                "take_profit": m["price"] * (1 + CONFIG["take_profit_pct"] / 100),
                "stop_loss": m["price"] * (1 - CONFIG["stop_loss_pct"] / 100),
                "max_hold_hours": CONFIG["max_hold_hours"],
                "net_if_tp": CONFIG["take_profit_pct"] - row["breakeven_pct"],
                "net_if_sl": -CONFIG["stop_loss_pct"] - row["breakeven_pct"],
            }
        return row

    def publish(self, rows):
        clean = []
        for r in sorted(rows, key=lambda r: (-r["score"], -(r["vol_24h"] or 0))):
            clean.append({k: v for k, v in r.items() if not k.startswith("_")})
        set_state(rows=clean)

    def scan_once(self):
        ts = now_ts()
        set_state(status="Fetching Coinbase product list…", progress=None, errors=[])
        products = fetch_products(self.throttle)
        q = CONFIG["quote_currency"]
        usd = [
            p for p in products
            if p.get("quote_currency") == q
            and p.get("status") == "online"
            and not p.get("trading_disabled")
            and not p.get("cancel_only")
            and not p.get("fx_stablecoin")
            and p.get("base_currency") not in STABLECOINS
        ]
        usd.sort(key=lambda p: p["id"])
        usd = usd[: CONFIG["max_products"]]

        # Track when we first saw each product, to spot new listings.
        first_run = not self.known
        for p in usd:
            if p["id"] not in self.known:
                self.known[p["id"]] = {"first_seen": ts, "baseline": first_run}
                if not first_run:
                    log(f"NEW LISTING spotted: {p['id']}")
        save_json(KNOWN_FILE, self.known)

        self.refresh_coingecko()

        rows, errors, candles_by_product = [], [], {}
        for i, p in enumerate(usd, 1):
            set_state(status="Scanning Coinbase markets", progress=f"{i}/{len(usd)}")
            try:
                candles = fetch_candles(p["id"], self.throttle)
            except Exception as e:  # noqa: BLE001
                errors.append(f"{p['id']}: {e}")
                continue
            if not isinstance(candles, list):
                continue
            candles_by_product[p["id"]] = candles
            m = candle_metrics(candles)
            if m:
                rows.append(self.build_row(p, m))
            if i % 25 == 0:
                self.publish(rows)

        # Check the real bid/ask spread for the top candidates and rescore.
        rows.sort(key=lambda r: -r["score"])
        set_state(status="Checking spreads on top candidates…", progress=None)
        for j, r in enumerate(rows[:25]):
            try:
                t = fetch_ticker(r["product"], self.throttle)
                bid, ask = float(t.get("bid") or 0), float(t.get("ask") or 0)
                if bid > 0 and ask > 0:
                    spread = (ask - bid) / ((ask + bid) / 2) * 100
                    rows[j] = self.build_row(r["_p"], r["_m"], spread)
            except Exception as e:  # noqa: BLE001
                errors.append(f"ticker {r['product']}: {e}")

        # Positions on coins that dropped out of the scan still need prices.
        for pos in self.paper.d["open"]:
            if pos["product"] not in candles_by_product:
                try:
                    candles_by_product[pos["product"]] = fetch_candles(pos["product"], self.throttle)
                except Exception as e:  # noqa: BLE001
                    errors.append(f"{pos['product']}: {e}")

        self.paper.update_exits(candles_by_product, ts)
        self.paper.maybe_open(rows, ts)
        self.paper.save()
        self.log_signals(rows, ts)
        self.publish(rows)
        set_state(paper=self.paper.summary(), errors=errors[:20],
                  last_scan_finished=iso(now_ts()), progress=None)
        log(f"Scan done: {len(rows)} coins scored, {len(errors)} errors.")
        return rows

    def log_signals(self, rows, ts):
        """Saves every decent-scoring coin to a CSV. Later this becomes training
        data for smarter (AI/ML) scoring, because we can check what happened next."""
        os.makedirs(DATA_DIR, exist_ok=True)
        new_file = not os.path.exists(SIGNALS_FILE)
        with open(SIGNALS_FILE, "a", newline="") as f:
            w = csv.writer(f)
            if new_file:
                w.writerow(["time", "product", "price", "score", "spike", "ret_1h",
                            "ret_4h", "ret_24h", "ret_7d", "vol_24h", "market_cap",
                            "volatility", "spread_pct", "flags"])
            for r in rows:
                if r["score"] >= 40:
                    w.writerow([iso(ts), r["product"], r["price"], r["score"],
                                r["spike"], r["ret_1h"], r["ret_4h"], r["ret_24h"],
                                r["ret_7d"], r["vol_24h"], r["market_cap"],
                                r["volatility"], r["spread_pct"], "|".join(r["flags"])])

    def run_forever(self):
        while True:
            try:
                self.scan_once()
            except Exception as e:  # noqa: BLE001
                log(f"Scan failed: {e}")
                set_state(errors=[f"Scan failed: {e}"])
            nxt = now_ts() + CONFIG["scan_every_minutes"] * 60
            set_state(status="Waiting for next scan", next_scan_at=iso(nxt))
            time.sleep(max(5, nxt - now_ts()))


# --------------------------------------------------------------------------
# Web dashboard
# --------------------------------------------------------------------------
class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):  # keep the terminal quiet
        pass

    def _send(self, code, body, ctype):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path in ("/", "/index.html"):
            with open(os.path.join(HERE, "coinbase_dashboard.html"), "rb") as f:
                self._send(200, f.read(), "text/html; charset=utf-8")
        elif self.path == "/api/state":
            with STATE_LOCK:
                payload = dict(STATE)
            payload["config"] = CONFIG
            payload["server_time"] = iso(now_ts())
            self._send(200, json.dumps(payload).encode(), "application/json")
        else:
            self._send(404, b"not found", "text/plain")


def main():
    ap = argparse.ArgumentParser(description="Crypto scanner + paper trader")
    ap.add_argument("--once", action="store_true", help="scan once, print results, exit")
    ap.add_argument("--port", type=int, default=CONFIG["port"])
    ap.add_argument("--no-browser", action="store_true")
    args = ap.parse_args()

    scanner = Scanner()
    if args.once:
        rows = scanner.scan_once()
        print(f"\n{'COIN':<12}{'SCORE':>6}  {'LABEL':<13}{'PRICE':>14}{'24H':>9}"
              f"{'SPIKE':>8}{'VOL 24H':>16}  FLAGS")
        for r in rows[:20]:
            spike = f"{r['spike']:.1f}x" if r["spike"] else "-"
            print(f"{r['product']:<12}{r['score']:>6}  {r['label']:<13}{r['price']:>14.6g}"
                  f"{fmt_pct(r['ret_24h']):>9}{spike:>8}{r['vol_24h']:>16,.0f}  "
                  f"{','.join(r['flags'])}")
        print("\nPaper account:", json.dumps(
            {k: v for k, v in scanner.paper.summary().items() if k not in ("open", "closed")}))
        return

    threading.Thread(target=scanner.run_forever, daemon=True).start()
    url = f"http://localhost:{args.port}"
    server = ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
    log(f"Dashboard running at {url}  (Ctrl+C to stop)")
    log("PAPER TRADING ONLY. No real orders are ever placed.")
    if not args.no_browser:
        threading.Timer(1.0, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        log("Stopped.")


if __name__ == "__main__":
    sys.exit(main())
