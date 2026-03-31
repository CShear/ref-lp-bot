# LP Bot Handoff — Hydrex kVCM/USDC Strategy Research & Implementation

## Your Mission

Research whether providing concentrated liquidity on the **kVCM/USDC pool on Hydrex (Base chain)** can be profitable, then implement and deploy it if the numbers work. The pool shows **164% APR** on hydrex.fi/pools with $94K TVL.

**CRITICAL: Before implementing, zoom out and ask yourself — does this really have a profitable edge? What am I missing? Check your assumptions.**

## Background Context

Read these files first for full context:
- `./CLAUDE.md` — Full bot architecture, code structure, known issues
- `your project memory file` — User's projects, wallet info, deployment details

### What happened today (Mar 14, 2026)

1. **LP bot ran for 45 hours on cbBTC/USDC Uniswap V3 at 0.05% fee tier** — lost $49. Too-frequent rebalancing (every 10 min) and swap slippage ate all fees.

2. **We reworked the strategy** with 4 changes:
   - Fee tier awareness in scanner/scorer
   - Out-of-range-only rebalancing (don't rebalance if price is in range)
   - Wider ranges (range_sigma 2.5, target_hours 1.0)
   - Hourly pool re-scanning with rotation

3. **Tried deploying to higher fee pools** — LMTS/USDC (STF error, non-standard token), then cbBTC/USDC at 1% fee tier on Uniswap. The 1% pool earned **zero fees in 6 hours** because no trades route through it.

4. **User pointed out Hydrex** — an Algebra Integral-based DEX on Base with **incentivized pools** paying 80-165% APR from HYDX token emissions. This is the key insight we were missing: pure trading fees on Uniswap V3 are insufficient for a $500 position. We need **emission rewards on top of fees**.

5. **Current bot status**: Running on Hetzner VPS at `YOUR_SERVER_IP`, deployed to cbBTC/USDC 1% Uniswap pool (earning nothing). Should be stopped and redeployed.

## What You Need to Research

### 1. Hydrex Algebra Integral Contracts

The bot needs an **Algebra adapter** — Algebra Integral pools differ from Uniswap V3:
- Uses `globalState()` instead of `slot0()` — returns (sqrtPriceX96, tick, lastFee, pluginConfig, communityFee, unlocked) but ABI has extra fields. Raw decode works — see `/tmp/hydrex_discover.py` on the VPS.
- NPM `mint()` params: **(token0, token1, tickLower, tickUpper, amount0Desired, amount1Desired, amount0Min, amount1Min, recipient, deadline)** — NO `fee` field (Algebra uses dynamic fees per pool, not fee tiers).
- Factory `getPool()` likely uses `(token0, token1)` without fee param — Algebra has one pool per pair.
- SwapRouter uses different params too.

**Known contract addresses:**
- Factory: `0x36077D39cdC65E1e3FB65810430E5b2c4D5fA29E`
- Pool Deployer: `0x1595A5D101d69D2a2bAB2976839cC8eeEb13Ab94`
- Plugin Factory: `0x1c219ba68A9100E4F3475A624cf225ADA02c0F1B`
- kVCM token: `0x00fBAC94Fec8D4089d3fe979F39454F48c71A65d` (18 decimals)
- USDC: `0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913` (6 decimals)
- kVCM/USDC pool: `0xEf96Ec76eEB36584FC4922e9fA268e0780170f33`

**Unknown — YOU MUST FIND:**
- **NonfungiblePositionManager (NPM)** address — needed for mint/burn/collect
- **SwapRouter** address — needed for token swaps
- **Gauge/Farming contract** — where LP positions are staked to earn HYDX rewards (the 164% APR)
- Whether rewards require staking the LP NFT into a gauge, or accrue automatically

**How to find them:**
- Search BaseScan for transactions on the kVCM/USDC pool — look for Mint events, the sender is the NPM
- Check Algebra Integral docs: https://docs.algebra.finance/algebra-integral-documentation/
- Search for Hydrex contracts on BaseScan via the factory's creation tx
- Check wallets with known Hydrex LP transactions on BaseScan
- Try DexScreener API, Defined.fi API, or web search for "Hydrex contracts base"
- You may need a paid RPC (the free `mainnet.base.org` rate-limits heavily on log queries). The bot's `.env` may have a `BASE_RPC_URL` — check if it's a better endpoint.

### 2. kVCM/USDC Pool Economics

**Research questions:**
- What is the **actual source of the 164% APR**? Is it: (a) trading fees only, (b) HYDX emissions only, (c) both?
- How much of the APR is from **trading fees** vs **HYDX emissions**?
- What is HYDX worth? Is it liquid enough to sell? (Check HYDX/USDC pool on DexScreener)
- What's the **volume** in this pool? ($7,898/day per DexScreener — is that enough for fee income?)
- What's the **price volatility** of kVCM? (Affects IL and how often we'd rebalance)
- If you already hold the volatile token, LP'ing is a way to earn yield on existing exposure.

### 3. Strategy Parameters

If the economics work, determine:
- **Range width**: kVCM is a governance/utility token, not a major like BTC. What's its daily volatility? Set range accordingly.
- **Rebalance trigger**: Out-of-range only (already implemented). But how often does kVCM price move enough to go out of range?
- **Position size**: How much capital to deploy? Consider available USDC, existing token holdings, and gas costs.
- **Farming/staking**: If rewards require staking the LP NFT, the bot needs to call the gauge contract after minting.

## Implementation Plan

### Step 1: Research (DO THIS FIRST)
- Find all Hydrex contract addresses
- Understand the reward mechanism
- Calculate expected returns with realistic assumptions
- **Sanity check: is 164% APR sustainable or is it inflated by low TVL / token emissions that will dump?**

### Step 2: Build Algebra Adapter
Key files to modify:
- `src/lpbot/chains/__init__.py` — Add Hydrex/Algebra contract addresses and ABIs
- `src/lpbot/pool/__init__.py` — Adapt mint/remove/collect for Algebra (no fee param in mint, globalState instead of slot0)
- `src/lpbot/swap/__init__.py` — Adapt swap for Algebra SwapRouter
- `src/lpbot/live.py` — Add gauge staking logic if needed

### Step 3: Test
- Run `lpbot scan` to verify pool discovery
- Do a small test mint on-chain
- Verify fee/reward accrual

### Step 4: Deploy
- Stop current bot: `ssh root@YOUR_SERVER_IP "systemctl stop lpbot-live"`
- May need to exit current position first (cbBTC/USDC on Uniswap) and swap to USDC + kVCM
- Push code and restart

## Key Files

```
./
├── CLAUDE.md                          # Full architecture doc
├── src/lpbot/
│   ├── chains/__init__.py             # Contract addresses, ABIs, Web3 setup
│   ├── pool/__init__.py               # Position lifecycle: mint, remove, collect, burn
│   ├── pool/range.py                  # Tick math, range calculation
│   ├── swap/__init__.py               # Token swaps
│   ├── live.py                        # Main trading loop (already has out-of-range logic)
│   ├── scanner/dexscreener.py         # Pool discovery
│   ├── scanner/scorer.py              # Pool scoring
│   ├── cli.py                         # CLI entry points
│   ├── config.py                      # pydantic-settings (.env)
│   ├── notify.py                      # Telegram alerts
│   ├── risk/__init__.py               # Kill switches
│   └── nav.py                         # NAV computation
├── data/lpbot.db                      # SQLite (on VPS at /opt/lpbot/data/)
└── .env                               # Secrets (on VPS)
```

## Deployment

- **Local dev**: `./`
- **VPS**: `ssh root@YOUR_SERVER_IP`, path `/opt/lpbot`
- **Deploy**: `git push && ssh root@YOUR_SERVER_IP "cd /opt/lpbot && git pull && systemctl restart lpbot-live"`
- **Logs**: `ssh root@YOUR_SERVER_IP "journalctl -u lpbot-live -f"`
- **GitHub**: `https://github.com/CShear/ref-lp-bot`

## Wallet Info

- **Address**: `0x_YOUR_WALLET_ADDRESS`
- **Private key**: In `.env` on your server

## Critical Warnings

1. **Don't deploy without understanding the reward mechanism.** If 164% APR requires staking into a gauge and you just mint an LP position, you'll earn 0% rewards.
2. **kVCM is illiquid.** $7,898 daily volume. Large swaps will have massive slippage. Use the user's existing kVCM holdings rather than buying on-market.
3. **HYDX emission rewards may require selling HYDX regularly** to realize the APR. Check HYDX liquidity.
4. **The free Base RPC (`mainnet.base.org`) rate-limits aggressively.** Consider getting a better RPC endpoint (Alchemy, Infura, etc.).
5. **Algebra mint has no `fee` field** — this is the #1 difference from Uniswap V3. The current `mint_position()` in `pool/__init__.py` passes fee as the 3rd tuple element. You MUST change this for Algebra.

## The Big Question

Before you implement anything, answer this honestly:

**Given $500 capital, ~$94K pool TVL, 164% stated APR, kVCM's low liquidity, and HYDX emission dependency — what is the realistic annualized return after accounting for: IL on kVCM, gas costs, rebalancing slippage, HYDX sell pressure, and smart contract risk?**

If the answer is still significantly positive (>30% net), proceed. If not, document why and suggest alternatives.
