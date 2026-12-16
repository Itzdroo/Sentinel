"""Read a token contract and assemble a token identity verdict.

``app.services.token_identity`` decides what a contract is from facts it is
handed. This module fetches those facts and nothing else:

* an EVM chain through the same RPC provider the tracer uses, with the ERC-20
  calls the pipeline already knows (``symbol``, ``name``, ``decimals``,
  ``totalSupply``) plus ``eth_getCode`` to tell a contract from a wallet;
* TRON through TronGrid's read-only HTTP API, which needs no key and reports the
  deploying address on ``/wallet/getcontract``;
* the deploying address on Ethereum through Blockscout's keyless API, and on the
  other EVM chains through the configured explorer API when a key is set.

Every network call is bounded, and every optional fact is allowed to fail: a
missing deployer costs one line of evidence, it does not fail the check. The one
thing that is never guessed is whether an address is a contract.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation

from app.core.chains import chain_is_configured, get_chain_config, resolve_rpc_url
from app.core.config import Settings
from app.core.exceptions import (
    AnalyzerError,
    ChainUnavailableError,
    RateLimitError,
    RpcQueryError,
)
from app.services.token_identity import (
    TRON_CHAIN,
    TokenFacts,
    TokenVerdict,
    assess,
    chain_label,
    normalize_address,
)
from app.services.web3_client import ERC20_BYTES32_SYMBOL_ABI, EthereumClient


EVM_ADDRESS_RE = re.compile(r"^0x[0-9a-fA-F]{40}$")
TX_HASH_RE = re.compile(r"^0x[0-9a-fA-F]{64}$")
TRON_ADDRESS_RE = re.compile(r"^T[1-9A-HJ-NP-Za-km-z]{33}$")
_B58_ALPHABET = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"

ERC20_METADATA_ABI: list[dict] = [
    {
        "constant": True,
        "inputs": [],
        "name": name,
        "outputs": [{"name": "", "type": output}],
        "stateMutability": "view",
        "type": "function",
    }
    for name, output in (
        ("symbol", "string"),
        ("name", "string"),
        ("decimals", "uint8"),
        ("totalSupply", "uint256"),
    )
]

# Blockscout serves a keyless read API, but not for every chain. Where a chain is
# missing here, the deployer comes from the explorer API when ETHERSCAN_API_KEY is
# set, and is reported as unavailable when it is not.
BLOCKSCOUT_URLS: dict[str, str] = {
    "ethereum": "https://eth.blockscout.com",
}

EXPLORER_TOKEN_URLS: dict[str, str] = {
    "ethereum": "https://eth.blockscout.com/token/{address}",
    "polygon": "https://polygonscan.com/token/{address}",
    "bsc": "https://bscscan.com/token/{address}",
    "arbitrum": "https://arbiscan.io/token/{address}",
    "base": "https://basescan.org/token/{address}",
    TRON_CHAIN: "https://tronscan.org/#/token20/{address}",
}

# Read straight from the environment rather than through Settings so this module
# does not collide with the TRON trace client's own settings block. The names are
# the ones that client uses, so a deployment only has to set them once.
TRON_API_URL_ENV = "TRON_API_URL"
TRON_API_KEY_ENV = "TRON_API_KEY"
DEFAULT_TRON_API_URL = "https://api.trongrid.io"
TRONSCAN_TOKEN_URL = "https://apilist.tronscanapi.com/api/token_trc20"

HTTP_TIMEOUT_SECONDS = 8.0
# Some explorer APIs sit behind a bot filter that rejects a request with no
# User-Agent at all, so the client names itself and where it comes from.
USER_AGENT = "Cupel/0.1 (+https://cupel.onrender.com)"
DEFAULT_CACHE_TTL_SECONDS = 900
MAX_CACHE_ENTRIES = 512


class InvalidTokenAddress(AnalyzerError):
    """The pasted value is not an address this tool can look up."""

    status_code = 422


@dataclass(frozen=True)
class TokenCheckResult:
    chain: str
    address: str
    facts: TokenFacts
    verdict: TokenVerdict
    sources: tuple[dict[str, object], ...] = ()
    notes: tuple[str, ...] = ()
    checked_at: str = ""
    cached: bool = False

    def to_payload(self) -> dict[str, object]:
        payload: dict[str, object] = {
            "chain": self.chain,
            "chain_display": chain_label(self.chain),
            "address": self.address,
            "checked_at": self.checked_at,
            "cached": self.cached,
            "token": {
                "symbol": self.facts.symbol,
                "name": self.facts.name,
                "decimals": self.facts.decimals,
                "total_supply": self.facts.total_supply,
            },
            "deployer": (
                {
                    "address": self.facts.deployer,
                    "creation_tx": self.facts.deployer_tx,
                    "source": self.facts.deployer_source,
                }
                if self.facts.deployer
                else None
            ),
            "explorer_url": self.facts.explorer_url,
            "sources": list(self.sources),
        }
        payload.update(self.verdict.to_dict())
        # The check's own notes and the verdict's notes read as one list: a reader
        # does not care which module wrote the sentence.
        payload["notes"] = list(self.notes) + list(self.verdict.notes)
        return payload


def explorer_token_url(chain: str, address: str) -> str | None:
    pattern = EXPLORER_TOKEN_URLS.get(chain)
    return pattern.format(address=address) if pattern else None


# --------------------------------------------------------------- address rules


def validate_address(chain: str, address: str) -> str:
    """Return the address in the form it is looked up in, or raise."""

    cleaned = (address or "").strip()
    if not cleaned:
        raise InvalidTokenAddress("Paste a token contract address.")
    if chain == TRON_CHAIN:
        if EVM_ADDRESS_RE.match(cleaned):
            raise InvalidTokenAddress(
                "That is an EVM address. Pick the chain it is on rather than TRON.",
                details={"address": cleaned},
            )
        if not TRON_ADDRESS_RE.match(cleaned):
            raise InvalidTokenAddress(
                "A TRON contract address is 34 characters and starts with T.",
                details={"address": cleaned},
            )
        if not tron_address_checksum_ok(cleaned):
            raise InvalidTokenAddress(
                "That TRON address fails its own checksum, so no contract can sit at it.",
                details={"address": cleaned},
            )
        return cleaned
    if TRON_ADDRESS_RE.match(cleaned):
        raise InvalidTokenAddress(
            f"That is a TRON address. Pick TRON as the chain, not {chain_label(chain)}.",
            details={"address": cleaned},
        )
    if EVM_ADDRESS_RE.match(cleaned):
        return cleaned
    if TX_HASH_RE.match(cleaned):
        raise InvalidTokenAddress(
            "That is a 32-byte transaction hash, not a 20-byte contract address. Open the "
            "transaction on an explorer and copy the token contract it touched.",
            details={"address": cleaned},
        )
    raise InvalidTokenAddress(
        "An EVM contract address is 0x followed by 40 hexadecimal characters.",
        details={"address": cleaned},
    )


def _b58decode(text: str) -> bytes:
    number = 0
    for char in text:
        index = _B58_ALPHABET.find(char)
        if index < 0:
            raise ValueError("not base58")
        number = number * 58 + index
    raw = number.to_bytes((number.bit_length() + 7) // 8, "big") if number else b""
    return b"\x00" * (len(text) - len(text.lstrip("1"))) + raw


def tron_address_checksum_ok(address: str) -> bool:
    """A TRON address is base58check over a 0x41-prefixed 20-byte hash."""

    try:
        decoded = _b58decode(address)
    except ValueError:
        return False
    if len(decoded) != 25 or decoded[0] != 0x41:
        return False
    payload, checksum = decoded[:21], decoded[21:]
    return hashlib.sha256(hashlib.sha256(payload).digest()).digest()[:4] == checksum


# ------------------------------------------------------------------ http helper


def _http_json(
    url: str,
    *,
    payload: dict | None = None,
    headers: dict[str, str] | None = None,
    timeout: float = HTTP_TIMEOUT_SECONDS,
    service: str = "lookup",
) -> dict:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    request = urllib.request.Request(
        url,
        data,
        {"accept": "application/json", "user-agent": USER_AGENT, **(headers or {})},
    )
    if data is not None:
        request.add_header("content-type", "application/json")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            body = response.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        if exc.code == 429:
            raise RateLimitError(
                f"{service} is rate limiting this instance right now. Try again in a minute."
            ) from exc
        raise RpcQueryError(
            f"{service} refused the request", details={"status": exc.code, "url": url}
        ) from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise RpcQueryError(f"Could not reach {service}", details={"error": str(exc)}) from exc
    try:
        parsed = json.loads(body)
    except json.JSONDecodeError as exc:
        raise RpcQueryError(f"{service} returned something that is not JSON") from exc
    if not isinstance(parsed, dict):
        raise RpcQueryError(f"{service} returned an unexpected payload")
    return parsed


# ---------------------------------------------------------------------- readers


class Erc20TokenSource:
    """Contract metadata for one EVM chain, read through the tracer's RPC client."""

    def __init__(self, settings: Settings, chain: str) -> None:
        self.chain = chain
        self.client = EthereumClient(settings, rpc_url=resolve_rpc_url(chain))
        self.warnings: list[str] = []

    def read(self, address: str) -> TokenFacts:
        checksum = self.client.checksum_address(address)
        self.client.ensure_connected()
        code = self._attempt(lambda: self.client.w3.eth.get_code(checksum), "read contract code")
        explorer = explorer_token_url(self.chain, checksum)
        if not code:
            return TokenFacts(chain=self.chain, address=checksum, is_contract=False, explorer_url=explorer)
        contract = self.client.w3.eth.contract(address=checksum, abi=ERC20_METADATA_ABI)
        symbol = self._attempt(lambda: contract.functions.symbol().call(), "read token symbol")
        if not isinstance(symbol, str):
            symbol = self._bytes32_symbol(checksum) or (None if symbol is None else str(symbol))
        name = self._attempt(lambda: contract.functions.name().call(), "read token name")
        decimals = self._attempt(lambda: contract.functions.decimals().call(), "read token decimals")
        supply = self._attempt(lambda: contract.functions.totalSupply().call(), "read token supply")
        return TokenFacts(
            chain=self.chain,
            address=checksum,
            is_contract=True,
            symbol=symbol,
            name=name if isinstance(name, str) else None,
            decimals=_bounded_int(decimals, 0, 255),
            total_supply=_format_supply(supply, _bounded_int(decimals, 0, 255)),
            explorer_url=explorer,
        )

    def _bytes32_symbol(self, address: str) -> str | None:
        """Tokens from before the string convention return a right-padded bytes32."""

        contract = self.client.w3.eth.contract(address=address, abi=ERC20_BYTES32_SYMBOL_ABI)
        raw = self._attempt(lambda: contract.functions.symbol().call(), "read bytes32 symbol")
        if isinstance(raw, (bytes, bytearray)):
            text = bytes(raw).rstrip(b"\x00").decode("utf-8", errors="ignore")
            return text or None
        return None

    @staticmethod
    def _attempt(operation, label: str):
        """A metadata call that is allowed to fail: a token can simply not have one."""

        try:
            return operation()
        except Exception:
            return None


class TronTokenSource:
    """TRC-20 metadata, contract first and the index as a fallback.

    ``/wallet/getcontract`` answers whether there is a contract and who deployed
    it, and ``/wallet/triggerconstantcontract`` runs the contract's own view
    functions, which is the strongest evidence available for a TRC-20 token.
    TronGrid rate-limits keyless callers in bursts, so when it refuses the same
    fields are read from Tronscan's token index instead, and the answer says
    which source gave it.
    """

    def __init__(
        self,
        api_url: str | None = None,
        api_key: str | None = None,
        index_url: str = TRONSCAN_TOKEN_URL,
    ) -> None:
        self.api_url = (api_url or os.getenv(TRON_API_URL_ENV) or DEFAULT_TRON_API_URL).rstrip("/")
        self.api_key = api_key if api_key is not None else (os.getenv(TRON_API_KEY_ENV) or None)
        self.index_url = index_url
        self.warnings: list[str] = []

    @property
    def _headers(self) -> dict[str, str]:
        return {"TRON-PRO-API-KEY": self.api_key} if self.api_key else {}

    def read(self, address: str) -> TokenFacts:
        try:
            return self._read_contract(address)
        except AnalyzerError as exc:
            return self._read_index(address, because=exc.message)

    def _read_contract(self, address: str) -> TokenFacts:
        explorer = explorer_token_url(TRON_CHAIN, address)
        contract = _http_json(
            f"{self.api_url}/wallet/getcontract",
            payload={"value": address, "visible": True},
            headers=self._headers,
            service="TronGrid",
        )
        if not contract or not contract.get("contract_address"):
            return TokenFacts(
                chain=TRON_CHAIN, address=address, is_contract=False, explorer_url=explorer
            )
        return TokenFacts(
            chain=TRON_CHAIN,
            address=address,
            is_contract=True,
            symbol=self._string_call(address, "symbol()"),
            name=self._string_call(address, "name()"),
            decimals=self._int_call(address, "decimals()"),
            deployer=contract.get("origin_address"),
            deployer_source="TronGrid /wallet/getcontract",
            explorer_url=explorer,
        )

    def _read_index(self, address: str, *, because: str) -> TokenFacts:
        explorer = explorer_token_url(TRON_CHAIN, address)
        query = urllib.parse.urlencode({"contract": address})
        try:
            data = _http_json(f"{self.index_url}?{query}", service="The TRON token index")
        except RpcQueryError as exc:
            if exc.details.get("status") == 400:
                # The index answers 400 for an address that is not a token.
                return TokenFacts(
                    chain=TRON_CHAIN, address=address, is_contract=False, explorer_url=explorer
                )
            raise RpcQueryError(
                "TRON lookups are unavailable right now. Try again in a minute.",
                details={"tron_grid": because, "index": exc.message},
            ) from exc
        rows = data.get("trc20_tokens") or []
        if not rows:
            return TokenFacts(
                chain=TRON_CHAIN, address=address, is_contract=False, explorer_url=explorer
            )
        row = rows[0]
        decimals = _bounded_int(row.get("decimals"), 0, 255)
        self.warnings.append(
            "TronGrid would not answer for this address just now, so the symbol, name and "
            "decimals come from Tronscan's token index rather than from the contract itself."
        )
        return TokenFacts(
            chain=TRON_CHAIN,
            address=address,
            is_contract=True,
            symbol=row.get("symbol") or None,
            name=row.get("name") or None,
            decimals=decimals,
            # The index reports the raw integer under total_supply_with_decimals and
            # often leaves total_supply at zero, so the raw field is the one to scale.
            total_supply=_format_supply(
                row.get("total_supply_with_decimals") or row.get("total_supply"), decimals
            ),
            deployer=row.get("issue_address") or None,
            deployer_source="Tronscan token index",
            explorer_url=explorer,
        )

    def _constant_call(self, address: str, selector: str) -> str | None:
        payload = {
            "owner_address": address,
            "contract_address": address,
            "function_selector": selector,
            "parameter": "",
            "visible": True,
        }
        response = _http_json(
            f"{self.api_url}/wallet/triggerconstantcontract",
            payload=payload,
            headers=self._headers,
            service="TronGrid",
        )
        result = response.get("constant_result") or []
        return str(result[0]) if result else None

    def _string_call(self, address: str, selector: str) -> str | None:
        raw = self._constant_call(address, selector)
        if not raw:
            return None
        try:
            body = bytes.fromhex(raw)
        except ValueError:
            return None
        if len(body) < 64:
            return None
        offset = int.from_bytes(body[0:32], "big")
        if offset + 32 > len(body):
            return None
        length = int.from_bytes(body[offset : offset + 32], "big")
        chunk = body[offset + 32 : offset + 32 + length]
        text = chunk.decode("utf-8", errors="replace")[:64]
        return text or None

    def _int_call(self, address: str, selector: str) -> int | None:
        raw = self._constant_call(address, selector)
        if not raw:
            return None
        try:
            return _bounded_int(int(raw, 16), 0, 255)
        except ValueError:
            return None


@dataclass(frozen=True)
class DeployerInfo:
    """What a source says about who deployed the contract."""

    address: str | None = None
    creation_tx: str | None = None
    source: str | None = None
    note: str | None = None
    reported_scam: bool = False


class DeployerLookup:
    """Who deployed the contract, and whether the source flags it. Evidence, never a verdict."""

    def __init__(self, settings: Settings) -> None:
        self.etherscan_api_key = settings.etherscan_api_key

    def lookup(self, chain: str, address: str) -> DeployerInfo:
        blockscout = BLOCKSCOUT_URLS.get(chain)
        if blockscout:
            try:
                data = _http_json(
                    f"{blockscout}/api/v2/addresses/{address}",
                    service="Blockscout",
                )
                creator = data.get("creator_address_hash")
                if creator:
                    return DeployerInfo(
                        address=creator,
                        creation_tx=data.get("creation_transaction_hash"),
                        source="Blockscout address API",
                        reported_scam=bool(data.get("is_scam")),
                    )
                return DeployerInfo(note="Blockscout has no creator recorded for this address.")
            except AnalyzerError as exc:
                return DeployerInfo(note=f"Deployer not retrieved: {exc.message}.")
        if self.etherscan_api_key:
            config = get_chain_config(chain)
            query = urllib.parse.urlencode(
                {
                    "module": "contract",
                    "action": "getcontractcreation",
                    "contractaddresses": address,
                    "apikey": self.etherscan_api_key,
                }
            )
            try:
                data = _http_json(f"{config.explorer_api_url}?{query}", service="The explorer API")
                rows = data.get("result") or []
                if isinstance(rows, list) and rows:
                    row = rows[0]
                    return DeployerInfo(
                        address=row.get("contractCreator"),
                        creation_tx=row.get("txHash"),
                        source=f"{config.display_name} explorer API",
                    )
                return DeployerInfo(note="The explorer API returned no creator for this address.")
            except AnalyzerError as exc:
                return DeployerInfo(note=f"Deployer not retrieved: {exc.message}.")
        return DeployerInfo(
            note=f"No keyless deployer lookup is configured for {chain_label(chain)}."
        )


# ---------------------------------------------------------------------- checker


class TokenChecker:
    """One token contract in, one verdict out, with a short cache in front.

    The cache matters because this is a public endpoint with no login in front of
    it: a token that ten people check in a minute costs one set of provider calls.
    """

    def __init__(
        self,
        settings: Settings,
        *,
        cache_ttl_seconds: int = DEFAULT_CACHE_TTL_SECONDS,
        clock=time.time,
        deployer_lookup: DeployerLookup | None = None,
    ) -> None:
        self.settings = settings
        self.cache_ttl_seconds = cache_ttl_seconds
        self._clock = clock
        self._cache: dict[tuple[str, str], tuple[float, TokenCheckResult]] = {}
        self._evm_sources: dict[str, Erc20TokenSource] = {}
        self._tron_source: TronTokenSource | None = None
        self._deployers = deployer_lookup or DeployerLookup(settings)

    def check(self, chain: str, address: str) -> TokenCheckResult:
        chain = (chain or "ethereum").strip().lower()
        address = validate_address(chain, address)
        if chain != TRON_CHAIN and not chain_is_configured(chain):
            raise ChainUnavailableError(
                f"{chain_label(chain)} is not configured on this instance.",
                details={"chain": chain, "supported_chains": sorted(EXPLORER_TOKEN_URLS)},
            )
        key = (chain, normalize_address(chain, address))
        cached = self._cache_get(key)
        if cached is not None:
            return replace(cached, cached=True)

        source = self._source(chain)
        facts = source.read(address)
        notes: list[str] = list(source.warnings)
        source.warnings.clear()
        if facts.is_contract and not facts.deployer:
            deployer = self._deployers.lookup(chain, facts.address)
            facts = replace(
                facts,
                deployer=deployer.address,
                deployer_tx=deployer.creation_tx,
                deployer_source=deployer.source,
                reported_scam=deployer.reported_scam,
            )
            if deployer.note:
                notes.append(deployer.note)
        verdict = assess(facts)
        result = TokenCheckResult(
            chain=chain,
            address=facts.address,
            facts=facts,
            verdict=verdict,
            sources=self._sources(chain, facts),
            notes=tuple(notes),
            checked_at=datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds"),
        )
        self._cache_put(key, result)
        return result

    def _source(self, chain: str):
        if chain == TRON_CHAIN:
            if self._tron_source is None:
                self._tron_source = TronTokenSource()
            return self._tron_source
        source = self._evm_sources.get(chain)
        if source is None:
            source = Erc20TokenSource(self.settings, chain)
            self._evm_sources[chain] = source
        return source

    @staticmethod
    def _sources(chain: str, facts: TokenFacts) -> tuple[dict[str, object], ...]:
        if chain == TRON_CHAIN:
            read = "symbol(), name() and decimals() run on the contract through TronGrid"
        else:
            read = "symbol(), name(), decimals() and totalSupply() read from the contract over RPC"
        sources: list[dict[str, object]] = [
            {"label": "Contract metadata", "detail": read, "url": facts.explorer_url},
        ]
        if facts.deployer:
            sources.append(
                {
                    "label": "Deployer",
                    "detail": f"Creator of the contract, from {facts.deployer_source}.",
                    "url": None,
                }
            )
        sources.append(
            {
                "label": "Protected list",
                "detail": (
                    "Cupel's own list of well-known token contracts. Each address, symbol and "
                    "decimal count was read from the contract itself before it was added."
                ),
                "url": None,
            }
        )
        return tuple(sources)

    def _cache_get(self, key: tuple[str, str]) -> TokenCheckResult | None:
        entry = self._cache.get(key)
        if entry is None:
            return None
        expires_at, result = entry
        if expires_at <= self._clock():
            self._cache.pop(key, None)
            return None
        return result

    def _cache_put(self, key: tuple[str, str], result: TokenCheckResult) -> None:
        if len(self._cache) >= MAX_CACHE_ENTRIES:
            oldest = min(self._cache, key=lambda item: self._cache[item][0])
            self._cache.pop(oldest, None)
        self._cache[key] = (self._clock() + self.cache_ttl_seconds, result)


def _bounded_int(value, low: int, high: int) -> int | None:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None
    return number if low <= number <= high else None


def _format_supply(value, decimals: int | None) -> str | None:
    if value is None or decimals is None:
        return None
    try:
        amount = Decimal(int(value)) / (Decimal(10) ** decimals)
    except (InvalidOperation, ValueError, TypeError):
        return None
    return f"{amount:,.2f}"
