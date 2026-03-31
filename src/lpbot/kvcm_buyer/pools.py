"""Read live pool prices and estimate swap outputs."""

from __future__ import annotations
import structlog
from web3 import Web3

from lpbot.chains import get_chain, ChainContracts, ALGEBRA_PROTOCOLS
from lpbot.pool import get_pool_slot0
from lpbot.pool.range import sqrt_price_x96_to_price

from .config import POOLS, KVCM_TOKEN, USDC_TOKEN

log = structlog.get_logger()


def get_kvcm_price_from_pool(chain: ChainContracts, pool_address: str, pool_config: dict) -> float | None:
    """Read kVCM price in USDC from a pool's on-chain state."""
    try:
        addr = Web3.to_checksum_address(pool_address)
        w3 = chain.w3

        protocol = pool_config.get("protocol", "hydrex")

        if protocol == "aerodrome":
            # V2-style constant product pool — use getReserves()
            raw = w3.eth.call({"to": addr, "data": "0x0902f1ac"})
            r0 = int.from_bytes(raw[:32], "big")
            r1 = int.from_bytes(raw[32:64], "big")
            # Read token0
            t0_raw = w3.eth.call({"to": addr, "data": "0x0dfe1681"})
            token0 = ("0x" + t0_raw[12:32].hex()).lower()
            if token0 == KVCM_TOKEN.lower():
                kvcm_amount = r0 / 1e18
                usdc_amount = r1 / 1e6
            else:
                kvcm_amount = r1 / 1e18
                usdc_amount = r0 / 1e6
            kvcm_price = usdc_amount / kvcm_amount if kvcm_amount > 0 else 0
        else:
            # CLMM pool (Algebra/Hydrex) — use globalState()
            raw = w3.eth.call({"to": addr, "data": "0xe76c01e4"})
            sqrt_price = int.from_bytes(raw[:32], "big")
            t0_raw = w3.eth.call({"to": addr, "data": "0x0dfe1681"})
            token0 = ("0x" + t0_raw[12:32].hex()).lower()

            if token0 == KVCM_TOKEN.lower():
                kvcm_price = sqrt_price_x96_to_price(sqrt_price, 18, 6)
            else:
                raw_price = sqrt_price_x96_to_price(sqrt_price, 6, 18)
                kvcm_price = 1.0 / raw_price if raw_price > 0 else 0

        return kvcm_price
    except Exception as e:
        log.warning("pool_price_read_failed", pool=pool_address, error=str(e))
        return None


def read_all_prices(chain: ChainContracts) -> dict[str, float]:
    """Read kVCM/USDC price from all configured pools. Returns {pool_id: price}."""
    prices = {}
    for pool_id, cfg in POOLS.items():
        if cfg.get("skip"):
            continue
        price = get_kvcm_price_from_pool(chain, cfg["address"], cfg)
        if price is not None and price > 0:
            prices[pool_id] = price
            log.info("pool_price", pool=cfg["label"], price=f"${price:.6f}")
    return prices


def cheapest_pool(prices: dict[str, float]) -> tuple[str, float] | None:
    """Return the pool_id with the lowest kVCM price (best deal for buyer)."""
    if not prices:
        return None
    best = min(prices.items(), key=lambda x: x[1])
    return best
