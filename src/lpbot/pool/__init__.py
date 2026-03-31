"""Position lifecycle — mint, remove, collect on Uniswap V3 NonfungiblePositionManager."""

from dataclasses import dataclass
from datetime import datetime, timezone
import time

from web3 import Web3

import structlog

from lpbot.chains import ALGEBRA_PROTOCOLS, ChainContracts, MAX_UINT128, order_tokens

log = structlog.get_logger()

DEADLINE_SECONDS = 300  # 5 minute deadline for all txs


@dataclass
class PositionInfo:
    """On-chain state of a Uniswap V3 / Algebra Integral position."""
    token_id: int
    token0: str
    token1: str
    fee: int | None  # None for Algebra (dynamic fee, not stored per-position)
    tick_lower: int
    tick_upper: int
    liquidity: int
    tokens_owed0: int
    tokens_owed1: int


def read_position(chain: ChainContracts, token_id: int) -> PositionInfo:
    """Read position state from the NFT position manager.

    Algebra Integral positions() returns 11 fields (no fee between token1 and tickLower).
    Uniswap V3 positions() returns 12 fields (has fee at index 4).
    """
    result = chain.npm.functions.positions(token_id).call()
    if chain.protocol in ALGEBRA_PROTOCOLS:
        # Algebra V2: nonce(0), operator(1), token0(2), token1(3), deployer(4),
        #             tickLower(5), tickUpper(6), liquidity(7), feeGrowth0(8),
        #             feeGrowth1(9), tokensOwed0(10), tokensOwed1(11)
        return PositionInfo(
            token_id=token_id,
            token0=result[2],
            token1=result[3],
            fee=None,
            tick_lower=result[5],
            tick_upper=result[6],
            liquidity=result[7],
            tokens_owed0=result[10],
            tokens_owed1=result[11],
        )
    else:
        # Uniswap V3: nonce(0), operator(1), token0(2), token1(3), fee(4),
        #             tickLower(5), tickUpper(6), liquidity(7), feeGrowth0(8),
        #             feeGrowth1(9), tokensOwed0(10), tokensOwed1(11)
        return PositionInfo(
            token_id=token_id,
            token0=result[2],
            token1=result[3],
            fee=result[4],
            tick_lower=result[5],
            tick_upper=result[6],
            liquidity=result[7],
            tokens_owed0=result[10],
            tokens_owed1=result[11],
        )


def get_pool_slot0(chain: ChainContracts, pool_address: str) -> dict:
    """Read current price/tick from pool.

    Algebra Integral pools use globalState() instead of slot0().
    Uniswap V3 and Aerodrome use slot0() (with raw fallback for ABI differences).
    """
    pool = chain.pool(pool_address)

    if chain.protocol in ALGEBRA_PROTOCOLS:
        # Algebra globalState returns: (sqrtPrice, tick, lastFee, pluginConfig, communityFee, unlocked)
        result = pool.functions.globalState().call()
        return {
            "sqrtPriceX96": result[0],
            "tick": result[1],
        }

    # Uniswap V3 / Aerodrome slot0
    try:
        result = pool.functions.slot0().call()
        return {
            "sqrtPriceX96": result[0],
            "tick": result[1],
        }
    except Exception:
        # Aerodrome has different slot0 return types — raw decode
        # slot0 selector: 0x3850c7bd
        raw = chain.w3.eth.call({
            "to": Web3.to_checksum_address(pool_address),
            "data": "0x3850c7bd",
        })
        # First 32 bytes = sqrtPriceX96, next 32 bytes = tick (int24, sign-extended)
        sqrt_price = int.from_bytes(raw[0:32], "big")
        tick_raw = int.from_bytes(raw[32:64], "big")
        # Convert to signed int24
        if tick_raw >= 2**255:
            tick_raw -= 2**256
        return {
            "sqrtPriceX96": sqrt_price,
            "tick": tick_raw,
        }


def get_pool_address(chain: ChainContracts, token0: str, token1: str, fee: int) -> str:
    """Look up pool address from factory.

    Algebra Integral uses poolByPair(token0, token1) — fee is ignored (one pool per pair).
    Uniswap V3 uses getPool(token0, token1, fee).
    """
    t0, t1 = order_tokens(token0, token1)
    if chain.protocol in ALGEBRA_PROTOCOLS:
        addr = chain.factory.functions.poolByPair(
            Web3.to_checksum_address(t0),
            Web3.to_checksum_address(t1),
        ).call()
    else:
        addr = chain.factory.functions.getPool(
            Web3.to_checksum_address(t0),
            Web3.to_checksum_address(t1),
            fee,
        ).call()
    if addr == "0x0000000000000000000000000000000000000000":
        raise ValueError(f"Pool not found: {t0}/{t1} fee={fee}")
    return addr


_nonce_cache: dict[str, int] = {}


def _build_and_send_tx(
    chain: ChainContracts,
    account: str,
    private_key: str,
    func,
    value: int = 0,
) -> dict:
    """Build, sign, send a transaction and wait for receipt."""
    w3 = chain.w3
    acct = Web3.to_checksum_address(account)

    # Use pending nonce and track locally to avoid collisions on fast chains
    chain_nonce = w3.eth.get_transaction_count(acct, "pending")
    cached = _nonce_cache.get(acct, 0)
    nonce = max(chain_nonce, cached)

    tx = func.build_transaction({
        "from": acct,
        "value": value,
        "nonce": nonce,
        "maxFeePerGas": w3.eth.gas_price * 2,
        "maxPriorityFeePerGas": w3.to_wei(0.001, "gwei"),
        "chainId": w3.eth.chain_id,
    })

    # Estimate gas with fallback to fixed limit (Base gas is ~0.001 gwei)
    try:
        gas_estimate = w3.eth.estimate_gas(tx)
        tx["gas"] = int(gas_estimate * 1.2)
    except Exception as e:
        log.warning("gas_estimate_failed", error=str(e))
        tx["gas"] = 600_000  # generous fixed limit, costs ~$0.001 on Base

    signed = w3.eth.account.sign_transaction(tx, private_key)
    tx_hash = w3.eth.send_raw_transaction(signed.raw_transaction)

    # Immediately bump cached nonce so next tx won't collide
    _nonce_cache[acct] = nonce + 1

    receipt = w3.eth.wait_for_transaction_receipt(tx_hash, timeout=120)

    if receipt["status"] != 1:
        raise RuntimeError(f"Transaction reverted: {tx_hash.hex()}")

    log.info("tx_confirmed", hash=tx_hash.hex(), gas_used=receipt["gasUsed"], nonce=nonce)
    return receipt


def ensure_approval(
    chain: ChainContracts,
    token_address: str,
    spender: str,
    amount: int,
    account: str,
    private_key: str,
) -> None:
    """Approve token spending if current allowance is insufficient."""
    token = chain.erc20(token_address)
    acct = Web3.to_checksum_address(account)
    spender = Web3.to_checksum_address(spender)

    current = token.functions.allowance(acct, spender).call()
    if current >= amount:
        return

    log.info("approving_token", token=token_address, spender=spender)
    func = token.functions.approve(spender, 2**256 - 1)  # max approve
    _build_and_send_tx(chain, account, private_key, func)


def mint_position(
    chain: ChainContracts,
    token0: str,
    token1: str,
    fee: int,
    tick_lower: int,
    tick_upper: int,
    amount0: int,
    amount1: int,
    account: str,
    private_key: str,
) -> tuple[int, int, int, int]:
    """Mint a new concentrated liquidity position.

    Returns (token_id, liquidity, amount0_deposited, amount1_deposited).
    """
    t0, t1 = order_tokens(token0, token1)
    # Ensure amounts match token order
    if Web3.to_checksum_address(token0).lower() != t0.lower():
        amount0, amount1 = amount1, amount0

    npm_addr = chain.npm.address
    ensure_approval(chain, t0, npm_addr, amount0, account, private_key)
    ensure_approval(chain, t1, npm_addr, amount1, account, private_key)

    # Set mins to 0 — NPM only takes what it needs from the offered amounts.
    # The exact ratio is determined by the pool price at execution time.
    amount0_min = 0
    amount1_min = 0
    deadline = int(time.time()) + DEADLINE_SECONDS

    if chain.protocol in ALGEBRA_PROTOCOLS:
        # Algebra V2 mint: includes deployer address (0x0 = default)
        # Selector: 0xfe3f3be7
        params = (
            Web3.to_checksum_address(t0),
            Web3.to_checksum_address(t1),
            Web3.to_checksum_address("0x0000000000000000000000000000000000000000"),
            tick_lower,
            tick_upper,
            amount0,
            amount1,
            amount0_min,
            amount1_min,
            Web3.to_checksum_address(account),
            deadline,
        )
    else:
        # Uniswap V3 mint params: includes fee field
        params = (
            Web3.to_checksum_address(t0),
            Web3.to_checksum_address(t1),
            fee,
            tick_lower,
            tick_upper,
            amount0,
            amount1,
            amount0_min,
            amount1_min,
            Web3.to_checksum_address(account),
            deadline,
        )

    log.info(
        "minting_position",
        token0=t0,
        token1=t1,
        fee=fee,
        tick_lower=tick_lower,
        tick_upper=tick_upper,
        amount0=amount0,
        amount1=amount1,
    )

    func = chain.npm.functions.mint(params)
    receipt = _build_and_send_tx(chain, account, private_key, func)

    # Parse the tokenId from the logs (Transfer event from NPM)
    # ERC721 Transfer: Transfer(address from, address to, uint256 tokenId)
    # Signature: 0xddf252ad...
    ERC721_TRANSFER_SIG = "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"

    token_id = None
    for event_log in receipt.get("logs", []):
        topics = event_log.get("topics", [])
        addr = event_log.get("address", "")

        # Log all NPM events for debugging
        if hasattr(addr, "lower") and addr.lower() == npm_addr.lower():
            topic_strs = []
            for t in topics:
                if hasattr(t, "hex"):
                    topic_strs.append(t.hex())
                else:
                    topic_strs.append(str(t))
            log.debug("npm_event", topics=topic_strs, data_len=len(event_log.get("data", b"")))

        # Match ERC721 Transfer: 4 topics, from NPM address
        if (
            hasattr(addr, "lower") and addr.lower() == npm_addr.lower()
            and len(topics) == 4
        ):
            # Verify it's a Transfer event by checking topic0
            topic0 = topics[0].hex() if hasattr(topics[0], "hex") else str(topics[0])
            if not topic0.startswith("0x"):
                topic0 = "0x" + topic0
            if topic0.lower() == ERC721_TRANSFER_SIG.lower():
                raw = topics[3]
                if hasattr(raw, "hex"):
                    token_id = int(raw.hex(), 16)
                elif isinstance(raw, (bytes, bytearray)):
                    token_id = int.from_bytes(raw, "big")
                elif isinstance(raw, str):
                    token_id = int(raw, 16) if raw.startswith("0x") else int(raw)
                elif isinstance(raw, int):
                    token_id = raw
                log.info("parsed_token_id", token_id=token_id, raw_type=type(raw).__name__)
                break

    if token_id is None:
        # Fallback: try IncreaseLiquidity event (2 topics: sig + tokenId)
        INCREASE_LIQ_SIG = "0x3067048beee31b25b2f1681f88dac838c8bba36af25bfb2b7cf7473a5847e35f"
        for event_log in receipt.get("logs", []):
            topics = event_log.get("topics", [])
            addr = event_log.get("address", "")
            if (
                hasattr(addr, "lower") and addr.lower() == npm_addr.lower()
                and len(topics) >= 2
            ):
                topic0 = topics[0].hex() if hasattr(topics[0], "hex") else str(topics[0])
                if not topic0.startswith("0x"):
                    topic0 = "0x" + topic0
                if topic0.lower() == INCREASE_LIQ_SIG.lower():
                    raw = topics[1]
                    if hasattr(raw, "hex"):
                        token_id = int(raw.hex(), 16)
                    elif isinstance(raw, int):
                        token_id = raw
                    log.info("parsed_token_id_from_increase_liq", token_id=token_id)
                    break

    if token_id is None:
        # Last resort: log all events for debugging
        for i, event_log in enumerate(receipt.get("logs", [])):
            topics = event_log.get("topics", [])
            log.error(
                "unparsed_log",
                idx=i,
                address=str(event_log.get("address", "")),
                num_topics=len(topics),
                topic_types=[type(t).__name__ for t in topics],
            )
        raise RuntimeError("Could not parse token_id from mint receipt")

    log.info(
        "position_minted",
        token_id=token_id,
        tick_lower=tick_lower,
        tick_upper=tick_upper,
    )

    # Skip read_position here — the RPC may return stale data right after mint.
    # The caller has all the info it needs from the token_id.
    return token_id, 0, amount0, amount1


def remove_liquidity(
    chain: ChainContracts,
    token_id: int,
    account: str,
    private_key: str,
) -> tuple[int, int]:
    """Remove all liquidity and collect all tokens from a position.

    Returns (amount0_collected, amount1_collected).
    """
    pos = read_position(chain, token_id)

    if pos.liquidity > 0:
        # Step 1: decreaseLiquidity — converts liquidity to owed tokens
        deadline = int(time.time()) + DEADLINE_SECONDS
        params = (token_id, pos.liquidity, 0, 0, deadline)

        log.info("removing_liquidity", token_id=token_id, liquidity=pos.liquidity)
        func = chain.npm.functions.decreaseLiquidity(params)
        _build_and_send_tx(chain, account, private_key, func)

    # Step 2: collect — withdraw all owed tokens (liquidity + fees)
    acct = Web3.to_checksum_address(account)
    params = (token_id, acct, MAX_UINT128, MAX_UINT128)

    log.info("collecting_tokens", token_id=token_id)
    func = chain.npm.functions.collect(params)
    receipt = _build_and_send_tx(chain, account, private_key, func)

    # Parse collected amounts from the Collect event
    # Collect(uint256 indexed tokenId, address recipient, uint256 amount0, uint256 amount1)
    # 2 topics: [event_sig, tokenId]. Data: (address, uint256, uint256) = 96 bytes
    COLLECT_SIG = "0x40d0efd1a53d60ecbf40971b9daf7dc90178c3aadc7aab1765632738fa8b8f01"
    amount0_collected = 0
    amount1_collected = 0
    for event_log in receipt.get("logs", []):
        addr = event_log.get("address", "")
        topics = event_log.get("topics", [])
        if not (hasattr(addr, "lower") and addr.lower() == chain.npm.address.lower()):
            continue
        if len(topics) < 2:
            continue

        # Check event signature
        topic0 = topics[0].hex() if hasattr(topics[0], "hex") else str(topics[0])
        if not topic0.startswith("0x"):
            topic0 = "0x" + topic0

        data = event_log.get("data", b"")
        if isinstance(data, str):
            data = bytes.fromhex(data[2:] if data.startswith("0x") else data)
        elif hasattr(data, "hex"):
            data = bytes(data)

        # Collect event: 2 topics, data = (address, uint256, uint256) = 96 bytes
        if len(topics) == 2 and len(data) >= 96:
            # Skip first 32 bytes (recipient address), then amount0 and amount1
            amount0_collected = int.from_bytes(data[32:64], "big")
            amount1_collected = int.from_bytes(data[64:96], "big")
            log.info("collect_parsed", amount0=amount0_collected, amount1=amount1_collected)
            break

    log.info(
        "liquidity_removed",
        token_id=token_id,
        amount0=amount0_collected,
        amount1=amount1_collected,
    )

    return amount0_collected, amount1_collected


def burn_position(
    chain: ChainContracts,
    token_id: int,
    account: str,
    private_key: str,
) -> None:
    """Burn an empty position NFT (liquidity and tokens must be 0)."""
    log.info("burning_nft", token_id=token_id)
    func = chain.npm.functions.burn(token_id)
    _build_and_send_tx(chain, account, private_key, func)
