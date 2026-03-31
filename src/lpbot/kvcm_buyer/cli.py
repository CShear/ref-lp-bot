"""CLI for kVCM buy executor."""

from __future__ import annotations
import typer

from .config import DEFAULT_TARGET_PRICE, DEFAULT_TRANCHE_USDC, DEFAULT_PRICE_WALL
from .executor import execute_buy

app = typer.Typer(help="kVCM multi-pool buy executor with price targeting.")


@app.command()
def buy(
    amount: float = typer.Argument(..., help="Total USDC budget to spend"),
    target: float = typer.Option(DEFAULT_TARGET_PRICE, help="Target kVCM price -- stop buying here"),
    wall: float = typer.Option(DEFAULT_PRICE_WALL, help="Hard stop price -- never buy above this"),
    tranche: float = typer.Option(DEFAULT_TRANCHE_USDC, help="USDC per tranche"),
    dry_run: bool = typer.Option(True, "--dry-run/--live", help="Dry run (read only) or live execution"),
    pause: float = typer.Option(2.0, help="Seconds between tranches"),
):
    """Buy kVCM across multiple pools up to a target price.

    Examples:
        # Dry run -- see what $10K buy would do
        python -m lpbot.kvcm_buyer buy 10000 --dry-run

        # Small live test -- $100 in $50 tranches
        python -m lpbot.kvcm_buyer buy 100 --tranche 50 --live

        # Full execution -- $12K targeting $0.08
        python -m lpbot.kvcm_buyer buy 12000 --target 0.08 --tranche 500 --live
    """
    if not dry_run:
        print(f"\n  WARNING: LIVE MODE -- This will execute real swaps!")
        print(f"  Budget: ${amount:,.2f} | Target: ${target} | Tranche: ${tranche}")
        confirm = typer.confirm("  Proceed?")
        if not confirm:
            raise typer.Abort()

    execute_buy(
        budget_usdc=amount,
        target_price=target,
        wall_price=wall,
        tranche_usdc=tranche,
        dry_run=dry_run,
        pause_seconds=pause,
    )


@app.command()
def prices():
    """Read current kVCM prices from all pools."""
    from lpbot.chains import get_chain
    from .pools import read_all_prices
    from .config import POOLS

    chain = get_chain("base", protocol="hydrex")
    pool_prices = read_all_prices(chain)

    print(f"\n  kVCM POOL PRICES")
    print(f"  {'─' * 50}")
    for pool_id, price in sorted(pool_prices.items(), key=lambda x: x[1]):
        label = POOLS[pool_id]["label"]
        print(f"  {label:<30s}  ${price:.6f}")

    if pool_prices:
        best_id = min(pool_prices, key=pool_prices.get)
        best_price = pool_prices[best_id]
        print(f"\n  Best price: ${best_price:.6f} ({POOLS[best_id]['label']})")


@app.command()
def blitz(
    amount: float = typer.Argument(..., help="Total USDC budget"),
    target: float = typer.Option(0.080, help="Target kVCM price"),
    wall: float = typer.Option(0.082, help="Hard stop price"),
    tranche: float = typer.Option(500, help="USDC per tranche (fast phase)"),
    small_tranche: float = typer.Option(100, help="USDC per tranche (approach phase)"),
    approach: float = typer.Option(0.075, help="Price to downshift to small tranches"),
    check_every: int = typer.Option(5, help="Check price every N tranches (fast phase)"),
    dry_run: bool = typer.Option(True, "--dry-run/--live", help="Dry run or live"),
):
    """BLITZ MODE — rapid-fire buys with automatic wall detection.

    Phase 1 (fast): $500 tranches, alternating pools, price check every 5.
    Phase 2 (approach): When price hits --approach, downshifts to $100 tranches
      with price check after every trade. Stops when thick liquidity detected
      (price barely moves per trade).

    Examples:
        # Dry run
        python -m lpbot.kvcm_buyer blitz 10000 --dry-run

        # Live — full execution with wall detection
        python -m lpbot.kvcm_buyer blitz 15000 --tranche 500 --approach 0.075 --live
    """
    if not dry_run:
        print(f"\n  ** BLITZ LIVE MODE — rapid-fire swaps with wall detection! **")
        print(f"  Budget: ${amount:,.2f}")
        print(f"  Fast phase: ${tranche} tranches until ${approach}")
        print(f"  Approach phase: ${small_tranche} tranches with per-trade price checks")
        print(f"  Target: ${target} | Hard stop: ${wall}")
        confirm = typer.confirm("  Proceed?")
        if not confirm:
            raise typer.Abort()

    from .blitz import blitz_buy
    blitz_buy(
        budget_usdc=amount,
        target_price=target,
        wall_price=wall,
        tranche_usdc=tranche,
        small_tranche_usdc=small_tranche,
        approach_price=approach,
        price_check_every=check_every,
        dry_run=dry_run,
    )


if __name__ == "__main__":
    app()
