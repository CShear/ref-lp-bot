"""Telegram notifications for LP bot with [LP] prefix."""

import structlog
from telegram import Bot
from telegram.constants import ParseMode

log = structlog.get_logger()

PREFIX = "[LP]"


class Notifier:
    """Async Telegram notifier. Fails silently if not configured."""

    def __init__(self, bot_token: str, chat_id: str):
        self._bot: Bot | None = None
        self._chat_id = chat_id
        if bot_token and chat_id:
            self._bot = Bot(token=bot_token)
            log.info("telegram_notifier_ready", chat_id=chat_id)
        else:
            log.warning("telegram_not_configured")

    async def send(self, message: str) -> None:
        """Send a message. Never raises — logs errors instead."""
        if not self._bot:
            return
        text = f"{PREFIX} {message}"
        try:
            await self._bot.send_message(
                chat_id=self._chat_id,
                text=text,
                parse_mode=ParseMode.HTML,
            )
        except Exception as e:
            log.error("telegram_send_failed", error=str(e))

    async def position_opened(
        self, pool_name: str, chain: str, deployed_usd: float, token_id: int
    ) -> None:
        await self.send(
            f"<b>Position Opened</b>\n"
            f"Pool: {pool_name} ({chain})\n"
            f"Deployed: ${deployed_usd:.2f}\n"
            f"NFT ID: {token_id}"
        )

    async def rebalance(
        self,
        pool_name: str,
        fees_earned: float,
        gas_cost: float,
        il_cost: float,
        net: float,
        cumulative_net: float,
        cycle_num: int,
    ) -> None:
        sign = "+" if net >= 0 else "-"
        await self.send(
            f"<b>Rebalance #{cycle_num}</b> — {pool_name}\n"
            f"Fees: ${fees_earned:.4f} | Gas: ${gas_cost:.4f} | IL: ${il_cost:.4f}\n"
            f"Cycle: {sign}${abs(net):.4f} | Total: ${cumulative_net:.2f}"
        )

    async def kill_switch(self, reason: str, net_pnl: float, deployed: float) -> None:
        await self.send(
            f"<b>KILL SWITCH TRIGGERED</b>\n"
            f"Reason: {reason}\n"
            f"Net P&L: ${net_pnl:.2f} on ${deployed:.0f} deployed\n"
            f"Withdrawing all liquidity..."
        )

    async def position_closed(
        self, pool_name: str, reason: str, net_pnl: float, cycles: int
    ) -> None:
        await self.send(
            f"<b>Position Closed</b>\n"
            f"Pool: {pool_name}\n"
            f"Reason: {reason}\n"
            f"Net P&L: ${net_pnl:.2f} over {cycles} cycles"
        )

    async def error(self, message: str) -> None:
        await self.send(f"<b>Error:</b> {message}")

    async def status(self, summary: dict) -> None:
        lines = ["<b>Status Update</b>"]
        for k, v in summary.items():
            lines.append(f"  {k}: {v}")
        await self.send("\n".join(lines))


def noop_notifier() -> "Notifier":
    """Return a notifier that does nothing (no bot token)."""
    return Notifier("", "")
