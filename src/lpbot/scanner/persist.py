"""Persist scan results to the database for historical tracking."""

import aiosqlite
import structlog

from lpbot.scanner.scorer import ScoredPool

log = structlog.get_logger()


async def save_scan_results(db: aiosqlite.Connection, scored: list[ScoredPool]) -> int:
    """Save scored pools to the database. Returns number saved."""
    saved = 0
    for s in scored:
        p = s.pool
        # Upsert pool
        await db.execute(
            """INSERT INTO pools (address, chain, protocol, token0_address, token0_symbol,
               token1_address, token1_symbol, fee_tier)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(address, chain) DO UPDATE SET
               protocol=excluded.protocol, fee_tier=excluded.fee_tier""",
            (p.address, p.chain, p.protocol, p.token0_address, p.token0_symbol,
             p.token1_address, p.token1_symbol, 0.003),
        )
        # Get pool id
        cursor = await db.execute(
            "SELECT id FROM pools WHERE address = ? AND chain = ?",
            (p.address, p.chain),
        )
        row = await cursor.fetchone()
        pool_id = row[0]

        # Insert score snapshot
        await db.execute(
            """INSERT INTO pool_scores
               (pool_id, volume_24h, volume_7d, tvl, spread_bps, fee_tier, score)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (pool_id, p.volume_24h, p.volume_24h * 7, p.tvl,
             s.vol_tvl_ratio * 100, 0.003, s.score),
        )
        saved += 1

    await db.commit()
    log.info("scan_results_saved", count=saved)
    return saved
