# Crypto Bot: new-token scanner + paper trader

Two scanners that find trade ideas, score them with a transparent checklist,
and **paper trade** them with $100 of fake money so you can measure whether
the ideas actually make money after costs.

| Scanner | What it watches | Run | Dashboard |
|---|---|---|---|
| **DEX scanner** (main) | Brand-new and trending tokens on Solana, Base and Ethereum, with rug checks | `python3 dex_scanner.py` | http://localhost:8765 |
| Coinbase scanner | Established coins listed on Coinbase | `python3 coinbase_scanner.py` | http://localhost:8764 |

> **Paper trading only.** Nothing is connected to a wallet or exchange
> account, nothing is ever bought, and no API keys are needed. The score is a
> rules-based heuristic, not a prediction or a promise of profit.

## Run it

You need Python 3.9 or newer (`python3 --version` in Terminal). There's
nothing to install.

```bash
cd ~/projects/crypto-bot
python3 dex_scanner.py
```

Your browser opens the dashboard. A full scan takes a few minutes, because
the free data sources only allow a few requests a minute. After that it
rescans every 3 minutes. Leave the Terminal window open and press `Ctrl+C` to
stop. Your paper account is saved in `data/` and survives restarts.

To test without the dashboard: `python3 dex_scanner.py --once`

If you see an SSL certificate error, run `pip3 install certifi`. If you
installed Python from python.org, you can instead open *Applications >
Python 3.x > Install Certificates.command*.

## Run it in Docker (on a server)

The image runs the DEX scanner only. The paper account stays in `data/`
beside `compose.yaml`, outside the container, so rebuilding never erases it.

```bash
git clone https://github.com/grambo88/crypto-bot.git && cd crypto-bot
cp .env.example .env && chmod 600 .env
echo "BOT_UID=$(id -u)" >> .env && echo "BOT_GID=$(id -g)" >> .env
nano .env                        # time zone, and an API key if you want the AI review
mkdir -p data
sudo docker compose up -d --build
sudo docker compose logs -f      # Ctrl+C stops watching, not the bot
```

The dashboard has no password, so it listens only on the server itself. Open
it through an SSH tunnel to port 8765. Don't run the bot in two places at
once: each copy keeps its own paper account.

## How the DEX scanner works

```
 GeckoTerminal ─ newest pools, trending pools ─┐
 DEX Screener ── new token profiles, boosts ───┤  discover tokens
                                               ▼
                        watchlist (tokens < 72h old, up to 300)
                                               │
 DEX Screener ── price, volume, buys/sells, liquidity (every 3 min)
                                               │
 RugCheck (Solana) / GoPlus (Base, Ethereum) ── safety checks on tokens with real liquidity
                                               ▼
                    Setup Score 0–100, with reasons and safety findings
                                               │
                   ┌───────────────────────────┴───────────────┐
                   ▼                                           ▼
        Paper trader ($100 fake, up to $30)         Dashboard (localhost:8765)
        buys and sells per the slider's level,      trade ideas, token table,
        or when liquidity is pulled; DEX costs      safety reports, paper P&L
                   │
                   ▼
        data/dex/signals_log.csv → training data for the AI step later
```

### Step 1: safety first

Every token with at least about $5k of liquidity gets a rug check. The busiest
tokens are checked first, and each result is reused for 30 minutes.

| Serious problem (marked **Avoid**, score capped at 15) | Why it matters |
|---|---|
| Creator can still mint new tokens | They can print more and dump them on you |
| Creator can freeze tokens (Solana) | You might not be able to sell |
| Under 50% of the liquidity is locked or burned | The creator can pull the pool (a "rug") |
| Honeypot, or you can't sell your whole balance (Base, Ethereum) | You can buy but not sell |
| Buy or sell tax over 10% (Base, Ethereum) | Hidden fees eat the trade |
| Contract code not verified, or hidden owner (Base, Ethereum) | Nobody can check what it does |
| Top 10 wallets hold over 50% | A few sellers can crash the price |

Smaller concerns cost 8 points each, for example 50–90% of liquidity locked,
top 10 wallets holding 30–50%, or a proxy contract. A token with no safety
result yet is capped at 45, so it's never traded. Passing every check lowers
the risk but **doesn't rule out a scam**.

### Scam filters (added Dec 18 after the first test)

The first paper test lost $90 of $100. Every dollar of that came from 9 Base
tokens that had the same pattern: bought 6 to 15 minutes after launch, around
$125k of headline liquidity, 20 to 49 buys and zero or one sell, and the
liquidity pulled within about 25 minutes. The same names kept relaunching on
new addresses. These rules now block that pattern:

| Rule | Effect |
|---|---|
| 20+ trades in the last hour but under 10% sells | **Avoid** (fake demand, or nobody can sell) |
| Same symbol on 3+ addresses within 48 hours | **Avoid** (serial rug-puller); 2 copies cost 10 points. A symbol on 5+ addresses is dropped from the watchlist entirely, so mass-produced spam doesn't crowd out real tokens |
| Token under 1 hour old | Shown, never bought |
| Liquidity | Counts only the SOL/ETH/USDC side of the pool (doubled), not the token's own side |
| Pool mostly made of the token itself | −8 points |
| Buy pressure | Full points at 65–80% buys, zero above 90% |
| Open paper trades | Re-priced every 30 seconds instead of every 3 minutes |

Replaying the first test's 14 trades through these rules blocks all 9 rugs.
It also blocks 2 Solana winners and still allows 2 Solana losers, so it isn't
a magic fix: it removes one known trap. Earlier paper accounts are archived in `data/dex/archive/`.

### Step 2: opportunity points

| Points | What it checks |
|---|---|
| up to 25 | **Volume momentum**: last hour vs an average hour (for tokens under 2h old: last 5 min vs last hour) |
| up to 20 | **Buy pressure**: share of the last hour's trades that were buys (65–80% = full, over 90% = zero) |
| up to 20 | **Liquidity**: pool size, from $10k (0 points) to $1M (full points) |
| up to 15 | **Activity**: trades in the last hour (500+ = full) |
| up to 10 | **Not chasing**: hasn't already gone up 30%+ in an hour |
| up to 10 | **Age**: survived the first 30 minutes, when sniper bots dominate |
| −5 | No website or social links |

"Setup" starts at the buy score set by the aggressiveness slider (below), and 75+ is "Strong setup". Click any token in the
dashboard to see every point and every safety finding.

**Why it isn't a probability:** nobody can know the real odds in advance.
The "Did the score work?" panel shows the actual win rate of paper trades by
score band. Trust it only after 30 or more closed trades.

## The honest numbers

- **Most new tokens are traps.** Solidus Labs found that about 98.6% of tokens
  launched on pump.fun (Jan 2024 to Mar 2025) collapsed into pump-and-dumps,
  and about 93% of Raydium pools showed "soft rug" signs. Expect the scanner
  to mark most tokens Avoid or Too thin. That's it working.
- **DEX costs at small sizes.** Each swap costs the pool fee (0.25–1%),
  slippage, a small network fee, and price impact in thin pools. The paper
  trader models all of these. A $20 trade usually costs 2–4% for the round
  trip. Phantom's built-in swap adds another 0.85%, so set
  `wallet_fee_pct` to 0.85 if you'd trade there instead of on Jupiter.
- **Ethereum gas.** A Uniswap swap on Ethereum usually costs a few cents in
  gas in late 2026, but it spikes around hot launches, so the scanner assumes
  $0.25 per swap. On a $20 trade that alone is 2.5% round trip, versus
  about 0.5% on Solana or Base. Any idea whose total round-trip cost is over 8%
  (`max_roundtrip_cost_pct`) is shown but never paper-traded. MetaMask's
  built-in swap also adds its own fee, so compare it with Uniswap directly.
- **Stops don't protect you from rugs.** If the liquidity is pulled between
  scans, the price can drop 90%+ at once. The paper trader sells at the real
  price it finds, not at your stop level.

## Aggressiveness slider

The dashboard has a 1–5 slider. It changes how picky the buy threshold is, the
bet size (which grows with the score), the target, the stop, and how many
trades can be open at once. It saves to `data/dex/settings.json`, takes effect
on the next scan, and never touches your balance or stats. The scam filters
and safety checks are identical at every level, and bets never exceed $30.

| Level | Buys at | Bet | Sell half at | Trail rest | Stop | Out if flat | Out by | Open trades |
|---|---|---|---|---|---|---|---|---|
| 1 Cautious | 72+ | $5–10 | +10% | 6% | −8% | 30 min | 60 min | 2 |
| 2 Careful | 68+ | $10–15 | +12% | 8% | −10% | 30 min | 75 min | 3 |
| 3 Balanced | 65+ | $10–20 | +15% | 10% | −12% | 40 min | 90 min | 4 |
| 4 Aggressive (default) | 62+ | $15–30 | +18% | 10% | −15% | 45 min | 2 h | 4 |
| 5 Maximum | 60+ | $20–30 | +20% | 12% | −18% | 45 min | 2 h | 5 |

**Quick in-and-out exits (Dec 19).** Holding was the biggest drag: trades left
open for hours drifted to −20% and worse. Now each trade:

1. Sells **half** once it's up the "sell half at" amount, locking in profit.
2. Lets the other half **trail**: it sells when the price drops the trail
   amount below its highest point, and never lower than the entry price
   (so a trade that took half profit can't turn into a loss on the rest,
   apart from price gaps between checks).
3. Cuts losers at the **stop**.
4. Closes trades that are still within ±3% after the "out if flat" time.
5. Closes everything by the "out by" time, whatever the price.
6. Sells all of it at once if it ever reaches the big target (+30% to +80%).

The "Did the score work?" stats count a trade's whole result, including the
half sold early.

The levels are defined in `AGGRESSIVENESS` near the top of `dex_scanner.py`.

## Portfolio-at-work slider

A second slider (0–100%, default 100%) sets the most of your paper balance
that may sit in open trades. The bar under it shows how much is in trades now
against the limit.

- **Raise it to scale in:** new buys are sized to fit the room under the limit.
- **Lower it to scale out:** within about 30 seconds the bot sells the same
  share of every open trade until the amount at work fits, paying normal
  fees. 0% sells everything and stops buying.

Part-sales are listed as "scaled out (part)" in closed trades, but they don't
count as separate trades in the win-rate stats. The setting is saved in
`data/dex/settings.json` with the aggressiveness level.

## Portfolio take-profit checkbox

When ticked, the bot watches the whole portfolio (cash plus open trades). Once
it's up 10% (`lock_in_pct`) from the baseline, it sells every open trade,
makes the new total the next baseline, and resumes buying on the next scan
under the normal rules and sliders. Tokens it just sold can be bought back
straight away if they still qualify. The baseline is the value when you tick
the box, or the value after the last lock-in. The dashboard shows the
baseline, the trigger value and how many times it has locked in.

## AI review (Claude's second opinion on each buy)

When a token clears the buy score and passes every rule, the scanner sends
Claude (model `claude-opus-5-5`) the facts about it: the score breakdown,
buys and sells, real liquidity, price moves, and the RugCheck or GoPlus
report, including how much of the supply the top wallets hold. Claude
answers with one of:

| Verdict | What happens |
|---|---|
| Approve | Buys at the normal size |
| Smaller bet | Buys at 25% to 75% of the normal size |
| Skip | Doesn't buy |

Each verdict comes with a one-line reason and any red flags, shown in the
**AI review** panel, on trade ideas, and on open and closed trades. The panel
also compares how AI-approved and AI-shrunk trades did, once there are some.

**What the AI can't do.** It can only shrink or skip a buy the rules already
allowed. It can't raise a bet, buy a token the rules rejected, change a
stop-loss or touch a wallet. These limits are in `dex_scanner.py`, not in the
AI's instructions:

- `max_trade_usd_hard` ($30): no paper buy is ever bigger.
- `max_daily_loss_usd` ($20): once today's realized paper losses reach this,
  no new buys until midnight. Open trades still sell normally.

**Cost.** Each review costs roughly 3 to 8 cents. At most
`ai_reviews_per_scan` (3) new reviews run per scan, a verdict is reused for 30
minutes, and `ai_max_reviews_per_day` (40) caps it at about $2 to $3 a day.
Most days will use far fewer.

**Setup (about 5 minutes).**

1. Install the library: `pip3 install anthropic`
2. Sign in, one of these two ways:
   - Easiest: install Anthropic's `ant` tool with
     `brew install anthropics/tap/ant`, then run `ant auth login`. It opens a
     browser to sign in to a Claude Console account (separate from your
     claude.ai chat account, with its own billing; you can create one there).
     No key to copy. API use is paid from Console credits, which you buy
     under Billing. If you also use Claude Code on this Mac and it ever warns
     that its own login is expiring, run `/login` in Claude Code first,
     otherwise it may switch to this Console sign-in and bill it.
   - Or create an API key at https://platform.claude.com/keys/api-keys, add a
     few dollars of credit under Billing, and run this in Terminal (replace
     the part in quotes):
     `echo 'export ANTHROPIC_API_KEY="sk-ant-..."' >> ~/.zshrc && source ~/.zshrc`
3. Restart the scanner: `python3 dex_scanner.py`. The terminal prints
   `AI review: ON` and the dashboard panel turns green.

Keep the key to yourself. Don't paste it into chats, screenshots or files
you share. If the key is missing or rejected, the scanner keeps trading on
the rules alone and the panel says why. If one review fails (for example the
internet drops), that token simply waits for the next scan. To turn the AI
off, set `"ai_review": False` in `CONFIG`.

Every review is also saved to `data/dex/ai_reviews.json`.

## Settings

Edit the `CONFIG` block at the top of `dex_scanner.py` to change the chains,
scan speed, minimum liquidity, costs, score threshold, trade size, target,
stop, and hold time. To reset the paper account, delete
`data/dex/paper_account_v3.json`.

## Roadmap (where AI and automation come in)

1. **Now: rules, rug checks and paper trading.** Run it for a week or two and
   collect signals and results.
2. **AI review of each idea. Done (Dec 21).** Claude approves, shrinks or
   skips each buy. Next: a daily AI look back at closed trades that suggests
   score changes for you to approve.
3. **Learn the score from data.** Train a simple model on
   `data/dex/signals_log.csv` plus what the price did next. Then compare it
   with the hand-picked weights.
4. **Alerts.** Get a phone notification when a strong, safe setup appears.
5. **Real trading, only if the paper results clearly beat costs.** Use a fresh
   self-custody wallet (such as Phantom) holding only what you can afford to
   lose, swap through Jupiter, keep sizes tiny, and set a hard daily loss
   limit. Never give a bot your main wallet's seed phrase.
