"""On-chain NAV (Net Asset Value) calculator.

This is the source of truth for portfolio P&L — not cumulative fee tracking.
Reads actual on-chain balances and LP position value to compute total USD value.
"""

import math
from dataclasses import dataclass

import structlog

from lpbot.chains import ChainContracts, TOKENS
from lpbot.pool import read_position, get_pool_slot0
from lpbot.pool.range import sqrt_price_x96_to_price, tick_to_price
from lpbot.swap import get_token_balance, get_eth_balance

log = structlog.get_logger()


@dataclass
class NavSnapshot:
    """Point-in-time portfolio valuation in USD."""
    position_usd: float
    wallet_usdc: float
    wallet_volatile_usd: float
    wallet_eth_usd: float
    volatile_price: float
    eth_price: float

    @property
    def total_usd(self) -> float:
        return (
            self.position_usd
            + self.wallet_usdc
            + self.wallet_volatile_usd
            + self.wallet_eth_usd
        )


def _lp_position_value(
    chain: ChainContracts,
    nft_token_id: int,
    pool_address: str,
) -> tuple[float, float, float]:
    """Calculate USD value of tokens locked in an LP position.

    Returns (usdc_value, volatile_value_usd, volatile_price_usd).
    """
    pos = read_position(chain, nft_token_id)
    slot0 = get_pool_slot0(chain, pool_address)
    current_tick = slot0["tick"]

    chain_name = chain.chain
    usdc_addr = TOKENS[chain_name]["USDC"]["address"]
    usdc_dec = TOKENS[chain_name]["USDC"]["decimals"]

    # Determine token ordering and decimals
    t0_is_usdc = pos.token0.lower() == usdc_addr.lower()
    if t0_is_usdc:
        dec0, dec1 = usdc_dec, _volatile_decimals(chain_name, pos.token1)
    else:
        dec0, dec1 = _volatile_decimals(chain_name, pos.token0), usdc_dec

    # Get volatile token price from pool
    # sqrt_price_x96_to_price returns token1_human / token0_human
    price_ratio = sqrt_price_x96_to_price(slot0["sqrtPriceX96"], dec0, dec1)
    if t0_is_usdc:
        # price_ratio = volatile_per_usdc, so volatile_price = 1/price_ratio
        volatile_price = 1.0 / price_ratio if price_ratio > 0 else 0
    else:
        # price_ratio = usdc_per_volatile
        volatile_price = price_ratio

    # Calculate token amounts using Uniswap V3 math
    liquidity = pos.liquidity
    if liquidity == 0:
        return 0.0, 0.0, volatile_price

    sa = math.sqrt(tick_to_price(pos.tick_lower))
    sb = math.sqrt(tick_to_price(pos.tick_upper))
    sp = math.sqrt(tick_to_price(current_tick))

    if current_tick < pos.tick_lower:
        amount0_raw = liquidity * (1 / sa - 1 / sb)
        amount1_raw = 0
    elif current_tick >= pos.tick_upper:
        amount0_raw = 0
        amount1_raw = liquidity * (sb - sa)
    else:
        amount0_raw = liquidity * (1 / sp - 1 / sb)
        amount1_raw = liquidity * (sp - sa)

    amount0_human = amount0_raw / 10**dec0
    amount1_human = amount1_raw / 10**dec1

    if t0_is_usdc:
        usdc_value = amount0_human
        volatile_value = amount1_human * volatile_price
    else:
        volatile_value = amount0_human * volatile_price
        usdc_value = amount1_human

    return usdc_value, volatile_value, volatile_price


def _volatile_decimals(chain_name: str, token_addr: str) -> int:
    """Look up decimals for a non-USDC token."""
    for sym, info in TOKENS.get(chain_name, {}).items():
        if sym == "USDC":
            continue
        if info["address"].lower() == token_addr.lower():
            return info["decimals"]
    return 18  # fallback


def compute_nav(
    chain: ChainContracts,
    account: str,
    pool_address: str,
    nft_token_id: int | None,
    eth_price: float,
) -> NavSnapshot:
    """Compute total on-chain portfolio value.

    Reads wallet balances (USDC, volatile tokens, ETH) and LP position value.
    """
    chain_name = chain.chain
    usdc_addr = TOKENS[chain_name]["USDC"]["address"]
    usdc_dec = TOKENS[chain_name]["USDC"]["decimals"]

    # Wallet USDC
    wallet_usdc = get_token_balance(chain, usdc_addr, account) / 10**usdc_dec

    # Wallet ETH
    wallet_eth = get_eth_balance(chain, account)
    wallet_eth_usd = wallet_eth * eth_price

    # Wallet volatile tokens + position
    wallet_volatile_usd = 0.0
    volatile_price = 0.0
    position_usd = 0.0

    if nft_token_id is not None:
        try:
            pos_usdc, pos_volatile, volatile_price = _lp_position_value(
                chain, nft_token_id, pool_address,
            )
            position_usd = pos_usdc + pos_volatile
        except Exception as e:
            log.warning("nav_position_error", error=str(e), token_id=nft_token_id)

    # Check all volatile tokens in wallet
    for sym, info in TOKENS.get(chain_name, {}).items():
        if sym in ("USDC", "WETH"):
            continue
        bal = get_token_balance(chain, info["address"], account) / 10**info["decimals"]
        if bal > 0 and volatile_price > 0:
            wallet_volatile_usd += bal * volatile_price

    nav = NavSnapshot(
        position_usd=round(position_usd, 2),
        wallet_usdc=round(wallet_usdc, 2),
        wallet_volatile_usd=round(wallet_volatile_usd, 2),
        wallet_eth_usd=round(wallet_eth_usd, 2),
        volatile_price=round(volatile_price, 2),
        eth_price=round(eth_price, 2),
    )

    log.info(
        "nav_snapshot",
        total=round(nav.total_usd, 2),
        position=nav.position_usd,
        wallet_usdc=nav.wallet_usdc,
        wallet_volatile=nav.wallet_volatile_usd,
        wallet_eth=nav.wallet_eth_usd,
    )

    return nav
