from __future__ import annotations

import pytest

from app.core.chains import describe_chains, get_chain_config, resolve_rpc_url
from app.core.exceptions import ChainUnavailableError


def test_ethereum_has_default_rpc():
    assert resolve_rpc_url("ethereum", environ={}) == "http://localhost:8545"


def test_env_override_wins():
    env = {"ETHEREUM_RPC_URL": "https://eth.example/rpc"}
    assert resolve_rpc_url("ethereum", environ=env) == "https://eth.example/rpc"


def test_unconfigured_chain_raises():
    with pytest.raises(ChainUnavailableError):
        resolve_rpc_url("polygon", environ={})


def test_configured_chain_resolves():
    env = {"POLYGON_RPC_URL": "https://polygon.example/rpc"}
    assert resolve_rpc_url("polygon", environ=env) == "https://polygon.example/rpc"


def test_unknown_chain_raises():
    with pytest.raises(ChainUnavailableError):
        get_chain_config("solana")


def test_describe_chains_lists_registry():
    chains = describe_chains()
    keys = {chain["key"] for chain in chains}
    assert {"ethereum", "polygon", "bsc", "arbitrum", "base"} <= keys
    assert all("configured" in chain for chain in chains)
