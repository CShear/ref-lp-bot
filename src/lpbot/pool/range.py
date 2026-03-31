"""Tick math and range calculation for Uniswap V3 concentrated liquidity.

Uniswap V3 uses ticks to represent discrete price levels:
    price = 1.0001 ^ tick
    tick  = log(price) / log(1.0001)

Ticks must be multiples of the pool's tick spacing (60 for 0.3% fee tier).
"""

import math

import structlog

log = structlog.get_logger()

# Q96 constant for sqrtPriceX96 conversion
Q96 = 2**96


def tick_to_price(tick: int) -> float:
    """Convert a Uniswap V3 tick to a price ratio (token1/token0)."""
    return 1.0001**tick


def price_to_tick(price: float) -> int:
    """Convert a price ratio (token1/token0) to the nearest tick."""
    if price <= 0:
        raise ValueError(f"Price must be positive, got {price}")
    return int(math.log(price) / math.log(1.0001))


def sqrt_price_x96_to_price(sqrt_price_x96: int, decimals0: int, decimals1: int) -> float:
    """Convert sqrtPriceX96 from slot0 to a human-readable price.

    sqrtPriceX96 = sqrt(token1/token0) * 2^96
    price = (sqrtPriceX96 / 2^96)^2 * 10^(decimals0 - decimals1)
    """
    ratio = (sqrt_price_x96 / Q96) ** 2
    return ratio * (10 ** (decimals0 - decimals1))


def sqrt_price_x96_to_tick(sqrt_price_x96: int) -> int:
    """Convert sqrtPriceX96 to the corresponding tick."""
    price = (sqrt_price_x96 / Q96) ** 2
    return price_to_tick(price)


def round_tick_down(tick: int, tick_spacing: int) -> int:
    """Round tick down to nearest valid tick spacing."""
    return (tick // tick_spacing) * tick_spacing


def round_tick_up(tick: int, tick_spacing: int) -> int:
    """Round tick up to nearest valid tick spacing."""
    return math.ceil(tick / tick_spacing) * tick_spacing


def calculate_range(
    current_tick: int,
    tick_spacing: int,
    daily_volatility_pct: float = 3.0,
    range_sigma: float = 2.5,
    target_hours: float = 1.0,
) -> tuple[int, int]:
    """Calculate tick range for a concentrated position.

    Uses recent volatility scaled to the target time horizon to set a range
    that is wide enough to stay in-range most of the time but narrow enough
    to concentrate liquidity effectively.

    Args:
        current_tick: Current pool tick from slot0.
        tick_spacing: Pool's tick spacing (60 for 0.3% fee tier).
        daily_volatility_pct: Daily price volatility (e.g., 3.0 for BTC).
        range_sigma: Number of std devs for range width.
        target_hours: Target time to stay in range (hours).

    Returns:
        (tick_lower, tick_upper) rounded to valid tick spacing.
    """
    # Scale daily vol to target time horizon: vol_T = vol_daily * sqrt(T_min / 1440)
    target_min = target_hours * 60
    interval_vol = (daily_volatility_pct / 100) * math.sqrt(target_min / 1440)

    # Range in price space: current_price * (1 ± range_sigma * interval_vol)
    range_pct = range_sigma * interval_vol

    # Convert to tick offset: log(1 + pct) / log(1.0001) ≈ pct / log(1.0001)
    # For small pct, this approximation works well
    tick_offset = abs(price_to_tick(1.0 + range_pct) - price_to_tick(1.0))

    # Ensure minimum range of 2 tick spacings
    tick_offset = max(tick_offset, tick_spacing * 2)

    tick_lower = round_tick_down(current_tick - tick_offset, tick_spacing)
    tick_upper = round_tick_up(current_tick + tick_offset, tick_spacing)

    log.debug(
        "range_calculated",
        current_tick=current_tick,
        tick_lower=tick_lower,
        tick_upper=tick_upper,
        range_pct=f"{range_pct:.4%}",
        tick_offset=tick_offset,
    )

    return tick_lower, tick_upper


def amounts_for_liquidity(
    sqrt_price_x96: int,
    tick_lower: int,
    tick_upper: int,
    amount_usd: float,
    price_token0_usd: float,
    decimals0: int,
    decimals1: int,
) -> tuple[int, int]:
    """Calculate token0 and token1 amounts to deposit for a given USD value.

    For a concentrated position, the ratio of token0:token1 depends on
    where the current price sits within the range.

    Args:
        sqrt_price_x96: Current sqrtPriceX96 from slot0.
        tick_lower: Lower tick of the range.
        tick_upper: Upper tick of the range.
        amount_usd: Total USD to deploy.
        price_token0_usd: USD price of token0.
        decimals0: Decimals of token0.
        decimals1: Decimals of token1.

    Returns:
        (amount0, amount1) in raw token units (wei-like).
    """
    sqrt_price = sqrt_price_x96 / Q96
    sqrt_lower = math.sqrt(tick_to_price(tick_lower))
    sqrt_upper = math.sqrt(tick_to_price(tick_upper))

    current_price = sqrt_price**2  # token1 per token0 in raw units

    # Human-readable price: token1_human / token0_human
    price_human = current_price * (10 ** (decimals0 - decimals1))

    # Price of token1 in USD: if token0 is $X, and price_human = token1/token0,
    # then token1 = token0 * price_human, so price_token1_usd = price_token0_usd / price_human
    if price_human > 0:
        price_token1_usd = price_token0_usd / price_human
    else:
        price_token1_usd = 1.0  # fallback

    # For the current price within range, calculate the ratio
    if sqrt_price <= sqrt_lower:
        # All token0
        amount0_human = amount_usd / price_token0_usd
        amount1_human = 0.0
    elif sqrt_price >= sqrt_upper:
        # All token1
        amount0_human = 0.0
        amount1_human = amount_usd / price_token1_usd
    else:
        # Mixed — per unit of liquidity L:
        #   dx = L * (1/sqrt(P) - 1/sqrt(Pu))   [raw token0]
        #   dy = L * (sqrt(P) - sqrt(Pl))         [raw token1]
        dx_per_L = 1.0 / sqrt_price - 1.0 / sqrt_upper
        dy_per_L = sqrt_price - sqrt_lower

        # Convert to USD per unit of L
        usd_x = (dx_per_L / 10**decimals0) * price_token0_usd
        usd_y = (dy_per_L / 10**decimals1) * price_token1_usd

        total_usd_per_L = usd_x + usd_y
        if total_usd_per_L <= 0:
            # Fallback: 50/50 split
            frac0 = 0.5
        else:
            frac0 = usd_x / total_usd_per_L

        frac0 = max(0.05, min(0.95, frac0))  # safety bounds

        amount0_human = (amount_usd * frac0) / price_token0_usd
        amount1_human = (amount_usd * (1 - frac0)) / price_token1_usd

    # Convert to raw amounts
    amount0 = int(amount0_human * 10**decimals0)
    amount1 = int(amount1_human * 10**decimals1)

    log.info(
        "amounts_calculated",
        amount0=amount0,
        amount1=amount1,
        amount0_usd=round(amount0_human * price_token0_usd, 2),
        amount1_usd=round(amount1_human * price_token1_usd, 2),
        price_token0_usd=round(price_token0_usd, 4),
        price_token1_usd=round(price_token1_usd, 2),
    )

    return amount0, amount1
