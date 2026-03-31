"""CLI entry point for LP bot."""

import asyncio

import structlog
import typer

structlog.configure(
    processors=[
        structlog.dev.ConsoleRenderer(),
    ],
    wrapper_class=structlog.make_filtering_bound_logger(20),  # INFO
)

app = typer.Typer(name="lpbot", help="Concentrated liquidity market making bot")


@app.command()
def scan(
    chain: str = typer.Option("all", help="Chain to scan (base, arbitrum, polygon, all)"),
    capital: float = typer.Option(500.0, help="Capital per pool in USD for scoring"),
    top: int = typer.Option(20, help="Number of top pools to show"),
    min_volume: float = typer.Option(5000, help="Min 24h volume USD"),
    min_tvl: float = typer.Option(10000, help="Min TVL USD"),
    max_tvl: float = typer.Option(5_000_000, help="Max TVL USD"),
):
    """Scan for profitable CLMM pools and display ranked scores."""
    asyncio.run(_scan(chain, capital, top, min_volume, min_tvl, max_tvl))


async def _scan(
    chain: str,
    capital: float,
    top: int,
    min_volume: float,
    min_tvl: float,
    max_tvl: float,
):
    from lpbot.scanner.dexscreener import scan_all_chains, scan_chain
    from lpbot.scanner.scorer import rank_pools

    if chain == "all":
        pools = await scan_all_chains(
            min_volume_24h=min_volume, min_tvl=min_tvl, max_tvl=max_tvl
        )
    else:
        pools = await scan_chain(
            chain, min_volume_24h=min_volume, min_tvl=min_tvl, max_tvl=max_tvl
        )

    if not pools:
        typer.echo("No pools found matching criteria.")
        return

    typer.echo(f"\nFound {len(pools)} CLMM pools. Scoring with ${capital:.0f} deployment...\n")

    ranked = rank_pools(pools, deployment_capital=capital, top_n=top)

    if not ranked:
        typer.echo("No pools scored above viability threshold (gas_ratio >= 1.5).")
        typer.echo(f"\nAll {len(pools)} pools scanned — none profitable at ${capital:.0f} capital.")
        return

    # Header
    typer.echo(
        f"{'#':>3}  {'Chain':8} | {'Protocol':15} | {'Pair':16} | {'Fee':>5} | "
        f"{'Volume 24h':>14} | {'TVL':>12} | {'V/T':>5} | "
        f"{'Fees/d':>8} | {'IL/d':>7} | {'Net $/d':>9} | {'Score':>7}"
    )
    typer.echo("-" * 145)

    for i, s in enumerate(ranked, 1):
        p = s.pool
        fee_str = f"{s.fee_tier_used*100:.2f}%" if s.fee_tier_used else "?.??%"
        typer.echo(
            f"{i:>3}  {p.chain:8} | {p.protocol:15} | {p.pair_name:16} | {fee_str:>5} | "
            f"${p.volume_24h:>12,.0f} | ${p.tvl:>10,.0f} | "
            f"{s.vol_tvl_ratio:5.2f} | "
            f"${s.est_daily_your_fees:>6.1f} | "
            f"${s.est_daily_il:>5.1f} | "
            f"${s.est_daily_net:>7.1f} | "
            f"{s.score:7.1f}"
        )

    typer.echo(f"\n--- Top pick: {ranked[0].pool.pair_name} on {ranked[0].pool.chain} ---")
    top_pool = ranked[0]
    typer.echo(f"  Protocol:        {top_pool.pool.protocol}")
    typer.echo(f"  Fee tier:        {top_pool.fee_tier_used*100:.2f}%{' (from pool)' if top_pool.pool.fee_tier else ' (default — verify on-chain)'}")
    typer.echo(f"  Pool address:    {top_pool.pool.address}")
    typer.echo(f"  URL:             {top_pool.pool.url}")
    typer.echo(f"  Volume 24h:      ${top_pool.pool.volume_24h:,.0f}")
    typer.echo(f"  TVL:             ${top_pool.pool.tvl:,.0f}")
    typer.echo(f"  Vol/TVL ratio:   {top_pool.vol_tvl_ratio:.3f}")
    typer.echo(f"  Txns 24h:        {top_pool.pool.txns_24h} (buys: {top_pool.pool.txns_buys_24h}, sells: {top_pool.pool.txns_sells_24h})")
    typer.echo(f"  Est daily fees:  ${top_pool.est_daily_your_fees:.2f} (your share: {top_pool.fee_share_pct:.1f}%)")
    typer.echo(f"  Est daily gas:   ${top_pool.est_daily_gas:.2f} ({top_pool.rebalances_per_day} rebalances)")
    typer.echo(f"  Est daily IL:    ${top_pool.est_daily_il:.2f} (vol: {abs(top_pool.pool.price_change_24h):.1f}%/day)")
    typer.echo(f"  Est daily net:   ${top_pool.est_daily_net:.2f} (fees - gas - IL)")
    typer.echo(f"  Gas ratio:       {top_pool.gas_ratio:.1f}x")
    typer.echo(f"  Vol consistency: {top_pool.volume_consistency:.1%}")


@app.command()
def run(
    paper: bool = typer.Option(True, help="Paper trade mode (no real txs)"),
    chain: str = typer.Option("base", help="Chain to trade on (base only for live)"),
    capital: float = typer.Option(500.0, help="Capital per pool in USD"),
    max_pools: int = typer.Option(5, help="Max simultaneous positions (paper only)"),
    interval: float = typer.Option(10.0, help="Check interval in minutes"),
    db_path: str = typer.Option("data/lpbot.db", help="Database path"),
    kill_pct: float = typer.Option(0.20, help="Kill switch at this % loss (live only)"),
    rpc_url: str = typer.Option(None, help="Override RPC URL"),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip confirmation prompt (live only)"),
):
    """Run the bot — paper mode (default) or live mode (--no-paper)."""
    if paper:
        typer.echo("Starting LP bot in PAPER mode...")
        typer.echo(f"  Chains: {chain}")
        typer.echo(f"  Capital/pool: ${capital:.0f}")
        typer.echo(f"  Max pools: {max_pools}")
        typer.echo(f"  Check interval: {interval} min")
        typer.echo(f"  DB: {db_path}")
        typer.echo(f"\nPress Ctrl+C to stop.\n")
        asyncio.run(_run_paper(chain, capital, max_pools, interval, db_path))
    else:
        typer.echo("Starting LP bot in LIVE mode...")
        typer.echo(f"  Chain: {chain}")
        typer.echo(f"  Capital: ${capital:.0f}")
        typer.echo(f"  Interval: {interval} min")
        typer.echo(f"  Kill switch: {kill_pct:.0%}")
        typer.echo(f"  DB: {db_path}")

        if chain != "base":
            typer.echo("WARNING: Only 'base' chain is supported for live trading.")
            raise typer.Exit(1)

        if not yes:
            typer.confirm(
                f"\nDeploy ${capital:.0f} LIVE on {chain}? Kill switch at {kill_pct:.0%}.",
                abort=True,
            )

        asyncio.run(_run_live(chain, capital, interval, db_path, kill_pct, rpc_url))


async def _run_paper(
    chain: str,
    capital: float,
    max_pools: int,
    interval: float,
    db_path: str,
):
    import os

    from lpbot.paper import paper_trade_loop
    from lpbot.tracker.db import get_db

    os.makedirs("data", exist_ok=True)
    db = await get_db(db_path)

    chains = None if chain == "all" else [chain]
    try:
        await paper_trade_loop(
            db=db,
            chains=chains,
            capital_per_pool=capital,
            max_pools=max_pools,
            check_interval_min=interval,
        )
    finally:
        await db.close()


async def _run_live(
    chain: str,
    capital: float,
    interval: float,
    db_path: str,
    kill_pct: float,
    rpc_url: str | None,
):
    import os

    from lpbot.config import Settings
    from lpbot.live import live_trade_loop
    from lpbot.notify import Notifier
    from lpbot.tracker.db import get_db

    settings = Settings()

    if not settings.private_key:
        typer.echo("ERROR: PRIVATE_KEY not set in .env")
        raise typer.Exit(1)

    os.makedirs("data", exist_ok=True)
    db = await get_db(db_path)

    # Derive account address from private key
    from web3 import Web3
    acct = Web3().eth.account.from_key(settings.private_key)
    account = acct.address

    notifier = Notifier(settings.telegram_bot_token, settings.telegram_chat_id)

    try:
        await live_trade_loop(
            db=db,
            chain_name=chain,
            rpc_url=rpc_url or settings.base_rpc_url,
            account=account,
            private_key=settings.private_key,
            capital_usd=capital,
            check_interval_min=interval,
            notifier=notifier,
            kill_switch_pct=kill_pct,
        )
    finally:
        await db.close()


@app.command()
def status(db_path: str = typer.Option("data/lpbot.db", help="Database path")):
    """Show active positions and current P&L."""
    asyncio.run(_status(db_path))


async def _status(db_path: str):
    from lpbot.tracker.db import get_db

    db = await get_db(db_path)
    cursor = await db.execute(
        """SELECT p.id, pl.chain, pl.token0_symbol, pl.token1_symbol, pl.protocol,
                  p.deployed_usd, p.created_at, p.paper_trade, p.nft_token_id,
                  pl.address as pool_address,
                  COALESCE(SUM(c.fees_earned_usd), 0) as total_fees,
                  COALESCE(SUM(c.gas_cost_usd), 0) as total_gas,
                  COALESCE(SUM(c.removed_token0), 0) as total_il,
                  COALESCE(SUM(c.net_pnl_usd), 0) as total_net,
                  COUNT(c.id) as cycle_count
           FROM positions p
           JOIN pools pl ON p.pool_id = pl.id
           LEFT JOIN cycles c ON c.position_id = p.id
           WHERE p.closed_at IS NULL
           GROUP BY p.id
           ORDER BY total_net DESC"""
    )
    rows = await cursor.fetchall()

    if not rows:
        typer.echo("No active positions.")
        await db.close()
        return

    typer.echo(f"\nActive positions: {len(rows)}\n")
    typer.echo(
        f"{'Mode':6} | {'Chain':8} | {'Protocol':12} | {'Pair':16} | {'Deployed':>10} | "
        f"{'Fees':>8} | {'Gas':>8} | {'Net':>8} | {'Cycles':>6}"
    )
    typer.echo("-" * 115)

    total_net = 0
    live_positions = []
    for r in rows:
        pair = f"{r['token0_symbol']}/{r['token1_symbol']}"
        mode = "PAPER" if r['paper_trade'] else "LIVE"
        typer.echo(
            f"{mode:6} | {r['chain']:8} | {r['protocol']:12} | {pair:16} | "
            f"${r['deployed_usd']:>8.0f} | ${r['total_fees']:>6.2f} | "
            f"${r['total_gas']:>6.2f} | ${r['total_net']:>6.2f} | {r['cycle_count']:>6}"
        )
        total_net += r['total_net']
        if not r['paper_trade'] and r['nft_token_id']:
            live_positions.append(r)

    typer.echo(f"\nCycle-summed P&L:  ${total_net:.2f}")

    # On-chain NAV for live positions — the source of truth
    if live_positions:
        typer.echo("\n--- On-Chain NAV (source of truth) ---\n")
        try:
            from lpbot.config import Settings
            from lpbot.chains import get_chain
            from lpbot.live import _get_eth_price
            from lpbot.nav import compute_nav

            settings = Settings()
            from web3 import Web3
            acct = Web3().eth.account.from_key(settings.private_key)
            account = acct.address

            for r in live_positions:
                chain = await asyncio.to_thread(
                    get_chain, r['chain'], settings.base_rpc_url
                )

                # Find current NFT token ID on-chain (DB may be stale)
                nft_token_id = await asyncio.to_thread(
                    _find_current_nft, chain, account,
                )
                if not nft_token_id:
                    nft_token_id = r['nft_token_id']

                eth_price = await asyncio.to_thread(_get_eth_price, chain)
                nav = await asyncio.to_thread(
                    compute_nav, chain, account, r['pool_address'],
                    nft_token_id, eth_price,
                )

                typer.echo(f"  LP Position:     ${nav.position_usd:>10.2f}")
                typer.echo(f"  Wallet USDC:     ${nav.wallet_usdc:>10.2f}")
                typer.echo(f"  Wallet Volatile: ${nav.wallet_volatile_usd:>10.2f}")
                typer.echo(f"  Wallet ETH:      ${nav.wallet_eth_usd:>10.2f}")
                typer.echo(f"  ─────────────────────────────")
                typer.echo(f"  PORTFOLIO NAV:   ${nav.total_usd:>10.2f}")
                typer.echo(f"  BTC price:       ${nav.volatile_price:>10,.2f}")
                typer.echo(f"  ETH price:       ${nav.eth_price:>10,.2f}")
                typer.echo("")
                typer.echo(f"  Compare to your time-0 baseline for true P&L.")
        except Exception as e:
            typer.echo(f"  (NAV check failed: {e})")

    await db.close()


def _find_current_nft(chain, account: str) -> int | None:
    """Find the active LP NFT token ID owned by the wallet on-chain."""
    from web3 import Web3
    acct = Web3.to_checksum_address(account)
    try:
        count = chain.npm.functions.balanceOf(acct).call()
        if count == 0:
            return None
        # Return the first (usually only) NFT owned
        token_id = chain.npm.functions.tokenOfOwnerByIndex(acct, 0).call()
        return token_id
    except Exception:
        return None


@app.command()
def stats(
    days: int = typer.Option(7, help="Number of days to summarize"),
    db_path: str = typer.Option("data/lpbot.db", help="Database path"),
):
    """Show P&L statistics."""
    asyncio.run(_stats(days, db_path))


async def _stats(days: int, db_path: str):
    from lpbot.tracker.db import get_db

    db = await get_db(db_path)
    cursor = await db.execute(
        """SELECT DATE(c.timestamp) as day,
                  COUNT(c.id) as cycles,
                  COALESCE(SUM(c.fees_earned_usd), 0) as fees,
                  COALESCE(SUM(c.gas_cost_usd), 0) as gas,
                  COALESCE(SUM(c.net_pnl_usd), 0) as net
           FROM cycles c
           WHERE c.timestamp >= datetime('now', ?)
           GROUP BY DATE(c.timestamp)
           ORDER BY day DESC""",
        (f"-{days} days",),
    )
    rows = await cursor.fetchall()

    if not rows:
        typer.echo(f"No data for last {days} days.")
        await db.close()
        return

    typer.echo(f"\nDaily P&L — last {days} days\n")
    typer.echo(f"{'Date':12} | {'Cycles':>7} | {'Fees':>9} | {'Gas':>9} | {'Net':>9}")
    typer.echo("-" * 55)

    total_net = 0
    for r in rows:
        typer.echo(
            f"{r['day']:12} | {r['cycles']:>7} | "
            f"${r['fees']:>7.2f} | ${r['gas']:>7.2f} | ${r['net']:>7.2f}"
        )
        total_net += r['net']

    typer.echo(f"\nCycle-summed total: ${total_net:.2f}")

    # Show latest NAV snapshot if available
    nav_cursor = await db.execute(
        """SELECT nav_usd, timestamp FROM cycles
           WHERE nav_usd IS NOT NULL
           ORDER BY timestamp DESC LIMIT 1"""
    )
    nav_row = await nav_cursor.fetchone()

    # Get initial deployed amount
    dep_cursor = await db.execute(
        """SELECT deployed_usd FROM positions
           WHERE paper_trade = 0 AND closed_at IS NULL
           ORDER BY id ASC LIMIT 1"""
    )
    dep_row = await dep_cursor.fetchone()

    if nav_row and dep_row:
        nav = nav_row['nav_usd']
        deployed = dep_row['deployed_usd']
        change = nav - deployed
        pct = (change / deployed * 100) if deployed > 0 else 0
        typer.echo(f"\nLatest NAV: ${nav:.2f} (vs ${deployed:.2f} deployed = {change:+.2f} / {pct:+.1f}%)")
        typer.echo(f"  as of {nav_row['timestamp']}")
    elif nav_row is None and dep_row:
        typer.echo(f"\n(No NAV snapshots yet — run `status` for live on-chain NAV)")

    await db.close()


@app.command()
def kvcm(
    capital: float = typer.Option(500.0, help="Capital to deploy in USD"),
    compound: bool = typer.Option(True, help="Compound oHYDX rewards into kVCM buys"),
    db_path: str = typer.Option("data/lpbot.db", help="Database path"),
    rpc_url: str = typer.Option(None, help="Override RPC URL"),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip confirmation"),
):
    """Run kVCM/USDC compound strategy on Hydrex — earn oHYDX, support kVCM price."""
    typer.echo("Starting kVCM/USDC Compound Strategy...")
    typer.echo(f"  Capital: ${capital:.0f}")
    typer.echo(f"  Compound rewards → kVCM: {compound}")
    typer.echo(f"  Pool: Hydrex kVCM/USDC (Algebra)")
    typer.echo(f"  Rewards: oHYDX via gauge staking")

    if not yes:
        typer.confirm(
            f"\nDeploy ${capital:.0f} to kVCM/USDC on Hydrex?",
            abort=True,
        )

    asyncio.run(_run_kvcm(capital, compound, db_path, rpc_url))


async def _run_kvcm(
    capital: float,
    compound: bool,
    db_path: str,
    rpc_url: str | None,
):
    import os

    from lpbot.config import Settings
    from lpbot.kvcm_strategy import kvcm_strategy_loop
    from lpbot.notify import Notifier
    from lpbot.tracker.db import get_db

    settings = Settings()

    if not settings.private_key:
        typer.echo("ERROR: PRIVATE_KEY not set in .env")
        raise typer.Exit(1)

    os.makedirs("data", exist_ok=True)
    db = await get_db(db_path)

    from web3 import Web3
    acct = Web3().eth.account.from_key(settings.private_key)
    account = acct.address

    notifier = Notifier(settings.telegram_bot_token, settings.telegram_chat_id)

    try:
        await kvcm_strategy_loop(
            db=db,
            rpc_url=rpc_url or settings.base_rpc_url,
            account=account,
            private_key=settings.private_key,
            capital_usd=capital,
            notifier=notifier,
            compound_to_kvcm=compound,
        )
    finally:
        await db.close()


@app.command()
def kill(
    db_path: str = typer.Option("data/lpbot.db", help="Database path"),
):
    """Emergency exit — withdraw all liquidity and swap to USDC."""
    typer.confirm(
        "EMERGENCY EXIT: Remove all live positions and convert to USDC?",
        abort=True,
    )
    asyncio.run(_kill(db_path))


async def _kill(db_path: str):
    from lpbot.config import Settings
    from lpbot.chains import get_chain, TOKENS
    from lpbot.live import emergency_exit, LivePosition
    from lpbot.pool import read_position
    from lpbot.swap import get_token_balance, get_eth_balance
    from lpbot.tracker.db import get_db
    from web3 import Web3

    settings = Settings()
    if not settings.private_key:
        typer.echo("ERROR: PRIVATE_KEY not set in .env")
        raise typer.Exit(1)

    acct = Web3().eth.account.from_key(settings.private_key)
    account = acct.address

    db = await get_db(db_path)

    # Find live positions with NFT token IDs
    cursor = await db.execute(
        """SELECT p.id, p.nft_token_id, p.deployed_usd, p.lower_tick, p.upper_tick,
                  pl.address, pl.chain, pl.fee_tier
           FROM positions p
           JOIN pools pl ON p.pool_id = pl.id
           WHERE p.paper_trade = 0 AND p.closed_at IS NULL AND p.nft_token_id IS NOT NULL"""
    )
    rows = await cursor.fetchall()

    if not rows:
        typer.echo("No live positions found.")
        await db.close()
        return

    for r in rows:
        chain_name = r["chain"]
        chain = get_chain(chain_name, settings.base_rpc_url)

        # Read on-chain position state
        pos_info = read_position(chain, r["nft_token_id"])

        position = LivePosition(
            token_id=r["nft_token_id"],
            pool_address=r["address"],
            pool_name="",
            chain=chain_name,
            token0=pos_info.token0,
            token1=pos_info.token1,
            fee=pos_info.fee,
            decimals0=6,  # will be determined from tokens
            decimals1=8,
            tick_lower=pos_info.tick_lower,
            tick_upper=pos_info.tick_upper,
            deployed_usd=r["deployed_usd"],
            entry_price=0,
            entry_time=None,
        )

        typer.echo(f"Exiting position NFT #{r['nft_token_id']} on {chain_name}...")
        usdc = await emergency_exit(chain, position, account, settings.private_key)
        typer.echo(f"  Recovered: ${usdc:.2f} USDC")

        # Mark position as closed
        await db.execute(
            "UPDATE positions SET closed_at = CURRENT_TIMESTAMP, close_reason = 'manual_kill' WHERE id = ?",
            (r["id"],),
        )
        await db.commit()

    typer.echo("All positions closed.")
    await db.close()


if __name__ == "__main__":
    app()
