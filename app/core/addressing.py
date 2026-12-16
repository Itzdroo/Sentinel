"""Address formats, per chain family.

An address is an opaque string everywhere downstream of the transfer decoder,
so a chain's address format only matters in two places: checking what the
investigator typed, and turning the 32-byte topic of a Transfer event into
something a person can paste into an explorer. Both live here.

EVM chains use 20-byte hex. TRON uses base58check over a 21-byte payload: the
0x41 network byte plus those same 20 bytes. A TRC-20 Transfer event indexes
from and to exactly like an ERC-20 one, so the topic on the wire is the 20-byte
address padded to 32 bytes, and the codec is what puts the ``T...`` form back.

Two rules the rest of the pipeline depends on:

* Comparison is case-insensitive. Every lookup lowercases, because that is how
  the graph, the heuristics and the feature builder have always matched wallets.
* Display is case-exact. Base58 is case-sensitive, so a user-visible address is
  always rendered from the original event field and never from a lowercased key.
"""

from __future__ import annotations

import hashlib

from web3 import Web3

from app.core.exceptions import DecodeError


TRON_ALPHABET = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
TRON_NETWORK_PREFIX = b"\x41"
TRON_ADDRESS_LENGTH = 34


def base58_encode(raw: bytes) -> str:
    number = int.from_bytes(raw, "big")
    encoded = ""
    while number:
        number, remainder = divmod(number, 58)
        encoded = TRON_ALPHABET[remainder] + encoded
    for byte in raw:
        if byte:
            break
        encoded = "1" + encoded
    return encoded


def base58_decode(text: str) -> bytes:
    number = 0
    for character in text:
        try:
            number = number * 58 + TRON_ALPHABET.index(character)
        except ValueError as exc:
            raise ValueError(f"'{character}' is not a base58 character") from exc
    body = number.to_bytes((number.bit_length() + 7) // 8, "big") if number else b""
    padding = len(text) - len(text.lstrip("1"))
    return b"\x00" * padding + body


def _tron_checksum(payload: bytes) -> bytes:
    return hashlib.sha256(hashlib.sha256(payload).digest()).digest()[:4]


def hex20_to_tron_address(hex_address: str) -> str:
    """Turn a 20-byte hex address into its TRON base58check form."""

    body = hex_address.lower().removeprefix("0x")
    if len(body) != 40:
        raise ValueError("expected a 20-byte hex address")
    payload = TRON_NETWORK_PREFIX + bytes.fromhex(body)
    return base58_encode(payload + _tron_checksum(payload))


def tron_address_to_hex20(address: str) -> str:
    """Turn a TRON base58check address into 0x-prefixed 20-byte hex."""

    raw = base58_decode(address)
    if len(raw) != 25 or raw[:1] != TRON_NETWORK_PREFIX:
        raise ValueError("not a TRON mainnet address")
    payload, checksum = raw[:-4], raw[-4:]
    if _tron_checksum(payload) != checksum:
        raise ValueError("TRON address checksum mismatch")
    return "0x" + payload[1:].hex()


def is_tron_address(value: str) -> bool:
    if not isinstance(value, str) or len(value) != TRON_ADDRESS_LENGTH or not value.startswith("T"):
        return False
    try:
        tron_address_to_hex20(value)
    except ValueError:
        return False
    return True


def is_evm_address(value: str) -> bool:
    if not isinstance(value, str) or len(value) != 42 or not value.startswith("0x"):
        return False
    try:
        int(value[2:], 16)
    except ValueError:
        return False
    return True


class AddressCodec:
    """How one chain family writes addresses, on the wire and on screen."""

    family: str = "evm"
    fungible_standard: str = "ERC20"
    fungible_event_type: str = "erc20_transfer"
    burn_addresses: frozenset[str] = frozenset(
        {
            "0x0000000000000000000000000000000000000000",
            "0x000000000000000000000000000000000000dead",
        }
    )

    def normalize(self, address: str) -> str:
        raise NotImplementedError

    def is_valid(self, address: str) -> bool:
        raise NotImplementedError

    def from_topic(self, topic: str) -> str:
        raise NotImplementedError

    def to_topic(self, address: str) -> str:
        raise NotImplementedError

    def contract_display(self, address: str) -> str:
        """The form a token contract address is reported in."""

        return self.normalize(address)


class EvmAddressCodec(AddressCodec):
    family = "evm"
    fungible_standard = "ERC20"
    fungible_event_type = "erc20_transfer"

    def normalize(self, address: str) -> str:
        try:
            return Web3.to_checksum_address(address)
        except Exception as exc:  # web3 raises a few different types here
            raise DecodeError("Invalid Ethereum address", details={"address": address}) from exc

    def is_valid(self, address: str) -> bool:
        return is_evm_address(address)

    def from_topic(self, topic: str) -> str:
        body = str(topic).lower().removeprefix("0x")
        if len(body) != 64:
            raise DecodeError("Address topic must be 32 bytes", details={"topic": topic})
        return Web3.to_checksum_address("0x" + body[-40:])

    def to_topic(self, address: str) -> str:
        return "0x" + self.normalize(address).lower().removeprefix("0x").rjust(64, "0")


class TronAddressCodec(AddressCodec):
    family = "tron"
    fungible_standard = "TRC20"
    fungible_event_type = "trc20_transfer"
    burn_addresses = frozenset({hex20_to_tron_address("0x" + "00" * 20)})

    def normalize(self, address: str) -> str:
        if is_tron_address(address):
            return address
        if is_evm_address(address):
            return hex20_to_tron_address(address)
        raise DecodeError("Invalid TRON address", details={"address": address})

    def is_valid(self, address: str) -> bool:
        return is_tron_address(address)

    def from_topic(self, topic: str) -> str:
        body = str(topic).lower().removeprefix("0x")
        if len(body) != 64:
            raise DecodeError("Address topic must be 32 bytes", details={"topic": topic})
        return hex20_to_tron_address("0x" + body[-40:])

    def to_topic(self, address: str) -> str:
        return "0x" + tron_address_to_hex20(self.normalize(address)).removeprefix("0x").rjust(64, "0")


EVM_CODEC = EvmAddressCodec()
TRON_CODEC = TronAddressCodec()


def codec_for_family(family: str) -> AddressCodec:
    if family == "tron":
        return TRON_CODEC
    return EVM_CODEC
