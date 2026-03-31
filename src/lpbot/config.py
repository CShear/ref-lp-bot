"""Configuration via environment variables."""

from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    # RPC endpoints
    base_rpc_url: str = "https://mainnet.base.org"
    arbitrum_rpc_url: str = "https://arb1.arbitrum.io/rpc"
    polygon_rpc_url: str = "https://polygon-rpc.com"

    # Wallet
    private_key: str = ""

    # 1inch API
    oneinch_api_key: str = ""

    # Telegram
    telegram_bot_token: str = ""
    telegram_chat_id: str = ""

    # Database
    db_path: str = "data/lpbot.db"

    # Mode
    paper_trade: bool = True  # start in paper mode by default

    model_config = {"env_file": ".env", "env_prefix": ""}
