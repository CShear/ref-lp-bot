"""Risk management — kill switch, loss limits, gas ceiling."""

from dataclasses import dataclass, field
from datetime import datetime, timezone

import structlog

log = structlog.get_logger()


@dataclass
class RiskLimits:
    """Configurable risk parameters."""
    kill_switch_pct: float = 0.15       # 15% of deployed capital
    per_cycle_loss_max: float = 50.0    # $50 max loss per cycle
    daily_loss_max: float = 100.0       # $100 max loss per day
    gas_ceiling_gwei: float = 50.0      # pause if base fee exceeds this
    min_eth_balance: float = 0.005      # ~$10 — enough for a few txs


@dataclass
class RiskState:
    """Tracks cumulative risk metrics."""
    deployed_usd: float = 0.0
    total_fees_earned: float = 0.0
    total_gas_spent: float = 0.0
    total_il_cost: float = 0.0
    total_swap_fees: float = 0.0
    cycle_count: int = 0
    daily_loss: float = 0.0
    last_daily_reset: datetime = field(default_factory=lambda: datetime.now(timezone.utc))

    @property
    def net_pnl(self) -> float:
        return self.total_fees_earned - self.total_gas_spent - self.total_il_cost - self.total_swap_fees

    @property
    def loss_pct(self) -> float:
        if self.deployed_usd <= 0:
            return 0.0
        return -self.net_pnl / self.deployed_usd if self.net_pnl < 0 else 0.0


class RiskManager:
    """Evaluates risk checks before and after each cycle."""

    def __init__(self, limits: RiskLimits | None = None):
        self.limits = limits or RiskLimits()
        self.state = RiskState()
        self._kill_triggered = False

    @property
    def is_killed(self) -> bool:
        return self._kill_triggered

    def set_deployed(self, amount_usd: float) -> None:
        self.state.deployed_usd = amount_usd

    def record_cycle(self, fees: float, gas: float, il: float, swap_fee: float) -> None:
        """Record a completed cycle's P&L."""
        self.state.total_fees_earned += fees
        self.state.total_gas_spent += gas
        self.state.total_il_cost += il
        self.state.total_swap_fees += swap_fee
        self.state.cycle_count += 1

        cycle_net = fees - gas - il - swap_fee
        if cycle_net < 0:
            self.state.daily_loss += abs(cycle_net)

        # Reset daily loss at midnight UTC
        now = datetime.now(timezone.utc)
        if now.date() > self.state.last_daily_reset.date():
            self.state.daily_loss = 0.0
            self.state.last_daily_reset = now

    def check_pre_cycle(self, gas_price_gwei: float, eth_balance: float) -> str | None:
        """Check risk limits before executing a cycle.

        Returns None if OK, or a reason string if the cycle should be skipped/killed.
        """
        if self._kill_triggered:
            return "kill_switch_already_triggered"

        # Kill switch — cumulative loss exceeds threshold
        if self.state.deployed_usd > 0 and self.state.loss_pct >= self.limits.kill_switch_pct:
            self._kill_triggered = True
            reason = (
                f"kill_switch: loss {self.state.loss_pct:.1%} >= "
                f"{self.limits.kill_switch_pct:.0%} "
                f"(net: ${self.state.net_pnl:.2f} on ${self.state.deployed_usd:.0f})"
            )
            log.critical("kill_switch_triggered", reason=reason)
            return reason

        # Gas ceiling
        if gas_price_gwei > self.limits.gas_ceiling_gwei:
            return f"gas_too_high: {gas_price_gwei:.1f} gwei > {self.limits.gas_ceiling_gwei} ceiling"

        # Minimum ETH for gas
        if eth_balance < self.limits.min_eth_balance:
            self._kill_triggered = True
            return f"eth_too_low: {eth_balance:.6f} ETH < {self.limits.min_eth_balance} minimum"

        # Daily loss limit
        if self.state.daily_loss >= self.limits.daily_loss_max:
            return f"daily_loss_limit: ${self.state.daily_loss:.2f} >= ${self.limits.daily_loss_max}"

        return None

    def check_post_cycle(self, cycle_net: float) -> str | None:
        """Check after a cycle completes. Returns reason if kill switch triggered."""
        if abs(cycle_net) > self.limits.per_cycle_loss_max and cycle_net < 0:
            log.warning("large_cycle_loss", loss=cycle_net, limit=self.limits.per_cycle_loss_max)

        # Re-check cumulative
        if self.state.deployed_usd > 0 and self.state.loss_pct >= self.limits.kill_switch_pct:
            self._kill_triggered = True
            return f"kill_switch_post_cycle: loss {self.state.loss_pct:.1%}"

        return None

    def summary(self) -> dict:
        """Return current risk state as a dict for logging/alerts."""
        return {
            "deployed": f"${self.state.deployed_usd:.0f}",
            "net_pnl": f"${self.state.net_pnl:.2f}",
            "loss_pct": f"{self.state.loss_pct:.1%}",
            "kill_threshold": f"{self.limits.kill_switch_pct:.0%}",
            "cycles": self.state.cycle_count,
            "fees": f"${self.state.total_fees_earned:.2f}",
            "gas": f"${self.state.total_gas_spent:.2f}",
            "il": f"${self.state.total_il_cost:.2f}",
            "killed": self._kill_triggered,
        }
