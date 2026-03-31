"""Paper trading engine — simulates CLMM rebalancing without real transactions.

Monitors top-scored pools, tracks simulated positions, and estimates P&L
based on real volume/fee data from DexScreener. This validates our scoring
model against reality before deploying real capital.
"""

import asyncio
from dataclasses import dataclass, field
from datetime import datetime, timezone

import aiosqlite
import httpx
import structlog

from lpbot.il import estimate_rebalance_il
from lpbot.scanner.dexscreener import (
    BASE_URL, PoolData, _is_clmm, _parse_pair, scan_all_chains,
)
from lpbot.scanner.persist import save_scan_results
from lpbot.scanner.scorer import ScoredPool, rank_pools, GAS_PER_CYCLE

log = structlog.get_logger()


async def _fetch_pool_update(chain: str, pool_address: str) -> PoolData | None:
    """Fetch fresh data for a single pool via DexScreener pairs endpoint."""
    url = f"{BASE_URL}/latest/dex/pairs/{chain}/{pool_address}"
    async with httpx.AsyncClient(timeout=15) as client:
        try:
            resp = await client.get(url)
            resp.raise_for_status()
            data = resp.json()
            pairs = data.get("pairs", [])
            if pairs:
                return _parse_pair(pairs[0], chain)
        except Exception as e:
            log.debug("pool_update_failed", pool=pool_address, error=str(e))
    return None


@dataclass
class PaperPosition:
    """A simulated LP position on a pool."""
    pool: PoolData
    scored: ScoredPool
    deployed_usd: float
    entry_price: float
    entry_time: datetime
    # Running totals
    total_fees_earned: float = 0.0
    total_gas_spent: float = 0.0
    total_swap_fees: float = 0.0
    total_il_cost: float = 0.0
    cycles_completed: int = 0
    last_check_time: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    last_volume_snapshot: float = 0.0
    last_price: float = 0.0  # price at last rebalance


async def run_paper_cycle(
    position: PaperPosition,
    current_pool: PoolData,
    db: aiosqlite.Connection,
) -> float:
    """Simulate one rebalance cycle for a paper position.

    Uses real-time pool data to estimate what fees would have been earned.
    Returns net P&L for this cycle.
    """
    now = datetime.now(timezone.utc)
    elapsed_hours = (now - position.last_check_time).total_seconds() / 3600
    if elapsed_hours <= 0:
        return 0.0

    # Estimate fees earned in this period
    # volume_1h gives us recent activity; scale by elapsed time
    period_volume = current_pool.volume_1h * elapsed_hours
    fee_tier = 0.003  # 0.3%
    pool_fees = period_volume * fee_tier

    # Our share: concentrated capital / pool TVL (capped at 50%)
    concentration = 10.0
    effective_capital = position.deployed_usd * concentration
    fee_share = min(effective_capital / max(current_pool.tvl, 1), 0.5)
    our_fees = pool_fees * fee_share

    # Gas cost for rebalances in this period
    interval_min = 10
    rebalances = max(1, int(elapsed_hours * 60 / interval_min))
    gas_per = GAS_PER_CYCLE.get(current_pool.chain, 0.10)
    gas_cost = rebalances * gas_per

    # Swap fees (estimate ~5% of fee revenue as swap cost)
    swap_fee = our_fees * 0.05

    # Impermanent loss estimation
    # Use price change since last rebalance to estimate IL
    last_price = position.last_price if position.last_price > 0 else current_pool.price_usd
    if last_price > 0 and current_pool.price_usd > 0:
        price_change_pct = ((current_pool.price_usd - last_price) / last_price) * 100
    else:
        price_change_pct = 0.0

    # Estimate daily volatility from the 24h price change (rough proxy)
    # |24h change| * sqrt(365) would give annualized, but we just want daily
    # Use absolute 24h change as a floor, with 3% as a reasonable default
    daily_vol = max(abs(current_pool.price_change_24h), 3.0)

    # IL per rebalance cycle
    il_fraction = estimate_rebalance_il(
        price_change_pct=price_change_pct,
        rebalance_interval_min=max(elapsed_hours * 60, 1),
        daily_volatility_pct=daily_vol,
    )
    il_cost = abs(il_fraction) * position.deployed_usd * rebalances

    net = our_fees - gas_cost - swap_fee - il_cost

    # Update position
    position.total_fees_earned += our_fees
    position.total_gas_spent += gas_cost
    position.total_swap_fees += swap_fee
    position.total_il_cost += il_cost
    position.cycles_completed += rebalances
    position.last_check_time = now
    position.last_volume_snapshot = current_pool.volume_1h
    position.last_price = current_pool.price_usd

    # Get pool_id
    cursor = await db.execute(
        "SELECT id FROM pools WHERE address = ? AND chain = ?",
        (current_pool.address, current_pool.chain),
    )
    row = await cursor.fetchone()
    if row:
        pool_id = row[0]

        # Ensure we have a paper position record
        cursor2 = await db.execute(
            "SELECT id FROM positions WHERE pool_id = ? AND paper_trade = 1 AND closed_at IS NULL",
            (pool_id,),
        )
        pos_row = await cursor2.fetchone()
        if not pos_row:
            await db.execute(
                """INSERT INTO positions (pool_id, deployed_usd, lower_tick, upper_tick, paper_trade)
                   VALUES (?, ?, 0, 0, 1)""",
                (pool_id, position.deployed_usd),
            )
            await db.commit()
            cursor2 = await db.execute(
                "SELECT id FROM positions WHERE pool_id = ? AND paper_trade = 1 AND closed_at IS NULL",
                (pool_id,),
            )
            pos_row = await cursor2.fetchone()

        position_id = pos_row[0]

        # Log the cycle
        await db.execute(
            """INSERT INTO cycles
               (position_id, trigger_reason, fees_earned_usd, gas_cost_usd,
                swap_fee_usd, net_pnl_usd, paper_trade,
                removed_token0, swap_amount)
               VALUES (?, ?, ?, ?, ?, ?, 1, ?, ?)""",
            (position_id, "paper_rebalance", round(our_fees, 4),
             round(gas_cost, 4), round(swap_fee, 4), round(net, 4),
             round(il_cost, 4), round(price_change_pct, 4)),
        )
        await db.commit()

    cumulative_net = (position.total_fees_earned - position.total_gas_spent
                      - position.total_swap_fees - position.total_il_cost)
    log.info(
        "paper_cycle",
        pool=current_pool.pair_name,
        chain=current_pool.chain,
        elapsed_h=round(elapsed_hours, 2),
        volume_1h=round(current_pool.volume_1h, 0),
        fees=round(our_fees, 2),
        gas=round(gas_cost, 2),
        il=round(il_cost, 2),
        net=round(net, 2),
        cumulative_net=round(cumulative_net, 2),
        price_chg=f"{price_change_pct:+.2f}%",
        daily_vol=f"{daily_vol:.1f}%",
    )

    return net


async def paper_trade_loop(
    db: aiosqlite.Connection,
    chains: list[str] | None = None,
    capital_per_pool: float = 500.0,
    max_pools: int = 5,
    check_interval_min: float = 10.0,
    min_volume_24h: float = 5_000,
    min_tvl: float = 10_000,
    max_tvl: float = 5_000_000,
):
    """Main paper trading loop.

    1. Scan for pools
    2. Pick top N
    3. Simulate positions
    4. Re-scan periodically and rotate if better pools appear
    """
    positions: dict[str, PaperPosition] = {}  # keyed by pool address

    log.info("paper_trading_started", max_pools=max_pools, capital_per_pool=capital_per_pool)

    rescan_counter = 0
    RESCAN_EVERY = 6  # re-rank pools every 6 check intervals (60 min at 10min intervals)

    while True:
        try:
            # Periodic full re-scan
            if rescan_counter % RESCAN_EVERY == 0:
                log.info("rescanning_pools")
                pools = await scan_all_chains(
                    chains=chains,
                    min_volume_24h=min_volume_24h,
                    min_tvl=min_tvl,
                    max_tvl=max_tvl,
                )
                ranked = rank_pools(pools, deployment_capital=capital_per_pool, top_n=max_pools)

                # Persist scan results
                await save_scan_results(db, ranked)

                # Open positions for new top pools
                for scored in ranked:
                    addr = scored.pool.address
                    if addr not in positions:
                        positions[addr] = PaperPosition(
                            pool=scored.pool,
                            scored=scored,
                            deployed_usd=capital_per_pool,
                            entry_price=scored.pool.price_usd,
                            entry_time=datetime.now(timezone.utc),
                            last_volume_snapshot=scored.pool.volume_1h,
                        )
                        log.info(
                            "paper_position_opened",
                            pool=scored.pool.pair_name,
                            chain=scored.pool.chain,
                            score=scored.score,
                        )

                # Close positions for pools that fell out of top N
                top_addrs = {s.pool.address for s in ranked}
                for addr in list(positions.keys()):
                    if addr not in top_addrs:
                        pos = positions.pop(addr)
                        net = pos.total_fees_earned - pos.total_gas_spent - pos.total_swap_fees
                        log.info(
                            "paper_position_closed",
                            pool=pos.pool.pair_name,
                            net_pnl=round(net, 2),
                            cycles=pos.cycles_completed,
                            reason="fell_out_of_top_n",
                        )

            # Run paper cycles for all active positions
            # Fetch fresh data per pool using the specific pair endpoint
            for addr, pos in list(positions.items()):
                try:
                    current = await _fetch_pool_update(pos.pool.chain, addr)
                    if current:
                        await run_paper_cycle(pos, current, db)
                    else:
                        log.warning("pool_not_found_in_refresh", pool=addr)
                except Exception as e:
                    log.error("paper_cycle_error", pool=addr, error=str(e))

            # Summary
            total_fees = sum(p.total_fees_earned for p in positions.values())
            total_gas = sum(p.total_gas_spent for p in positions.values())
            total_swap = sum(p.total_swap_fees for p in positions.values())
            total_il = sum(p.total_il_cost for p in positions.values())
            total_net = total_fees - total_gas - total_swap - total_il
            log.info(
                "paper_summary",
                active_positions=len(positions),
                fees=round(total_fees, 2),
                gas=round(total_gas, 2),
                il=round(total_il, 2),
                net=round(total_net, 2),
            )

            rescan_counter += 1
            await asyncio.sleep(check_interval_min * 60)

        except asyncio.CancelledError:
            log.info("paper_trading_stopped")
            break
        except Exception as e:
            log.error("paper_loop_error", error=str(e))
            await asyncio.sleep(60)
