"""Configuration for kVCM buyer."""

# Token addresses (Base chain)
KVCM_TOKEN = "0x00fBAC94Fec8D4089d3fe979F39454F48c71A65d"
USDC_TOKEN = "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913"
AZUSD_TOKEN = "0x3595ca37596D5895B70EFAB592ac315D5B9809B2"

# Pool addresses (Base chain)
POOLS = {
    "hydrex_kvcm_usdc": {
        "address": "0xEf96Ec76eEB36584FC4922e9fA268e0780170f33",
        "protocol": "hydrex",  # Algebra — fee=0
        "token_in": USDC_TOKEN,
        "token_out": KVCM_TOKEN,
        "token_in_decimals": 6,
        "token_out_decimals": 18,
        "fee": 0,  # Algebra has no fee tiers
        "label": "Hydrex kVCM/USDC",
    },
    "hydrex_kvcm_azusd": {
        "address": "0x763ADCf71cB195184088A26BE01662119E303F5f",
        "protocol": "hydrex",
        "token_in": AZUSD_TOKEN,  # Would need AZUSD first — skip for now
        "token_out": KVCM_TOKEN,
        "token_in_decimals": 18,
        "token_out_decimals": 18,
        "fee": 0,
        "label": "Hydrex kVCM/AZUSD",
        "skip": True,  # Requires AZUSD — not a direct USDC path
    },
    "aerodrome_kvcm_usdc": {
        "address": "0x5C0D76fab1822bDeb47308eD6028231761ED723E",
        "protocol": "aerodrome",  # Aerodrome SlipStream (constant product-ish)
        "token_in": USDC_TOKEN,
        "token_out": KVCM_TOKEN,
        "token_in_decimals": 6,
        "token_out_decimals": 18,
        "fee": 0,  # Aerodrome uses its own routing
        "label": "Aerodrome kVCM/USDC",
    },
}

# Default execution parameters
DEFAULT_TARGET_PRICE = 0.080  # Stop buying at this kVCM price
DEFAULT_TRANCHE_USDC = 500  # USDC per tranche
DEFAULT_MAX_SLIPPAGE_PCT = 3.0  # Max slippage per tranche
DEFAULT_PRICE_WALL = 0.082  # Don't buy into the thick wall above this
