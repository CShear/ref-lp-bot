"""Reward harvesting for Hydrex oHYDX emissions.

Handles the full reward compounding loop:
1. Claim oHYDX rewards from gauge (or Merkl)
2. Exercise oHYDX → HYDX (costs 0.01 USDC per token)
3. Sell HYDX → USDC
4. Optionally buy kVCM with USDC (price support / compound)
"""

import asyncio
import time
from dataclasses import dataclass

from web3 import Web3

import structlog

from lpbot.chains import (
    ChainContracts,
    HYDREX_CONTRACTS,
    TOKENS,
    GAUGE_ABI,
    ERC20_ABI,
)
from lpbot.pool import _build_and_send_tx, ensure_approval
from lpbot.swap import get_token_balance

log = structlog.get_logger()

DEADLINE_SECONDS = 300


@dataclass
class RewardSnapshot:
    """Snapshot of reward state for tracking."""
    ohydx_earned: float  # oHYDX claimed
    hydx_received: float  # HYDX after exercising
    usdc_received: float  # USDC after selling HYDX
    kvcm_bought: float  # kVCM bought with USDC (if compounding)
    exercise_cost_usdc: float  # USDC spent to exercise oHYDX


def get_gauge_contract(chain: ChainContracts):
    """Get the kVCM/USDC gauge contract."""
    return chain.gauge(HYDREX_CONTRACTS["kvcm_usdc_gauge"])


async def check_earned_rewards(
    chain: ChainContracts,
    account: str,
) -> float:
    """Check pending oHYDX rewards from gauge."""
    gauge = get_gauge_contract(chain)
    acct = Web3.to_checksum_address(account)
    try:
        earned_raw = await asyncio.to_thread(
            lambda: gauge.functions.earned(acct).call()
        )
        earned = earned_raw / 10**18
        return earned
    except Exception as e:
        log.warning("check_earned_failed", error=str(e))
        return 0.0


async def deposit_to_gauge(
    chain: ChainContracts,
    token_id: int,
    account: str,
    private_key: str,
) -> None:
    """Deposit LP NFT into gauge to start earning oHYDX rewards.

    Must approve the gauge to transfer the NFT first.
    """
    gauge_addr = Web3.to_checksum_address(HYDREX_CONTRACTS["kvcm_usdc_gauge"])
    npm_addr = chain.npm.address
    acct = Web3.to_checksum_address(account)

    # Approve gauge to take the NFT (ERC721 approve)
    log.info("approving_gauge_for_nft", token_id=token_id, gauge=gauge_addr)
    approve_func = chain.npm.functions.approve(gauge_addr, token_id)
    await asyncio.to_thread(
        _build_and_send_tx, chain, account, private_key, approve_func
    )
    await asyncio.sleep(2)

    # Deposit into gauge
    gauge = get_gauge_contract(chain)
    log.info("depositing_to_gauge", token_id=token_id)
    deposit_func = gauge.functions.deposit(token_id)
    await asyncio.to_thread(
        _build_and_send_tx, chain, account, private_key, deposit_func
    )
    log.info("gauge_deposit_complete", token_id=token_id)


async def withdraw_from_gauge(
    chain: ChainContracts,
    token_id: int,
    account: str,
    private_key: str,
) -> None:
    """Withdraw LP NFT from gauge (stops earning, returns NFT)."""
    gauge = get_gauge_contract(chain)
    log.info("withdrawing_from_gauge", token_id=token_id)
    withdraw_func = gauge.functions.withdraw(token_id)
    await asyncio.to_thread(
        _build_and_send_tx, chain, account, private_key, withdraw_func
    )
    log.info("gauge_withdraw_complete", token_id=token_id)


async def claim_gauge_rewards(
    chain: ChainContracts,
    account: str,
    private_key: str,
) -> float:
    """Claim oHYDX rewards from gauge. Returns amount claimed."""
    ohydx_addr = TOKENS[chain.chain]["oHYDX"]["address"]

    # Check balance before
    before = await asyncio.to_thread(
        get_token_balance, chain, ohydx_addr, account
    )

    gauge = get_gauge_contract(chain)
    log.info("claiming_gauge_rewards")
    claim_func = gauge.functions.getReward()
    await asyncio.to_thread(
        _build_and_send_tx, chain, account, private_key, claim_func
    )
    await asyncio.sleep(2)

    # Check balance after
    after = await asyncio.to_thread(
        get_token_balance, chain, ohydx_addr, account
    )

    claimed = (after - before) / 10**18
    log.info("rewards_claimed", ohydx=round(claimed, 2))
    return claimed


async def exercise_ohydx(
    chain: ChainContracts,
    amount_ohydx: int,
    account: str,
    private_key: str,
) -> float:
    """Exercise oHYDX options → receive HYDX (costs 0.01 USDC per token).

    Returns HYDX received.
    """
    ohydx_addr = TOKENS[chain.chain]["oHYDX"]["address"]
    hydx_addr = TOKENS[chain.chain]["HYDX"]["address"]
    usdc_addr = TOKENS[chain.chain]["USDC"]["address"]
    usdc_decimals = TOKENS[chain.chain]["USDC"]["decimals"]

    if amount_ohydx <= 0:
        return 0.0

    # Calculate USDC needed: 0.01 USDC per oHYDX token
    ohydx_tokens = amount_ohydx / 10**18
    usdc_cost = int(ohydx_tokens * 0.01 * 10**usdc_decimals)

    # Check USDC balance
    usdc_bal = await asyncio.to_thread(
        get_token_balance, chain, usdc_addr, account
    )
    if usdc_bal < usdc_cost:
        log.warning(
            "insufficient_usdc_for_exercise",
            need=usdc_cost,
            have=usdc_bal,
        )
        # Scale down to what we can afford
        affordable_ohydx = int((usdc_bal / 10**usdc_decimals) / 0.01 * 10**18)
        if affordable_ohydx <= 0:
            return 0.0
        amount_ohydx = affordable_ohydx
        usdc_cost = int((amount_ohydx / 10**18) * 0.01 * 10**usdc_decimals)

    # Approve oHYDX contract to spend USDC (payment token)
    ensure_approval(
        chain, usdc_addr, ohydx_addr, usdc_cost, account, private_key
    )
    await asyncio.sleep(1)

    # Exercise: call exercise(uint256 amount, uint256 maxPaymentAmount, address recipient)
    # on the oHYDX (OptionTokenV4) contract
    # We need to build this call manually since we don't have the full ABI
    ohydx_contract = chain.w3.eth.contract(
        address=Web3.to_checksum_address(ohydx_addr),
        abi=[{
            "inputs": [
                {"name": "_amount", "type": "uint256"},
                {"name": "_maxPaymentAmount", "type": "uint256"},
                {"name": "_recipient", "type": "address"},
            ],
            "name": "exercise",
            "outputs": [
                {"name": "", "type": "uint256"},
                {"name": "", "type": "uint256"},
            ],
            "stateMutability": "nonpayable",
            "type": "function",
        }],
    )

    # Check HYDX balance before
    hydx_before = await asyncio.to_thread(
        get_token_balance, chain, hydx_addr, account
    )

    log.info(
        "exercising_ohydx",
        ohydx_amount=round(amount_ohydx / 10**18, 2),
        usdc_cost=round(usdc_cost / 10**usdc_decimals, 2),
    )

    exercise_func = ohydx_contract.functions.exercise(
        amount_ohydx,
        usdc_cost,
        Web3.to_checksum_address(account),
    )
    await asyncio.to_thread(
        _build_and_send_tx, chain, account, private_key, exercise_func
    )
    await asyncio.sleep(2)

    hydx_after = await asyncio.to_thread(
        get_token_balance, chain, hydx_addr, account
    )

    hydx_received = (hydx_after - hydx_before) / 10**18
    log.info("ohydx_exercised", hydx_received=round(hydx_received, 2))
    return hydx_received


async def sell_hydx_for_usdc(
    chain: ChainContracts,
    amount_hydx: int,
    account: str,
    private_key: str,
) -> float:
    """Sell HYDX → USDC via Algebra SwapRouter. Returns USDC received."""
    from lpbot.swap import swap_exact_input

    hydx_addr = TOKENS[chain.chain]["HYDX"]["address"]
    usdc_addr = TOKENS[chain.chain]["USDC"]["address"]
    usdc_decimals = TOKENS[chain.chain]["USDC"]["decimals"]

    if amount_hydx <= 0:
        return 0.0

    log.info("selling_hydx", amount=round(amount_hydx / 10**18, 2))

    usdc_received_raw = await asyncio.to_thread(
        swap_exact_input,
        chain,
        hydx_addr,
        usdc_addr,
        0,  # fee=0 for Algebra (ignored)
        amount_hydx,
        account,
        private_key,
    )

    usdc_received = usdc_received_raw / 10**usdc_decimals
    log.info("hydx_sold", usdc_received=round(usdc_received, 2))
    return usdc_received


async def buy_kvcm_with_usdc(
    chain: ChainContracts,
    usdc_amount: int,
    account: str,
    private_key: str,
) -> float:
    """Buy kVCM with USDC via Algebra SwapRouter. Returns kVCM received."""
    from lpbot.swap import swap_exact_input

    usdc_addr = TOKENS[chain.chain]["USDC"]["address"]
    kvcm_addr = TOKENS[chain.chain]["kVCM"]["address"]

    if usdc_amount <= 0:
        return 0.0

    log.info("buying_kvcm", usdc_amount=round(usdc_amount / 10**6, 2))

    kvcm_received_raw = await asyncio.to_thread(
        swap_exact_input,
        chain,
        usdc_addr,
        kvcm_addr,
        0,  # fee=0 for Algebra
        usdc_amount,
        account,
        private_key,
    )

    kvcm_received = kvcm_received_raw / 10**18
    log.info("kvcm_bought", kvcm=round(kvcm_received, 2))
    return kvcm_received


async def harvest_and_compound(
    chain: ChainContracts,
    account: str,
    private_key: str,
    compound_to_kvcm: bool = True,
    min_ohydx_to_harvest: float = 100.0,
) -> RewardSnapshot | None:
    """Full reward harvesting cycle: claim → exercise → sell → optionally buy kVCM.

    Returns a RewardSnapshot with all amounts, or None if nothing to harvest.
    """
    ohydx_addr = TOKENS[chain.chain]["oHYDX"]["address"]
    hydx_addr = TOKENS[chain.chain]["HYDX"]["address"]
    usdc_addr = TOKENS[chain.chain]["USDC"]["address"]

    # Check pending rewards
    earned = await check_earned_rewards(chain, account)
    if earned < min_ohydx_to_harvest:
        log.info("rewards_below_threshold", earned=round(earned, 2), min=min_ohydx_to_harvest)
        return None

    # Step 1: Claim oHYDX from gauge
    claimed = await claim_gauge_rewards(chain, account, private_key)
    if claimed < min_ohydx_to_harvest:
        return None
    await asyncio.sleep(2)

    # Step 2: Exercise oHYDX → HYDX
    ohydx_balance = await asyncio.to_thread(
        get_token_balance, chain, ohydx_addr, account
    )
    exercise_cost = (ohydx_balance / 10**18) * 0.01  # USDC cost

    hydx_received = await exercise_ohydx(
        chain, ohydx_balance, account, private_key
    )
    await asyncio.sleep(2)

    # Step 3: Sell HYDX → USDC
    hydx_balance = await asyncio.to_thread(
        get_token_balance, chain, hydx_addr, account
    )
    usdc_received = await sell_hydx_for_usdc(
        chain, hydx_balance, account, private_key
    )
    await asyncio.sleep(2)

    # Step 4: Optionally buy kVCM
    kvcm_bought = 0.0
    if compound_to_kvcm and usdc_received > 1.0:
        usdc_for_buy = int(usdc_received * 0.9 * 10**6)  # keep 10% buffer
        kvcm_bought = await buy_kvcm_with_usdc(
            chain, usdc_for_buy, account, private_key
        )

    snapshot = RewardSnapshot(
        ohydx_earned=claimed,
        hydx_received=hydx_received,
        usdc_received=usdc_received,
        kvcm_bought=kvcm_bought,
        exercise_cost_usdc=exercise_cost,
    )

    log.info(
        "harvest_complete",
        ohydx=round(claimed, 2),
        hydx=round(hydx_received, 2),
        usdc=round(usdc_received, 2),
        kvcm_bought=round(kvcm_bought, 2),
        exercise_cost=round(exercise_cost, 2),
    )

    return snapshot
