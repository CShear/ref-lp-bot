"""Blitz buy mode — fire swaps as fast as possible across pools.

Skips inter-tranche price reads. Alternates between Hydrex and Aerodrome
to hit both pools simultaneously. Checks price only every N tranches.
"""

import time
from dataclasses import dataclass
from datetime import datetime, timezone

import structlog
from web3 import Web3

from lpbot.chains import get_chain, ChainContracts
from lpbot.swap import swap_exact_input, get_token_balance
from lpbot.config import Settings

from .config import KVCM_TOKEN, USDC_TOKEN, POOLS
from .pools import read_all_prices, get_kvcm_price_from_pool
from .aerodrome import swap_aerodrome_v2

log = structlog.get_logger()


@dataclass
class BlitzResult:
    tranche: int
    pool: str
    usdc_spent: float
    kvcm_received: float
    effective_price: float
    elapsed_ms: int
    tx_hash: str = ""
    error: str = ""


def blitz_buy(
    budget_usdc: float,
    target_price: float = 0.080,
    wall_price: float = 0.082,
    tranche_usdc: float = 500,
    small_tranche_usdc: float = 100,
    approach_price: float = 0.075,
    wall_detect_threshold: float = 0.0003,
    price_check_every: int = 5,
    dry_run: bool = True,
) -> list[BlitzResult]:
    """Execute rapid-fire kVCM buys across both pools.

    Fires swaps as fast as the chain confirms them (~3-4s each on Base).
    Alternates between Hydrex and Aerodrome to drain both pools.
    Only checks price every `price_check_every` tranches to save time.

    When price exceeds `approach_price`, downshifts to `small_tranche_usdc`
    and checks price after every trade. Stops when price impact per trade
    drops below `wall_detect_threshold` (hit thick liquidity).
    """
    settings = Settings()
    chain = get_chain("base", protocol="hydrex")
    wallet = chain.w3.eth.account.from_key(settings.private_key).address

    # Initial state
    usdc_balance = get_token_balance(chain, USDC_TOKEN, wallet) / 1e6
    kvcm_before = get_token_balance(chain, KVCM_TOKEN, wallet) / 1e18

    # Read starting prices
    prices = read_all_prices(chain)
    start_price = min(prices.values()) if prices else 0

    print(f"\n{'='*70}")
    print(f"  kVCM BLITZ BUY {'(DRY RUN)' if dry_run else '** LIVE **'}")
    print(f"{'='*70}")
    print(f"  Budget:         ${budget_usdc:,.2f}")
    print(f"  Tranche:        ${tranche_usdc:,.2f}")
    print(f"  Target:         ${target_price:.4f}")
    print(f"  Wall:           ${wall_price:.4f}")
    print(f"  Price check:    every {price_check_every} tranches")
    print(f"  Approach price: ${approach_price:.4f} (downshift to ${small_tranche_usdc})")
    print(f"  Wall detection: stop if price moves <${wall_detect_threshold:.4f} per trade")
    print(f"  Starting price: ${start_price:.6f}")
    print(f"  USDC balance:   ${usdc_balance:,.2f}")
    print(f"  Wallet:         {wallet}")
    print(f"{'='*70}")

    if not dry_run and usdc_balance < tranche_usdc:
        print("  INSUFFICIENT USDC")
        return []

    results: list[BlitzResult] = []
    remaining = budget_usdc
    tranche_num = 0
    # Alternate pools: start with cheapest, then alternate
    pool_order = sorted(prices.keys(), key=lambda k: prices[k])
    current_pool_idx = 0
    session_start = time.time()
    approach_mode = False
    last_known_price = start_price

    print(f"\n  {'#':>3}  {'Pool':<22}  {'USDC':>8}  {'kVCM':>12}  {'$/kVCM':>9}  {'ms':>6}  Status")
    print(f"  {'-'*80}")

    min_tranche = small_tranche_usdc if approach_mode else tranche_usdc

    while remaining >= small_tranche_usdc:
        tranche_num += 1

        # Determine tranche size based on mode
        if approach_mode:
            this_tranche = min(small_tranche_usdc, remaining)
        else:
            this_tranche = min(tranche_usdc, remaining)
        amount_in_raw = int(this_tranche * 1e6)

        # Pick pool (alternate between available pools)
        pool_id = pool_order[current_pool_idx % len(pool_order)]
        pool_cfg = POOLS[pool_id]
        current_pool_idx += 1

        # Price check logic depends on mode
        do_price_check = False
        if approach_mode:
            # In approach mode, check price every trade
            do_price_check = True
        elif tranche_num % price_check_every == 1 or tranche_num == 1:
            do_price_check = True

        if do_price_check:
            hydrex_price = get_kvcm_price_from_pool(
                chain, POOLS["hydrex_kvcm_usdc"]["address"],
                POOLS["hydrex_kvcm_usdc"]
            )
            if hydrex_price:
                # Check if we should enter approach mode
                if not approach_mode and hydrex_price >= approach_price:
                    approach_mode = True
                    print(f"\n  >> APPROACHING WALL — downshifting to ${small_tranche_usdc} tranches (price: ${hydrex_price:.5f})")
                    this_tranche = min(small_tranche_usdc, remaining)
                    amount_in_raw = int(this_tranche * 1e6)

                # Wall detection: if price barely moved from last check
                if approach_mode and last_known_price > 0:
                    price_delta = hydrex_price - last_known_price
                    if price_delta < wall_detect_threshold and tranche_num > 1:
                        consecutive_wall = getattr(blitz_buy, '_wall_count', 0) + 1
                        blitz_buy._wall_count = consecutive_wall
                        if consecutive_wall >= 2:
                            print(f"\n  >> WALL DETECTED — price moved only ${price_delta:.6f} in last trade")
                            print(f"     Price: ${hydrex_price:.5f} — stopping here.")
                            break
                    else:
                        blitz_buy._wall_count = 0

                last_known_price = hydrex_price

                if hydrex_price >= target_price:
                    print(f"\n  TARGET REACHED: ${hydrex_price:.5f} >= ${target_price:.4f}")
                    break
                if hydrex_price >= wall_price:
                    print(f"\n  WALL HIT: ${hydrex_price:.5f} >= ${wall_price:.4f}")
                    break

        t0 = time.time()

        if dry_run:
            # Simulate
            est_kvcm = this_tranche / start_price * 0.97
            r = BlitzResult(
                tranche=tranche_num,
                pool=pool_cfg["label"],
                usdc_spent=this_tranche,
                kvcm_received=est_kvcm,
                effective_price=this_tranche / est_kvcm,
                elapsed_ms=50,
            )
        else:
            try:
                if pool_cfg["protocol"] == "aerodrome":
                    amount_out = swap_aerodrome_v2(
                        chain=chain,
                        amount_in=amount_in_raw,
                        account=wallet,
                        private_key=settings.private_key,
                    )
                else:
                    amount_out = swap_exact_input(
                        chain=chain,
                        token_in=USDC_TOKEN,
                        token_out=KVCM_TOKEN,
                        fee=0,
                        amount_in=amount_in_raw,
                        account=wallet,
                        private_key=settings.private_key,
                    )

                kvcm_out = amount_out / 1e18
                elapsed = int((time.time() - t0) * 1000)

                r = BlitzResult(
                    tranche=tranche_num,
                    pool=pool_cfg["label"],
                    usdc_spent=this_tranche,
                    kvcm_received=kvcm_out,
                    effective_price=this_tranche / kvcm_out if kvcm_out > 0 else 0,
                    elapsed_ms=elapsed,
                )
            except Exception as e:
                elapsed = int((time.time() - t0) * 1000)
                r = BlitzResult(
                    tranche=tranche_num,
                    pool=pool_cfg["label"],
                    usdc_spent=0,
                    kvcm_received=0,
                    effective_price=0,
                    elapsed_ms=elapsed,
                    error=str(e)[:50],
                )

        results.append(r)
        remaining -= r.usdc_spent

        status = "ERR" if r.error else ("DRY" if dry_run else "OK")
        print(
            f"  {r.tranche:>3}  {r.pool:<22}  "
            f"${r.usdc_spent:>7,.2f}  "
            f"{r.kvcm_received:>12,.2f}  "
            f"${r.effective_price:.5f}  "
            f"{r.elapsed_ms:>5}  {status}"
            + (f"  {r.error}" if r.error else "")
        )

        if r.error:
            # Skip this pool next time
            if pool_id in pool_order:
                pool_order.remove(pool_id)
            if not pool_order:
                print("  ALL POOLS FAILED")
                break
            continue

    # Final state
    total_elapsed = time.time() - session_start
    total_usdc = sum(r.usdc_spent for r in results if not r.error)
    total_kvcm = sum(r.kvcm_received for r in results if not r.error)
    avg_price = total_usdc / total_kvcm if total_kvcm > 0 else 0

    # Final price read
    final_prices = read_all_prices(chain)
    final_price = min(final_prices.values()) if final_prices else 0

    print(f"\n{'='*70}")
    print(f"  BLITZ SUMMARY")
    print(f"{'='*70}")
    print(f"  Total time:        {total_elapsed:.1f}s ({total_elapsed/max(len(results),1):.1f}s per tranche)")
    print(f"  Tranches:          {len(results)} ({sum(1 for r in results if not r.error)} successful)")
    print(f"  USDC spent:        ${total_usdc:,.2f}")
    print(f"  kVCM bought:       {total_kvcm:,.2f}")
    print(f"  Avg exec price:    ${avg_price:.5f}")
    print(f"  Start price:       ${start_price:.5f}")
    print(f"  Final price:       ${final_price:.5f}")
    if start_price > 0:
        print(f"  Price impact:      {(final_price - start_price) / start_price * 100:+.1f}%")
    print(f"{'='*70}\n")

    return results
