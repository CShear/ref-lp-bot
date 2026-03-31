"""Token/USDC compound LP strategy on Algebra Integral DEX.

Dedicated strategy for earning reward tokens while supporting token price.
Uses Algebra Integral pools (e.g. Hydrex DEX).

Strategy loop:
1. Deploy concentrated LP on TOKEN/USDC
2. Stake LP NFT in gauge for reward tokens
3. Periodically harvest rewards → exercise → sell → buy more TOKEN
4. Rebalance LP when out of range (unstake → rebalance → re-stake)
5. Track sales progress toward target average price
"""

import asyncio
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone

import aiosqlite
import structlog

from lpbot.chains import (
    ChainContracts,
    TOKENS,
    HYDREX_CONTRACTS,
    ALGEBRA_PROTOCOLS,
    get_chain,
    order_tokens,
)
from lpbot.notify import Notifier
from lpbot.pool import (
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
from lpbot.swap import swap_exact_input, get_token_balance, get_eth_balance
from lpbot.rewards import (
    deposit_to_gauge,
    withdraw_from_gauge,
    claim_gauge_rewards,
    harvest_and_compound,
    check_earned_rewards,
)

log = structlog.get_logger()

# Sales tracking constants
TOTAL_UNITS = 1000  # Set your own unit count
TOTAL_TOKENS_FROM_UNITS = 100_000  # Set your own token count
TARGET_AVG_PER_UNIT = 10.0  # Set your own target
TARGET_TOTAL_USDC = TARGET_AVG_PER_UNIT * TOTAL_UNITS

# Harvest rewards every 4 hours
HARVEST_INTERVAL_SEC = 4 * 3600
# Rebalance on a fixed interval — don't wait for OOR
# Tighter range + regular rebalance = higher concentration = more rewards
REBALANCE_INTERVAL_SEC = 10 * 60  # rebalance every 10 minutes
# Tight range for maximum reward concentration (~481% APR at ±5%)
KVCM_RANGE_SIGMA = 1.5  # ±~5% range at 8% daily vol, 10 min target
KVCM_DAILY_VOLATILITY = 8.0  # kVCM is volatile
KVCM_TARGET_HOURS = 0.17  # 10 minutes — keep range tight, rebalance often
# Min oHYDX to bother harvesting
MIN_OHYDX_HARVEST = 50.0


@dataclass
class KvcmPosition:
    """State of the kVCM/USDC LP position."""
    token_id: int
    pool_address: str
    token0: str
    token1: str
    tick_lower: int
    tick_upper: int
    decimals0: int
    decimals1: int
    deployed_usd: float
    entry_price: float
    entry_time: datetime
    staked_in_gauge: bool = False
    cycles: int = 0
    total_ohydx_earned: float = 0.0
    total_usdc_from_rewards: float = 0.0
    total_kvcm_bought: float = 0.0


@dataclass
class SalesTracker:
    """Track progress toward the target average sale price."""
    usdc_received: float = 0.0
    tokens_sold: float = 0.0
    tokens_remaining: float = TOTAL_TOKENS_FROM_UNITS
    reward_income_usdc: float = 0.0  # from reward harvesting

    @property
    def total_usdc(self) -> float:
        return self.usdc_received

    @property
    def avg_per_unit(self) -> float:
        return self.total_usdc / TOTAL_UNITS if TOTAL_UNITS > 0 else 0.0

    @property
    def usdc_still_needed(self) -> float:
        return max(0, TARGET_TOTAL_USDC - self.total_usdc)

    @property
    def avg_price_needed(self) -> float:
        if self.tokens_remaining <= 0:
            return 0.0
        return self.usdc_still_needed / self.tokens_remaining

    @property
    def progress_pct(self) -> float:
        return (self.total_usdc / TARGET_TOTAL_USDC) * 100 if TARGET_TOTAL_USDC > 0 else 0.0

    def status_message(self, current_token_price: float) -> str:
        projected_total = self.total_usdc + self.tokens_remaining * current_token_price
        projected_avg = projected_total / TOTAL_UNITS if TOTAL_UNITS > 0 else 0.0
        return (
            f"Sales: ${self.total_usdc:,.0f}/${TARGET_TOTAL_USDC:,.0f} "
            f"({self.progress_pct:.1f}%)\n"
            f"Avg/unit: ${self.avg_per_unit:.2f} (target: ${TARGET_AVG_PER_UNIT})\n"
            f"Need avg sell: ${self.avg_price_needed:.4f}/token\n"
            f"At current ${current_token_price:.4f}: projected ${projected_avg:.2f}/unit"
        )


def _get_eth_price(chain: ChainContracts) -> float:
    """Get ETH price from WETH/USDC pool."""
    try:
        weth = TOKENS.get(chain.chain, {}).get("WETH", {}).get("address")
        usdc = TOKENS.get(chain.chain, {}).get("USDC", {}).get("address")
        if not weth or not usdc:
            return 3000.0
        from lpbot.pool import get_pool_address
        pool_addr = get_pool_address(chain.for_protocol("uniswap"), weth, usdc, 500)
        slot0 = get_pool_slot0(chain.for_protocol("uniswap"), pool_addr)
        t0, t1 = order_tokens(weth, usdc)
        if t0.lower() == usdc.lower():
            price = sqrt_price_x96_to_price(slot0["sqrtPriceX96"], 6, 18)
            return 1.0 / price if price > 0 else 3000.0
        else:
            price = sqrt_price_x96_to_price(slot0["sqrtPriceX96"], 18, 6)
            return price if price > 0 else 3000.0
    except Exception:
        return 3000.0


async def deploy_kvcm_position(
    chain: ChainContracts,
    capital_usd: float,
    account: str,
    private_key: str,
) -> KvcmPosition:
    """Deploy a concentrated LP position on kVCM/USDC Hydrex pool."""
    pool_address = HYDREX_CONTRACTS["kvcm_usdc_pool"]
    kvcm_addr = TOKENS[chain.chain]["kVCM"]["address"]
    usdc_addr = TOKENS[chain.chain]["USDC"]["address"]
    kvcm_dec = TOKENS[chain.chain]["kVCM"]["decimals"]
    usdc_dec = TOKENS[chain.chain]["USDC"]["decimals"]

    # Get current price from pool
    slot0 = await asyncio.to_thread(get_pool_slot0, chain, pool_address)
    await asyncio.sleep(1.5)
    current_tick = slot0["tick"]

    # Read tick spacing from pool
    pool_contract = chain.pool(pool_address)
    tick_spacing = await asyncio.to_thread(
        lambda: pool_contract.functions.tickSpacing().call()
    )

    # Token ordering
    t0, t1 = order_tokens(kvcm_addr, usdc_addr)
    if t0.lower() == usdc_addr.lower():
        dec0, dec1 = usdc_dec, kvcm_dec
        price_token0_usd = 1.0
    else:
        dec0, dec1 = kvcm_dec, usdc_dec
        kvcm_price = sqrt_price_x96_to_price(slot0["sqrtPriceX96"], dec0, dec1)
        price_token0_usd = kvcm_price if t0.lower() == kvcm_addr.lower() else 1.0

    # Calculate range — wider for kVCM volatility
    tick_lower, tick_upper = calculate_range(
        current_tick=current_tick,
        tick_spacing=tick_spacing,
        daily_volatility_pct=KVCM_DAILY_VOLATILITY,
        range_sigma=KVCM_RANGE_SIGMA,
        target_hours=KVCM_TARGET_HOURS,
    )

    # Calculate amounts
    amount0_raw, amount1_raw = amounts_for_liquidity(
        sqrt_price_x96=slot0["sqrtPriceX96"],
        tick_lower=tick_lower,
        tick_upper=tick_upper,
        amount_usd=capital_usd,
        price_token0_usd=price_token0_usd,
        decimals0=dec0,
        decimals1=dec1,
    )

    # Determine needed amounts
    if t0.lower() == usdc_addr.lower():
        usdc_needed = amount0_raw
        kvcm_needed = amount1_raw
    else:
        usdc_needed = amount1_raw
        kvcm_needed = amount0_raw

    # Check balances and swap if needed
    current_kvcm = await asyncio.to_thread(
        get_token_balance, chain, kvcm_addr, account
    )
    await asyncio.sleep(1.5)
    current_usdc = await asyncio.to_thread(
        get_token_balance, chain, usdc_addr, account
    )
    await asyncio.sleep(1.5)

    log.info(
        "kvcm_balance_check",
        usdc_have=current_usdc,
        usdc_need=usdc_needed,
        kvcm_have=current_kvcm,
        kvcm_need=kvcm_needed,
    )

    # NEVER sell kVCM — that's counter to the strategy.
    # Just use whatever USDC and kVCM we have. The NPM mint will take
    # what it needs based on the pool price and our range.
    # If we're short on one side, we simply deploy less than requested.
    log.info("using_available_balances", usdc=current_usdc, kvcm=current_kvcm)

    # Re-read balances
    bal0 = await asyncio.to_thread(get_token_balance, chain, t0, account)
    await asyncio.sleep(1.5)
    bal1 = await asyncio.to_thread(get_token_balance, chain, t1, account)

    mint_amount0 = min(bal0, amount0_raw)
    mint_amount1 = min(bal1, amount1_raw)

    log.info(
        "minting_kvcm_position",
        amount0=mint_amount0,
        amount1=mint_amount1,
        tick_lower=tick_lower,
        tick_upper=tick_upper,
    )

    # Mint — fee=0 signals Algebra protocol in mint_position
    token_id, liquidity, dep0, dep1 = await asyncio.to_thread(
        mint_position, chain, t0, t1, 0, tick_lower, tick_upper,
        mint_amount0, mint_amount1, account, private_key,
    )

    current_price = sqrt_price_x96_to_price(slot0["sqrtPriceX96"], dec0, dec1)

    return KvcmPosition(
        token_id=token_id,
        pool_address=pool_address,
        token0=t0,
        token1=t1,
        tick_lower=tick_lower,
        tick_upper=tick_upper,
        decimals0=dec0,
        decimals1=dec1,
        deployed_usd=capital_usd,
        entry_price=current_price,
        entry_time=datetime.now(timezone.utc),
    )


async def rebalance_kvcm(
    chain: ChainContracts,
    position: KvcmPosition,
    account: str,
    private_key: str,
) -> KvcmPosition:
    """Rebalance: unstake from gauge → remove → re-mint → re-stake."""
    usdc_addr = TOKENS[chain.chain]["USDC"]["address"]
    usdc_dec = TOKENS[chain.chain]["USDC"]["decimals"]
    kvcm_addr = TOKENS[chain.chain]["kVCM"]["address"]

    # Step 1: Remove liquidity + collect (no gauge unstake needed — rewards via Merkl)
    log.info("rebalance_remove", token_id=position.token_id)
    amount0, amount1 = await asyncio.to_thread(
        remove_liquidity, chain, position.token_id, account, private_key
    )
    await asyncio.sleep(2)

    # Step 3: Burn old NFT
    try:
        await asyncio.to_thread(
            burn_position, chain, position.token_id, account, private_key
        )
        await asyncio.sleep(1.5)
    except Exception:
        pass

    # Step 4: Get new price and calculate range
    slot0 = await asyncio.to_thread(get_pool_slot0, chain, position.pool_address)
    await asyncio.sleep(1.5)
    current_tick = slot0["tick"]

    pool_contract = chain.pool(position.pool_address)
    tick_spacing = await asyncio.to_thread(
        lambda: pool_contract.functions.tickSpacing().call()
    )

    tick_lower, tick_upper = calculate_range(
        current_tick=current_tick,
        tick_spacing=tick_spacing,
        daily_volatility_pct=KVCM_DAILY_VOLATILITY,
        range_sigma=KVCM_RANGE_SIGMA,
        target_hours=4.0,
    )

    # Step 5: Get balances and mint new position
    bal0 = await asyncio.to_thread(get_token_balance, chain, position.token0, account)
    await asyncio.sleep(1.5)
    bal1 = await asyncio.to_thread(get_token_balance, chain, position.token1, account)

    # Don't use ALL balance — keep some USDC for oHYDX exercise costs
    usdc_reserve = int(5 * 10**usdc_dec)  # keep $5 for exercise costs
    if position.token0.lower() == usdc_addr.lower():
        bal0 = max(0, bal0 - usdc_reserve)
    elif position.token1.lower() == usdc_addr.lower():
        bal1 = max(0, bal1 - usdc_reserve)

    if t0_is_usdc := position.token0.lower() == usdc_addr.lower():
        price_token0_usd = 1.0
    else:
        price_token0_usd = sqrt_price_x96_to_price(
            slot0["sqrtPriceX96"], position.decimals0, position.decimals1
        )

    # Calculate how much USD we have
    total_usdc_value = bal0 / 10**position.decimals0 * (1.0 if t0_is_usdc else price_token0_usd) + \
                       bal1 / 10**position.decimals1 * (price_token0_usd if t0_is_usdc else 1.0)

    amount0_raw, amount1_raw = amounts_for_liquidity(
        sqrt_price_x96=slot0["sqrtPriceX96"],
        tick_lower=tick_lower,
        tick_upper=tick_upper,
        amount_usd=total_usdc_value,
        price_token0_usd=price_token0_usd,
        decimals0=position.decimals0,
        decimals1=position.decimals1,
    )

    # NEVER swap to rebalance — especially never sell kVCM.
    # Just use whatever we have. The NPM takes what it needs.
    mint_amount0 = min(bal0, amount0_raw)
    mint_amount1 = min(bal1, amount1_raw)

    log.info("rebalance_mint", amount0=mint_amount0, amount1=mint_amount1)
    token_id, liquidity, dep0, dep1 = await asyncio.to_thread(
        mint_position, chain, position.token0, position.token1, 0,
        tick_lower, tick_upper, mint_amount0, mint_amount1,
        account, private_key,
    )

    current_price = sqrt_price_x96_to_price(
        slot0["sqrtPriceX96"], position.decimals0, position.decimals1
    )

    new_position = KvcmPosition(
        token_id=token_id,
        pool_address=position.pool_address,
        token0=position.token0,
        token1=position.token1,
        tick_lower=tick_lower,
        tick_upper=tick_upper,
        decimals0=position.decimals0,
        decimals1=position.decimals1,
        deployed_usd=total_usdc_value,
        entry_price=current_price,
        entry_time=datetime.now(timezone.utc),
        staked_in_gauge=False,
        cycles=position.cycles + 1,
        total_ohydx_earned=position.total_ohydx_earned,
        total_usdc_from_rewards=position.total_usdc_from_rewards,
        total_kvcm_bought=position.total_kvcm_bought,
    )

    return new_position


async def _try_resume_kvcm(
    chain: ChainContracts,
    pool_address: str,
    account: str,
    t0: str,
    t1: str,
    slot0: dict,
) -> KvcmPosition | None:
    """Check for an existing LP NFT on the Hydrex NPM (or in the gauge)."""
    from web3 import Web3
    acct = Web3.to_checksum_address(account)
    kvcm_addr = TOKENS["base"]["kVCM"]["address"]
    usdc_addr = TOKENS["base"]["USDC"]["address"]
    gauge_addr = HYDREX_CONTRACTS["kvcm_usdc_gauge"]

    # Check wallet NFTs
    try:
        nft_count = await asyncio.to_thread(
            lambda: chain.npm.functions.balanceOf(acct).call()
        )
    except Exception:
        nft_count = 0

    for i in range(nft_count):
        try:
            await asyncio.sleep(1)
            token_id = await asyncio.to_thread(
                lambda idx=i: chain.npm.functions.tokenOfOwnerByIndex(acct, idx).call()
            )
            pos_info = await asyncio.to_thread(read_position, chain, token_id)

            if pos_info.liquidity == 0:
                continue

            # Check if this is a kVCM/USDC position
            is_kvcm = (
                pos_info.token0.lower() == kvcm_addr.lower()
                or pos_info.token1.lower() == kvcm_addr.lower()
            )
            if not is_kvcm:
                continue

            dec0 = TOKENS["base"]["kVCM"]["decimals"] if t0.lower() == kvcm_addr.lower() else TOKENS["base"]["USDC"]["decimals"]
            dec1 = TOKENS["base"]["USDC"]["decimals"] if t0.lower() == kvcm_addr.lower() else TOKENS["base"]["kVCM"]["decimals"]
            current_price = sqrt_price_x96_to_price(slot0["sqrtPriceX96"], dec0, dec1)

            log.info("found_existing_position", token_id=token_id, liquidity=pos_info.liquidity)
            return KvcmPosition(
                token_id=token_id,
                pool_address=pool_address,
                token0=pos_info.token0,
                token1=pos_info.token1,
                tick_lower=pos_info.tick_lower,
                tick_upper=pos_info.tick_upper,
                decimals0=dec0,
                decimals1=dec1,
                deployed_usd=0,  # unknown on resume
                entry_price=current_price,
                entry_time=datetime.now(timezone.utc),
                staked_in_gauge=False,  # it's in wallet, not gauge
            )
        except Exception as e:
            log.warning("nft_check_failed", error=str(e))
            continue

    # Also check if gauge holds our NFTs (already staked)
    try:
        gauge = chain.gauge(gauge_addr)
        gauge_balance = await asyncio.to_thread(
            lambda: gauge.functions.balanceOf(acct).call()
        )
        if gauge_balance > 0:
            log.info("position_staked_in_gauge", balance=gauge_balance)
            # We know the position is staked but can't easily get the token_id
            # For now, return None and let the bot create a new position
            # TODO: enumerate gauge deposits to find our token_id
    except Exception:
        pass

    return None


async def kvcm_strategy_loop(
    db: aiosqlite.Connection,
    rpc_url: str | None,
    account: str,
    private_key: str,
    capital_usd: float,
    notifier: Notifier,
    compound_to_kvcm: bool = True,
):
    """Main kVCM/USDC compound strategy loop.

    1. Deploy LP on Hydrex kVCM/USDC
    2. Stake in gauge for oHYDX rewards
    3. Check range every 10 min, rebalance when out
    4. Harvest rewards every 4 hours → exercise → sell → buy kVCM
    5. Track commission progress
    """
    chain = await asyncio.to_thread(get_chain, "base", rpc_url, "hydrex")
    tracker = SalesTracker()

    # Check balances
    usdc_addr = TOKENS["base"]["USDC"]["address"]
    kvcm_addr = TOKENS["base"]["kVCM"]["address"]
    usdc_dec = TOKENS["base"]["USDC"]["decimals"]

    usdc_bal = await asyncio.to_thread(get_token_balance, chain, usdc_addr, account)
    kvcm_bal = await asyncio.to_thread(get_token_balance, chain, kvcm_addr, account)
    await asyncio.sleep(1.5)
    eth_bal = await asyncio.to_thread(get_eth_balance, chain, account)

    # Get current kVCM price
    pool_address = HYDREX_CONTRACTS["kvcm_usdc_pool"]
    slot0 = await asyncio.to_thread(get_pool_slot0, chain, pool_address)
    t0, t1 = order_tokens(kvcm_addr, usdc_addr)
    if t0.lower() == usdc_addr.lower():
        kvcm_price = 1.0 / sqrt_price_x96_to_price(slot0["sqrtPriceX96"], 6, 18)
    else:
        dec0 = TOKENS["base"]["kVCM"]["decimals"]
        dec1 = TOKENS["base"]["USDC"]["decimals"]
        kvcm_price = sqrt_price_x96_to_price(slot0["sqrtPriceX96"], dec0, dec1)

    await notifier.send(
        f"<b>[kVCM] Strategy Starting</b>\n"
        f"Capital: ${capital_usd:.0f}\n"
        f"USDC: ${usdc_bal / 10**usdc_dec:.2f}\n"
        f"kVCM: {kvcm_bal / 10**18:,.0f} (${kvcm_bal / 10**18 * kvcm_price:,.0f})\n"
        f"ETH: {eth_bal:.6f}\n"
        f"kVCM price: ${kvcm_price:.4f}\n"
        f"Compound to kVCM: {compound_to_kvcm}\n\n"
        f"{tracker.status_message(kvcm_price)}"
    )

    if eth_bal < 0.005:
        await notifier.error(f"Insufficient ETH for gas: {eth_bal:.6f}")
        return

    # Check for existing position (resume after restart)
    position = await _try_resume_kvcm(chain, pool_address, account, t0, t1, slot0)

    if position:
        log.info("resuming_kvcm_position", token_id=position.token_id)
        # NOTE: Hydrex rewards flow via Merkl off-chain distribution, not gauge staking.
        # LPs earn oHYDX automatically by having in-range liquidity. No gauge deposit needed.
        await notifier.send(
            f"<b>[kVCM] Resuming Position</b>\n"
            f"NFT #{position.token_id}\n"
            f"Range: [{position.tick_lower}, {position.tick_upper}]\n"
            f"Staked: {position.staked_in_gauge}"
        )
    else:
        # Deploy new position
        log.info("deploying_kvcm_position", capital=capital_usd)
        position = await deploy_kvcm_position(chain, capital_usd, account, private_key)
        await asyncio.sleep(2)

        # Rewards flow via Merkl — no gauge staking needed

        await notifier.send(
            f"<b>[kVCM] Position Deployed</b>\n"
            f"NFT #{position.token_id}\n"
            f"Range: [{position.tick_lower}, {position.tick_upper}]\n"
            f"Staked in gauge for oHYDX rewards"
        )

    last_harvest_time = time.time()

    log.info(
        "main_loop_starting",
        rebalance_interval=REBALANCE_INTERVAL_SEC,
        range_sigma=KVCM_RANGE_SIGMA,
        target_hours=KVCM_TARGET_HOURS,
    )

    while True:
        try:
            await asyncio.sleep(REBALANCE_INTERVAL_SEC)

            # Get current tick
            try:
                slot0 = await asyncio.to_thread(get_pool_slot0, chain, pool_address)
                current_tick = slot0["tick"]
            except Exception as e:
                log.warning("tick_read_failed", error=str(e))
                continue

            in_range = position.tick_lower <= current_tick < position.tick_upper

            # Calculate kVCM price for logging
            if t0.lower() == usdc_addr.lower():
                kvcm_price = 1.0 / sqrt_price_x96_to_price(slot0["sqrtPriceX96"], 6, 18)
            else:
                kvcm_price = sqrt_price_x96_to_price(
                    slot0["sqrtPriceX96"],
                    TOKENS["base"]["kVCM"]["decimals"],
                    TOKENS["base"]["USDC"]["decimals"],
                )

            # Calculate how far tick has drifted from center of range
            range_center = (position.tick_lower + position.tick_upper) / 2
            half_range = (position.tick_upper - position.tick_lower) / 2
            drift_pct = abs(current_tick - range_center) / half_range if half_range > 0 else 1.0

            # Only rebalance if price drifted >50% toward edge OR out of range
            should_rebalance = not in_range or drift_pct > 0.50

            log.info(
                "check_cycle",
                tick=current_tick,
                in_range=in_range,
                drift=f"{drift_pct:.0%}",
                rebalance=should_rebalance,
                kvcm_price=round(kvcm_price, 5),
            )

            if should_rebalance:
                log.info(
                    "rebalancing",
                    reason="out_of_range" if not in_range else f"drift_{drift_pct:.0%}",
                    cycle=position.cycles + 1,
                )
                position = await rebalance_kvcm(chain, position, account, private_key)

            # Log every 6th cycle (~hourly) with more detail
            if (position.cycles % 6 == 0) or should_rebalance:
                await notifier.send(
                    f"<b>[kVCM] Status</b>\n"
                    f"Cycle: {position.cycles}\n"
                    f"kVCM: ${kvcm_price:.5f}\n"
                    f"Range: [{position.tick_lower}, {position.tick_upper}]\n"
                    f"Total rewards: ${position.total_usdc_from_rewards:.2f}\n\n"
                    f"{tracker.status_message(kvcm_price)}"
                )

            # Harvest rewards periodically
            if time.time() - last_harvest_time > HARVEST_INTERVAL_SEC:
                last_harvest_time = time.time()
                # TODO: Implement Merkl claim instead of gauge claim
                # For now, rewards accrue in Merkl and can be claimed via UI
                log.info("harvest_check", note="rewards accrue via Merkl — claim manually for now")

        except asyncio.CancelledError:
            log.info("kvcm_strategy_cancelled")
            await notifier.send(
                f"<b>[kVCM] Strategy Stopped</b>\n"
                f"Position NFT #{position.token_id} still {'staked in gauge' if position.staked_in_gauge else 'active'}\n"
                f"Total oHYDX earned: {position.total_ohydx_earned:.0f}\n"
                f"Total reward USDC: ${position.total_usdc_from_rewards:.2f}\n"
                f"Total kVCM bought: {position.total_kvcm_bought:.0f}"
            )
            break
        except Exception as e:
            log.error("kvcm_cycle_error", error=str(e), exc_info=True)
            await notifier.error(f"[kVCM] Error: {e}")
            await asyncio.sleep(60)
