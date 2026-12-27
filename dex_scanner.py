#!/usr/bin/env python3
"""
New-Token Scanner + Paper Trader (DEX prototype)
================================================

What it does, in plain terms:
  1. Every few minutes it collects brand-new and trending tokens on
     decentralized exchanges (Solana, Base, Ethereum) from free public sources:
       - GeckoTerminal: newest pools and trending pools
       - DEX Screener: newly listed token profiles and paid "boosts",
         plus live price, volume, buys/sells and liquidity for every token
  2. It runs SAFETY CHECKS on each token that has real liquidity:
       - Solana: RugCheck (can the creator mint more or freeze your coins?
         is the liquidity locked? do a few wallets own most of it?)
       - Base/ETH: GoPlus (is it a honeypot you can't sell? hidden taxes?
         is the liquidity locked? is the contract verified?)
  3. It gives each token a SETUP SCORE from 0 to 100 with every point
     explained. Any serious safety problem caps the score and marks the
     token "Avoid". The score is a checklist, NOT a probability.
  4. A PAPER trader buys high-scoring tokens with fake money, pays realistic
     DEX costs (pool fee, price impact, slippage, network fee) and sells at a
     take-profit, a stop-loss, a time limit, or when liquidity is pulled.
     Its win rate by score band is the honest measure of "will this work".

  5. Optional AI review: before each paper buy, Claude gets a second look at
     the token and approves, shrinks or skips the buy, with a one-line
     reason (ai_review.py). Hard limits on bet size and daily loss stay in
     this file, where the AI can't change them.

It never touches a wallet and never signs a transaction. The AI review needs
a Claude API key or `ant auth login`; without one the scanner runs on the
rules alone.

Run it:   python3 dex_scanner.py          (then open http://localhost:8765)
Test it:  python3 dex_scanner.py --once   (one scan, prints the top tokens)

The scanner itself uses only the Python standard library. The AI review
also needs:  pip3 install anthropic
"""

import argparse
import csv
import json
import math
import os
import ssl
import sys
import threading
import time
import urllib.error
import urllib.request
import webbrowser
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import ai_review  # optional Claude second opinion; works without it

# --------------------------------------------------------------------------
# Settings. Change these freely; they are explained in README.md.
# --------------------------------------------------------------------------
CONFIG = {
    "chains": ["solana", "base", "ethereum"],
    "scan_every_seconds": 180,       # re-price, re-score and trade every 3 minutes
    # Finding NEW tokens uses GeckoTerminal, whose free tier allows only about
    # 5 calls a minute, so that part runs every 3 minutes.
    "discover_every_seconds": 180,
    "max_token_age_hours": 72,       # stop tracking tokens older than this
    "watchlist_max": 300,            # most tokens tracked at once
    "min_liquidity_usd": 10_000,     # thinner pools are never paper-traded
    "safety_check_every_minutes": 30,
    "safety_checks_per_scan": 40,    # rug checks per scan (busiest tokens first)

    # Trading costs, per swap (a round trip is two swaps).
    "swap_fee_pct": 0.5,             # pool + router fee (Raydium ~0.25%, many meme pools 1%)
    "wallet_fee_pct": 0.0,           # set to 0.85 if you swap inside Phantom's app
    "slippage_pct": 0.5,             # price moving / bots front-running your swap
    # Ethereum gas is usually cents in late 2026 but spikes around hot
    # launches, so we assume more than the quiet-time price.
    "network_fee_usd": {"solana": 0.05, "base": 0.05, "ethereum": 0.25},
    "max_roundtrip_cost_pct": 8.0,   # never paper-trade if costs eat more than this

    # Scam filters added after the first test lost $90 to Base rug pulls
    "min_age_hours_to_trade": 1.0,   # never buy a token younger than this
    "min_sell_share_pct": 10,        # 20+ trades with fewer sells than this = Avoid
    "relaunch_window_days": 7,       # same name on a new address within this = Avoid
    "position_check_seconds": 30,    # how often open paper trades are re-priced

    # Paper trading rules. The values below are overwritten by the
    # aggressiveness slider on the dashboard (see AGGRESSIVENESS further down).
    "aggressiveness": 4,
    # Portfolio slider: the most of the paper balance that may sit in open
    # trades. Raise it to scale in; lower it to scale out.
    "deploy_pct": 100,
    "trim_when_lowered": True,       # lowering the slider sells part of open trades to fit
    # Portfolio take-profit checkbox: when ticked on the dashboard, sell every
    # open trade once the whole portfolio is up this much from its baseline,
    # then keep trading from the new, higher baseline.
    "lock_in_pct": 10.0,
    "signal_score": 62,              # paper-buy at this score or higher
    "paper_start_balance": 100.0,    # fake dollars
    "paper_trade_size_usd": 30.0,    # biggest bet, used for scores of 75+
    "paper_min_trade_usd": 15.0,     # smallest bet, used at the signal score
    "paper_max_open": 4,
    "take_profit_pct": 60.0,
    "stop_loss_pct": 15.0,
    "half_profit_pct": 18.0,
    "trail_pct": 10.0,
    "stale_minutes": 45,
    "max_hold_minutes": 120,
    "cooldown_hours": 24,

    # Hard limits. These live in code: neither the sliders nor the AI can
    # raise them.
    "max_trade_usd_hard": 30.0,      # no single paper buy is ever bigger than this
    "max_daily_loss_usd": 20.0,      # after losing this much today, no new buys until tomorrow

    # AI review (see ai_review.py and README.md). Claude looks at each token
    # that clears the buy score and approves, shrinks or skips the buy.
    "ai_review": True,               # set False to trade on the rules alone
    "ai_reviews_per_scan": 3,        # at most this many new reviews per scan
    "ai_max_reviews_per_day": 40,    # caps the API bill (roughly 3-8 cents a review)
    "ai_cache_minutes": 30,          # re-use a verdict this long before asking again

    "port": 8765,
}

# The dashboard's aggressiveness slider picks one of these. The scam filters
# and safety checks are the same at every level; only bet size, how picky the
# buy threshold is, and the target/stop change. Bets never go over $30.
# In each level the bet grows with the score, from min_trade at the
# threshold to max_trade at a score of 75+.
AGGRESSIVENESS = {
    # Buy scores raised Dec 21: in the v3 paper test, 13 trades scored 50-59
    # and lost $17.94 (4 wins), while 5 trades scoring 60+ made $37.37.
    # Quick in-and-out exits (Dec 19): take half the position off at
    # half_profit_pct, then trail the rest trail_pct below its peak (never
    # below the entry price), cut losers at stop_loss_pct, close anything that
    # hasn't moved after stale_minutes, and close everything after
    # max_hold_minutes. take_profit_pct sells whatever is left in one go.
    1: {"name": "Cautious",   "signal_score": 72, "paper_min_trade_usd": 5.0,  "paper_trade_size_usd": 10.0,
        "paper_max_open": 2, "half_profit_pct": 10.0, "trail_pct": 6.0, "stop_loss_pct": 8.0,
        "take_profit_pct": 30.0, "stale_minutes": 30, "max_hold_minutes": 60},
    2: {"name": "Careful",    "signal_score": 68, "paper_min_trade_usd": 10.0, "paper_trade_size_usd": 15.0,
        "paper_max_open": 3, "half_profit_pct": 12.0, "trail_pct": 8.0, "stop_loss_pct": 10.0,
        "take_profit_pct": 40.0, "stale_minutes": 30, "max_hold_minutes": 75},
    3: {"name": "Balanced",   "signal_score": 65, "paper_min_trade_usd": 10.0, "paper_trade_size_usd": 20.0,
        "paper_max_open": 4, "half_profit_pct": 15.0, "trail_pct": 10.0, "stop_loss_pct": 12.0,
        "take_profit_pct": 50.0, "stale_minutes": 40, "max_hold_minutes": 90},
    4: {"name": "Aggressive", "signal_score": 62, "paper_min_trade_usd": 15.0, "paper_trade_size_usd": 30.0,
        "paper_max_open": 4, "half_profit_pct": 18.0, "trail_pct": 10.0, "stop_loss_pct": 15.0,
        "take_profit_pct": 60.0, "stale_minutes": 45, "max_hold_minutes": 120},
    5: {"name": "Maximum",    "signal_score": 60, "paper_min_trade_usd": 20.0, "paper_trade_size_usd": 30.0,
        "paper_max_open": 5, "half_profit_pct": 20.0, "trail_pct": 12.0, "stop_loss_pct": 18.0,
        "take_profit_pct": 80.0, "stale_minutes": 45, "max_hold_minutes": 120},
}
STALE_MOVE_PCT = 3.0  # "hasn't moved" means within ±3% of the entry price

def apply_aggressiveness(level):
    level = int(level)
    if level not in AGGRESSIVENESS:
        raise ValueError("level must be 1 to 5")
    for k, v in AGGRESSIVENESS[level].items():
        if k != "name":
            CONFIG[k] = v
    CONFIG["aggressiveness"] = level
    CONFIG["aggressiveness_name"] = AGGRESSIVENESS[level]["name"]


HERE = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(HERE, "data", "dex")
WATCH_FILE = os.path.join(DATA_DIR, "watchlist.json")
# v3: fresh $100 start on Dec 19 with the quick in-and-out exits. Earlier
# accounts are kept in data/dex/archive/ as a record.
PAPER_FILE = os.path.join(DATA_DIR, "paper_account_v3.json")
NAMES_FILE = os.path.join(DATA_DIR, "names_seen.json")
SIGNALS_FILE = os.path.join(DATA_DIR, "signals_log.csv")
SETTINGS_FILE = os.path.join(DATA_DIR, "settings.json")
AI_LOG_FILE = os.path.join(DATA_DIR, "ai_reviews.json")

DEXSCREENER = "https://api.dexscreener.com"
GECKOTERMINAL = "https://api.geckoterminal.com/api/v2"
RUGCHECK = "https://api.rugcheck.xyz/v1"
GOPLUS = "https://api.gopluslabs.io/api/v1"
GOPLUS_CHAIN_IDS = {"base": "8453", "ethereum": "1", "bsc": "56"}
# GeckoTerminal names a few networks differently from DEX Screener.
GECKO_NETWORK = {"ethereum": "eth"}
USER_AGENT = "dex-scanner-prototype/0.1"

ZERO_ADDRS = {
    "0x0000000000000000000000000000000000000000",
    "0x000000000000000000000000000000000000dead",
}


# --------------------------------------------------------------------------
# Small helpers
# --------------------------------------------------------------------------
def now_ts():
    return time.time()


def iso(ts):
    return None if ts is None else datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()


def log(msg):
    print(f"[{datetime.now().strftime('%H:%M:%S')}] {msg}", flush=True)


def load_json(path, default):
    try:
        with open(path) as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def save_json(path, obj):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(obj, f, indent=2)
    os.replace(tmp, path)


def num(x, default=None):
    """Turns API values like "0.05", 12, None into floats safely."""
    try:
        if x is None or x == "":
            return default
        return float(x)
    except (TypeError, ValueError):
        return default


def dig(d, *keys, default=None):
    for k in keys:
        if not isinstance(d, dict):
            return default
        d = d.get(k)
    return default if d is None else d


def _ssl_context():
    try:
        import certifi  # type: ignore
        return ssl.create_default_context(cafile=certifi.where())
    except ImportError:
        return ssl.create_default_context()


SSL_CTX = _ssl_context()


class RateLimited(Exception):
    pass


# Every web request gets a hard 30-second deadline. urllib's own timeout only
# limits each network read, so a server that trickles data (or a connection
# that half-dies) could hang a scan forever. That froze the scanner on Dec 19.
_HTTP_POOL = None
HTTP_DEADLINE_SECONDS = 30


def get_json(url, timeout=20):
    global _HTTP_POOL
    if _HTTP_POOL is None:
        import concurrent.futures
        _HTTP_POOL = concurrent.futures.ThreadPoolExecutor(max_workers=8)
    fut = _HTTP_POOL.submit(_get_json, url, timeout)
    try:
        return fut.result(timeout=HTTP_DEADLINE_SECONDS)
    except (TimeoutError, __import__("concurrent.futures").futures.TimeoutError):
        raise TimeoutError(f"no answer within {HTTP_DEADLINE_SECONDS}s: {url.split('?')[0]}") from None


def _get_json(url, timeout=20):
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
    def __init__(self, per_second):
        self.gap = 1.0 / per_second
        self.last = 0.0
        self.lock = threading.Lock()

    def wait(self):
        with self.lock:
            delta = time.time() - self.last
            if delta < self.gap:
                time.sleep(self.gap - delta)
            self.last = time.time()


# Each source gets its own pace, matched to its free limit.
T_DEXSCREENER = Throttle(3)       # ~300/min on pair endpoints, 60/min on profiles
T_GECKO = Throttle(1 / 13)        # keyless GeckoTerminal: ~5 calls/minute
T_SAFETY = Throttle(1)


def fetch(url, throttle, retries=2):
    for attempt in range(retries + 1):
        throttle.wait()
        try:
            return get_json(url)
        except RateLimited:
            if attempt == retries:
                raise
            time.sleep(10 * (attempt + 1))


# --------------------------------------------------------------------------
# Discovery: where new tokens come from
# --------------------------------------------------------------------------
def gecko_pools(chain, kind):
    """kind is 'new_pools' or 'trending_pools'. Returns token addresses."""
    network = GECKO_NETWORK.get(chain, chain)
    data = fetch(f"{GECKOTERMINAL}/networks/{network}/{kind}?page=1", T_GECKO)
    out = []
    for p in (data or {}).get("data", []) or []:
        tok_id = dig(p, "relationships", "base_token", "data", "id", default="")
        if "_" in tok_id:
            out.append(tok_id.split("_", 1)[1])
    return out


def dexscreener_list(path):
    data = fetch(DEXSCREENER + path, T_DEXSCREENER)
    if isinstance(data, dict):  # some endpoints wrap the list
        data = data.get("data") or data.get("pairs") or []
    return data if isinstance(data, list) else []


def dexscreener_pairs(chain, addresses):
    """Live market data for up to 30 tokens per call. Returns best pair per token."""
    best = {}
    for i in range(0, len(addresses), 30):
        chunk = addresses[i:i + 30]
        pairs = dexscreener_list(f"/tokens/v1/{chain}/{','.join(chunk)}")
        wanted = {a.lower(): a for a in chunk}
        for pr in pairs:
            base = (dig(pr, "baseToken", "address", default="") or "").lower()
            if base not in wanted:
                continue  # our token is the quote side; skip that pair
            liq = num(dig(pr, "liquidity", "usd"), 0)
            key = wanted[base]
            if key not in best or liq > num(dig(best[key], "liquidity", "usd"), 0):
                best[key] = pr
    return best


# --------------------------------------------------------------------------
# Safety checks (rug-pull and honeypot screening)
# --------------------------------------------------------------------------
def safety_solana(mint):
    """RugCheck report -> lists of dangers and warnings in plain English."""
    r = fetch(f"{RUGCHECK}/tokens/{mint}/report", T_SAFETY)
    dangers, warns, info = [], [], {}
    if not isinstance(r, dict):
        return None
    if r.get("rugged"):
        dangers.append("RugCheck marks this token as already rugged.")
    if r.get("mintAuthority"):
        dangers.append("The creator can still mint unlimited new tokens and dump them.")
    if r.get("freezeAuthority"):
        dangers.append("The creator can freeze your tokens so you can't sell.")
    locked = None
    for m in r.get("markets") or []:
        pct = num(dig(m, "lp", "lpLockedPct"))
        if pct is not None:
            locked = pct if locked is None else max(locked, pct)
    if locked is not None:
        info["lp_locked_pct"] = locked
        if locked < 50:
            dangers.append(f"Only {locked:.0f}% of the liquidity is locked or burned: "
                           "the creator can pull it (a 'rug').")
        elif locked < 90:
            warns.append(f"{locked:.0f}% of liquidity is locked; the rest could be pulled.")
    holders = r.get("topHolders") or []
    top10 = sum(num(h.get("pct"), 0) for h in holders[:10] if isinstance(h, dict))
    if holders:
        info["top10_pct"] = top10
        info["top_holders_pct"] = [round(num(h.get("pct"), 0), 2) for h in holders[:10]
                                   if isinstance(h, dict)]
    insiders = sum(1 for h in holders[:20] if isinstance(h, dict) and h.get("insider"))
    if insiders >= 3:
        warns.append(f"{insiders} of the top 20 holders look linked to the creator.")
    # Skip RugCheck risks we already explain above in plainer words.
    covered = ("mint authority", "freeze authority", "lp unlocked", "lp locked",
               "top 10 holder", "top holder", "rugged")
    for risk in r.get("risks") or []:
        name = risk.get("name") or ""
        desc = risk.get("description") or ""
        text = f"{name}: {desc}".strip(": ")
        if not name or any(c in name.lower() for c in covered):
            continue
        level = (risk.get("level") or "").lower()
        if level == "danger":
            dangers.append(f"RugCheck: {text}")
        elif level == "warn":
            warns.append(f"RugCheck: {text}")
    info["rugcheck_score"] = r.get("score_normalised", r.get("score"))
    info["holders"] = r.get("totalHolders")
    return {"source": "RugCheck", "dangers": dangers, "warns": warns, "info": info,
            "link": f"https://rugcheck.xyz/tokens/{mint}"}


def safety_evm(chain, address, pair_address=None):
    """GoPlus token security -> dangers and warnings."""
    cid = GOPLUS_CHAIN_IDS.get(chain)
    if not cid:
        return None
    r = fetch(f"{GOPLUS}/token_security/{cid}?contract_addresses={address}", T_SAFETY)
    res = dig(r, "result", default={}) or {}
    t = res.get(address.lower()) or res.get(address)
    if not isinstance(t, dict):
        return None
    # Very fresh tokens sometimes come back half-analysed. Without the
    # honeypot test we can't call it safe, so treat it as "not checked yet".
    if t.get("is_honeypot") in (None, ""):
        return None
    dangers, warns, info = [], [], {}

    def flag(k):
        return str(t.get(k, "")) == "1"

    if flag("is_honeypot"):
        dangers.append("Honeypot: simulations show you can buy but NOT sell.")
    if flag("cannot_sell_all"):
        dangers.append("Holders can't sell their whole balance.")
    if str(t.get("is_open_source", "")) == "0":
        dangers.append("Contract code isn't published, so nobody can check what it does.")
    if flag("hidden_owner") or flag("can_take_back_ownership"):
        dangers.append("Contract has a hidden or recoverable owner.")
    owner = (t.get("owner_address") or "").lower()
    owner_live = owner and owner not in ZERO_ADDRS
    if flag("is_mintable") and owner_live:
        dangers.append("The owner can mint more tokens.")
    if flag("transfer_pausable") and owner_live:
        dangers.append("The owner can pause transfers (you couldn't sell).")
    if flag("is_blacklisted") and owner_live:
        warns.append("The owner can blacklist wallets from trading.")
    if flag("is_proxy"):
        warns.append("Upgradeable contract: the rules can be changed later.")
    for side in ("buy_tax", "sell_tax"):
        tax = num(t.get(side))
        if tax is None:
            continue
        info[side] = tax * 100
        if tax > 0.10:
            dangers.append(f"{side.replace('_', ' ').title()} is {tax * 100:.0f}%.")
        elif tax > 0.03:
            warns.append(f"{side.replace('_', ' ').title()} is {tax * 100:.0f}%.")
    lp = t.get("lp_holders") or []
    if lp:
        locked = sum(
            num(h.get("percent"), 0) for h in lp
            if str(h.get("is_locked")) == "1" or (h.get("address") or "").lower() in ZERO_ADDRS
        ) * 100
        info["lp_locked_pct"] = locked
        if locked < 50:
            dangers.append(f"Only {locked:.0f}% of the liquidity is locked or burned: "
                           "the creator can pull it (a 'rug').")
        elif locked < 90:
            warns.append(f"{locked:.0f}% of liquidity is locked; the rest could be pulled.")
    holders = t.get("holders") or []
    skip = {(pair_address or "").lower()} | ZERO_ADDRS
    top = [h for h in holders if (h.get("address") or "").lower() not in skip
           and str(h.get("is_locked")) != "1"][:10]
    if top:
        info["top10_pct"] = sum(num(h.get("percent"), 0) for h in top) * 100
        info["top_holders_pct"] = [round(num(h.get("percent"), 0) * 100, 2) for h in top]
    info["holders"] = num(t.get("holder_count"))
    return {"source": "GoPlus", "dangers": dangers, "warns": warns, "info": info,
            "link": f"https://gopluslabs.io/token-security/{cid}/{address}"}


def holder_concentration(safety):
    """Shared rule for both chains, using whichever top-10 figure we got."""
    pct = dig(safety, "info", "top10_pct")
    if pct is None:
        return
    if pct > 50:
        safety["dangers"].append(f"The top 10 wallets hold {pct:.0f}% of the supply; "
                                 "a few sellers can crash the price.")
    elif pct > 30:
        safety["warns"].append(f"The top 10 wallets hold {pct:.0f}% of the supply.")


# --------------------------------------------------------------------------
# Costs: what a round trip really costs on a DEX
# --------------------------------------------------------------------------
def price_impact_pct(size_usd, liquidity_usd):
    # In a standard pool, half the liquidity is on each side. Buying S dollars
    # moves the price roughly S / (liquidity / 2).
    if not liquidity_usd or liquidity_usd <= 0:
        return 100.0
    return min(100.0, size_usd / (liquidity_usd / 2) * 100)


def swap_cost_pct(chain, size_usd, liquidity_usd):
    pct = (CONFIG["swap_fee_pct"] + CONFIG["wallet_fee_pct"] + CONFIG["slippage_pct"]
           + price_impact_pct(size_usd, liquidity_usd))
    pct += CONFIG["network_fee_usd"].get(chain, 0.05) / size_usd * 100
    return pct


def trade_size(score):
    """Bigger bets on higher scores, between the min and max trade size."""
    lo, hi = CONFIG["paper_min_trade_usd"], CONFIG["paper_trade_size_usd"]
    t = (score - CONFIG["signal_score"]) / max(1, 75 - CONFIG["signal_score"])
    return round(lo + (hi - lo) * max(0.0, min(1.0, t)), 2)


def breakeven_pct(chain, liquidity_usd):
    size = CONFIG["paper_trade_size_usd"]
    return 2 * swap_cost_pct(chain, size, liquidity_usd)


# --------------------------------------------------------------------------
# The Setup Score
# --------------------------------------------------------------------------
def fmt_pct(x):
    return "n/a" if x is None else f"{x:+.1f}%"


def pair_metrics(pr):
    created = num(pr.get("pairCreatedAt"))
    age_h = (now_ts() * 1000 - created) / 3.6e6 if created else None
    vol = pr.get("volume") or {}
    tx_h1 = dig(pr, "txns", "h1", default={}) or {}
    buys, sells = num(tx_h1.get("buys"), 0), num(tx_h1.get("sells"), 0)
    v_m5, v_h1, v_h6 = num(vol.get("m5"), 0), num(vol.get("h1"), 0), num(vol.get("h6"), 0)

    # Volume spike: last hour vs an average hour of the last 6 (or of the
    # token's life, if younger). Under 2 hours old we compare the last 5
    # minutes with the last hour instead.
    if age_h is not None and age_h < 2:
        spike = (v_m5 * 12) / v_h1 if v_h1 > 0 else None
        spike_basis = "last 5 min vs last hour"
    else:
        hours = 6 if age_h is None else min(6.0, max(age_h, 1.0))
        base = v_h6 / hours
        spike = v_h1 / base if base > 0 else None
        spike_basis = "last hour vs average hour over 6h"

    # Real liquidity: only the SOL/ETH/USDC side of the pool can pay you when
    # you sell. Scam pools are often seeded mostly with the token itself, which
    # makes the headline liquidity look big. We count the quote side twice
    # (as in a balanced pool) and never more than the headline figure.
    liq_total = num(dig(pr, "liquidity", "usd"), 0)
    quote_amt = num(dig(pr, "liquidity", "quote"))
    p_usd, p_native = num(pr.get("priceUsd")), num(pr.get("priceNative"))
    if quote_amt is not None and p_usd and p_native:
        quote_usd = quote_amt * p_usd / p_native
        liq_real = min(liq_total, 2 * quote_usd) if liq_total else 2 * quote_usd
    else:
        quote_usd, liq_real = None, liq_total

    info = pr.get("info") or {}
    return {
        "price": p_usd,
        "liquidity": liq_real,
        "liquidity_total": liq_total,
        "quote_usd": quote_usd,
        "fdv": num(pr.get("fdv")),
        "market_cap": num(pr.get("marketCap")),
        "age_h": age_h,
        "vol_m5": v_m5, "vol_h1": v_h1, "vol_h6": v_h6, "vol_h24": num(vol.get("h24"), 0),
        "buys_h1": buys, "sells_h1": sells,
        "chg_m5": num(dig(pr, "priceChange", "m5")),
        "chg_h1": num(dig(pr, "priceChange", "h1")),
        "chg_h6": num(dig(pr, "priceChange", "h6")),
        "chg_h24": num(dig(pr, "priceChange", "h24")),
        "spike": spike, "spike_basis": spike_basis,
        "has_socials": bool(info.get("websites") or info.get("socials")),
        "boost": num(dig(pr, "boosts", "active"), 0),
        "dex": pr.get("dexId"),
        "url": pr.get("url") if str(pr.get("url", "")).startswith("https://dexscreener.com/") else None,
        "pair_address": pr.get("pairAddress"),
    }


RELAUNCH_NEAR_HOURS = 48   # copies launched this close together count as relaunches
SPAM_COPIES = 4            # this many copies = a mass-produced name; drop them all


def norm_name(x):
    """Lower-case letters and digits only, so look-alike names with hidden
    characters (a common scam trick) still match."""
    return "".join(ch for ch in (x or "").lower() if ch.isalnum())


def score_token(m, safety, relaunches=0):
    parts, penalties = [], []

    # 1. Volume momentum (0-25)
    s = m["spike"]
    if s is None:
        pts, why = 0, "Not enough trading yet to measure a volume spike."
    else:
        pts = max(0.0, min(25.0, (s - 1) / 2 * 25))
        why = f"Volume is {s:.1f}x normal ({m['spike_basis']}). 3x or more earns full points."
    parts.append({"name": "Volume momentum", "points": pts, "max": 25, "why": why})

    # 2. Buy pressure (0-20)
    total = m["buys_h1"] + m["sells_h1"]
    if total < 20:
        pts, why = 0, f"Only {total:.0f} trades in the last hour: too few to read."
    else:
        ratio = m["buys_h1"] / total
        # Healthy demand is mostly buys but with real sellers too. Almost no
        # sells usually means bots faking demand, or that nobody CAN sell.
        if ratio <= 0.5:
            pts = 0.0
        elif ratio < 0.65:
            pts = (ratio - 0.5) / 0.15 * 20
        elif ratio <= 0.8:
            pts = 20.0
        elif ratio < 0.9:
            pts = (0.9 - ratio) / 0.1 * 20
        else:
            pts = 0.0
        why = (f"{ratio * 100:.0f}% of the last hour's {total:.0f} trades were buys. "
               "65-80% earns full points. Under 50% means more sellers; over 90% "
               "looks like fake or trapped demand.")
    parts.append({"name": "Buy pressure", "points": pts, "max": 20, "why": why})

    # 3. Liquidity depth (0-20)
    liq = m["liquidity"]
    pts = 0.0 if liq < 1e4 else min(20.0, (math.log10(liq) - 4) / 2 * 20)
    shown = (f"${liq:,.0f} of real liquidity (the SOL/ETH/USDC side, doubled; "
             f"headline ${m.get('liquidity_total') or 0:,.0f})")
    parts.append({"name": "Liquidity", "points": pts, "max": 20,
                  "why": f"{shown}. $1M+ earns full points; under $10k "
                         "earns none, because your own trade would move the price."})

    # 4. Real activity (0-15)
    pts = 0.0 if total < 20 else min(15.0, math.log10(total / 20) / math.log10(25) * 15)
    parts.append({"name": "Activity", "points": pts, "max": 15,
                  "why": f"{total:.0f} trades in the last hour. 500+ earns full points."})

    # 5. Not chasing (0-10)
    c1, c24 = m["chg_h1"], m["chg_h24"]
    if c1 is None:
        pts, why = 5, "No 1-hour price change yet."
    elif c1 <= 30:
        pts, why = 10, f"Price {fmt_pct(c1)} in the last hour: not a vertical spike."
    elif c1 < 100:
        pts = 10 * (100 - c1) / 70
        why = f"Already {fmt_pct(c1)} in an hour: late buyers often become exit liquidity."
    else:
        pts, why = 0, f"Already {fmt_pct(c1)} in an hour: classic pump territory."
    if c24 is not None and c24 > 500:
        pts, why = 0, f"Up {fmt_pct(c24)} in 24h: very likely to be near a top."
    parts.append({"name": "Not chasing", "points": pts, "max": 10, "why": why})

    # 6. Age sweet spot (0-10)
    a = m["age_h"]
    if a is None:
        pts, why = 3, "Launch time unknown."
    elif a < 0.5:
        pts, why = 0, f"Only {a * 60:.0f} minutes old. The first minutes belong to sniper bots."
    elif a < 1:
        pts, why = 5, f"{a * 60:.0f} minutes old: very early, still chaotic."
    elif a <= 24:
        pts, why = 10, f"{a:.1f} hours old: survived launch, still early."
    else:
        pts, why = 6, f"{a:.0f} hours old: no longer brand new."
    parts.append({"name": "Age", "points": pts, "max": 10, "why": why})

    raw = sum(p["points"] for p in parts)

    # Safety
    capped_reason = None
    if safety is None:
        penalties.append({"name": "Not safety-checked", "points": -15,
                          "why": "No rug check result yet, so it can't be traded."})
        capped_reason = ("unchecked", 45)
    else:
        for w in safety["warns"]:
            penalties.append({"name": "Safety warning", "points": -8, "why": w})
        if safety["dangers"]:
            capped_reason = ("avoid", 15)
    # Scam filters
    if total >= 20 and m["sells_h1"] / total * 100 < CONFIG["min_sell_share_pct"]:
        penalties.append({"name": "One-sided trading", "points": -20,
                          "why": f"{m['buys_h1']:.0f} buys and only {m['sells_h1']:.0f} sells in the "
                                 "last hour. That usually means bots faking demand or a token "
                                 "nobody can sell. This pattern caused every Base loss in the first test."})
        capped_reason = ("avoid", 15)
    if relaunches == 1:
        penalties.append({"name": "Copycat name", "points": -10,
                          "why": "Another token with this name launched shortly before this one. "
                                 "Copycats often ride an earlier token's hype."})
    elif relaunches >= 2:
        penalties.append({"name": "Relaunched name", "points": -20,
                          "why": f"This name was launched on {relaunches + 1} different addresses "
                                 f"within {RELAUNCH_NEAR_HOURS} hours: the signature "
                                 "of a serial rug-puller."})
        capped_reason = ("avoid", 15)
    lt = m.get("liquidity_total") or 0
    if m.get("quote_usd") is not None and lt > 0 and liq < 0.5 * lt:
        penalties.append({"name": "Lopsided pool", "points": -8,
                          "why": f"Only ${m['quote_usd']:,.0f} of the ${lt:,.0f} pool is SOL/ETH/USDC; "
                                 "the rest is the token itself, which can't pay you out."})
    if not m["has_socials"]:
        penalties.append({"name": "No website or socials", "points": -5,
                          "why": "No website or social links listed: often a throwaway token."})
    if liq < CONFIG["min_liquidity_usd"] and not (capped_reason and capped_reason[0] == "avoid"):
        capped_reason = ("thin", 20)

    total_score = raw + sum(p["points"] for p in penalties)
    if capped_reason:
        total_score = min(total_score, capped_reason[1])
    total_score = max(0, min(100, round(total_score)))
    for p in parts:
        p["points"] = round(p["points"], 1)

    if capped_reason and capped_reason[0] == "avoid":
        label = "Avoid"
    elif capped_reason and capped_reason[0] == "thin":
        label = "Too thin"
    elif total_score >= 75:
        label = "Strong setup"
    elif total_score >= CONFIG["signal_score"]:
        label = "Setup"
    elif total_score >= 40:
        label = "Watch"
    else:
        label = "Weak"
    return total_score, label, parts, penalties


# --------------------------------------------------------------------------
# Paper trading with DEX costs (fake money only)
# --------------------------------------------------------------------------
class PaperAccount:
    def __init__(self):
        self.lock = threading.RLock()  # the 30-second position checker shares this
        d = load_json(PAPER_FILE, None)
        if not d:
            d = {"cash": CONFIG["paper_start_balance"],
                 "start_balance": CONFIG["paper_start_balance"],
                 "open": [], "closed": [], "next_id": 1}
        self.d = d

    def save(self):
        save_json(PAPER_FILE, self.d)

    def _sell(self, pos, price, liq, reason, ts):
        gross = pos["tokens"] * price
        cost_pct = swap_cost_pct(pos["chain"], max(gross, 0.01), liq) if gross > 0 else 0
        proceeds = max(0.0, gross * (1 - min(cost_pct, 100) / 100))
        self.d["cash"] += proceeds
        pnl = proceeds - pos["cost"]
        pos.update({"exit_price": price, "exit_time": ts, "exit_reason": reason,
                    "pnl": round(pnl, 4), "pnl_pct": round(pnl / pos["cost"] * 100, 2) if pos["cost"] else 0})
        if not pos.get("partial"):
            # Whole-trade result, including any half sold earlier, for the stats.
            orig = pos.get("orig_cost", pos["cost"])
            total = pnl + pos.get("realized", 0.0)
            pos["trade_pnl"] = round(total, 4)
            pos["trade_pnl_pct"] = round(total / orig * 100, 2) if orig else 0
        self.d["closed"].append(pos)
        log(f"PAPER SELL {pos['symbol']} ({reason}) cost ${pos['cost']:.2f}, "
            f"got back ${proceeds:.2f}, P&L ${pnl:+.2f}")
        return pnl

    def sell_part(self, pos, frac, price, liq, reason, ts):
        """Sells a fraction of a position and keeps the rest open."""
        pos.setdefault("orig_cost", pos["cost"])
        part = dict(pos, tokens=pos["tokens"] * frac, cost=pos["cost"] * frac, partial=True)
        pnl = self._sell(part, price, liq, reason, ts)
        pos["realized"] = pos.get("realized", 0.0) + pnl
        pos["tokens"] *= 1 - frac
        pos["cost"] *= 1 - frac

    def update(self, market, ts):
        keep = []
        for pos in self.d["open"]:
            m = market.get(pos["key"])
            if m is None or not m.get("price"):
                pos.setdefault("missing_since", ts)
                if ts - pos["missing_since"] > 600:  # gone for 10 minutes
                    self._sell(pos, 0.0, 0, "pool disappeared", ts)
                else:
                    keep.append(pos)
                continue
            pos.pop("missing_since", None)
            price, liq = m["price"], m["liquidity"]
            pos["last_price"] = price
            pos["last_liquidity"] = liq
            change = (price / pos["entry_price"] - 1) * 100
            pos["peak_price"] = max(pos.get("peak_price", pos["entry_price"]), price)
            minutes = (ts - pos["entry_time"]) / 60
            # After the first half is sold, the rest trails below its peak and
            # never falls back below the entry price.
            trail_floor = max(pos["peak_price"] * (1 - CONFIG["trail_pct"] / 100), pos["entry_price"])
            if liq < pos["entry_liquidity"] * 0.2:
                self._sell(pos, price, liq, "liquidity pulled", ts)
            elif change <= -CONFIG["stop_loss_pct"]:
                # Sold at the CURRENT price, which can be far below the stop if
                # it crashed between checks. That's realistic on a DEX.
                self._sell(pos, price, liq, "stop-loss", ts)
            elif change >= CONFIG["take_profit_pct"]:
                self._sell(pos, price, liq, "take-profit", ts)
            elif pos.get("half_taken") and price <= trail_floor:
                reason = "trailing stop" if trail_floor > pos["entry_price"] else "breakeven stop"
                self._sell(pos, price, liq, reason, ts)
            elif not pos.get("half_taken") and change >= CONFIG["half_profit_pct"]:
                self.sell_part(pos, 0.5, price, liq, "took half profit", ts)
                pos["half_taken"] = True
                keep.append(pos)
            elif minutes > CONFIG["max_hold_minutes"]:
                self._sell(pos, price, liq, "time limit", ts)
            elif (minutes > CONFIG["stale_minutes"] and not pos.get("half_taken")
                  and abs(change) < STALE_MOVE_PCT):
                self._sell(pos, price, liq, "no movement", ts)
            else:
                keep.append(pos)
        self.d["open"] = keep

    def equity(self):
        return self.d["cash"] + sum(p["tokens"] * p.get("last_price", p["entry_price"])
                                    for p in self.d["open"])

    def set_lock_in(self, on):
        with self.lock:
            self.d["lock_in_on"] = bool(on)
            if on:  # count the 10% from today's value
                self.d["lock_in_baseline"] = round(self.equity(), 2)
            self.save()

    def check_lock_in(self, ts):
        """Portfolio take-profit: if the whole portfolio is up lock_in_pct from
        the baseline, sell everything and start again from the new value."""
        if not self.d.get("lock_in_on"):
            return
        base = self.d.get("lock_in_baseline") or self.equity()
        eq = self.equity()
        if eq < base * (1 + CONFIG["lock_in_pct"] / 100):
            return
        n = len(self.d["open"])
        for pos in list(self.d["open"]):
            self._sell(pos, pos.get("last_price", pos["entry_price"]),
                       pos.get("last_liquidity", pos["entry_liquidity"]), "portfolio take-profit", ts)
        self.d["open"] = []
        self.d["lock_in_baseline"] = round(self.equity(), 2)
        self.d["lock_ins"] = self.d.get("lock_ins", 0) + 1
        log(f"PORTFOLIO TAKE-PROFIT: up {CONFIG['lock_in_pct']:.0f}% from ${base:.2f}. Sold {n} "
            f"trades; new baseline ${self.d['lock_in_baseline']:.2f}. Buying resumes next scan.")
        self.save()

    def invested(self):
        return sum(p["tokens"] * p.get("last_price", p["entry_price"]) for p in self.d["open"])

    def room_to_invest(self):
        return self.equity() * CONFIG["deploy_pct"] / 100 - self.invested()

    def scale_out(self, ts):
        """If more is at work than the portfolio slider allows, sell the same
        share of every open trade until it fits."""
        if not CONFIG.get("trim_when_lowered", True):
            return
        inv = self.invested()
        excess = inv - self.equity() * CONFIG["deploy_pct"] / 100
        if inv <= 0 or excess < 2:  # ignore tiny differences (fees would eat them)
            return
        frac = min(1.0, excess / inv)
        keep = []
        for pos in self.d["open"]:
            price = pos.get("last_price", pos["entry_price"])
            liq = pos.get("last_liquidity", pos["entry_liquidity"])
            if frac > 0.95:
                self._sell(pos, price, liq, "scaled out", ts)
                continue
            self.sell_part(pos, frac, price, liq, "scaled out (part)", ts)
            keep.append(pos)
        self.d["open"] = keep
        log(f"Scaled out {frac * 100:.0f}% of every open trade to fit the "
            f"{CONFIG['deploy_pct']}% portfolio limit.")

    def realized_today(self):
        """Paper profit or loss from everything sold since local midnight."""
        today = datetime.now().date()
        return sum(p.get("pnl", 0) for p in self.d["closed"]
                   if datetime.fromtimestamp(p["exit_time"]).date() == today)

    def daily_loss_hit(self):
        return self.realized_today() <= -CONFIG["max_daily_loss_usd"]

    def candidates(self, rows, ts):
        """Tokens the rules would buy right now, best score first."""
        if self.daily_loss_hit():
            return []
        held = {p["key"] for p in self.d["open"]}
        # Tokens sold by the portfolio take-profit may be bought back right away.
        recent = {p["key"] for p in self.d["closed"]
                  if ts - p["exit_time"] < CONFIG["cooldown_hours"] * 3600
                  and p["exit_reason"] != "portfolio take-profit"}
        out = []
        slots = CONFIG["paper_max_open"] - len(self.d["open"])
        for r in sorted(rows, key=lambda r: -r["score"]):
            if r["score"] < CONFIG["signal_score"] or len(out) >= slots:
                break
            if r["key"] in held or r["key"] in recent:
                continue
            if r["label"] in ("Avoid", "Too thin") or not r.get("safety"):
                continue  # never buy a token that failed or skipped the safety checks
            if r.get("too_costly") or r.get("too_young"):
                continue  # costs would eat it, or it hasn't survived its first hour
            out.append(r)
        return out

    def maybe_buy(self, rows, ts, verdicts=None, ai_on=False):
        """verdicts: token key -> AI verdict. With the AI on, a token with no
        verdict yet waits for the next scan."""
        verdicts = verdicts or {}
        for r in self.candidates(rows, ts):
            if len(self.d["open"]) >= CONFIG["paper_max_open"]:
                break
            size = min(trade_size(r["score"]), CONFIG["max_trade_usd_hard"])
            v = verdicts.get(r["key"])
            if ai_on and v is None:
                continue
            if v is not None:
                if v["decision"] == "skip":
                    continue
                # The AI can only shrink a bet, never grow it.
                size *= max(0.0, min(1.0, v["size_multiplier"]))
            size = round(min(size, self.d["cash"], self.room_to_invest()), 2)
            if size < 5:
                continue
            cost_pct = swap_cost_pct(r["chain"], size, r["liquidity"])
            tokens = size * (1 - cost_pct / 100) / r["price"]
            self.d["cash"] -= size
            pos = {
                "id": self.d["next_id"], "key": r["key"], "chain": r["chain"],
                "symbol": r["symbol"], "name": r["name"], "url": r["url"],
                "entry_time": ts, "entry_price": r["price"], "last_price": r["price"],
                "entry_liquidity": r["liquidity"], "last_liquidity": r["liquidity"],
                "cost": size, "entry_cost_pct": round(cost_pct, 2), "tokens": tokens,
                "score": r["score"], "label": r["label"],
            }
            if v is not None:
                pos["ai"] = {"decision": v["decision"], "reason": v["reason"],
                             "size_multiplier": v["size_multiplier"]}
            self.d["open"].append(pos)
            self.d["next_id"] += 1
            ai_note = f", AI {v['decision']}" if v is not None else ""
            log(f"PAPER BUY  {r['symbol']} on {r['chain']} @ {r['price']:.6g} score {r['score']} "
                f"cost ${size:.2f} (fees and slippage {cost_pct:.1f}%{ai_note})")

    def summary(self):
        with self.lock:
            return self._summary()

    def _summary(self):
        closed = list(self.d["closed"])
        whole = [p for p in closed if not p.get("partial")]  # scale-out slices aren't separate trades

        def band(lo, hi):
            sel = [p for p in whole if lo <= p["score"] < hi]
            w = [p for p in sel if p.get("trade_pnl", p["pnl"]) > 0]
            return {"trades": len(sel), "wins": len(w),
                    "win_rate": len(w) / len(sel) * 100 if sel else None,
                    "avg_pnl_pct": sum(p.get("trade_pnl_pct", p["pnl_pct"]) for p in sel) / len(sel) if sel else None}

        def band_ai(decision):
            sel = [p for p in whole if (p.get("ai") or {}).get("decision", "none") == decision]
            w = [p for p in sel if p.get("trade_pnl", p["pnl"]) > 0]
            return {"trades": len(sel), "wins": len(w),
                    "pnl": round(sum(p.get("trade_pnl", p["pnl"]) for p in sel), 2)}

        eq = self.equity()
        reasons = {}
        for p in closed:
            reasons[p["exit_reason"]] = reasons.get(p["exit_reason"], 0) + 1
        return {
            "cash": round(self.d["cash"], 2), "equity": round(eq, 2),
            "start_balance": self.d["start_balance"],
            "total_pnl": round(eq - self.d["start_balance"], 2),
            "open": self.d["open"], "closed": closed[-30:][::-1],
            "closed_count": len(whole),
            "win_rate": (sum(1 for p in whole if p.get("trade_pnl", p["pnl"]) > 0) / len(whole) * 100) if whole else None,
            "invested": round(self.invested(), 2),
            "lock_in_on": bool(self.d.get("lock_in_on")),
            "lock_in_baseline": self.d.get("lock_in_baseline"),
            "lock_in_trigger": round(self.d["lock_in_baseline"] * (1 + CONFIG["lock_in_pct"] / 100), 2)
                               if self.d.get("lock_in_baseline") else None,
            "lock_ins": self.d.get("lock_ins", 0),
            "deploy_cap": round(eq * CONFIG["deploy_pct"] / 100, 2),
            "bands": {"60-74": band(0, 75), "75-100": band(75, 101)},
            "ai_bands": {d: band_ai(d) for d in ("approve", "shrink", "none")},
            "realized_today": round(self.realized_today(), 2),
            "max_daily_loss": CONFIG["max_daily_loss_usd"],
            "daily_loss_hit": self.daily_loss_hit(),
            "exit_reasons": reasons,
        }


# --------------------------------------------------------------------------
# Scanner loop
# --------------------------------------------------------------------------
SCANNER = None  # set in main(), so the dashboard can reach the paper account
STATE_LOCK = threading.Lock()
STATE = {"status": "starting", "progress": None, "last_scan_finished": None,
         "next_scan_at": None, "errors": [], "rows": [], "paper": None,
         "sources": {}, "stats": {}}


def set_state(**kw):
    with STATE_LOCK:
        STATE.update(kw)


class Scanner:
    def __init__(self):
        # watchlist: "chain:address" -> {chain, address, first_seen, sources, safety, safety_at}
        self.watch = load_json(WATCH_FILE, {})
        # names: "chain|name" -> {address: first_seen}, to catch relaunches
        self.names = load_json(NAMES_FILE, None)
        if self.names is None:
            self.names = self._seed_names_from_log()
        self.paper = PaperAccount()
        self.monitoring = False
        self.ai = None
        if CONFIG["ai_review"]:
            self.ai = ai_review.AIReviewer(max_per_day=CONFIG["ai_max_reviews_per_day"],
                                           cache_minutes=CONFIG["ai_cache_minutes"])
            log("AI review: " + ("ON, using " + ai_review.MODEL if self.ai.enabled
                                 else "OFF. " + self.ai.status_detail))
        self.ai_log = load_json(AI_LOG_FILE, [])
        if self.ai:  # so an automatic restart doesn't reset the daily spending cap
            self.ai.restore_daily_count(self.ai_log)
        set_state(ai=self.ai_state())
        set_state(paper=self.paper.summary())

    def watch_positions(self):
        """Re-prices open paper trades every 30 seconds, so stops and rug
        exits happen close to when they would in real life."""
        self.monitoring = True
        while True:
            time.sleep(CONFIG["position_check_seconds"])
            try:
                with self.paper.lock:
                    self.paper.scale_out(now_ts())
                    keys = [p["key"] for p in self.paper.d["open"]]
                    set_state(paper=self.paper.summary())
                if not keys:
                    self.paper.save()
                    continue
                by_chain = {}
                for k in keys:
                    ch, a = k.split(":", 1)
                    by_chain.setdefault(ch, []).append(a)
                market = {}
                for ch, addrs in by_chain.items():
                    for a, pr in dexscreener_pairs(ch, addrs).items():
                        market[f"{ch}:{a}"] = pair_metrics(pr)
                with self.paper.lock:
                    self.paper.update(market, now_ts())
                    self.paper.check_lock_in(now_ts())
                    self.paper.save()
                    set_state(paper=self.paper.summary())
            except Exception as e:  # noqa: BLE001
                log(f"Position check failed (will retry): {e}")

    def _seed_names_from_log(self):
        """Starts relaunch detection from the signal log, so it works at once."""
        names = {}
        cutoff = now_ts() - CONFIG["relaunch_window_days"] * 86400
        try:
            with open(SIGNALS_FILE) as f:
                for r in csv.DictReader(f):
                    try:
                        ts = datetime.fromisoformat(r["time"]).timestamp()
                    except (KeyError, ValueError):
                        continue
                    if ts < cutoff:
                        continue
                    key = f"{r['chain']}|{norm_name(r['symbol'])}"
                    names.setdefault(key, {}).setdefault(r["address"], ts)
        except FileNotFoundError:
            pass
        return names

    def remember_names(self, market):
        ts = now_ts()
        for key, m in market.items():
            chain, addr = key.split(":", 1)
            for label in {norm_name(m.get("symbol")), norm_name(m.get("name"))}:
                if label:
                    self.names.setdefault(f"{chain}|{label}", {}).setdefault(addr, ts)
        cutoff = ts - CONFIG["relaunch_window_days"] * 86400
        for k in list(self.names):
            self.names[k] = {a: t for a, t in self.names[k].items() if t >= cutoff}
            if not self.names[k]:
                del self.names[k]

    def relaunch_count(self, key, m):
        """How many OTHER addresses launched this token's symbol within
        RELAUNCH_NEAR_HOURS of it. The first copy seen is never flagged for a
        single later copycat (copying it isn't its fault); it's flagged only
        when the name is being mass-produced."""
        if m.get("age_h") is not None and m["age_h"] > CONFIG["relaunch_window_days"] * 24:
            return 0  # established tokens get copied; that's not their fault
        chain, addr = key.split(":", 1)
        label = norm_name(m.get("symbol"))
        if len(label) < 3:
            return 0  # names like "AI" or "C" are shared by chance
        seen = self.names.get(f"{chain}|{label}", {})
        mine = seen.get(addr)
        if mine is None:
            return 0
        near = [t for a, t in seen.items()
                if a != addr and abs(t - mine) <= RELAUNCH_NEAR_HOURS * 3600]
        earliest = all(t >= mine for t in near)
        if earliest and len(near) < SPAM_COPIES:
            return 0
        return len(near)

    def add(self, chain, address, source):
        if chain not in CONFIG["chains"] or not address:
            return
        key = f"{chain}:{address}"
        w = self.watch.setdefault(key, {"chain": chain, "address": address,
                                        "first_seen": now_ts(), "sources": []})
        if source not in w["sources"]:
            w["sources"].append(source)

    def discover(self, errors):
        counts = {}
        for chain in CONFIG["chains"]:
            for kind, label in (("new_pools", "new pool"), ("trending_pools", "trending")):
                set_state(status=f"Finding {label}s on {chain} (GeckoTerminal)…")
                try:
                    addrs = gecko_pools(chain, kind)
                    for a in addrs:
                        self.add(chain, a, label)
                    counts[f"GeckoTerminal {chain} {label}s"] = len(addrs)
                except Exception as e:  # noqa: BLE001
                    errors.append(f"GeckoTerminal {chain} {kind}: {e}")
        for path, label in (("/token-profiles/latest/v1", "new profile"),
                            ("/token-boosts/latest/v1", "boosted")):
            set_state(status=f"Checking DEX Screener {label}s…")
            try:
                items = dexscreener_list(path)
                n = 0
                for it in items:
                    if it.get("chainId") in CONFIG["chains"]:
                        self.add(it["chainId"], it.get("tokenAddress"), label)
                        n += 1
                counts[f"DEX Screener {label}s"] = n
            except Exception as e:  # noqa: BLE001
                errors.append(f"DEX Screener {path}: {e}")
        return counts

    def refresh_market(self, errors):
        market = {}
        keys_by_chain = {}
        for key, w in self.watch.items():
            keys_by_chain.setdefault(w["chain"], []).append(w["address"])
        for pos in self.paper.d["open"]:  # always price open positions
            ch, addr = pos["key"].split(":", 1)
            if addr not in keys_by_chain.setdefault(ch, []):
                keys_by_chain[ch].append(addr)
        for chain, addrs in keys_by_chain.items():
            set_state(status=f"Pricing {len(addrs)} {chain} tokens (DEX Screener)…")
            try:
                best = dexscreener_pairs(chain, addrs)
            except Exception as e:  # noqa: BLE001
                errors.append(f"DEX Screener prices {chain}: {e}")
                continue
            for addr, pr in best.items():
                m = pair_metrics(pr)
                m["symbol"] = dig(pr, "baseToken", "symbol", default="?")
                m["name"] = dig(pr, "baseToken", "name", default="")
                market[f"{chain}:{addr}"] = m
        return market

    def prune(self, market):
        ts = now_ts()
        max_age = CONFIG["max_token_age_hours"]
        held = {p["key"] for p in self.paper.d["open"]}
        for key in list(self.watch):
            if key in held:
                continue
            w, m = self.watch[key], market.get(key)
            age = m["age_h"] if m and m["age_h"] is not None else (ts - w["first_seen"]) / 3600
            dead = m is not None and age > 1 and m["liquidity"] < 1000
            never_priced = m is None and ts - w["first_seen"] > 3600
            spam = m is not None and self.relaunch_count(key, m) >= SPAM_COPIES
            if age > max_age or dead or never_priced or spam:
                del self.watch[key]
        if len(self.watch) > CONFIG["watchlist_max"]:
            ranked = sorted(self.watch, key=lambda k: -(market.get(k) or {}).get("vol_h1", 0))
            for k in ranked[CONFIG["watchlist_max"]:]:
                if k not in held:
                    del self.watch[k]

    def run_safety(self, market, errors):
        ts = now_ts()
        due = []
        for key, m in market.items():
            w = self.watch.get(key)
            if not w or m["liquidity"] < CONFIG["min_liquidity_usd"] / 2:
                continue
            if ts - w.get("safety_at", 0) < CONFIG["safety_check_every_minutes"] * 60:
                continue
            due.append((m["vol_h1"], key))
        due.sort(reverse=True)
        for i, (_v, key) in enumerate(due[: CONFIG["safety_checks_per_scan"]], 1):
            w, m = self.watch[key], market[key]
            set_state(status="Running rug checks", progress=f"{i}/{min(len(due), CONFIG['safety_checks_per_scan'])}")
            try:
                if w["chain"] == "solana":
                    s = safety_solana(w["address"])
                else:
                    s = safety_evm(w["chain"], w["address"], m.get("pair_address"))
                if s:
                    holder_concentration(s)
                    w["safety"] = s
                    w["safety_at"] = ts
                else:
                    # Incomplete data: try again in about 5 minutes.
                    w["safety"] = None
                    w["safety_at"] = ts - CONFIG["safety_check_every_minutes"] * 60 + 300
            except RateLimited:
                errors.append("Safety API rate limit hit; will retry next scan.")
                break
            except Exception as e:  # noqa: BLE001
                errors.append(f"safety {key}: {e}")
                w["safety_at"] = ts - CONFIG["safety_check_every_minutes"] * 60 + 300

    def build_rows(self, market):
        rows = []
        for key, m in market.items():
            w = self.watch.get(key)
            if not w or not m.get("price"):
                continue
            safety = w.get("safety")
            relaunches = self.relaunch_count(key, m)
            score, label, parts, penalties = score_token(m, safety, relaunches)
            flags = []
            if m["spike"] is not None and m["spike"] >= 2:
                flags.append("volume_spike")
            if m["age_h"] is not None and m["age_h"] < 24:
                flags.append("new")
            if "trending" in w["sources"]:
                flags.append("trending")
            if relaunches:
                flags.append("relaunch")
            if "boosted" in w["sources"] or m["boost"]:
                flags.append("boosted")
            be = breakeven_pct(w["chain"], m["liquidity"])
            row = {
                "key": key, "chain": w["chain"], "address": w["address"],
                "symbol": m["symbol"], "name": m["name"], "url": m["url"], "dex": m["dex"],
                "price": m["price"], "liquidity": m["liquidity"], "market_cap": m["market_cap"] or m["fdv"],
                "age_h": m["age_h"], "vol_h1": m["vol_h1"], "vol_h24": m["vol_h24"],
                "buys_h1": m["buys_h1"], "sells_h1": m["sells_h1"],
                "chg_m5": m["chg_m5"], "chg_h1": m["chg_h1"], "chg_h24": m["chg_h24"],
                "spike": m["spike"], "score": score, "label": label,
                "parts": parts, "penalties": penalties, "flags": flags,
                "sources": w["sources"], "breakeven_pct": be,
                "safety": safety, "safety_checked_at": iso(w.get("safety_at")),
            }
            row["too_costly"] = be > CONFIG["max_roundtrip_cost_pct"]
            # If DEX Screener doesn't give a launch time, use how long we've
            # been watching it instead of blocking it forever.
            known_age = m["age_h"] if m["age_h"] is not None else (now_ts() - w["first_seen"]) / 3600
            row["too_young"] = known_age < CONFIG["min_age_hours_to_trade"]
            row["liquidity_total"] = m.get("liquidity_total")
            row["quote_usd"] = m.get("quote_usd")
            if score >= CONFIG["signal_score"] and not row["too_costly"] and not row["too_young"]:
                row["suggestion"] = {
                    "entry": m["price"],
                    "half_at": m["price"] * (1 + CONFIG["half_profit_pct"] / 100),
                    "take_profit": m["price"] * (1 + CONFIG["take_profit_pct"] / 100),
                    "stop_loss": m["price"] * (1 - CONFIG["stop_loss_pct"] / 100),
                    "net_if_half": CONFIG["half_profit_pct"] - be,
                    "net_if_tp": CONFIG["take_profit_pct"] - be,
                    "net_if_sl": -CONFIG["stop_loss_pct"] - be,
                }
            rows.append(row)
        rows.sort(key=lambda r: (-r["score"], -r["vol_h1"]))
        return rows

    def scan_once(self):
        ts = now_ts()
        errors = []
        set_state(errors=[], progress=None)
        if now_ts() - getattr(self, "last_discover", 0) >= CONFIG["discover_every_seconds"]:
            self.last_sources = self.discover(errors)
            self.last_discover = now_ts()
        sources = getattr(self, "last_sources", {})
        market = self.refresh_market(errors)
        self.remember_names(market)
        save_json(NAMES_FILE, self.names)
        self.prune(market)
        set_state(rows=self.build_rows(market))  # show something before rug checks
        self.run_safety(market, errors)
        save_json(WATCH_FILE, self.watch)
        rows = self.build_rows(market)
        verdicts = self.ai_reviews(rows)
        with self.paper.lock:
            if not self.monitoring:  # otherwise the 30-second checker handles exits
                self.paper.update(market, ts)
            self.paper.check_lock_in(now_ts())
            self.paper.scale_out(now_ts())
            self.paper.maybe_buy(rows, now_ts(), verdicts,
                                 ai_on=bool(self.ai and self.ai.enabled))
            self.paper.save()
        self.log_signals(rows, ts)
        checked = [r for r in rows if r["safety"]]
        stats = {
            "tracked": len(rows),
            "checked": len(checked),
            "failed_safety": sum(1 for r in checked if r["safety"]["dangers"]),
            "avoided": sum(1 for r in rows if r["label"] == "Avoid"),
            "too_thin": sum(1 for r in rows if r["liquidity"] < CONFIG["min_liquidity_usd"]),
            "ideas": sum(1 for r in rows if r.get("suggestion")),
        }
        set_state(rows=rows, paper=self.paper.summary(), errors=errors[:20], ai=self.ai_state(),
                  sources=sources, stats=stats, last_scan_finished=iso(now_ts()),
                  progress=None)
        log(f"Scan done: {len(rows)} tokens, {stats['checked']} rug-checked, "
            f"{stats['failed_safety']} failed, {stats['ideas']} ideas, {len(errors)} errors.")
        return rows

    def ai_state(self):
        info = self.ai.info() if self.ai else {"status": "disabled",
                                               "detail": "Turned off in CONFIG (ai_review)."}
        info["recent"] = self.ai_log[-25:][::-1]
        return info

    def ai_reviews(self, rows):
        """Asks Claude about the tokens the rules want to buy. Runs outside the
        paper-account lock, because each review takes a few seconds."""
        if not self.ai or not self.ai.enabled:
            return {}
        ts = now_ts()
        with self.paper.lock:
            cands = self.paper.candidates(rows, ts)
        verdicts, asked = {}, 0
        for r in cands:
            v = self.ai.cached(r["key"], ts)
            if v is None:
                if asked >= CONFIG["ai_reviews_per_scan"] or not self.ai.enabled:
                    continue
                asked += 1
                set_state(status="AI reviewing", progress=r["symbol"])
                size = min(trade_size(r["score"]), CONFIG["max_trade_usd_hard"])
                brief = ai_review.token_brief(r, size, r["breakeven_pct"],
                                              CONFIG["stop_loss_pct"], CONFIG["half_profit_pct"])
                v = self.ai.review(r["key"], brief, ts)
                self.ai_log.append({"time": iso(ts), "key": r["key"], "chain": r["chain"],
                                    "symbol": r["symbol"], "score": r["score"], "url": r["url"],
                                    "decision": v["decision"], "size_multiplier": v["size_multiplier"],
                                    "reason": v["reason"], "red_flags": v["red_flags"],
                                    "error": v["error"]})
                self.ai_log = self.ai_log[-500:]
                save_json(AI_LOG_FILE, self.ai_log)
                log(f"AI {('ERROR' if v['error'] else v['decision'].upper()):8} {r['symbol']} (score {r['score']}): {v['reason']}")
            if not v["error"]:  # a failed review never counts as a verdict
                verdicts[r["key"]] = v
        for r in rows:
            v = self.ai.cached(r["key"], ts)
            if v and not v["error"]:
                r["ai"] = {"decision": v["decision"], "reason": v["reason"],
                           "size_multiplier": v["size_multiplier"]}
        set_state(ai=self.ai_state())
        return verdicts

    def log_signals(self, rows, ts):
        """Every scored token goes in a CSV. Later this becomes training data for
        an AI/ML model, because we can look up what the price did next."""
        os.makedirs(DATA_DIR, exist_ok=True)
        new_file = not os.path.exists(SIGNALS_FILE)
        with open(SIGNALS_FILE, "a", newline="") as f:
            wr = csv.writer(f)
            if new_file:
                wr.writerow(["time", "chain", "address", "symbol", "price", "score", "label",
                             "liquidity", "age_h", "vol_h1", "buys_h1", "sells_h1", "spike",
                             "chg_h1", "chg_h24", "dangers", "warns", "flags"])
            for r in rows:
                if r["liquidity"] < 1000:
                    continue
                s = r["safety"] or {}
                wr.writerow([iso(ts), r["chain"], r["address"], r["symbol"], r["price"],
                             r["score"], r["label"], r["liquidity"], r["age_h"], r["vol_h1"],
                             r["buys_h1"], r["sells_h1"], r["spike"], r["chg_h1"], r["chg_h24"],
                             len(s.get("dangers", [])) if s else "", len(s.get("warns", [])) if s else "",
                             "|".join(r["flags"])])

    def run_forever(self):
        while True:
            started = now_ts()
            try:
                self.scan_once()
            except Exception as e:  # noqa: BLE001
                log(f"Scan failed: {e}")
                set_state(errors=[f"Scan failed: {e}"])
            # Scans start every 60 seconds. If one runs long (for example on a
            # discovery round), the next starts a few seconds after it ends.
            nxt = max(started + CONFIG["scan_every_seconds"], now_ts() + 5)
            set_state(status="Waiting for next scan", next_scan_at=iso(nxt))
            time.sleep(max(1, nxt - now_ts()))


# --------------------------------------------------------------------------
# Web dashboard
# --------------------------------------------------------------------------
class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _send(self, code, body, ctype):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path in ("/", "/index.html"):
            with open(os.path.join(HERE, "dex_dashboard.html"), "rb") as f:
                self._send(200, f.read(), "text/html; charset=utf-8")
        elif self.path == "/api/state":
            with STATE_LOCK:
                payload = dict(STATE)
            payload["config"] = CONFIG
            payload["levels"] = AGGRESSIVENESS
            self._send(200, json.dumps(payload).encode(), "application/json")
        else:
            self._send(404, b"not found", "text/plain")

    def do_POST(self):
        # Only the dashboard's slider posts here. Requiring a JSON body stops
        # other websites in your browser from changing it behind your back.
        if self.path != "/api/settings" or \
                "application/json" not in (self.headers.get("Content-Type") or ""):
            self._send(404, b"not found", "text/plain")
            return
        try:
            n = min(int(self.headers.get("Content-Length") or 0), 1000)
            body = json.loads(self.rfile.read(n) or b"{}")
            saved = load_json(SETTINGS_FILE, {})
            if "aggressiveness" in body:
                level = int(body["aggressiveness"])
                apply_aggressiveness(level)
                saved["aggressiveness"] = level
                log(f"Aggressiveness set to {level} ({CONFIG['aggressiveness_name']}).")
            if "lock_in" in body:
                if SCANNER is None:
                    raise ValueError("scanner not running")
                SCANNER.paper.set_lock_in(bool(body["lock_in"]))
                set_state(paper=SCANNER.paper.summary())
                log(f"Portfolio take-profit {'ON' if body['lock_in'] else 'OFF'}.")
            if "deploy_pct" in body:
                pct = int(body["deploy_pct"])
                if not 0 <= pct <= 100:
                    raise ValueError("deploy_pct must be 0 to 100")
                CONFIG["deploy_pct"] = pct
                saved["deploy_pct"] = pct
                log(f"Portfolio at work limit set to {pct}%.")
            save_json(SETTINGS_FILE, saved)
            self._send(200, json.dumps({"ok": True, **saved}).encode(), "application/json")
        except (ValueError, TypeError, AttributeError, json.JSONDecodeError):
            self._send(400, b'{"ok": false}', "application/json")


def main():
    ap = argparse.ArgumentParser(description="New-token DEX scanner + paper trader")
    ap.add_argument("--once", action="store_true", help="scan once, print results, exit")
    ap.add_argument("--port", type=int, default=CONFIG["port"])
    # Stay on 127.0.0.1 unless you run in Docker: the dashboard has no password.
    ap.add_argument("--host", default="127.0.0.1", help="address to listen on")
    ap.add_argument("--no-browser", action="store_true")
    args = ap.parse_args()

    saved = load_json(SETTINGS_FILE, {})
    apply_aggressiveness(saved.get("aggressiveness", CONFIG["aggressiveness"]))
    CONFIG["deploy_pct"] = int(saved.get("deploy_pct", CONFIG["deploy_pct"]))
    scanner = Scanner()
    if args.once:
        rows = scanner.scan_once()
        print(f"\n{'TOKEN':<14}{'CHAIN':<8}{'SCORE':>6}  {'LABEL':<13}{'AGE':>7}{'LIQUIDITY':>13}"
              f"{'VOL 1H':>12}{'1H':>9}  SAFETY")
        for r in rows[:25]:
            s = r["safety"]
            safety = ("not checked" if not s else
                      f"{len(s['dangers'])} danger, {len(s['warns'])} warn ({s['source']})")
            age = "-" if r["age_h"] is None else f"{r['age_h']:.1f}h"
            print(f"{r['symbol'][:13]:<14}{r['chain']:<8}{r['score']:>6}  {r['label']:<13}{age:>7}"
                  f"{r['liquidity']:>13,.0f}{r['vol_h1']:>12,.0f}{fmt_pct(r['chg_h1']):>9}  {safety}")
        st = STATE["stats"]
        print(f"\nTracked {st.get('tracked')} tokens, rug-checked {st.get('checked')}, "
              f"{st.get('failed_safety')} failed safety, {st.get('ideas')} trade ideas.")
        for e in STATE["errors"]:
            print("  error:", e)
        return

    global SCANNER
    SCANNER = scanner
    threading.Thread(target=scanner.run_forever, daemon=True).start()
    threading.Thread(target=scanner.watch_positions, daemon=True).start()
    url = f"http://localhost:{args.port}"
    server = ThreadingHTTPServer((args.host, args.port), Handler)
    log(f"Dashboard running at {url}  (Ctrl+C to stop)")
    log("PAPER TRADING ONLY. No wallet is connected and nothing is ever bought.")
    if not args.no_browser:
        threading.Timer(1.0, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        log("Stopped.")


if __name__ == "__main__":
    sys.exit(main())
