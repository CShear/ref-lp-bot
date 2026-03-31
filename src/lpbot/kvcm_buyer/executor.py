"""Tranche-based kVCM buy executor with price targeting."""

from __future__ import annotations
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone

import structlog

from lpbot.chains import get_chain, ChainContracts
from lpbot.swap import swap_exact_input, get_token_balance
from lpbot.config import Settings

from .config import (
    KVCM_TOKEN,
    USDC_TOKEN,
    POOLS,
    DEFAULT_TARGET_PRICE,
    DEFAULT_TRANCHE_USDC,
    DEFAULT_PRICE_WALL,
)
from .pools import read_all_prices, cheapest_pool
from .aerodrome import swap_aerodrome_v2

log = structlog.get_logger()


@dataclass
class TrancheResult:
    """Result of a single tranche execution."""
    timestamp: str
    pool_id: str
    pool_label: str
    usdc_spent: float
    kvcm_received: float
    price_before: float
    price_after: float
    effective_price: float  # usdc_spent / kvcm_received
    tx_hash: str | None = None
    error: str | None = None


@dataclass
class BuySession:
    """Aggregated results of a buy session."""
    target_price: float
    wall_price: float
    tranche_size: float
    total_budget: float
    tranches: list[TrancheResult] = field(default_factory=list)

    @property
    def total_usdc_spent(self) -> float:
        return sum(t.usdc_spent for t in self.tranches if not t.error)

    @property
    def total_kvcm_received(self) -> float:
        return sum(t.kvcm_received for t in self.tranches if not t.error)

    @property
    def avg_execution_price(self) -> float:
        if self.total_kvcm_received == 0:
            return 0
        return self.total_usdc_spent / self.total_kvcm_received

    @property
    def current_price(self) -> float:
        if self.tranches:
            return self.tranches[-1].price_after
        return 0


def execute_buy(
    budget_usdc: float,
    target_price: float = DEFAULT_TARGET_PRICE,
    wall_price: float = DEFAULT_PRICE_WALL,
    tranche_usdc: float = DEFAULT_TRANCHE_USDC,
    dry_run: bool = True,
    pause_seconds: float = 2.0,
) -> BuySession:
    """Execute a multi-tranche kVCM buy across pools.

    Args:
        budget_usdc: Total USDC to spend
        target_price: Stop buying when kVCM reaches this price
        wall_price: Hard stop — never buy above this price
        tranche_usdc: USDC per tranche
        dry_run: If True, only read prices, don't execute swaps
        pause_seconds: Delay between tranches (avoid rate limits)

    Returns:
        BuySession with all tranche results
    """
    settings = Settings()
    chain = get_chain("base", protocol="hydrex")

    session = BuySession(
        target_price=target_price,
        wall_price=wall_price,
        tranche_size=tranche_usdc,
        total_budget=budget_usdc,
    )

    if dry_run and not settings.private_key:
        wallet = "DRY_RUN (no wallet configured)"
        usdc_balance = budget_usdc  # Assume sufficient for simulation
    else:
        wallet = chain.w3.eth.account.from_key(settings.private_key).address
        usdc_balance_raw = get_token_balance(chain, USDC_TOKEN, wallet)
        usdc_balance = usdc_balance_raw / 1e6
        log.info("wallet_state", wallet=wallet, usdc_balance=f"${usdc_balance:.2f}")

        if not dry_run and usdc_balance < tranche_usdc:
            log.error("insufficient_usdc", balance=usdc_balance, needed=tranche_usdc)
            return session

    # Read initial prices
    print(f"\n{'='*70}")
    print(f"  kVCM BUY EXECUTOR {'(DRY RUN)' if dry_run else '(LIVE)'}")
    print(f"{'='*70}")
    print(f"  Budget: ${budget_usdc:,.2f} USDC")
    print(f"  Tranche size: ${tranche_usdc:,.2f}")
    print(f"  Target price: ${target_price:.4f}")
    print(f"  Wall price: ${wall_price:.4f} (hard stop)")
    print(f"  Wallet: {wallet}")
    print(f"  USDC balance: ${usdc_balance:,.2f}")
    print(f"{'='*70}\n")

    remaining = budget_usdc
    tranche_num = 0

    while remaining >= tranche_usdc:
        tranche_num += 1
        this_tranche = min(tranche_usdc, remaining)

        # Read prices from all pools
        prices = read_all_prices(chain)
        if not prices:
            log.error("no_pool_prices_available")
            break

        # Find cheapest pool
        best = cheapest_pool(prices)
        if best is None:
            break

        pool_id, price_before = best
        pool_cfg = POOLS[pool_id]

        # Check if we've hit the target or wall
        if price_before >= target_price:
            print(f"\n  TARGET REACHED: kVCM at ${price_before:.5f} >= ${target_price:.4f}")
            break

        if price_before >= wall_price:
            print(f"\n  WALL HIT: kVCM at ${price_before:.5f} >= ${wall_price:.4f}")
            break

        # Calculate amount in raw units (USDC has 6 decimals)
        amount_in_raw = int(this_tranche * 1e6)

        if dry_run:
            # Estimate output based on current price (simplified — no slippage model)
            est_kvcm = this_tranche / price_before
            # Simulate ~2-5% slippage depending on tranche size vs liquidity
            slippage = 0.02 + (this_tranche / 50_000) * 0.03
            est_kvcm_after_slippage = est_kvcm * (1 - slippage)
            est_price_after = price_before * (1 + this_tranche / 30_000)  # rough model

            result = TrancheResult(
                timestamp=datetime.now(timezone.utc).strftime("%H:%M:%S"),
                pool_id=pool_id,
                pool_label=pool_cfg["label"],
                usdc_spent=this_tranche,
                kvcm_received=est_kvcm_after_slippage,
                price_before=price_before,
                price_after=min(est_price_after, wall_price),
                effective_price=this_tranche / est_kvcm_after_slippage if est_kvcm_after_slippage > 0 else 0,
            )
        else:
            # LIVE EXECUTION
            try:
                if pool_cfg["protocol"] == "aerodrome":
                    # Aerodrome V2 — uses separate router and swap function
                    amount_out_raw = swap_aerodrome_v2(
                        chain=chain,
                        amount_in=amount_in_raw,
                        account=wallet,
                        private_key=settings.private_key,
                    )
                else:
                    # Hydrex (Algebra) — use standard swap_exact_input
                    amount_out_raw = swap_exact_input(
                        chain=chain,
                        token_in=pool_cfg["token_in"],
                        token_out=pool_cfg["token_out"],
                        fee=pool_cfg["fee"],
                        amount_in=amount_in_raw,
                        account=wallet,
                        private_key=settings.private_key,
                    )

                kvcm_received = amount_out_raw / 1e18

                # Read new price after swap
                time.sleep(1)  # Wait for block
                new_prices = read_all_prices(chain)
                price_after = new_prices.get(pool_id, price_before)

                result = TrancheResult(
                    timestamp=datetime.now(timezone.utc).strftime("%H:%M:%S"),
                    pool_id=pool_id,
                    pool_label=pool_cfg["label"],
                    usdc_spent=this_tranche,
                    kvcm_received=kvcm_received,
                    price_before=price_before,
                    price_after=price_after,
                    effective_price=this_tranche / kvcm_received if kvcm_received > 0 else 0,
                )
            except Exception as e:
                result = TrancheResult(
                    timestamp=datetime.now(timezone.utc).strftime("%H:%M:%S"),
                    pool_id=pool_id,
                    pool_label=pool_cfg["label"],
                    usdc_spent=0,
                    kvcm_received=0,
                    price_before=price_before,
                    price_after=price_before,
                    effective_price=0,
                    error=str(e),
                )
                log.error("tranche_failed", error=str(e))

        session.tranches.append(result)
        remaining -= result.usdc_spent

        # Print progress
        status = "ERROR" if result.error else ("DRY" if dry_run else "EXEC")
        print(
            f"  [{status}] #{tranche_num:3d}  "
            f"${result.usdc_spent:>8,.2f} -> {result.kvcm_received:>12,.2f} kVCM  "
            f"@ ${result.effective_price:.5f}  "
            f"| price: ${result.price_before:.5f} -> ${result.price_after:.5f}  "
            f"| pool: {result.pool_label}"
        )

        if result.error:
            print(f"         ERROR: {result.error}")
            break

        if not dry_run:
            time.sleep(pause_seconds)

    # Print summary
    print(f"\n{'='*70}")
    print(f"  SESSION SUMMARY")
    print(f"{'='*70}")
    print(f"  Tranches executed: {len(session.tranches)}")
    print(f"  Total USDC spent:  ${session.total_usdc_spent:,.2f}")
    print(f"  Total kVCM bought: {session.total_kvcm_received:,.2f}")
    print(f"  Avg exec price:    ${session.avg_execution_price:.5f}")
    if session.tranches:
        print(f"  Starting price:    ${session.tranches[0].price_before:.5f}")
        print(f"  Final price:       ${session.tranches[-1].price_after:.5f}")
        pct = (session.tranches[-1].price_after - session.tranches[0].price_before) / session.tranches[0].price_before * 100
        print(f"  Price impact:      {pct:+.1f}%")
    print(f"{'='*70}\n")

    return session
