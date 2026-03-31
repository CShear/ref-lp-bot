"""Token swaps via Uniswap V3 SwapRouter02 and Algebra Integral (Hydrex)."""

import time

from web3 import Web3

import structlog

from lpbot.chains import ALGEBRA_PROTOCOLS, ChainContracts
from lpbot.pool import ensure_approval, _build_and_send_tx

log = structlog.get_logger()

DEADLINE_SECONDS = 300


PREFERRED_FEE_TIERS = [500, 3000, 10000, 100]  # try 0.05% first (major pairs)


def swap_exact_input(
    chain: ChainContracts,
    token_in: str,
    token_out: str,
    fee: int,
    amount_in: int,
    account: str,
    private_key: str,
    slippage_pct: float = 0.005,
) -> int:
    """Swap an exact amount of token_in for token_out via SwapRouter.

    Supports both Uniswap V3 (fee-tier iteration) and Algebra Integral / Hydrex
    (single pool per pair, no fee field).

    Returns:
        amount_out — raw amount of token_out received.
    """
    if amount_in <= 0:
        return 0

    router_addr = chain.swap_router.address
    ensure_approval(chain, token_in, router_addr, amount_in, account, private_key)

    if chain.protocol in ALGEBRA_PROTOCOLS:
        # Algebra Integral (Hydrex): one pool per pair, no fee tier
        deadline = int(time.time()) + DEADLINE_SECONDS

        # Algebra requires non-zero limitSqrtPrice:
        # - If token_in < token_out (selling token0): price goes DOWN → use MIN
        # - If token_in > token_out (selling token1): price goes UP → use MAX
        MAX_SQRT_PRICE = (1 << 160) - 1
        MIN_SQRT_PRICE = 1
        if token_in.lower() < token_out.lower():
            limit_sqrt_price = MIN_SQRT_PRICE
        else:
            limit_sqrt_price = MAX_SQRT_PRICE

        # Hydrex router struct: tokenIn, tokenOut, deployer, recipient, deadline,
        # amountIn, amountOutMinimum, limitSqrtPrice
        # deployer = address(0) for default pool deployer, limitSqrtPrice = 0 for no limit
        params = (
            Web3.to_checksum_address(token_in),
            Web3.to_checksum_address(token_out),
            Web3.to_checksum_address("0x0000000000000000000000000000000000000000"),
            Web3.to_checksum_address(account),
            deadline,
            amount_in,
            0,  # amountOutMinimum
            0,  # limitSqrtPrice — 0 means no limit on Hydrex
        )

        log.info(
            "swapping",
            token_in=token_in,
            token_out=token_out,
            amount_in=amount_in,
            protocol=chain.protocol,
        )

        func = chain.swap_router.functions.exactInputSingle(params)
        receipt = _build_and_send_tx(chain, account, private_key, func)
    else:
        # Uniswap V3: try specified fee tier first, then fall back to others
        fee_tiers = [fee] + [f for f in PREFERRED_FEE_TIERS if f != fee]

        last_error = None
        for try_fee in fee_tiers:
            params = (
                Web3.to_checksum_address(token_in),
                Web3.to_checksum_address(token_out),
                try_fee,
                Web3.to_checksum_address(account),
                amount_in,
                0,  # amountOutMinimum
                0,  # sqrtPriceLimitX96 — no limit
            )

            log.info(
                "swapping",
                token_in=token_in,
                token_out=token_out,
                amount_in=amount_in,
                fee=try_fee,
            )

            try:
                func = chain.swap_router.functions.exactInputSingle(params)
                receipt = _build_and_send_tx(chain, account, private_key, func)
                break  # success
            except Exception as e:
                last_error = e
                log.warning("swap_fee_tier_failed", fee=try_fee, error=str(e))
                continue
        else:
            raise RuntimeError(f"Swap failed on all fee tiers: {last_error}")

    # Parse amountOut from the Swap event on the pool
    # The pool emits Swap(sender, recipient, amount0, amount1, sqrtPriceX96, liquidity, tick)
    amount_out = 0
    for event_log in receipt.get("logs", []):
        # Swap event has 3 topics: event sig, sender, recipient
        # Data: int256 amount0, int256 amount1, uint160 sqrtPriceX96, uint128 liquidity, int24 tick
        if len(event_log["topics"]) == 3:
            data = event_log["data"]
            if isinstance(data, str):
                data = bytes.fromhex(data[2:] if data.startswith("0x") else data)
            if len(data) >= 64:
                # amount0 and amount1 are int256 (signed)
                a0 = int.from_bytes(data[:32], "big", signed=True)
                a1 = int.from_bytes(data[32:64], "big", signed=True)
                # The positive value is what the pool received (our input)
                # The negative value is what the pool sent out (our output)
                if a0 < 0:
                    amount_out = abs(a0)
                elif a1 < 0:
                    amount_out = abs(a1)
                if amount_out > 0:
                    break

    log.info("swap_complete", amount_out=amount_out)
    return amount_out


def get_token_balance(chain: ChainContracts, token_address: str, account: str) -> int:
    """Get raw token balance for an account."""
    token = chain.erc20(token_address)
    return token.functions.balanceOf(Web3.to_checksum_address(account)).call()


def get_eth_balance(chain: ChainContracts, account: str) -> float:
    """Get ETH balance in ether."""
    wei = chain.w3.eth.get_balance(Web3.to_checksum_address(account))
    return float(Web3.from_wei(wei, "ether"))
