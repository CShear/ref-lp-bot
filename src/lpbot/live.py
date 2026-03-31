"""Live trading engine — real on-chain CLMM positions on Uniswap V3.

Single-pool focus: scan for the best pool, deploy a concentrated position,
rebalance every N minutes, track P&L, enforce kill switch.
"""

import asyncio
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone

import aiosqlite
import structlog

from lpbot.chains import ChainContracts, TOKENS, FEE_TICK_SPACING, SUPPORTED_PROTOCOLS, get_chain, order_tokens
from lpbot.notify import Notifier
from lpbot.pool import (
    get_pool_address,
    get_pool_slot0,
    mint_position,
    read_position,
    remove_liquidity,
    burn_position,
    ensure_approval,
)
from lpbot.pool.range import (
    calculate_range,
    sqrt_price_x96_to_price,
    amounts_for_liquidity,
)
from lpbot.risk import RiskManager, RiskLimits
from lpbot.scanner.dexscreener import PoolData, scan_all_chains
from lpbot.scanner.scorer import rank_pools, ScoredPool, GAS_PER_CYCLE
from lpbot.swap import swap_exact_input, get_token_balance, get_eth_balance

log = structlog.get_logger()


@dataclass
class LivePosition:
    """State of a live on-chain position."""
    token_id: int
    pool_address: str
    pool_name: str
    chain: str
    token0: str
    token1: str
    fee: int
    decimals0: int
    decimals1: int
    tick_lower: int
    tick_upper: int
    deployed_usd: float
    entry_price: float
    entry_time: datetime
    cycles: int = 0
    total_fees_usd: float = 0.0
    total_gas_usd: float = 0.0


def _gas_cost_usd(chain: ChainContracts, receipt: dict, eth_price_usd: float) -> float:
    """Calculate gas cost in USD from a receipt."""
    gas_used = receipt.get("gasUsed", 0)
    gas_price = receipt.get("effectiveGasPrice", 0)
    eth_cost = float(chain.w3.from_wei(gas_used * gas_price, "ether"))
    return eth_cost * eth_price_usd


def _get_eth_price(chain: ChainContracts) -> float:
    """Get ETH price in USD from the WETH/USDC pool on-chain.

    Falls back to a rough estimate if the pool isn't available.
    """
    try:
        weth = TOKENS.get(chain.chain, {}).get("WETH", {}).get("address")
        usdc = TOKENS.get(chain.chain, {}).get("USDC", {}).get("address")
        if not weth or not usdc:
            return 3000.0  # fallback

        pool_addr = get_pool_address(chain, weth, usdc, 500)  # 0.05% fee tier
        slot0 = get_pool_slot0(chain, pool_addr)

        t0, t1 = order_tokens(weth, usdc)
        # Determine which token is WETH and which is USDC
        if t0.lower() == usdc.lower():
            # token0=USDC, token1=WETH → price = 1/raw_price
            price = sqrt_price_x96_to_price(slot0["sqrtPriceX96"], 6, 18)
            return 1.0 / price if price > 0 else 3000.0
        else:
            # token0=WETH, token1=USDC → price = raw_price
            price = sqrt_price_x96_to_price(slot0["sqrtPriceX96"], 18, 6)
            return price if price > 0 else 3000.0
    except Exception as e:
        log.warning("eth_price_fallback", error=str(e))
        return 3000.0


async def deploy_position(
    chain: ChainContracts,
    pool_data: PoolData,
    capital_usd: float,
    account: str,
    private_key: str,
    daily_volatility_pct: float = 3.0,
    range_sigma: float = 2.5,
) -> LivePosition:
    """Deploy a new concentrated liquidity position.

    Steps:
    1. Switch to correct DEX protocol contracts
    2. Look up pool on-chain
    3. Get current price/tick
    4. Calculate tick range
    5. Calculate token amounts
    6. Swap USDC → volatile token for the right ratio
    7. Mint position
    """
    # Switch to the correct DEX protocol if needed
    protocol = pool_data.protocol
    if protocol in SUPPORTED_PROTOCOLS and protocol != chain.protocol:
        chain = chain.for_protocol(protocol)
        log.info("switched_protocol", protocol=protocol)

    # Determine tokens — use TOKENS dict if available, else read decimals on-chain
    volatile_sym = pool_data.volatile_symbol
    chain_tokens = TOKENS.get(chain.chain, {})
    volatile_info = chain_tokens.get(volatile_sym)
    usdc_info = chain_tokens.get("USDC")

    if not usdc_info:
        raise ValueError(f"USDC token info not found for {chain.chain}")

    usdc_addr = usdc_info["address"]
    usdc_dec = usdc_info["decimals"]

    if volatile_info:
        volatile_addr = volatile_info["address"]
        volatile_dec = volatile_info["decimals"]
    else:
        # Token not in config — use address from DexScreener and read decimals on-chain
        volatile_addr = pool_data.token0_address if pool_data.token0_symbol == volatile_sym else pool_data.token1_address
        try:
            erc20 = chain.erc20(volatile_addr)
            volatile_dec = await asyncio.to_thread(lambda: erc20.functions.decimals().call())
            log.info("read_decimals_on_chain", token=volatile_sym, decimals=volatile_dec)
        except Exception:
            volatile_dec = 18  # default for most ERC20s
            log.warning("decimals_fallback", token=volatile_sym, decimals=volatile_dec)

    # Find pool on-chain — strategy depends on DEX protocol
    from lpbot.chains import AERODROME_TICK_SPACINGS
    pool_address = None
    fee = None

    if chain.protocol == "aerodrome":
        # Aerodrome uses tickSpacing in factory.getPool, not fee
        for ts in AERODROME_TICK_SPACINGS:
            try:
                pool_address = await asyncio.to_thread(
                    get_pool_address, chain, volatile_addr, usdc_addr, ts
                )
                pool_contract = chain.pool(pool_address)
                liq = await asyncio.to_thread(lambda: pool_contract.functions.liquidity().call())
                if liq > 0:
                    # Read actual fee from the pool contract
                    fee = await asyncio.to_thread(lambda: pool_contract.functions.fee().call())
                    log.info("pool_found", protocol="aerodrome", tick_spacing=ts, fee=fee, pool=pool_address, liquidity=liq)
                    break
                else:
                    pool_address = None
            except (ValueError, Exception):
                pool_address = None
                continue
            finally:
                await asyncio.sleep(1.5)
    else:
        # Uniswap V3 — try high fee tiers first (more profitable)
        for try_fee in [10000, 3000, 500]:
            try:
                pool_address = await asyncio.to_thread(
                    get_pool_address, chain, volatile_addr, usdc_addr, try_fee
                )
                fee = try_fee
                pool_contract = chain.pool(pool_address)
                liq = await asyncio.to_thread(lambda: pool_contract.functions.liquidity().call())
                if liq > 0:
                    log.info("pool_found", protocol="uniswap", fee=try_fee, pool=pool_address, liquidity=liq)
                    break
                else:
                    pool_address = None
            except ValueError:
                continue
            finally:
                await asyncio.sleep(1.5)

    if not pool_address or not fee:
        raise ValueError(f"No liquid pool found for {volatile_sym}/USDC on {chain.protocol}")

    # Get current tick/price
    slot0 = await asyncio.to_thread(get_pool_slot0, chain, pool_address)
    await asyncio.sleep(1.5)  # rate limit
    current_tick = slot0["tick"]
    tick_spacing = FEE_TICK_SPACING.get(fee)
    if not tick_spacing:
        # Read tick spacing from pool contract (needed for Aerodrome)
        pool_contract = chain.pool(pool_address)
        tick_spacing = await asyncio.to_thread(
            lambda: pool_contract.functions.tickSpacing().call()
        )
        log.info("tick_spacing_from_chain", tick_spacing=tick_spacing)

    # Token ordering
    t0, t1 = order_tokens(volatile_addr, usdc_addr)
    if t0.lower() == usdc_addr.lower():
        dec0, dec1 = usdc_dec, volatile_dec
        price_token0_usd = 1.0  # USDC
    else:
        dec0, dec1 = volatile_dec, usdc_dec
        price_token0_usd = pool_data.price_usd  # volatile token

    # Calculate range — use target_hours=1.0 for ~1 hour in range
    tick_lower, tick_upper = calculate_range(
        current_tick=current_tick,
        tick_spacing=tick_spacing,
        daily_volatility_pct=daily_volatility_pct,
        range_sigma=range_sigma,
        target_hours=1.0,
    )

    # Calculate amounts needed
    amount0_raw, amount1_raw = amounts_for_liquidity(
        sqrt_price_x96=slot0["sqrtPriceX96"],
        tick_lower=tick_lower,
        tick_upper=tick_upper,
        amount_usd=capital_usd,
        price_token0_usd=price_token0_usd,
        decimals0=dec0,
        decimals1=dec1,
    )

    # Determine needed amounts per token
    if t0.lower() == usdc_addr.lower():
        usdc_needed = amount0_raw
        volatile_needed = amount1_raw
    else:
        usdc_needed = amount1_raw
        volatile_needed = amount0_raw

    # Check current balances
    current_volatile = await asyncio.to_thread(
        get_token_balance, chain, volatile_addr, account
    )
    await asyncio.sleep(1.5)

    current_usdc_raw = await asyncio.to_thread(
        get_token_balance, chain, usdc_addr, account
    )
    await asyncio.sleep(1.5)

    volatile_price_usd = pool_data.price_usd

    log.info(
        "balance_check",
        usdc_have=current_usdc_raw,
        usdc_need=usdc_needed,
        volatile_have=current_volatile,
        volatile_need=volatile_needed,
    )

    if current_volatile < volatile_needed and current_usdc_raw > usdc_needed:
        # Need more volatile — swap excess USDC → volatile
        shortfall = volatile_needed - current_volatile
        shortfall_usd = (shortfall / 10**volatile_dec) * volatile_price_usd
        usdc_for_swap = int(min(shortfall_usd * 1.05, (current_usdc_raw - usdc_needed) * 0.95 / 10**usdc_dec + shortfall_usd) * 10**usdc_dec)
        usdc_for_swap = min(usdc_for_swap, int(current_usdc_raw * 0.90))  # keep 10% buffer

        if usdc_for_swap > 0:
            log.info("swap_usdc_to_volatile", usdc_amount=usdc_for_swap, shortfall_usd=round(shortfall_usd, 2))
            await asyncio.to_thread(
                swap_exact_input, chain, usdc_addr, volatile_addr, fee,
                usdc_for_swap, account, private_key,
            )
            await asyncio.sleep(2)

    elif current_usdc_raw < usdc_needed and current_volatile > volatile_needed:
        # Need more USDC — swap excess volatile → USDC
        excess_volatile = current_volatile - volatile_needed
        excess_usd = (excess_volatile / 10**volatile_dec) * volatile_price_usd
        usdc_shortfall_usd = (usdc_needed - current_usdc_raw) / 10**usdc_dec
        # Swap enough volatile to cover the USDC shortfall (with 5% buffer)
        volatile_to_swap = int(min(usdc_shortfall_usd * 1.05 / volatile_price_usd, excess_volatile * 0.95 / 10**volatile_dec) * 10**volatile_dec)
        volatile_to_swap = min(volatile_to_swap, int(current_volatile * 0.90))  # keep 10% buffer

        if volatile_to_swap > 0:
            log.info("swap_volatile_to_usdc", volatile_amount=volatile_to_swap, shortfall_usd=round(usdc_shortfall_usd, 2))
            await asyncio.to_thread(
                swap_exact_input, chain, volatile_addr, usdc_addr, fee,
                volatile_to_swap, account, private_key,
            )
            await asyncio.sleep(2)
    else:
        log.info("balances_sufficient")

    # Re-read balances after swap
    bal0 = await asyncio.to_thread(get_token_balance, chain, t0, account)
    await asyncio.sleep(1.5)
    bal1 = await asyncio.to_thread(get_token_balance, chain, t1, account)

    # Use actual balances (capped at desired amounts)
    mint_amount0 = min(bal0, amount0_raw)
    mint_amount1 = min(bal1, amount1_raw)

    log.info(
        "minting",
        token0=t0,
        token1=t1,
        amount0=mint_amount0,
        amount1=mint_amount1,
        tick_lower=tick_lower,
        tick_upper=tick_upper,
    )

    # Mint the position
    token_id, liquidity, deposited0, deposited1 = await asyncio.to_thread(
        mint_position,
        chain,
        t0,
        t1,
        fee,
        tick_lower,
        tick_upper,
        mint_amount0,
        mint_amount1,
        account,
        private_key,
    )

    current_price = sqrt_price_x96_to_price(slot0["sqrtPriceX96"], dec0, dec1)

    return LivePosition(
        token_id=token_id,
        pool_address=pool_address,
        pool_name=pool_data.pair_name,
        chain=chain.chain,
        token0=t0,
        token1=t1,
        fee=fee,
        decimals0=dec0,
        decimals1=dec1,
        tick_lower=tick_lower,
        tick_upper=tick_upper,
        deployed_usd=capital_usd,
        entry_price=current_price,
        entry_time=datetime.now(timezone.utc),
    )


async def rebalance(
    chain: ChainContracts,
    position: LivePosition,
    account: str,
    private_key: str,
    daily_volatility_pct: float = 3.0,
    range_sigma: float = 2.5,
) -> tuple[LivePosition, dict]:
    """Rebalance a live position.

    Steps:
    1. Remove all liquidity + collect fees
    2. Swap everything to USDC
    3. Calculate new range
    4. Swap back to the right ratio
    5. Mint new position

    Returns (new_position, cycle_stats).
    """
    usdc_addr = TOKENS[chain.chain]["USDC"]["address"]
    usdc_dec = TOKENS[chain.chain]["USDC"]["decimals"]

    # Step 1: Remove liquidity
    log.info("rebalance_step1_remove", token_id=position.token_id)
    amount0, amount1 = await asyncio.to_thread(
        remove_liquidity, chain, position.token_id, account, private_key
    )
    await asyncio.sleep(2)  # rate limit after remove (2 txs)

    # Step 2: Swap ALL volatile tokens → USDC (consolidate everything to USDC)
    # Use actual wallet balance, not collect event amounts (which may be 0 due to parsing)
    if position.token0.lower() == usdc_addr.lower():
        volatile_addr = position.token1
    else:
        volatile_addr = position.token0

    volatile_balance = await asyncio.to_thread(
        get_token_balance, chain, volatile_addr, account
    )
    await asyncio.sleep(1.5)

    if volatile_balance > 0:
        log.info("rebalance_step2_swap_to_usdc", volatile_balance=volatile_balance)
        await asyncio.to_thread(
            swap_exact_input,
            chain,
            volatile_addr,
            usdc_addr,
            position.fee,
            volatile_balance,
            account,
            private_key,
        )
        await asyncio.sleep(2)

    usdc_after_consolidate = await asyncio.to_thread(
        get_token_balance, chain, usdc_addr, account
    )
    await asyncio.sleep(1.5)

    # Calculate fees earned: total USDC now vs what we deployed
    total_usdc = usdc_after_consolidate / 10**usdc_dec
    deployed = position.deployed_usd

    # Try to burn old NFT (save gas on future operations)
    try:
        await asyncio.to_thread(
            burn_position, chain, position.token_id, account, private_key
        )
        await asyncio.sleep(1.5)
    except Exception:
        pass  # non-critical

    # Step 3: Get new price/tick and calculate new range
    slot0 = await asyncio.to_thread(get_pool_slot0, chain, position.pool_address)
    await asyncio.sleep(1.5)
    current_tick = slot0["tick"]
    tick_spacing = FEE_TICK_SPACING.get(position.fee)
    if not tick_spacing:
        pool_contract = chain.pool(position.pool_address)
        tick_spacing = pool_contract.functions.tickSpacing().call()

    tick_lower, tick_upper = calculate_range(
        current_tick=current_tick,
        tick_spacing=tick_spacing,
        daily_volatility_pct=daily_volatility_pct,
        range_sigma=range_sigma,
        target_hours=1.0,
    )

    current_price = sqrt_price_x96_to_price(
        slot0["sqrtPriceX96"], position.decimals0, position.decimals1
    )

    # Figure out token0 price for amount calculation
    if position.token0.lower() == usdc_addr.lower():
        price_token0_usd = 1.0
    else:
        # token0 is the volatile token — derive price from pool
        price_token0_usd = current_price  # token1/token0 where token1 is USDC

    # Step 4: Calculate amounts for new range and swap
    new_capital_usd = total_usdc  # deploy everything we have
    amount0_raw, amount1_raw = amounts_for_liquidity(
        sqrt_price_x96=slot0["sqrtPriceX96"],
        tick_lower=tick_lower,
        tick_upper=tick_upper,
        amount_usd=new_capital_usd,
        price_token0_usd=price_token0_usd,
        decimals0=position.decimals0,
        decimals1=position.decimals1,
    )

    # Determine how much USDC to swap → volatile
    if position.token0.lower() == usdc_addr.lower():
        # Need amount1 of volatile token
        # Swap some USDC → volatile
        volatile_addr = position.token1
        usdc_to_swap = int(new_capital_usd * 0.50 * 10**usdc_dec)  # rough 50%
    else:
        # Need amount0 of volatile token
        volatile_addr = position.token0
        usdc_to_swap = int(new_capital_usd * 0.50 * 10**usdc_dec)

    if usdc_to_swap > 0:
        log.info("rebalance_step4_swap_to_volatile", usdc_to_swap=usdc_to_swap)
        await asyncio.to_thread(
            swap_exact_input,
            chain,
            usdc_addr,
            volatile_addr,
            position.fee,
            usdc_to_swap,
            account,
            private_key,
        )
        await asyncio.sleep(2)  # rate limit after swap

    # Read actual balances for minting
    bal0 = await asyncio.to_thread(get_token_balance, chain, position.token0, account)
    await asyncio.sleep(1.5)
    bal1 = await asyncio.to_thread(get_token_balance, chain, position.token1, account)
    mint_amount0 = min(bal0, amount0_raw)
    mint_amount1 = min(bal1, amount1_raw)

    # Step 5: Mint new position
    log.info("rebalance_step5_mint", amount0=mint_amount0, amount1=mint_amount1)
    token_id, liquidity, dep0, dep1 = await asyncio.to_thread(
        mint_position,
        chain,
        position.token0,
        position.token1,
        position.fee,
        tick_lower,
        tick_upper,
        mint_amount0,
        mint_amount1,
        account,
        private_key,
    )

    # Calculate cycle P&L
    gas_estimate = GAS_PER_CYCLE.get(chain.chain, 0.10) * 5  # 5 txs this cycle
    # Allow negative: IL can exceed fees earned
    value_change = total_usdc - deployed

    # Compute on-chain NAV after re-minting for ground-truth tracking
    from lpbot.nav import compute_nav
    eth_price = _get_eth_price(chain)
    nav = await asyncio.to_thread(
        compute_nav, chain, account, position.pool_address, token_id, eth_price,
    )

    cycle_stats = {
        "fees_earned_usd": round(value_change, 4),
        "gas_cost_usd": round(gas_estimate, 4),
        "total_usdc_at_rebalance": round(total_usdc, 4),
        "nav_usd": round(nav.total_usd, 2),
        "new_token_id": token_id,
        "old_token_id": position.token_id,
        "tick_lower": tick_lower,
        "tick_upper": tick_upper,
        "current_price": current_price,
    }

    # Build new position
    new_position = LivePosition(
        token_id=token_id,
        pool_address=position.pool_address,
        pool_name=position.pool_name,
        chain=position.chain,
        token0=position.token0,
        token1=position.token1,
        fee=position.fee,
        decimals0=position.decimals0,
        decimals1=position.decimals1,
        tick_lower=tick_lower,
        tick_upper=tick_upper,
        deployed_usd=new_capital_usd,
        entry_price=current_price,
        entry_time=datetime.now(timezone.utc),
        cycles=position.cycles + 1,
        total_fees_usd=position.total_fees_usd + value_change,
        total_gas_usd=position.total_gas_usd + gas_estimate,
    )

    return new_position, cycle_stats


async def emergency_exit(
    chain: ChainContracts,
    position: LivePosition,
    account: str,
    private_key: str,
) -> float:
    """Emergency exit — remove all liquidity and convert to USDC.

    Returns total USDC recovered.
    """
    usdc_addr = TOKENS[chain.chain]["USDC"]["address"]
    usdc_dec = TOKENS[chain.chain]["USDC"]["decimals"]

    log.critical("emergency_exit", token_id=position.token_id, pool=position.pool_name)

    # Remove liquidity
    amount0, amount1 = await asyncio.to_thread(
        remove_liquidity, chain, position.token_id, account, private_key
    )

    # Swap volatile → USDC
    if position.token0.lower() == usdc_addr.lower():
        volatile_addr = position.token1
        volatile_amount = amount1
    else:
        volatile_addr = position.token0
        volatile_amount = amount0

    if volatile_amount > 0:
        await asyncio.to_thread(
            swap_exact_input,
            chain,
            volatile_addr,
            usdc_addr,
            position.fee,
            volatile_amount,
            account,
            private_key,
        )

    total_usdc_raw = await asyncio.to_thread(
        get_token_balance, chain, usdc_addr, account
    )
    total_usdc = total_usdc_raw / 10**usdc_dec

    log.critical("emergency_exit_complete", total_usdc=total_usdc)
    return total_usdc


RESCAN_INTERVAL_SEC = 3600  # re-scan for better pools every hour
ROTATION_THRESHOLD = 1.5    # rotate if new pool score is 50% better


async def _scan_and_deploy(
    chain: ChainContracts,
    chain_name: str,
    capital_usd: float,
    account: str,
    private_key: str,
    notifier: Notifier,
    daily_volatility_pct: float,
    range_sigma: float,
) -> tuple[LivePosition, ScoredPool] | None:
    """Scan for the best pool and deploy a position. Returns (position, scored_pool) or None."""
    log.info("scanning_for_pool")
    pools = await scan_all_chains(chains=[chain_name])
    ranked = rank_pools(pools, deployment_capital=capital_usd, top_n=5)

    if not ranked:
        await notifier.error("No viable pools found")
        return None

    best = ranked[0]
    log.info(
        "pool_selected",
        pool=best.pool.pair_name,
        protocol=best.pool.protocol,
        fee_tier=best.fee_tier_used,
        score=best.score,
        est_daily_net=best.est_daily_net,
    )

    try:
        position = await deploy_position(
            chain=chain,
            pool_data=best.pool,
            capital_usd=capital_usd,
            account=account,
            private_key=private_key,
            daily_volatility_pct=daily_volatility_pct,
            range_sigma=range_sigma,
        )
    except Exception as e:
        log.error("deploy_failed", error=str(e), exc_info=True)
        await notifier.error(f"Deploy failed: {e}")
        return None

    await notifier.position_opened(
        position.pool_name, chain_name, capital_usd, position.token_id
    )
    return position, best


async def live_trade_loop(
    db: aiosqlite.Connection,
    chain_name: str,
    rpc_url: str | None,
    account: str,
    private_key: str,
    capital_usd: float,
    check_interval_min: float,
    notifier: Notifier,
    kill_switch_pct: float = 0.15,
    daily_volatility_pct: float = 3.0,
    range_sigma: float = 2.5,
):
    """Main live trading loop.

    1. Scan for best pool (preferring high fee tiers)
    2. Deploy position with wide range
    3. Check every interval — only rebalance when out of range
    4. Re-scan hourly and rotate to better pools if found
    5. Kill switch if cumulative loss exceeds threshold
    """
    chain = await asyncio.to_thread(get_chain, chain_name, rpc_url)

    risk = RiskManager(RiskLimits(kill_switch_pct=kill_switch_pct))
    risk.set_deployed(capital_usd)

    # Check balances
    usdc_addr = TOKENS[chain_name]["USDC"]["address"]
    usdc_dec = TOKENS[chain_name]["USDC"]["decimals"]
    usdc_bal_raw = await asyncio.to_thread(get_token_balance, chain, usdc_addr, account)
    usdc_bal = usdc_bal_raw / 10**usdc_dec
    await asyncio.sleep(1.5)
    eth_bal = await asyncio.to_thread(get_eth_balance, chain, account)

    log.info("wallet_balances", usdc=usdc_bal, eth=eth_bal, chain=chain_name)
    await notifier.send(
        f"<b>Live Bot Starting</b>\n"
        f"Chain: {chain_name}\n"
        f"Capital: ${capital_usd:.0f}\n"
        f"USDC Balance: ${usdc_bal:.2f}\n"
        f"ETH Balance: {eth_bal:.6f}\n"
        f"Kill switch: {kill_switch_pct:.0%}\n"
        f"Range sigma: {range_sigma}\n"
        f"Mode: rebalance only when out of range"
    )

    if eth_bal < 0.005:
        msg = f"Insufficient ETH for gas: {eth_bal:.6f} ETH"
        log.error(msg)
        await notifier.error(msg)
        return

    # Check for existing open position
    position = await _try_resume_position(db, chain, chain_name, account, capital_usd)
    current_pool_score = 0.0  # track for rotation comparison

    if position:
        log.info("resuming_position", token_id=position.token_id, pool=position.pool_address)
        await notifier.send(
            f"<b>Resuming position</b>\n"
            f"NFT #{position.token_id}\n"
            f"Pool: {position.pool_address[:20]}..."
        )
    else:
        result = await _scan_and_deploy(
            chain, chain_name, capital_usd, account, private_key,
            notifier, daily_volatility_pct, range_sigma,
        )
        if not result:
            return
        position, best_scored = result
        current_pool_score = best_scored.score
        await _save_live_position(db, position)

    # Main loop — check if out of range, rebalance only when needed
    last_scan_time = time.time()
    in_range_checks = 0

    log.info("main_loop_starting", check_interval_min=check_interval_min, range_sigma=range_sigma)

    while True:
        try:
            await asyncio.sleep(check_interval_min * 60)

            # Pre-cycle risk checks
            gas_price = await asyncio.to_thread(
                lambda: float(chain.w3.from_wei(chain.w3.eth.gas_price, "gwei"))
            )
            eth_bal = await asyncio.to_thread(get_eth_balance, chain, account)

            risk_check = risk.check_pre_cycle(gas_price, eth_bal)
            if risk_check:
                log.warning("risk_check_failed", reason=risk_check)
                if risk.is_killed:
                    await notifier.kill_switch(
                        risk_check, risk.state.net_pnl, risk.state.deployed_usd
                    )
                    usdc_recovered = await emergency_exit(
                        chain, position, account, private_key
                    )
                    await notifier.position_closed(
                        position.pool_name, risk_check, risk.state.net_pnl, position.cycles
                    )
                    log.critical("bot_stopped_by_kill_switch", usdc_recovered=usdc_recovered)
                    return
                continue

            # Check if price is still in range
            try:
                slot0 = await asyncio.to_thread(
                    get_pool_slot0, chain, position.pool_address
                )
                current_tick = slot0["tick"]
            except Exception as e:
                log.warning("slot0_read_failed", error=str(e))
                continue  # skip this check, try next interval

            in_range = position.tick_lower <= current_tick < position.tick_upper
            in_range_checks += 1

            if in_range:
                # Still in range — no rebalance needed
                if in_range_checks % 6 == 0:  # log every ~hour
                    log.info(
                        "in_range",
                        tick=current_tick,
                        lower=position.tick_lower,
                        upper=position.tick_upper,
                        checks=in_range_checks,
                    )

                # Periodic re-scan for better pools
                if time.time() - last_scan_time > RESCAN_INTERVAL_SEC:
                    last_scan_time = time.time()
                    try:
                        pools = await scan_all_chains(chains=[chain_name])
                        ranked = rank_pools(pools, deployment_capital=capital_usd, top_n=5)
                        if ranked:
                            best = ranked[0]
                            # Only rotate if significantly better AND different pool
                            if (best.score > current_pool_score * ROTATION_THRESHOLD
                                    and best.pool.address.lower() != position.pool_address.lower()):
                                log.info(
                                    "better_pool_found",
                                    new_pool=best.pool.pair_name,
                                    new_score=best.score,
                                    old_score=current_pool_score,
                                    fee_tier=best.fee_tier_used,
                                )
                                await notifier.send(
                                    f"<b>Rotating to better pool</b>\n"
                                    f"{best.pool.pair_name} (fee: {best.fee_tier_used*100:.2f}%)\n"
                                    f"Score: {best.score:.0f} vs {current_pool_score:.0f}"
                                )
                                # Exit current position
                                usdc_recovered = await emergency_exit(
                                    chain, position, account, private_key
                                )
                                await asyncio.sleep(2)
                                # Deploy into new pool
                                position = await deploy_position(
                                    chain=chain,
                                    pool_data=best.pool,
                                    capital_usd=usdc_recovered,
                                    account=account,
                                    private_key=private_key,
                                    daily_volatility_pct=daily_volatility_pct,
                                    range_sigma=range_sigma,
                                )
                                current_pool_score = best.score
                                in_range_checks = 0
                                await _save_live_position(db, position)
                                await notifier.position_opened(
                                    position.pool_name, chain_name, usdc_recovered, position.token_id
                                )
                            else:
                                log.info("rescan_no_rotation", best_score=best.score if ranked else 0)
                    except Exception as e:
                        log.warning("rescan_failed", error=str(e))

                continue  # still in range, skip rebalance

            # OUT OF RANGE — rebalance
            log.info(
                "out_of_range_rebalancing",
                tick=current_tick,
                lower=position.tick_lower,
                upper=position.tick_upper,
                cycle=position.cycles + 1,
            )

            new_position, stats = await rebalance(
                chain=chain,
                position=position,
                account=account,
                private_key=private_key,
                daily_volatility_pct=daily_volatility_pct,
                range_sigma=range_sigma,
            )

            # Record cycle
            fees = stats["fees_earned_usd"]
            gas = stats["gas_cost_usd"]
            il = 0.0
            swap_fee = fees * 0.05

            risk.record_cycle(fees, gas, il, swap_fee)
            await _save_live_cycle(db, position, stats)

            # Post-cycle risk check
            post_check = risk.check_post_cycle(fees - gas - swap_fee)
            if post_check:
                await notifier.kill_switch(
                    post_check, risk.state.net_pnl, risk.state.deployed_usd
                )
                usdc_recovered = await emergency_exit(
                    chain, new_position, account, private_key
                )
                await notifier.position_closed(
                    new_position.pool_name, post_check, risk.state.net_pnl, new_position.cycles
                )
                return

            await notifier.rebalance(
                pool_name=new_position.pool_name,
                fees_earned=fees,
                gas_cost=gas,
                il_cost=il,
                net=fees - gas - swap_fee,
                cumulative_net=risk.state.net_pnl,
                cycle_num=new_position.cycles,
            )

            position = new_position
            in_range_checks = 0

            log.info(
                "cycle_complete",
                cycle=position.cycles,
                fees=fees,
                gas=gas,
                net_pnl=risk.state.net_pnl,
                token_id=position.token_id,
            )

        except asyncio.CancelledError:
            log.info("live_trading_cancelled")
            await notifier.send("<b>Bot stopped</b> — Ctrl+C received. Position still open.")
            break
        except Exception as e:
            log.error("cycle_error", error=str(e), exc_info=True)
            await notifier.error(f"Cycle error: {e}")

            # If the NFT is gone (burned/invalid), re-discover the current position
            if "Invalid token ID" in str(e):
                stale_id = position.token_id
                log.warning("stale_token_id_detected", old_token_id=stale_id)
                recovered = await _try_resume_position(
                    db, chain, chain_name, account, capital_usd
                )
                if recovered:
                    position = recovered
                    log.info("position_recovered", new_token_id=position.token_id)
                    await notifier.send(
                        f"<b>Position recovered</b>\n"
                        f"Old NFT #{stale_id} was stale\n"
                        f"Resumed NFT #{recovered.token_id}"
                    )
                    continue
                else:
                    log.error("no_position_found_after_stale_token")
                    await notifier.error("Position NFT gone and no replacement found on-chain. Stopping.")
                    return

            # Wait before retrying
            await asyncio.sleep(60)


async def _try_resume_position(
    db: aiosqlite.Connection,
    chain: ChainContracts,
    chain_name: str,
    account: str,
    capital_usd: float,
) -> LivePosition | None:
    """Check for an existing live position — on-chain first, then DB fallback.

    The NFT token ID changes every rebalance cycle. The DB may have a stale ID
    if the bot was restarted between cycles. So we first check what NFTs the
    wallet actually owns on-chain, then cross-reference with the DB.
    """
    from web3 import Web3
    acct = Web3.to_checksum_address(account)
    usdc_addr = TOKENS[chain_name]["USDC"]["address"]

    # Step 1: Find NFTs owned by the wallet on-chain
    try:
        nft_count = await asyncio.to_thread(
            lambda: chain.npm.functions.balanceOf(acct).call()
        )
    except Exception as e:
        log.warning("nft_balance_check_failed", error=str(e))
        nft_count = 0

    # Try each on-chain NFT to find one with liquidity
    for i in range(nft_count):
        try:
            await asyncio.sleep(1)
            token_id = await asyncio.to_thread(
                lambda idx=i: chain.npm.functions.tokenOfOwnerByIndex(acct, idx).call()
            )
            pos_info = await asyncio.to_thread(read_position, chain, token_id)

            if pos_info.liquidity == 0:
                log.info("skipping_empty_nft", token_id=token_id)
                continue

            log.info("found_on_chain_position", token_id=token_id, liquidity=pos_info.liquidity)

            # Determine pool address
            pool_address = await asyncio.to_thread(
                get_pool_address, chain, pos_info.token0, pos_info.token1, pos_info.fee
            )

            # Determine decimals
            if pos_info.token0.lower() == usdc_addr.lower():
                dec0 = TOKENS[chain_name]["USDC"]["decimals"]
                dec1 = 8  # cbBTC default
            else:
                dec0 = 8
                dec1 = TOKENS[chain_name]["USDC"]["decimals"]

            # Get current price
            await asyncio.sleep(1)
            slot0 = await asyncio.to_thread(get_pool_slot0, chain, pool_address)
            current_price = sqrt_price_x96_to_price(slot0["sqrtPriceX96"], dec0, dec1)

            # Get deployed_usd from DB if we have a matching open position
            cursor = await db.execute(
                """SELECT p.deployed_usd FROM positions p
                   JOIN pools pl ON p.pool_id = pl.id
                   WHERE p.paper_trade = 0 AND p.closed_at IS NULL
                   ORDER BY p.id DESC LIMIT 1"""
            )
            row = await cursor.fetchone()
            deployed = (row[0] if row else None) or capital_usd

            # Update DB with the current on-chain token ID
            await db.execute(
                """UPDATE positions SET nft_token_id = ?
                   WHERE paper_trade = 0 AND closed_at IS NULL""",
                (token_id,),
            )
            await db.commit()

            return LivePosition(
                token_id=token_id,
                pool_address=pool_address,
                pool_name=f"{pos_info.token0[:8]}/{pos_info.token1[:8]}",
                chain=chain_name,
                token0=pos_info.token0,
                token1=pos_info.token1,
                fee=pos_info.fee,
                decimals0=dec0,
                decimals1=dec1,
                tick_lower=pos_info.tick_lower,
                tick_upper=pos_info.tick_upper,
                deployed_usd=deployed,
                entry_price=current_price,
                entry_time=datetime.now(timezone.utc),
            )

        except Exception as e:
            log.warning("nft_check_failed", token_id=token_id if 'token_id' in dir() else '?', error=str(e))
            continue

    # No on-chain position found — close any stale DB entries
    await db.execute(
        """UPDATE positions SET closed_at = CURRENT_TIMESTAMP, close_reason = 'not_found'
           WHERE paper_trade = 0 AND closed_at IS NULL""",
    )
    await db.commit()
    log.info("no_on_chain_position_found")
    return None


async def _save_live_position(db: aiosqlite.Connection, pos: LivePosition) -> None:
    """Save a live position to the database."""
    # Get or create pool
    await db.execute(
        """INSERT INTO pools (address, chain, protocol, token0_address, token0_symbol,
           token1_address, token1_symbol, fee_tier)
           VALUES (?, ?, 'uniswap', ?, '', ?, '', ?)
           ON CONFLICT(address, chain) DO NOTHING""",
        (pos.pool_address, pos.chain, pos.token0, pos.token1, pos.fee / 1_000_000),
    )
    cursor = await db.execute(
        "SELECT id FROM pools WHERE address = ? AND chain = ?",
        (pos.pool_address, pos.chain),
    )
    row = await cursor.fetchone()
    pool_id = row[0]

    await db.execute(
        """INSERT INTO positions
           (pool_id, nft_token_id, deployed_usd, lower_tick, upper_tick, paper_trade)
           VALUES (?, ?, ?, ?, ?, 0)""",
        (pool_id, pos.token_id, pos.deployed_usd, pos.tick_lower, pos.tick_upper),
    )
    await db.commit()


async def _save_live_cycle(
    db: aiosqlite.Connection, pos: LivePosition, stats: dict
) -> None:
    """Save a live rebalance cycle to the database."""
    cursor = await db.execute(
        """SELECT p.id FROM positions p
           JOIN pools pl ON pl.id = p.pool_id
           WHERE pl.address = ? AND p.paper_trade = 0 AND p.closed_at IS NULL""",
        (pos.pool_address,),
    )
    row = await cursor.fetchone()
    if not row:
        return
    position_id = row[0]

    await db.execute(
        """INSERT INTO cycles
           (position_id, trigger_reason, fees_earned_usd, gas_cost_usd,
            net_pnl_usd, nav_usd, paper_trade, new_lower_tick, new_upper_tick)
           VALUES (?, 'rebalance', ?, ?, ?, ?, 0, ?, ?)""",
        (
            position_id,
            stats["fees_earned_usd"],
            stats["gas_cost_usd"],
            stats["fees_earned_usd"] - stats["gas_cost_usd"],
            stats.get("nav_usd"),
            stats["tick_lower"],
            stats["tick_upper"],
        ),
    )

    # Update the position's NFT token ID (it changes every rebalance)
    new_token_id = stats.get("new_token_id")
    if new_token_id:
        await db.execute(
            "UPDATE positions SET nft_token_id = ? WHERE id = ?",
            (new_token_id, position_id),
        )

    await db.commit()
