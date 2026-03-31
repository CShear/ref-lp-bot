# LP Bot — Claude Context

## What This Is

Automated concentrated liquidity market making (CLMM) bot. Deploys tight-range liquidity on Uniswap V3, rebalances every 10 minutes to earn trading fees while minimizing impermanent loss.

## Origin

Observed a wallet running this strategy on an Algebra pool (Base) with a concentrated position and fast rebalance cycles. Goal: generalize this to any pool with favorable dynamics.

## Architecture

```
Scanner (DexScreener) → Scorer → Deployer → Rebalancer (per pool) → P&L Tracker
                                                    ↓
                                          Risk Manager + Telegram Alerts
```

### The Rebalance Cycle (per pool)
1. Remove liquidity + collect via NonfungiblePositionManager
2. Swap all volatile token → USDC (consolidate)
3. Burn old NFT
4. Calculate new range from current tick
5. Swap ~50% USDC → volatile token
6. Mint new position in tight range around current price

## Key Libraries

| Purpose | Library |
|---------|---------|
| Blockchain | `web3.py` |
| Pool discovery | `httpx` → DexScreener API (free, no key) |
| Swap routing | Uniswap V3 SwapRouter02 (on-chain) |
| Config | `pydantic-settings` (.env) |
| Database | `aiosqlite` → `data/lpbot.db` |
| Logging | `structlog` |
| CLI | `typer` |
| Alerts | `python-telegram-bot` |

## Current Status (Mar 12, 2026)

**Phase 2 — LIVE** on Hetzner VPS as systemd service `lpbot-live`.

### Live Deployment
- **Chain**: Base (Uniswap V3)
- **Pool**: cbBTC/USDC `0xfBB6Eed8e7aa03B138556eeDaF5D271A5E1e43ef` (fee=500, 0.05%)
- **Wallet**: `0x_YOUR_WALLET_ADDRESS`
- **Rebalance interval**: 10 minutes
- **Kill switch**: 20% portfolio loss
- **Service**: `lpbot-live` (enabled) — runs independently on VPS
- **Paper service**: `lpbot` (disabled)

### Time 0 Baseline (Mar 12, 15:32 UTC)
- **Total portfolio**: $1,146.23
- **Position value**: $967.92 (USDC + cbBTC in LP)
- **Wallet USDC**: $77.35
- **Wallet ETH**: $100.97 (0.0488 ETH for gas)
- **BTC price**: $70,290
- **ETH price**: $2,070
- **Cycle**: 4

### On-Chain Contracts (Base)
- **NPM**: `0x03a520b32C04BF3bEEf7BEb72E919cf822Ed34f1`
- **SwapRouter02**: `0x2626664c2603336E57B271c5C0b26F421741e481`
- **Factory**: `0x33128a8fC17869897dcE68Ed026d694621f6FDfD`
- **USDC**: `0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913` (6 decimals, token0)
- **cbBTC**: `0xcbB7C0000aB88B473b1f5aFd9ef808440eed33Bf` (8 decimals, token1)

### VPS Details
- **VPS**: Hetzner `YOUR_SERVER_IP`
- **Path**: `/opt/lpbot`
- **DB**: `/opt/lpbot/data/lpbot.db`
- **Deploy key**: SSH host `github-lpbot` → `~/.ssh/your_deploy_key`
- **Git pull**: `cd /opt/lpbot && git pull`
- **Logs**: `journalctl -u lpbot-live -f`
- **Status**: `systemctl status lpbot-live`

## Key Code Files

- `src/lpbot/live.py` — Live trading engine: deploy, rebalance, emergency exit, main loop
- `src/lpbot/pool/__init__.py` — Position lifecycle: mint, remove, collect, burn + tx building
- `src/lpbot/pool/range.py` — Tick math, range calculation, amount calculation
- `src/lpbot/swap/__init__.py` — Token swaps via SwapRouter02, balance queries
- `src/lpbot/chains/__init__.py` — Chain config, contract addresses, token info
- `src/lpbot/risk/__init__.py` — Kill switches, per-cycle/per-day loss limits
- `src/lpbot/cli.py` — CLI: `run --no-paper`, `scan`, `status`, `stats`, `kill`

## Bugs Fixed During Go-Live (Mar 12)

1. **amounts_for_liquidity** treated token1 USD as raw units → 475 BTC for $500 position. Fixed: derive `price_token1_usd = price_token0_usd / price_human`
2. **Mint slippage** 2% too tight for pool ratio calculation → `amount0_min = 0`, `amount1_min = 0` (NPM handles ratios)
3. **Fee tier hardcoded 3000** but cbBTC/USDC on Base uses 500. Fixed: try [500, 3000, 10000] in order
4. **Nonce collision** on fast chains (2s blocks) → use `get_transaction_count("pending")` + local `_nonce_cache`
5. **Gas estimation fails** on public Base RPC → fallback to fixed 600K gas limit
6. **Collect event parsing** looked for 3 topics but Collect has 2 → fixed to parse 96-byte data (address + uint256 + uint256)
7. **read_position after mint** returned stale data → removed, return token_id directly
8. **No position resume** on restart → added `_try_resume_position()` that checks DB + verifies on-chain
9. **Orphaned positions** from failed deploys → recovered ~$406 via `recover_orphans.py`

## Risk Controls

- Per-cycle loss limit: $50
- Per-day loss limit per pool: $100
- Cumulative loss limit: 15% of deployed
- Global kill switch at 20% portfolio loss
- Gas ceiling per chain (pause if gas spikes)
- Stale pool exit: no volume for 72 hours

## Development Phases

1. Scanner + paper trading (validate scoring model) — DONE
2. Single-pool live on Base — CURRENT
3. Multi-pool with more capital
4. Scale up if profitable

## Known Issues

- **Fee P&L inflation**: `total_usdc_at_rebalance - deployed_usd` includes wallet buffer USDC, overstating fees
- **50/50 swap ratio**: rebalance always swaps 50% to volatile instead of using calculated ratio from `amounts_for_liquidity`
- **No pool diversity**: scanner picks multiple fee tiers of same pair
- **Concentration factor unvalidated**: real multiplier likely 3-5x, not 10x

## Conventions

- Async Python 3.12 throughout
- `httpx.AsyncClient` for REST
- Dataclasses for domain objects
- pydantic-settings for config (.env)
- aiosqlite for persistence
- structlog for logging

## Telegram

- Bot: @YOUR_BOT
- Prefix: [LP]
- Chat ID: YOUR_CHAT_ID
