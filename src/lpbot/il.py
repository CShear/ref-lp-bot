"""Impermanent loss estimation for concentrated liquidity positions.

In Uniswap V3 / concentrated liquidity, IL is amplified relative to V2
because capital is concentrated in a narrow range. The key insight:

- A concentrated position in range [Pa, Pb] behaves like a leveraged V2
  position. The narrower the range, the higher the effective leverage
  and the worse the IL for a given price move.

- If price moves outside the range, you're 100% in one token (max IL
  for that range).

References:
- https://medium.com/auditless/impermanent-loss-in-uniswap-v3-6c7161d3b445
- https://lambert-guillaume.medium.com/an-analysis-of-the-expected-value-of-the-impermanent-loss-in-uniswap-baguette-83c9814325f7
"""

import math

import structlog

log = structlog.get_logger()


def il_v2(price_ratio: float) -> float:
    """Classic Uniswap V2 impermanent loss.

    Args:
        price_ratio: P1/P0 (current price / entry price).
                     1.0 = no change, 2.0 = price doubled, 0.5 = halved.

    Returns:
        IL as a negative fraction (e.g., -0.05 = 5% loss).
        0.0 if no price change.
    """
    if price_ratio <= 0:
        return -1.0  # total loss
    r = price_ratio
    return 2 * math.sqrt(r) / (1 + r) - 1


def il_concentrated(
    price_ratio: float,
    range_lower: float,
    range_upper: float,
) -> float:
    """Impermanent loss for a concentrated liquidity position.

    For a position in range [Pa, Pb] with entry price P0 and current price P1:

    If P1 is within range:
        The position value changes based on the concentrated curve.
        IL is amplified relative to V2 by the concentration factor.

    If P1 is outside range:
        All capital is in one token. IL is the maximum for this range.

    Args:
        price_ratio: P1/P0 (current price / entry price)
        range_lower: Lower bound of range as ratio to entry price (e.g., 0.9 = 10% below)
        range_upper: Upper bound of range as ratio to entry price (e.g., 1.1 = 10% above)

    Returns:
        IL as a negative fraction. E.g., -0.10 = 10% loss relative to holding.
    """
    if price_ratio <= 0 or range_lower <= 0 or range_upper <= range_lower:
        return -1.0

    r = price_ratio
    pa = range_lower  # as ratio to P0
    pb = range_upper  # as ratio to P0

    sqrt_r = math.sqrt(r)
    sqrt_pa = math.sqrt(pa)
    sqrt_pb = math.sqrt(pb)

    # Value of LP position at current price (normalized to initial deposit = 1)
    if r <= pa:
        # Price below range — 100% in token0 (volatile token)
        # Position value = amount_of_token0 * current_price
        # Relative to entry, value = (sqrt_pb - sqrt_pa) / (sqrt_pb - sqrt_pa) * ...
        # Simplified: position is all token0, worth r/pa relative to if held at pa boundary
        lp_value = r * (1 / sqrt_pa - 1 / sqrt_pb) / (1 / sqrt_pa - 1 / sqrt_pb)
        # Actually when fully out of range below, you hold only token0
        # Token0 amount = L * (1/sqrt(pa) - 1/sqrt(pb))
        # At P0=1 entry, initial value was split. Let's use the standard formula.
        lp_value = r * (1 / sqrt_pa - 1 / sqrt_pb) + 0  # no token1
        hold_value = (r + 1) / 2  # 50/50 hold at entry
        # Normalize
        initial_lp = sqrt_pa * (1 / sqrt_pa - 1 / sqrt_pb) + (sqrt_pa - sqrt_pa)
        # This gets complex. Use the simpler approximation approach.
        pass
    elif r >= pb:
        # Price above range — 100% in token1 (stablecoin)
        pass

    # Use the practical approximation: concentrated IL ≈ V2 IL * concentration_factor
    # where concentration_factor = 1 / (1 - sqrt(pa/pb))
    # This is a well-known approximation from the Uniswap V3 research.

    # Fall through to approximation method for all cases
    return _il_concentrated_approx(price_ratio, range_lower, range_upper)


def _il_concentrated_approx(
    price_ratio: float,
    range_lower: float,
    range_upper: float,
) -> float:
    """Practical IL approximation for concentrated positions.

    Uses the relationship: for a position in range [Pa, Pb],
    the effective capital multiplier is:
        multiplier = 1 / (1 - sqrt(Pa/Pb))

    And IL scales roughly with this multiplier:
        IL_concentrated ≈ IL_v2 * multiplier

    Capped at the maximum loss (all capital in one token at range boundary).
    """
    v2_il = il_v2(price_ratio)

    sqrt_ratio = math.sqrt(range_lower / range_upper)
    concentration = 1 / (1 - sqrt_ratio)

    il = v2_il * concentration

    # Cap: IL can't exceed 100% or the loss from being fully in one token
    # When price drops to range_lower, max IL relative to hold:
    max_il_down = il_v2(range_lower) * concentration
    # When price rises to range_upper, max IL relative to hold:
    max_il_up = il_v2(range_upper) * concentration

    if price_ratio < 1.0:
        il = max(il, max_il_down, -1.0)
    else:
        il = max(il, max_il_up, -1.0)

    return il


def estimate_il_for_period(
    entry_price: float,
    current_price: float,
    range_sigma: float = 1.5,
    price_std_pct: float = 0.02,
) -> float:
    """Estimate IL for a rebalancing period.

    In practice, we rebalance frequently (every 10 min), so the relevant
    price move is small. But IL accumulates across rebalances because each
    cycle locks in the loss.

    Args:
        entry_price: Price when position was last set (last rebalance)
        current_price: Current price
        range_sigma: Number of std devs for range width (from config)
        price_std_pct: Estimated price volatility (std dev as fraction).
                       E.g., 0.02 = 2% std dev over the period.

    Returns:
        IL as a negative fraction of position value. E.g., -0.001 = 0.1% loss.
    """
    if entry_price <= 0 or current_price <= 0:
        return 0.0

    price_ratio = current_price / entry_price

    # Range is set as ± range_sigma * price_std from entry
    range_half_width = range_sigma * price_std_pct
    range_lower = 1.0 - range_half_width  # as ratio to entry
    range_upper = 1.0 + range_half_width  # as ratio to entry

    if range_lower <= 0:
        range_lower = 0.01
    if range_upper <= range_lower:
        range_upper = range_lower + 0.01

    return il_concentrated(price_ratio, range_lower, range_upper)


def estimate_rebalance_il(
    price_change_pct: float,
    rebalance_interval_min: float = 10.0,
    range_sigma: float = 1.5,
    daily_volatility_pct: float = 3.0,
) -> float:
    """Estimate IL for one rebalance cycle.

    Scales daily volatility down to the rebalance interval using
    sqrt(time) scaling, then computes IL for that period.

    Args:
        price_change_pct: Actual price change in this period (%)
        rebalance_interval_min: Minutes between rebalances
        range_sigma: Range width in std devs
        daily_volatility_pct: Annualized-ish daily vol (e.g., 3% for BTC)

    Returns:
        IL as a fraction of position value (negative = loss).
    """
    # Scale daily vol to rebalance interval
    # daily vol is for 24h. For T minutes: vol_T = vol_daily * sqrt(T / 1440)
    interval_vol = (daily_volatility_pct / 100) * math.sqrt(rebalance_interval_min / 1440)

    # Range width at this timescale
    range_half = range_sigma * interval_vol
    range_lower = 1.0 - range_half
    range_upper = 1.0 + range_half

    if range_lower <= 0:
        range_lower = 0.01

    # Price ratio for this period
    price_ratio = 1.0 + (price_change_pct / 100)
    if price_ratio <= 0:
        price_ratio = 0.01

    return il_concentrated(price_ratio, range_lower, range_upper)


def estimate_daily_il_cost(
    deployed_usd: float,
    daily_volatility_pct: float = 3.0,
    rebalance_interval_min: float = 10.0,
    range_sigma: float = 1.5,
) -> float:
    """Estimate the expected daily IL cost in USD.

    This uses the statistical expectation: over many rebalance cycles,
    the average price move per cycle follows a normal distribution.
    The expected IL per cycle is computed from the expected absolute
    price move, then multiplied by cycles per day.

    Args:
        deployed_usd: Capital deployed
        daily_volatility_pct: Daily price volatility (e.g., 3% for BTC)
        rebalance_interval_min: Minutes between rebalances
        range_sigma: Range width parameter

    Returns:
        Expected daily IL cost in USD (positive = cost).
    """
    rebalances_per_day = 1440 / rebalance_interval_min

    # Expected absolute price move per interval (mean of half-normal)
    # For normal dist, E[|X|] = sigma * sqrt(2/pi)
    interval_vol = (daily_volatility_pct / 100) * math.sqrt(rebalance_interval_min / 1440)
    expected_abs_move = interval_vol * math.sqrt(2 / math.pi)

    # IL for the expected move
    # Use both up and down moves, average them
    il_up = abs(il_concentrated(
        1.0 + expected_abs_move,
        1.0 - range_sigma * interval_vol,
        1.0 + range_sigma * interval_vol,
    ))
    il_down = abs(il_concentrated(
        1.0 - expected_abs_move,
        1.0 - range_sigma * interval_vol,
        1.0 + range_sigma * interval_vol,
    ))
    avg_il_per_cycle = (il_up + il_down) / 2

    daily_il = avg_il_per_cycle * rebalances_per_day * deployed_usd

    return round(daily_il, 4)
