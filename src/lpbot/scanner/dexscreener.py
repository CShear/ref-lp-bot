"""Pool discovery via DexScreener API (free, no API key).

Strategy: two-pass approach:
1. Query all pairs for major stablecoins on each chain via token-pairs endpoint
2. Supplement with search endpoint queries for popular tokens to catch pools
   that don't appear in the stablecoin pair list

This gives us CLMM pools where one side is a stable — ideal for market making.
"""

from dataclasses import dataclass, field

import httpx
import structlog

log = structlog.get_logger()

BASE_URL = "https://api.dexscreener.com"

# Stablecoin addresses per chain — we scan all pairs for these
STABLECOINS: dict[str, list[dict[str, str]]] = {
    "base": [
        {"symbol": "USDC", "address": "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913"},
    ],
    "arbitrum": [
        {"symbol": "USDC", "address": "0xaf88d065e77c8cC2239327C5EDb3A432268e5831"},
        {"symbol": "USDT", "address": "0xFd086bC7CD5C481DCC9C85ebE478A1C0b69FCbb9"},
    ],
    "polygon": [
        {"symbol": "USDC", "address": "0x3c499c542cEF5E3811e1192ce70d8cC03d5c3359"},
        {"symbol": "USDT", "address": "0xc2132D05D31c914a87C6611C10748AEb04B58e8F"},
    ],
}

# Protocols that use concentrated liquidity (tick-based positions)
CLMM_DEXES = {
    "aerodrome",  # Aerodrome SlipStream (CL variant)
    "uniswap",    # Uniswap V3/V4
    "camelot",    # Camelot V3 (Algebra)
    "quickswap",  # QuickSwap V3 (Algebra)
    "algebra",    # Generic Algebra
    "pancakeswap",  # PancakeSwap V3
}

# Skip stable/stable pairs — no volatile token to earn spread on
STABLECOIN_SYMBOLS = {"USDC", "USDbC", "USDT", "USDT0", "DAI", "BUSD", "TUSD", "FRAX", "LUSD", "crvUSD"}

# Only trade these volatile tokens — standard ERC20s we've verified
WHITELISTED_VOLATILE = {"cbBTC", "WETH", "AERO", "DEGEN", "BRETT", "VIRTUAL", "SOL"}

# Search queries to find additional pools via the search endpoint.
# These are popular tokens that likely have CLMM pools with stables.
SEARCH_QUERIES: dict[str, list[str]] = {
    "base": ["WETH USDC base", "cbBTC USDC base", "AERO USDC base", "DEGEN USDC base",
             "BRETT USDC base", "VIRTUAL USDC base"],
    "arbitrum": ["WETH USDC arbitrum", "ARB USDC arbitrum", "GMX USDC arbitrum",
                 "PENDLE USDC arbitrum", "RDNT USDC arbitrum"],
    "polygon": ["WMATIC USDC polygon", "WETH USDC polygon", "AAVE USDC polygon",
                "LINK USDC polygon"],
}


@dataclass
class PoolData:
    address: str
    chain: str
    protocol: str
    url: str
    token0_address: str
    token0_symbol: str
    token1_address: str
    token1_symbol: str
    price_usd: float
    volume_24h: float
    volume_6h: float
    volume_1h: float
    tvl: float
    txns_24h: int
    txns_buys_24h: int
    txns_sells_24h: int
    price_change_24h: float
    fee_tier: float | None = None  # actual fee as fraction (0.003 = 0.3%), None if unknown
    labels: list[str] = field(default_factory=list)

    @property
    def vol_tvl_ratio(self) -> float:
        return self.volume_24h / self.tvl if self.tvl > 0 else 0

    @property
    def is_stable_pair(self) -> bool:
        return (self.token0_symbol in STABLECOIN_SYMBOLS
                and self.token1_symbol in STABLECOIN_SYMBOLS)

    @property
    def volatile_symbol(self) -> str:
        """The non-stable token symbol."""
        if self.token0_symbol in STABLECOIN_SYMBOLS:
            return self.token1_symbol
        return self.token0_symbol

    @property
    def pair_name(self) -> str:
        return f"{self.token0_symbol}/{self.token1_symbol}"


def _parse_fee_tier(pair: dict) -> float | None:
    """Try to extract fee tier from DexScreener pair data.

    Returns fee as a fraction (e.g., 0.003 for 0.3%) or None if unknown.
    """
    # Some pairs have explicit fee info in the data
    fee_tier = pair.get("feeTier")
    if fee_tier is not None:
        try:
            val = float(fee_tier)
            # DexScreener may report as bps (30) or fraction (0.003)
            if val > 1:
                return val / 10000  # bps -> fraction
            return val
        except (ValueError, TypeError):
            pass

    # Try parsing from pair attributes (some aggregators embed fee info)
    attrs = pair.get("attributes", {})
    if isinstance(attrs, dict):
        for key in ("fee", "feeTier", "fee_tier"):
            val = attrs.get(key)
            if val is not None:
                try:
                    v = float(val)
                    return v / 10000 if v > 1 else v
                except (ValueError, TypeError):
                    pass

    return None


def _is_clmm(pair: dict) -> bool:
    """Check if a pair is on a concentrated liquidity DEX."""
    dex = pair.get("dexId", "").lower()
    labels = pair.get("labels", [])
    # Some DEXs have both V2 and V3 — check labels for 'v3' or 'v4'
    if dex in ("uniswap", "pancakeswap"):
        return any(l in ("v3", "v4") for l in labels)
    return any(c in dex for c in CLMM_DEXES)


def _parse_pair(pair: dict, chain: str) -> PoolData | None:
    """Parse a DexScreener pair into our PoolData."""
    try:
        volume = pair.get("volume", {})
        txns = pair.get("txns", {}).get("h24", {})
        buys = int(txns.get("buys", 0) or 0)
        sells = int(txns.get("sells", 0) or 0)

        return PoolData(
            address=pair["pairAddress"],
            chain=chain,
            protocol=pair.get("dexId", "unknown"),
            url=pair.get("url", ""),
            token0_address=pair["baseToken"]["address"],
            token0_symbol=pair["baseToken"]["symbol"],
            token1_address=pair["quoteToken"]["address"],
            token1_symbol=pair["quoteToken"]["symbol"],
            price_usd=float(pair.get("priceUsd", 0) or 0),
            volume_24h=float(volume.get("h24", 0) or 0),
            volume_6h=float(volume.get("h6", 0) or 0),
            volume_1h=float(volume.get("h1", 0) or 0),
            tvl=float(pair.get("liquidity", {}).get("usd", 0) or 0),
            txns_24h=buys + sells,
            txns_buys_24h=buys,
            txns_sells_24h=sells,
            price_change_24h=float(pair.get("priceChange", {}).get("h24", 0) or 0),
            fee_tier=_parse_fee_tier(pair),
            labels=pair.get("labels", []),
        )
    except (KeyError, TypeError, ValueError) as e:
        log.debug("parse_pair_failed", error=str(e), pair_address=pair.get("pairAddress"))
        return None


def _has_stablecoin(pool: PoolData) -> bool:
    """Check if at least one side of the pair is a stablecoin."""
    return (pool.token0_symbol in STABLECOIN_SYMBOLS
            or pool.token1_symbol in STABLECOIN_SYMBOLS)


# Protocols the bot can deploy to — Aerodrome NPM has a different mint interface
# (tickSpacing instead of fee, extra sqrtPriceX96 param) so it's not supported yet
SUPPORTED_PROTOCOLS = {"uniswap"}


def _apply_filters(
    pool: PoolData,
    min_volume_24h: float,
    min_tvl: float,
    max_tvl: float,
) -> bool:
    """Return True if pool passes all filters."""
    if pool.is_stable_pair:
        return False
    if not _has_stablecoin(pool):
        return False  # we want one side to be stable for clean P&L
    if pool.protocol not in SUPPORTED_PROTOCOLS:
        return False  # can only deploy to DEXes we have contracts for
    if pool.volatile_symbol not in WHITELISTED_VOLATILE:
        return False  # only trade verified standard ERC20s
    if pool.volume_24h < min_volume_24h:
        return False
    if pool.tvl < min_tvl or pool.tvl > max_tvl:
        return False
    return True


async def _fetch_token_pairs(
    client: httpx.AsyncClient,
    chain: str,
    token_address: str,
    label: str,
) -> list[dict]:
    """Fetch pairs for a token on a chain."""
    url = f"{BASE_URL}/token-pairs/v1/{chain}/{token_address}"
    log.info("fetching_token_pairs", chain=chain, label=label)
    try:
        resp = await client.get(url)
        resp.raise_for_status()
        data = resp.json()
        return data if isinstance(data, list) else data.get("pairs", [])
    except Exception as e:
        log.error("fetch_failed", chain=chain, label=label, error=str(e))
        return []


async def _search_pairs(
    client: httpx.AsyncClient,
    query: str,
) -> list[dict]:
    """Search for pairs via DexScreener search endpoint."""
    url = f"{BASE_URL}/latest/dex/search"
    log.debug("searching", query=query)
    try:
        resp = await client.get(url, params={"q": query})
        resp.raise_for_status()
        data = resp.json()
        return data.get("pairs", [])
    except Exception as e:
        log.error("search_failed", query=query, error=str(e))
        return []


async def scan_chain(
    chain: str,
    min_volume_24h: float = 5_000,
    min_tvl: float = 10_000,
    max_tvl: float = 5_000_000,
) -> list[PoolData]:
    """Scan a chain for CLMM pools paired with stablecoins.

    Uses two approaches:
    1. token-pairs endpoint for each configured stablecoin
    2. search endpoint with popular token queries

    Returns pools sorted by volume descending.
    """
    stables = STABLECOINS.get(chain, [])
    if not stables:
        log.warning("no_stablecoins_configured", chain=chain)
        return []

    all_pools: dict[str, PoolData] = {}  # dedupe by address

    async with httpx.AsyncClient(timeout=30) as client:
        # Pass 1: token-pairs for each stablecoin
        for stable in stables:
            pairs = await _fetch_token_pairs(
                client, chain, stable["address"], stable["symbol"]
            )
            for pair in pairs:
                if pair.get("chainId") != chain:
                    continue
                if not _is_clmm(pair):
                    continue
                pool = _parse_pair(pair, chain)
                if pool and _apply_filters(pool, min_volume_24h, min_tvl, max_tvl):
                    existing = all_pools.get(pool.address)
                    if existing is None or pool.volume_24h > existing.volume_24h:
                        all_pools[pool.address] = pool

        # Pass 2: search queries for popular tokens
        queries = SEARCH_QUERIES.get(chain, [])
        for query in queries:
            pairs = await _search_pairs(client, query)
            for pair in pairs:
                if pair.get("chainId") != chain:
                    continue
                if not _is_clmm(pair):
                    continue
                pool = _parse_pair(pair, chain)
                if pool and _apply_filters(pool, min_volume_24h, min_tvl, max_tvl):
                    existing = all_pools.get(pool.address)
                    if existing is None or pool.volume_24h > existing.volume_24h:
                        all_pools[pool.address] = pool

    pools = sorted(all_pools.values(), key=lambda p: p.volume_24h, reverse=True)
    log.info("scan_complete", chain=chain, pools_found=len(pools))
    return pools


async def scan_all_chains(
    chains: list[str] | None = None,
    min_volume_24h: float = 5_000,
    min_tvl: float = 10_000,
    max_tvl: float = 5_000_000,
) -> list[PoolData]:
    """Scan multiple chains and return all pools sorted by volume."""
    if chains is None:
        chains = list(STABLECOINS.keys())

    all_pools = []
    for chain in chains:
        pools = await scan_chain(chain, min_volume_24h, min_tvl, max_tvl)
        all_pools.extend(pools)

    all_pools.sort(key=lambda p: p.volume_24h, reverse=True)
    log.info("multi_chain_scan_complete", total_pools=len(all_pools))
    return all_pools
