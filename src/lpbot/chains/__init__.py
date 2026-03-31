"""Chain configuration, Web3 providers, and contract ABIs for Uniswap V3 and Algebra Integral on Base."""

import time
from dataclasses import dataclass
from functools import lru_cache

import requests.adapters
from urllib3.util.retry import Retry
from web3 import Web3
from web3.middleware import ExtraDataToPOAMiddleware

import structlog

log = structlog.get_logger()

# ---------------------------------------------------------------------------
# Token addresses
# ---------------------------------------------------------------------------

TOKENS: dict[str, dict[str, dict[str, str | int]]] = {
    "base": {
        "USDC": {
            "address": "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913",
            "decimals": 6,
        },
        "cbBTC": {
            "address": "0xcbB7C0000aB88B473b1f5aFd9ef808440eed33Bf",
            "decimals": 8,
        },
        "WETH": {
            "address": "0x4200000000000000000000000000000000000006",
            "decimals": 18,
        },
        "AERO": {
            "address": "0x940181a94A35A4569E4529A3CDfB74e38FD98631",
            "decimals": 18,
        },
        "DEGEN": {
            "address": "0x4ed4E862860beD51a9570b96d89aF5E1B0Efefed",
            "decimals": 18,
        },
        "BRETT": {
            "address": "0x532f27101965dd16442E59d40670FaF5eBB142E4",
            "decimals": 18,
        },
        "VIRTUAL": {
            "address": "0x0b3e328455c4059EEb9e3f84b5543F74E24e7E1b",
            "decimals": 18,
        },
        "SOL": {
            "address": "0x1C61629598e4a901136a81BC138E5828dc150d67",
            "decimals": 18,
        },
        "kVCM": {
            "address": "0x00fBAC94Fec8D4089d3fe979F39454F48c71A65d",
            "decimals": 18,
        },
        "HYDX": {
            "address": "0x00000e7efa313F4E11Bfff432471eD9423AC6B30",
            "decimals": 18,
        },
        "oHYDX": {
            "address": "0xA1136031150E50B015b41f1ca6B2e99e49D8cB78",
            "decimals": 18,
        },
    },
}

# ---------------------------------------------------------------------------
# DEX contract addresses per chain — all use Uniswap V3 compatible ABIs
# ---------------------------------------------------------------------------

# Aerodrome SlipStream is a Uni V3 fork with same NPM/factory/pool interface
DEX_CONTRACTS: dict[str, dict[str, dict[str, str]]] = {
    "base": {
        "uniswap": {
            "factory": "0x33128a8fC17869897dcE68Ed026d694621f6FDfD",
            "npm": "0x03a520b32C04BF3bEEf7BEb72E919cf822Ed34f1",
            "swap_router": "0x2626664c2603336E57B271c5C0b26F421741e481",
        },
        "aerodrome": {
            "factory": "0x5e7BB104d84c7CB9B682AaC2F3d509f5F406809A",
            "npm": "0x827922686190790b37229fd06084350E74485b72",
            "swap_router": "0xBE6D8f0d05cC4be24d5167a3eF062215bE6D18a5",
        },
        "hydrex": {
            "factory": "0x36077D39cdC65E1e3FB65810430E5b2c4D5fA29E",
            "npm": "0xC63E9672f8e93234C73cE954a1d1292e4103Ab86",
            "swap_router": "0x6f4bE24d7dC93b6ffcBAb3Fd0747c5817Cea3F9e",
        },
    },
}

# Hydrex-specific contract addresses (Algebra Integral + ve(3,3))
HYDREX_CONTRACTS: dict[str, str] = {
    "voter": "0xc69e3ef39e3ffbce2a1c570f8d3adf76909ef17b",
    "kvcm_usdc_pool": "0xEf96Ec76eEB36584FC4922e9fA268e0780170f33",
    "kvcm_usdc_gauge": "0xdc470dc0b3247058ea4605dba6e48a9b2a083971",
    "ohydx": "0xA1136031150E50B015b41f1ca6B2e99e49D8cB78",
    "hydx": "0x00000e7efa313F4E11Bfff432471eD9423AC6B30",
    "merkl_distributor": "0x3Ef3D8bA38EBe18DB133cEc108f4D14CE00Dd9Ae",
    "hydrex_reward_distributer": "0x8604d646df5A15074876fc2825CfeE306473dD45",
    "farming_center": "0xB781A7afCf46dEC1Fa16a722eFD25433D1B9F261",
    "eternal_farming": "0xdFEB2C88C32311792665b8626093193b959138D3",
    "hydrex_router": "0x599bfa1039c9e22603f15642b711d56be62071f4",
}

# Legacy alias — default DEX for each chain
UNISWAP_V3: dict[str, dict[str, str]] = {
    chain: dexes["uniswap"] for chain, dexes in DEX_CONTRACTS.items()
}

# Protocols the bot can deploy to
SUPPORTED_PROTOCOLS: set[str] = {"uniswap", "hydrex"}

# Protocols that use Algebra Integral (no fee in mint, globalState instead of slot0)
ALGEBRA_PROTOCOLS: set[str] = {"hydrex"}

# ---------------------------------------------------------------------------
# Fee tier → tick spacing mapping
# ---------------------------------------------------------------------------

FEE_TICK_SPACING: dict[int, int] = {
    100: 1,      # 0.01%
    500: 10,     # 0.05%
    3000: 60,    # 0.30%
    10000: 200,  # 1.00%
}

# ---------------------------------------------------------------------------
# Minimal ABIs — only the functions we actually call
# ---------------------------------------------------------------------------

ERC20_ABI = [
    {
        "inputs": [{"name": "spender", "type": "address"}, {"name": "amount", "type": "uint256"}],
        "name": "approve",
        "outputs": [{"name": "", "type": "bool"}],
        "stateMutability": "nonpayable",
        "type": "function",
    },
    {
        "inputs": [{"name": "account", "type": "address"}],
        "name": "balanceOf",
        "outputs": [{"name": "", "type": "uint256"}],
        "stateMutability": "view",
        "type": "function",
    },
    {
        "inputs": [],
        "name": "decimals",
        "outputs": [{"name": "", "type": "uint8"}],
        "stateMutability": "view",
        "type": "function",
    },
    {
        "inputs": [
            {"name": "owner", "type": "address"},
            {"name": "spender", "type": "address"},
        ],
        "name": "allowance",
        "outputs": [{"name": "", "type": "uint256"}],
        "stateMutability": "view",
        "type": "function",
    },
]

NPM_ABI = [
    # ERC721 enumerable — find NFTs owned by an address
    {
        "inputs": [{"name": "owner", "type": "address"}],
        "name": "balanceOf",
        "outputs": [{"name": "", "type": "uint256"}],
        "stateMutability": "view",
        "type": "function",
    },
    {
        "inputs": [
            {"name": "owner", "type": "address"},
            {"name": "index", "type": "uint256"},
        ],
        "name": "tokenOfOwnerByIndex",
        "outputs": [{"name": "", "type": "uint256"}],
        "stateMutability": "view",
        "type": "function",
    },
    # mint — create a new position
    {
        "inputs": [
            {
                "components": [
                    {"name": "token0", "type": "address"},
                    {"name": "token1", "type": "address"},
                    {"name": "fee", "type": "uint24"},
                    {"name": "tickLower", "type": "int24"},
                    {"name": "tickUpper", "type": "int24"},
                    {"name": "amount0Desired", "type": "uint256"},
                    {"name": "amount1Desired", "type": "uint256"},
                    {"name": "amount0Min", "type": "uint256"},
                    {"name": "amount1Min", "type": "uint256"},
                    {"name": "recipient", "type": "address"},
                    {"name": "deadline", "type": "uint256"},
                ],
                "name": "params",
                "type": "tuple",
            }
        ],
        "name": "mint",
        "outputs": [
            {"name": "tokenId", "type": "uint256"},
            {"name": "liquidity", "type": "uint128"},
            {"name": "amount0", "type": "uint256"},
            {"name": "amount1", "type": "uint256"},
        ],
        "stateMutability": "payable",
        "type": "function",
    },
    # decreaseLiquidity — remove liquidity from a position
    {
        "inputs": [
            {
                "components": [
                    {"name": "tokenId", "type": "uint256"},
                    {"name": "liquidity", "type": "uint128"},
                    {"name": "amount0Min", "type": "uint256"},
                    {"name": "amount1Min", "type": "uint256"},
                    {"name": "deadline", "type": "uint256"},
                ],
                "name": "params",
                "type": "tuple",
            }
        ],
        "name": "decreaseLiquidity",
        "outputs": [
            {"name": "amount0", "type": "uint256"},
            {"name": "amount1", "type": "uint256"},
        ],
        "stateMutability": "payable",
        "type": "function",
    },
    # collect — withdraw tokens owed (fees + removed liquidity)
    {
        "inputs": [
            {
                "components": [
                    {"name": "tokenId", "type": "uint256"},
                    {"name": "recipient", "type": "address"},
                    {"name": "amount0Max", "type": "uint128"},
                    {"name": "amount1Max", "type": "uint128"},
                ],
                "name": "params",
                "type": "tuple",
            }
        ],
        "name": "collect",
        "outputs": [
            {"name": "amount0", "type": "uint256"},
            {"name": "amount1", "type": "uint256"},
        ],
        "stateMutability": "payable",
        "type": "function",
    },
    # positions — read position state
    {
        "inputs": [{"name": "tokenId", "type": "uint256"}],
        "name": "positions",
        "outputs": [
            {"name": "nonce", "type": "uint96"},
            {"name": "operator", "type": "address"},
            {"name": "token0", "type": "address"},
            {"name": "token1", "type": "address"},
            {"name": "fee", "type": "uint24"},
            {"name": "tickLower", "type": "int24"},
            {"name": "tickUpper", "type": "int24"},
            {"name": "liquidity", "type": "uint128"},
            {"name": "feeGrowthInside0LastX128", "type": "uint256"},
            {"name": "feeGrowthInside1LastX128", "type": "uint256"},
            {"name": "tokensOwed0", "type": "uint128"},
            {"name": "tokensOwed1", "type": "uint128"},
        ],
        "stateMutability": "view",
        "type": "function",
    },
    # burn — burn an empty position NFT
    {
        "inputs": [{"name": "tokenId", "type": "uint256"}],
        "name": "burn",
        "outputs": [],
        "stateMutability": "payable",
        "type": "function",
    },
]

POOL_ABI = [
    # slot0 — current price and tick (Uniswap V3: 7 outputs)
    {
        "inputs": [],
        "name": "slot0",
        "outputs": [
            {"name": "sqrtPriceX96", "type": "uint160"},
            {"name": "tick", "type": "int24"},
            {"name": "observationIndex", "type": "uint16"},
            {"name": "observationCardinality", "type": "uint16"},
            {"name": "observationCardinalityNext", "type": "uint16"},
            {"name": "feeProtocol", "type": "uint8"},
            {"name": "unlocked", "type": "bool"},
        ],
        "stateMutability": "view",
        "type": "function",
    },
    {
        "inputs": [],
        "name": "token0",
        "outputs": [{"name": "", "type": "address"}],
        "stateMutability": "view",
        "type": "function",
    },
    {
        "inputs": [],
        "name": "token1",
        "outputs": [{"name": "", "type": "address"}],
        "stateMutability": "view",
        "type": "function",
    },
    {
        "inputs": [],
        "name": "fee",
        "outputs": [{"name": "", "type": "uint24"}],
        "stateMutability": "view",
        "type": "function",
    },
    {
        "inputs": [],
        "name": "liquidity",
        "outputs": [{"name": "", "type": "uint128"}],
        "stateMutability": "view",
        "type": "function",
    },
    {
        "inputs": [],
        "name": "tickSpacing",
        "outputs": [{"name": "", "type": "int24"}],
        "stateMutability": "view",
        "type": "function",
    },
]

SWAP_ROUTER_ABI = [
    # exactInputSingle
    {
        "inputs": [
            {
                "components": [
                    {"name": "tokenIn", "type": "address"},
                    {"name": "tokenOut", "type": "address"},
                    {"name": "fee", "type": "uint24"},
                    {"name": "recipient", "type": "address"},
                    {"name": "amountIn", "type": "uint256"},
                    {"name": "amountOutMinimum", "type": "uint256"},
                    {"name": "sqrtPriceLimitX96", "type": "uint160"},
                ],
                "name": "params",
                "type": "tuple",
            }
        ],
        "name": "exactInputSingle",
        "outputs": [{"name": "amountOut", "type": "uint256"}],
        "stateMutability": "payable",
        "type": "function",
    },
]

FACTORY_ABI = [
    # Uniswap V3: getPool(tokenA, tokenB, fee)
    {
        "inputs": [
            {"name": "tokenA", "type": "address"},
            {"name": "tokenB", "type": "address"},
            {"name": "fee", "type": "uint24"},
        ],
        "name": "getPool",
        "outputs": [{"name": "pool", "type": "address"}],
        "stateMutability": "view",
        "type": "function",
    },
]

# ---------------------------------------------------------------------------
# Algebra Integral ABIs — Hydrex uses Algebra, not Uniswap V3
# Key differences: no fee field in mint, globalState() instead of slot0(),
# factory uses poolByPair(tokenA, tokenB) instead of getPool(tokenA, tokenB, fee)
# ---------------------------------------------------------------------------

ALGEBRA_NPM_ABI = [
    # ERC721 approve — needed for gauge staking
    {
        "inputs": [
            {"name": "to", "type": "address"},
            {"name": "tokenId", "type": "uint256"},
        ],
        "name": "approve",
        "outputs": [],
        "stateMutability": "nonpayable",
        "type": "function",
    },
    # ERC721 enumerable
    {
        "inputs": [{"name": "owner", "type": "address"}],
        "name": "balanceOf",
        "outputs": [{"name": "", "type": "uint256"}],
        "stateMutability": "view",
        "type": "function",
    },
    {
        "inputs": [
            {"name": "owner", "type": "address"},
            {"name": "index", "type": "uint256"},
        ],
        "name": "tokenOfOwnerByIndex",
        "outputs": [{"name": "", "type": "uint256"}],
        "stateMutability": "view",
        "type": "function",
    },
    # mint — Hydrex Algebra V2: includes deployer address field (0x for default)
    # Selector: 0xfe3f3be7
    {
        "inputs": [
            {
                "components": [
                    {"name": "token0", "type": "address"},
                    {"name": "token1", "type": "address"},
                    {"name": "deployer", "type": "address"},
                    {"name": "tickLower", "type": "int24"},
                    {"name": "tickUpper", "type": "int24"},
                    {"name": "amount0Desired", "type": "uint256"},
                    {"name": "amount1Desired", "type": "uint256"},
                    {"name": "amount0Min", "type": "uint256"},
                    {"name": "amount1Min", "type": "uint256"},
                    {"name": "recipient", "type": "address"},
                    {"name": "deadline", "type": "uint256"},
                ],
                "name": "params",
                "type": "tuple",
            }
        ],
        "name": "mint",
        "outputs": [
            {"name": "tokenId", "type": "uint256"},
            {"name": "liquidity", "type": "uint128"},
            {"name": "amount0", "type": "uint256"},
            {"name": "amount1", "type": "uint256"},
        ],
        "stateMutability": "payable",
        "type": "function",
    },
    # decreaseLiquidity — same as Uniswap V3
    {
        "inputs": [
            {
                "components": [
                    {"name": "tokenId", "type": "uint256"},
                    {"name": "liquidity", "type": "uint128"},
                    {"name": "amount0Min", "type": "uint256"},
                    {"name": "amount1Min", "type": "uint256"},
                    {"name": "deadline", "type": "uint256"},
                ],
                "name": "params",
                "type": "tuple",
            }
        ],
        "name": "decreaseLiquidity",
        "outputs": [
            {"name": "amount0", "type": "uint256"},
            {"name": "amount1", "type": "uint256"},
        ],
        "stateMutability": "payable",
        "type": "function",
    },
    # collect — same as Uniswap V3
    {
        "inputs": [
            {
                "components": [
                    {"name": "tokenId", "type": "uint256"},
                    {"name": "recipient", "type": "address"},
                    {"name": "amount0Max", "type": "uint128"},
                    {"name": "amount1Max", "type": "uint128"},
                ],
                "name": "params",
                "type": "tuple",
            }
        ],
        "name": "collect",
        "outputs": [
            {"name": "amount0", "type": "uint256"},
            {"name": "amount1", "type": "uint256"},
        ],
        "stateMutability": "payable",
        "type": "function",
    },
    # positions — Algebra V2 returns 12 fields: deployer address at index 4 instead of fee
    {
        "inputs": [{"name": "tokenId", "type": "uint256"}],
        "name": "positions",
        "outputs": [
            {"name": "nonce", "type": "uint96"},
            {"name": "operator", "type": "address"},
            {"name": "token0", "type": "address"},
            {"name": "token1", "type": "address"},
            {"name": "deployer", "type": "address"},
            {"name": "tickLower", "type": "int24"},
            {"name": "tickUpper", "type": "int24"},
            {"name": "liquidity", "type": "uint128"},
            {"name": "feeGrowthInside0LastX128", "type": "uint256"},
            {"name": "feeGrowthInside1LastX128", "type": "uint256"},
            {"name": "tokensOwed0", "type": "uint128"},
            {"name": "tokensOwed1", "type": "uint128"},
        ],
        "stateMutability": "view",
        "type": "function",
    },
    # burn
    {
        "inputs": [{"name": "tokenId", "type": "uint256"}],
        "name": "burn",
        "outputs": [],
        "stateMutability": "payable",
        "type": "function",
    },
]

ALGEBRA_POOL_ABI = [
    # globalState — replaces slot0 in Algebra
    {
        "inputs": [],
        "name": "globalState",
        "outputs": [
            {"name": "price", "type": "uint160"},
            {"name": "tick", "type": "int24"},
            {"name": "lastFee", "type": "uint16"},
            {"name": "pluginConfig", "type": "uint8"},
            {"name": "communityFee", "type": "uint16"},
            {"name": "unlocked", "type": "bool"},
        ],
        "stateMutability": "view",
        "type": "function",
    },
    {
        "inputs": [],
        "name": "token0",
        "outputs": [{"name": "", "type": "address"}],
        "stateMutability": "view",
        "type": "function",
    },
    {
        "inputs": [],
        "name": "token1",
        "outputs": [{"name": "", "type": "address"}],
        "stateMutability": "view",
        "type": "function",
    },
    {
        "inputs": [],
        "name": "liquidity",
        "outputs": [{"name": "", "type": "uint128"}],
        "stateMutability": "view",
        "type": "function",
    },
    {
        "inputs": [],
        "name": "tickSpacing",
        "outputs": [{"name": "", "type": "int24"}],
        "stateMutability": "view",
        "type": "function",
    },
]

ALGEBRA_FACTORY_ABI = [
    # Algebra: poolByPair(tokenA, tokenB) — no fee param
    {
        "inputs": [
            {"name": "tokenA", "type": "address"},
            {"name": "tokenB", "type": "address"},
        ],
        "name": "poolByPair",
        "outputs": [{"name": "pool", "type": "address"}],
        "stateMutability": "view",
        "type": "function",
    },
]

ALGEBRA_SWAP_ROUTER_ABI = [
    # exactInputSingle — no fee field, uses limitSqrtPrice
    {
        "inputs": [
            {
                "components": [
                    {"name": "tokenIn", "type": "address"},
                    {"name": "tokenOut", "type": "address"},
                    {"name": "deployer", "type": "address"},
                    {"name": "recipient", "type": "address"},
                    {"name": "deadline", "type": "uint256"},
                    {"name": "amountIn", "type": "uint256"},
                    {"name": "amountOutMinimum", "type": "uint256"},
                    {"name": "limitSqrtPrice", "type": "uint160"},
                ],
                "name": "params",
                "type": "tuple",
            }
        ],
        "name": "exactInputSingle",
        "outputs": [{"name": "amountOut", "type": "uint256"}],
        "stateMutability": "payable",
        "type": "function",
    },
]

# Gauge ABI — Hydrex gauge takes LP NFT deposits, distributes oHYDX
GAUGE_ABI = [
    {
        "inputs": [{"name": "tokenId", "type": "uint256"}],
        "name": "deposit",
        "outputs": [],
        "stateMutability": "nonpayable",
        "type": "function",
    },
    {
        "inputs": [{"name": "tokenId", "type": "uint256"}],
        "name": "withdraw",
        "outputs": [],
        "stateMutability": "nonpayable",
        "type": "function",
    },
    {
        "inputs": [],
        "name": "getReward",
        "outputs": [],
        "stateMutability": "nonpayable",
        "type": "function",
    },
    {
        "inputs": [{"name": "account", "type": "address"}],
        "name": "balanceOf",
        "outputs": [{"name": "", "type": "uint256"}],
        "stateMutability": "view",
        "type": "function",
    },
    {
        "inputs": [{"name": "account", "type": "address"}],
        "name": "earned",
        "outputs": [{"name": "", "type": "uint256"}],
        "stateMutability": "view",
        "type": "function",
    },
    {
        "inputs": [],
        "name": "rewardToken",
        "outputs": [{"name": "", "type": "address"}],
        "stateMutability": "view",
        "type": "function",
    },
    {
        "inputs": [],
        "name": "totalSupply",
        "outputs": [{"name": "", "type": "uint256"}],
        "stateMutability": "view",
        "type": "function",
    },
]

# Aerodrome SlipStream uses tickSpacing instead of fee for pool lookup
AERODROME_FACTORY_ABI = [
    {
        "inputs": [
            {"name": "tokenA", "type": "address"},
            {"name": "tokenB", "type": "address"},
            {"name": "tickSpacing", "type": "int24"},
        ],
        "name": "getPool",
        "outputs": [{"name": "pool", "type": "address"}],
        "stateMutability": "view",
        "type": "function",
    },
]

# Aerodrome tick spacings (different from Uniswap fee tiers)
AERODROME_TICK_SPACINGS = [1, 50, 100, 200]

# ---------------------------------------------------------------------------
# Web3 provider helpers
# ---------------------------------------------------------------------------

RPC_URLS: dict[str, str] = {
    "base": "https://mainnet.base.org",
}


@dataclass
class ChainContracts:
    """Contract instances for a chain. Supports multiple DEX protocols."""
    w3: Web3
    npm: "Web3.eth.contract"
    swap_router: "Web3.eth.contract"
    factory: "Web3.eth.contract"
    chain: str
    protocol: str = "uniswap"  # which DEX these contracts belong to

    def erc20(self, address: str):
        return self.w3.eth.contract(
            address=Web3.to_checksum_address(address), abi=ERC20_ABI
        )

    def pool(self, address: str):
        abi = ALGEBRA_POOL_ABI if self.protocol in ALGEBRA_PROTOCOLS else POOL_ABI
        return self.w3.eth.contract(
            address=Web3.to_checksum_address(address), abi=abi
        )

    def gauge(self, address: str):
        return self.w3.eth.contract(
            address=Web3.to_checksum_address(address), abi=GAUGE_ABI
        )

    def for_protocol(self, protocol: str) -> "ChainContracts":
        """Return a ChainContracts instance for a different DEX on the same chain."""
        if protocol == self.protocol:
            return self
        return _build_chain_contracts(self.w3, self.chain, protocol)


def _build_chain_contracts(w3: Web3, chain: str, protocol: str) -> ChainContracts:
    """Build contract instances for a specific DEX protocol."""
    chain_dexes = DEX_CONTRACTS.get(chain, {})
    addrs = chain_dexes.get(protocol)
    if not addrs:
        raise ValueError(f"No {protocol} addresses for chain {chain}")

    is_algebra = protocol in ALGEBRA_PROTOCOLS

    npm_abi = ALGEBRA_NPM_ABI if is_algebra else NPM_ABI
    npm = w3.eth.contract(
        address=Web3.to_checksum_address(addrs["npm"]), abi=npm_abi
    )

    router_abi = ALGEBRA_SWAP_ROUTER_ABI if is_algebra else SWAP_ROUTER_ABI
    swap_router = w3.eth.contract(
        address=Web3.to_checksum_address(addrs["swap_router"]), abi=router_abi
    )

    if is_algebra:
        factory_abi = ALGEBRA_FACTORY_ABI
    elif protocol == "aerodrome":
        factory_abi = AERODROME_FACTORY_ABI
    else:
        factory_abi = FACTORY_ABI
    factory = w3.eth.contract(
        address=Web3.to_checksum_address(addrs["factory"]), abi=factory_abi
    )

    return ChainContracts(
        w3=w3, npm=npm, swap_router=swap_router, factory=factory,
        chain=chain, protocol=protocol,
    )


def get_chain(chain: str, rpc_url: str | None = None, protocol: str = "uniswap") -> ChainContracts:
    """Create Web3 provider and contract instances for a chain."""
    url = rpc_url or RPC_URLS.get(chain)
    if not url:
        raise ValueError(f"No RPC URL for chain {chain}")

    # Use a requests session with retry/backoff for 429s and 5xx
    session = requests.Session()
    retry_strategy = Retry(
        total=5,
        backoff_factor=1.0,        # 1s, 2s, 4s, 8s, 16s
        status_forcelist=[429, 500, 502, 503, 504],
        allowed_methods=["POST", "GET"],
    )
    adapter = requests.adapters.HTTPAdapter(max_retries=retry_strategy)
    session.mount("https://", adapter)
    session.mount("http://", adapter)

    provider = Web3.HTTPProvider(url, session=session, request_kwargs={"timeout": 30})
    w3 = Web3(provider)
    # Base is a PoA chain
    w3.middleware_onion.inject(ExtraDataToPOAMiddleware, layer=0)

    contracts = _build_chain_contracts(w3, chain, protocol)
    log.info("chain_connected", chain=chain, protocol=protocol, rpc=url, block=w3.eth.block_number)

    return contracts


def order_tokens(token_a: str, token_b: str) -> tuple[str, str]:
    """Return (token0, token1) in Uniswap V3 canonical order (lower address first)."""
    a = Web3.to_checksum_address(token_a)
    b = Web3.to_checksum_address(token_b)
    return (a, b) if a.lower() < b.lower() else (b, a)


MAX_UINT128 = 2**128 - 1
