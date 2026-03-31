"""Database schema and connection management for LP bot."""

import aiosqlite
import structlog

log = structlog.get_logger()

SCHEMA = """
CREATE TABLE IF NOT EXISTS pools (
    id INTEGER PRIMARY KEY,
    address TEXT NOT NULL,
    chain TEXT NOT NULL,
    protocol TEXT NOT NULL,
    token0_address TEXT NOT NULL,
    token0_symbol TEXT NOT NULL,
    token1_address TEXT NOT NULL,
    token1_symbol TEXT NOT NULL,
    fee_tier REAL,
    first_seen_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(address, chain)
);

CREATE TABLE IF NOT EXISTS pool_scores (
    id INTEGER PRIMARY KEY,
    pool_id INTEGER REFERENCES pools(id),
    scanned_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    volume_24h REAL,
    volume_7d REAL,
    tvl REAL,
    spread_bps REAL,
    fee_tier REAL,
    score REAL,
    deployed INTEGER DEFAULT 0
);

CREATE TABLE IF NOT EXISTS positions (
    id INTEGER PRIMARY KEY,
    pool_id INTEGER REFERENCES pools(id),
    nft_token_id INTEGER,
    deployed_usd REAL NOT NULL,
    lower_tick INTEGER NOT NULL,
    upper_tick INTEGER NOT NULL,
    token0_deposited REAL,
    token1_deposited REAL,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    closed_at TIMESTAMP,
    close_reason TEXT,
    paper_trade INTEGER DEFAULT 0
);

CREATE TABLE IF NOT EXISTS cycles (
    id INTEGER PRIMARY KEY,
    position_id INTEGER REFERENCES positions(id),
    timestamp TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    trigger_reason TEXT,
    -- Remove step
    removed_token0 REAL,
    removed_token1 REAL,
    -- Swap step
    swap_from_token TEXT,
    swap_amount REAL,
    swap_received REAL,
    swap_route TEXT,
    -- Re-add step
    added_token0 REAL,
    added_token1 REAL,
    new_lower_tick INTEGER,
    new_upper_tick INTEGER,
    -- Costs
    gas_cost_usd REAL,
    swap_fee_usd REAL,
    -- Net
    fees_earned_usd REAL,
    net_pnl_usd REAL,
    -- Paper trading
    paper_trade INTEGER DEFAULT 0
);

CREATE TABLE IF NOT EXISTS daily_summary (
    id INTEGER PRIMARY KEY,
    pool_id INTEGER REFERENCES pools(id),
    date TEXT NOT NULL,
    cycles_count INTEGER,
    total_fees_usd REAL,
    total_gas_usd REAL,
    total_swap_fees_usd REAL,
    net_pnl_usd REAL,
    UNIQUE(pool_id, date)
);
"""


MIGRATIONS = [
    # Add nav_usd column to cycles for on-chain NAV tracking
    "ALTER TABLE cycles ADD COLUMN nav_usd REAL",
]


async def get_db(db_path: str = "data/lpbot.db") -> aiosqlite.Connection:
    db = await aiosqlite.connect(db_path)
    db.row_factory = aiosqlite.Row
    await db.executescript(SCHEMA)
    for migration in MIGRATIONS:
        try:
            await db.execute(migration)
        except Exception:
            pass  # column already exists
    await db.commit()
    log.info("database_ready", path=db_path)
    return db
