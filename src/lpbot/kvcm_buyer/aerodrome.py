"""Aerodrome V2 swap for kVCM/USDC pool on Base."""

import time

import structlog
from web3 import Web3

from lpbot.chains import ChainContracts
from lpbot.pool import ensure_approval, _build_and_send_tx

from .config import KVCM_TOKEN, USDC_TOKEN

log = structlog.get_logger()

# Aerodrome V2 Router on Base
AERO_ROUTER = "0xcF77a3Ba9A5CA399B7c97c74d54e5b1Beb874E43"
AERO_FACTORY = "0x420DD381b31aEf6683db6B902084cB0FFECe40Da"

ROUTER_ABI = [{
    "inputs": [
        {"name": "amountIn", "type": "uint256"},
        {"name": "amountOutMin", "type": "uint256"},
        {"components": [
            {"name": "from", "type": "address"},
            {"name": "to", "type": "address"},
            {"name": "stable", "type": "bool"},
            {"name": "factory", "type": "address"},
        ], "name": "routes", "type": "tuple[]"},
        {"name": "to", "type": "address"},
        {"name": "deadline", "type": "uint256"},
    ],
    "name": "swapExactTokensForTokens",
    "outputs": [{"name": "amounts", "type": "uint256[]"}],
    "stateMutability": "nonpayable",
    "type": "function",
}]


def swap_aerodrome_v2(
    chain: ChainContracts,
    amount_in: int,
    account: str,
    private_key: str,
) -> int:
    """Swap USDC → kVCM via Aerodrome V2 router.

    Returns amount of kVCM received (raw, 18 decimals).
    """
    w3 = chain.w3
    router_addr = Web3.to_checksum_address(AERO_ROUTER)

    # Ensure USDC approved for Aerodrome router
    ensure_approval(chain, USDC_TOKEN, AERO_ROUTER, amount_in, account, private_key)

    router = w3.eth.contract(address=router_addr, abi=ROUTER_ABI)

    route = [(
        Web3.to_checksum_address(USDC_TOKEN),
        Web3.to_checksum_address(KVCM_TOKEN),
        False,  # not stable
        Web3.to_checksum_address(AERO_FACTORY),
    )]
    deadline = int(time.time()) + 300

    log.info(
        "swapping",
        token_in=USDC_TOKEN,
        token_out=KVCM_TOKEN,
        amount_in=amount_in,
        protocol="aerodrome_v2",
    )

    func = router.functions.swapExactTokensForTokens(
        amount_in, 0, route, Web3.to_checksum_address(account), deadline
    )

    # Static call to get expected output
    amounts = func.call({"from": account})
    expected_out = amounts[-1]

    # Execute
    receipt = _build_and_send_tx(chain, account, private_key, func)

    log.info("swap_complete", amount_out=expected_out, protocol="aerodrome_v2")
    return expected_out
