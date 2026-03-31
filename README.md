# ref-lp-bot

Reference implementation of a concentrated liquidity market-making bot.

## Architecture

```
DexScreener Scanner ──► Pool Scorer ──► Position Manager ──► Rebalance Loop
                                              │
                                              ├─ Mint LP position
                                              ├─ Monitor range
                                              ├─ Remove + swap + re-mint
                                              └─ Collect fees
```

### How It Works

1. **Scan** -- Uses DexScreener API to find high-volume pools with tight spreads
2. **Score** -- Ranks pools by volume, fee APR, liquidity depth, and volatility
3. **Deploy** -- Mints a concentrated LP position in a tight price range
4. **Monitor** -- Checks every 10 minutes if price has moved out of range
5. **Rebalance** -- If out of range: remove liquidity -> swap to rebalance -> mint new position

### Concentrated Liquidity Concepts

- **Tick math**: Prices in Uniswap V3 are stored as `sqrtPriceX96 = sqrt(price) * 2^96`
- **Range selection**: Tighter range = more capital efficiency but more rebalances
- **Impermanent loss**: Tracked per cycle to measure real vs theoretical performance
- **Fee tiers**: 0.01%, 0.05%, 0.30%, 1.00% -- lower fee = tighter tick spacing

### Multi-DEX Support

- **Uniswap V3** -- Standard implementation (Base, Ethereum, Arbitrum)
- **Aerodrome SlipStream** -- Uniswap V3 fork on Base with gauge rewards
- **Algebra Integral (Hydrex)** -- Single pool per pair, different ABI (`globalState()` vs `slot0()`)

### Risk Controls

- **Kill switch**: Stops if cumulative loss exceeds threshold (default 15%)
- **Gas ceiling**: Pauses rebalancing when gas > 50 gwei
- **Per-cycle loss limit**: $50 max loss per rebalance cycle
- **Daily loss limit**: $100 max loss per day
- **Min ETH balance**: Stops if ETH drops below 0.005 (not enough for gas)

## Stack

- Python 3.12
- `web3.py` -- on-chain interaction (mint, swap, remove, collect)
- `httpx` -- DexScreener API
- `aiosqlite` -- position and P&L tracking
- `structlog` -- structured logging
- `typer` -- CLI (`run`, `scan`, `status`, `stats`, `kill`)

## Quick Start

```bash
git clone https://github.com/CShear/ref-lp-bot.git
cd ref-lp-bot
python -m venv .venv && source .venv/bin/activate
pip install -e .
cp .env.example .env
# Edit .env with your wallet and RPC

# Paper trading (default)
python -m lpbot.cli run --paper

# Live trading
python -m lpbot.cli run --no-paper
```

## Gas Management

- Always `estimateGas()` before sending -- revert reasons are in the estimate
- Batch approvals before minting
- Nonce management: fetch once, increment locally for multi-tx sequences
- Speed up stuck txs by resubmitting same nonce with higher gas

## License

MIT
