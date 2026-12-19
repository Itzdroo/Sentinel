from __future__ import annotations

import os
from dataclasses import dataclass

from app.core.exceptions import ChainUnavailableError


@dataclass(frozen=True)
class ChainConfig:
    key: str
    chain_id: int | None
    display_name: str
    rpc_env_var: str
    default_rpc_url: str | None
    explorer_api_url: str
    native_symbol: str
    # "evm" chains share one trace client and one address format; "tron" has its
    # own client, its own base58 address form and its own block cadence.
    family: str = "evm"
    address_hint: str = "0x..."
    # The structural heuristics ask "did this happen quickly", and the answer
    # has to be a duration, not a block count: the same 2 blocks is 24s on
    # Ethereum and 6s on TRON, so a block count silently asks a different
    # question on every chain. default_window_seconds is the starting value on
    # every chain; default_block_window is that same duration in this chain's
    # blocks, for display, and a test pins the two together.
    default_window_seconds: float = 24.0
    default_block_window: int = 2
    block_seconds: float = 12.0
    # Tighter than the per-deployment cap where a provider charges per block.
    block_range_cap: int | None = None


CHAIN_REGISTRY: dict[str, ChainConfig] = {
    "ethereum": ChainConfig(
        key="ethereum",
        chain_id=1,
        display_name="Ethereum",
        rpc_env_var="ETHEREUM_RPC_URL",
        default_rpc_url="http://localhost:8545",
        explorer_api_url="https://api.etherscan.io/api",
        native_symbol="ETH",
    ),
    "polygon": ChainConfig(
        key="polygon",
        chain_id=137,
        display_name="Polygon",
        rpc_env_var="POLYGON_RPC_URL",
        default_rpc_url=None,
        explorer_api_url="https://api.polygonscan.com/api",
        native_symbol="POL",
        default_block_window=12,
        block_seconds=2.0,
    ),
    "bsc": ChainConfig(
        key="bsc",
        chain_id=56,
        display_name="BNB Smart Chain",
        rpc_env_var="BSC_RPC_URL",
        default_rpc_url=None,
        explorer_api_url="https://api.bscscan.com/api",
        native_symbol="BNB",
        default_block_window=8,
        block_seconds=3.0,
    ),
    "arbitrum": ChainConfig(
        key="arbitrum",
        chain_id=42161,
        display_name="Arbitrum One",
        rpc_env_var="ARBITRUM_RPC_URL",
        default_rpc_url=None,
        explorer_api_url="https://api.arbiscan.io/api",
        native_symbol="ETH",
        default_block_window=60,
        block_seconds=0.25,
    ),
    "base": ChainConfig(
        key="base",
        chain_id=8453,
        display_name="Base",
        rpc_env_var="BASE_RPC_URL",
        default_rpc_url=None,
        explorer_api_url="https://api.basescan.org/api",
        native_symbol="ETH",
        default_block_window=12,
        block_seconds=2.0,
    ),
    "tron": ChainConfig(
        key="tron",
        chain_id=None,
        display_name="TRON",
        rpc_env_var="TRON_API_URL",
        default_rpc_url="https://api.trongrid.io",
        explorer_api_url="https://api.trongrid.io",
        native_symbol="TRX",
        family="tron",
        address_hint="T...",
        default_block_window=8,
        block_seconds=3.0,
    ),
}


def get_chain_config(chain_key: str) -> ChainConfig:
    config = CHAIN_REGISTRY.get(chain_key)
    if config is None:
        raise ChainUnavailableError(
            f"Unsupported chain '{chain_key}'",
            details={"chain": chain_key, "supported_chains": sorted(CHAIN_REGISTRY)},
        )
    return config


# The heuristics compare block numbers, so a duration has to become a block
# count. The cap keeps a fast chain's converted window from turning the
# O(events x window) detectors into a stall; when it binds, the payload says so.
MAX_WINDOW_BLOCKS = 60


def blocks_for_window(chain_key: str, seconds: float) -> int:
    """Blocks covering ``seconds`` on this chain.

    This is the only place a duration becomes a block count. Ethereum is
    unchanged by construction: the default 24s is two 12s blocks, which is the
    window the detectors ran with before they took a duration.
    """

    config = get_chain_config(chain_key)
    if seconds <= 0:
        return 0
    blocks = int(round(seconds / config.block_seconds))
    return max(1, min(MAX_WINDOW_BLOCKS, blocks))


def window_blocks_for(chain_key: str, seconds: float) -> tuple[int, bool]:
    """(blocks, capped) for a duration on a chain."""

    config = get_chain_config(chain_key)
    if seconds <= 0:
        return 0, False
    raw = int(round(seconds / config.block_seconds))
    return blocks_for_window(chain_key, seconds), raw > MAX_WINDOW_BLOCKS


def chain_family(chain_key: str) -> str:
    return get_chain_config(chain_key).family


def resolve_rpc_url(chain_key: str, environ: dict[str, str] | None = None) -> str:
    config = get_chain_config(chain_key)
    env = os.environ if environ is None else environ
    url = env.get(config.rpc_env_var) or config.default_rpc_url
    if not url:
        raise ChainUnavailableError(
            f"No RPC URL configured for {config.display_name}",
            details={
                "chain": chain_key,
                "hint": f"Set {config.rpc_env_var} in the environment or .env to enable this chain.",
            },
        )
    return url


def chain_is_configured(chain_key: str, environ: dict[str, str] | None = None) -> bool:
    config = get_chain_config(chain_key)
    env = os.environ if environ is None else environ
    return bool(env.get(config.rpc_env_var) or config.default_rpc_url)


def describe_chains() -> list[dict[str, object]]:
    return [
        {
            "key": config.key,
            "chain_id": config.chain_id,
            "display_name": config.display_name,
            "native_symbol": config.native_symbol,
            "family": config.family,
            "address_hint": config.address_hint,
            "default_window_seconds": config.default_window_seconds,
            "max_window_blocks": MAX_WINDOW_BLOCKS,
            "default_block_window": config.default_block_window,
            "block_seconds": config.block_seconds,
            "configured": chain_is_configured(config.key),
        }
        for config in CHAIN_REGISTRY.values()
    ]
