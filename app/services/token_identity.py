"""Token identity: is this contract the token its symbol claims to be?

A symbol is not an identifier. ``symbol()`` returns whatever string the deployer
typed, in whatever script they typed it in, and a block explorer renders that
string next to the address as if it were the token's name. A contract can
therefore report ``ꓴᎠ឵SⲦ`` - four characters from four different scripts and one
invisible one - and a reader sees USDT. The identifier is the contract address.

This module answers three questions from the address and the contract's own
metadata:

* is there a contract at the address at all;
* is it one of the protected contracts (the real USDT, USDC, DAI, ...);
* if not, was its symbol or name chosen to read as one of them.

Everything here is pure: no network, no clock, no settings, so every rule below
is testable without a provider. The readers that fetch the metadata live in
``app.services.token_check``.
"""

from __future__ import annotations

import unicodedata
from dataclasses import dataclass

from app.core.chains import get_chain_config
from app.core.exceptions import ChainUnavailableError


TRON_CHAIN = "tron"

VERDICT_GENUINE = "genuine"
VERDICT_IMPERSONATION = "impersonation"
VERDICT_SUSPICIOUS = "suspicious"
VERDICT_UNVERIFIED = "unverified"
VERDICT_NOT_A_CONTRACT = "not_a_contract"

VERDICT_LABELS = {
    VERDICT_GENUINE: "Real token",
    VERDICT_IMPERSONATION: "Impostor",
    VERDICT_SUSPICIOUS: "Lookalike symbol",
    VERDICT_UNVERIFIED: "Not on the protected list",
    VERDICT_NOT_A_CONTRACT: "No contract at this address",
}

SIGNAL_SYMBOL_MATCH = "symbol_reads_as_protected"
SIGNAL_NAME_MATCH = "name_reads_as_protected"
SIGNAL_DIGIT_LOOKALIKE = "digit_lookalike"
SIGNAL_INVISIBLE = "invisible_characters"
SIGNAL_MIXED_SCRIPTS = "mixed_scripts"
SIGNAL_NON_ASCII = "non_ascii_symbol"
SIGNAL_NEAR_MISS = "near_miss_symbol"
SIGNAL_REORDERED = "reordered_symbol"
SIGNAL_DECIMALS_MISMATCH = "decimals_mismatch"
SIGNAL_REPORTED_SCAM = "reported_scam"
SIGNAL_UNREADABLE = "unreadable_symbol"


@dataclass(frozen=True)
class ProtectedToken:
    """A contract whose ticker a reader is entitled to trust at that address."""

    chain: str
    address: str
    symbol: str
    name: str
    decimals: int
    # What the contract itself reports, when that differs from the ticker people
    # know it by. Polygon's USDT was migrated in place to USDT0 and Arbitrum's
    # USDT reports "USD₮0", so the expected reading is not always the ticker.
    onchain_symbol: str | None = None
    note: str | None = None


# Verified against the contracts themselves (symbol(), name(), decimals()) and
# cross-checked against CoinGecko's platform list. A wrong address here would
# vouch for an impostor, so this list stays short and every entry is checked.
PROTECTED_TOKENS: tuple[ProtectedToken, ...] = (
    ProtectedToken(
        chain="ethereum",
        address="0xdAC17F958D2ee523a2206206994597C13D831ec7",
        symbol="USDT",
        name="Tether USD",
        decimals=6,
    ),
    ProtectedToken(
        chain="ethereum",
        address="0xA0b86991c6218b36c1d19D4a2e9Eb0cE3606eB48",
        symbol="USDC",
        name="USD Coin",
        decimals=6,
    ),
    ProtectedToken(
        chain="ethereum",
        address="0x6B175474E89094C44Da98b954EedeAC495271d0F",
        symbol="DAI",
        name="Dai Stablecoin",
        decimals=18,
    ),
    ProtectedToken(
        chain="ethereum",
        address="0xC02aaA39b223FE8D0A0e5C4F27eAD9083C756Cc2",
        symbol="WETH",
        name="Wrapped Ether",
        decimals=18,
    ),
    ProtectedToken(
        chain="ethereum",
        address="0x2260FAC5E5542a773Aa44fBCfeDf7C193bc2C599",
        symbol="WBTC",
        name="Wrapped BTC",
        decimals=8,
    ),
    ProtectedToken(
        chain="ethereum",
        address="0x4Fabb145d64652a948d72533023f6E7A623C7C53",
        symbol="BUSD",
        name="BUSD",
        decimals=18,
    ),
    ProtectedToken(
        chain="polygon",
        address="0xc2132D05D31c914a87C6611C10748AEb04B58e8F",
        symbol="USDT",
        name="Tether USD",
        decimals=6,
        onchain_symbol="USDT0",
        note="Polygon's USDT was migrated in place to USDT0; the address did not change.",
    ),
    ProtectedToken(
        chain="polygon",
        address="0x3c499c542cEF5E3811e1192ce70d8cC03d5c3359",
        symbol="USDC",
        name="USD Coin",
        decimals=6,
    ),
    ProtectedToken(
        chain="polygon",
        address="0x8f3Cf7ad23Cd3CaDbD9735AFf958023239c6A063",
        symbol="DAI",
        name="Dai Stablecoin",
        decimals=18,
    ),
    ProtectedToken(
        chain="polygon",
        address="0x7ceB23fD6bC0adD59E62ac25578270cFf1b9f619",
        symbol="WETH",
        name="Wrapped Ether",
        decimals=18,
    ),
    ProtectedToken(
        chain="bsc",
        address="0x55d398326f99059fF775485246999027B3197955",
        symbol="USDT",
        name="Tether USD",
        decimals=18,
    ),
    ProtectedToken(
        chain="bsc",
        address="0x8AC76a51cc950d9822D68b83fE1Ad97B32Cd580d",
        symbol="USDC",
        name="USD Coin",
        decimals=18,
    ),
    ProtectedToken(
        chain="bsc",
        address="0xe9e7CEA3DedcA5984780Bafc599bD69ADd087D56",
        symbol="BUSD",
        name="BUSD Token",
        decimals=18,
    ),
    ProtectedToken(
        chain="arbitrum",
        address="0xFd086bC7CD5C481DCC9C85ebE478A1C0b69FCbb9",
        symbol="USDT",
        name="Tether USD",
        decimals=6,
        onchain_symbol="USD₮0",
        note="Arbitrum's USDT reports the ticker with a tugrik sign instead of a T.",
    ),
    ProtectedToken(
        chain="arbitrum",
        address="0xaf88d065e77c8cC2239327C5EDb3A432268e5831",
        symbol="USDC",
        name="USD Coin",
        decimals=6,
    ),
    ProtectedToken(
        chain="arbitrum",
        address="0xDA10009cBd5D07dd0CeCc66161FC93D7c9000da1",
        symbol="DAI",
        name="Dai Stablecoin",
        decimals=18,
    ),
    ProtectedToken(
        chain="base",
        address="0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913",
        symbol="USDC",
        name="USD Coin",
        decimals=6,
    ),
    ProtectedToken(
        chain="base",
        address="0x50c5725949A6F0c72E6C4a641F24049A917DB0Cb",
        symbol="DAI",
        name="Dai Stablecoin",
        decimals=18,
    ),
    ProtectedToken(
        chain=TRON_CHAIN,
        address="TR7NHqjeKQxGTCi8q8ZY4pL8otSzgjLj6t",
        symbol="USDT",
        name="Tether USD",
        decimals=6,
    ),
)


# Characters that render as a Latin letter but are not one. Grouped by the script
# they come from, because the script is the evidence: a ticker that mixes four
# scripts was assembled on purpose. NFKC already folds fullwidth forms, the
# mathematical alphanumerics and the Roman numerals, so those are not listed.
CONFUSABLES: dict[str, str] = {
    # Cyrillic
    "А": "A", "В": "B", "Е": "E", "К": "K", "М": "M", "Н": "H", "О": "O",
    "Р": "P", "С": "C", "Т": "T", "У": "Y", "Х": "X", "Ѕ": "S", "І": "I",
    "Ј": "J", "Ү": "Y", "Ԛ": "Q", "Ԝ": "W", "Һ": "H", "Ӏ": "I", "Ԁ": "D",
    "а": "a", "е": "e", "о": "o", "р": "p", "с": "c", "у": "y", "х": "x",
    "ѕ": "s", "і": "i", "ј": "j", "ԁ": "d", "һ": "h", "ӏ": "l", "к": "k",
    "м": "m", "н": "h", "т": "t", "в": "b",
    # Greek
    "Α": "A", "Β": "B", "Ε": "E", "Ζ": "Z", "Η": "H", "Ι": "I", "Κ": "K",
    "Μ": "M", "Ν": "N", "Ο": "O", "Ρ": "P", "Τ": "T", "Υ": "Y", "Χ": "X",
    "Ϲ": "C", "Ϳ": "J", "Θ": "O",
    "α": "a", "β": "b", "γ": "y", "ε": "e", "ι": "i", "κ": "k", "ν": "v",
    "ο": "o", "ρ": "p", "τ": "t", "υ": "u", "χ": "x", "ω": "w",
    # Cherokee (the glyphs, not the letter names: Ꭰ is drawn as a D)
    "Ꭺ": "A", "Ᏼ": "B", "Ꮯ": "C", "Ꭰ": "D", "Ꭼ": "E", "Ꮐ": "H", "Ꭻ": "J",
    "Ꮶ": "K", "Ꮮ": "L", "Ꮇ": "M", "Ꮲ": "P", "Ꮢ": "R", "Ꮪ": "S", "Ꭲ": "I",
    "Ꮩ": "V", "Ꮃ": "W", "Ꮓ": "Z", "Ꮟ": "B",
    # Lisu (designed on Latin letterforms)
    "ꓮ": "A", "ꓐ": "B", "ꓚ": "C", "ꓓ": "D", "ꓱ": "E", "ꓝ": "F", "ꓖ": "G",
    "ꓧ": "H", "ꓲ": "I", "ꓙ": "J", "ꓗ": "K", "ꓡ": "L", "ꓟ": "M", "ꓠ": "N",
    "ꓳ": "O", "ꓑ": "P", "ꓛ": "Q", "ꓣ": "R", "ꓢ": "S", "ꓔ": "T", "ꓴ": "U",
    "ꓦ": "V", "ꓪ": "W", "ꓫ": "X", "ꓬ": "Y", "ꓜ": "Z",
    # Coptic
    "Ⲁ": "A", "Ⲃ": "B", "Ⲉ": "E", "Ⲕ": "K", "Ⲙ": "M", "Ⲛ": "N", "Ⲟ": "O",
    "Ⲣ": "P", "Ⲥ": "S", "Ⲧ": "T", "Ⲭ": "X", "Ⲍ": "Z", "Ⲩ": "U",
    # Latin small capitals and modifier letters
    "ᴀ": "A", "ʙ": "B", "ᴄ": "C", "ᴅ": "D", "ᴇ": "E", "ꜰ": "F", "ɢ": "G",
    "ʜ": "H", "ɪ": "I", "ᴊ": "J", "ᴋ": "K", "ʟ": "L", "ᴍ": "M", "ɴ": "N",
    "ᴏ": "O", "ᴘ": "P", "ʀ": "R", "ꜱ": "S", "ᴛ": "T", "ᴜ": "U", "ᴠ": "V",
    "ᴡ": "W", "ʏ": "Y", "ᴢ": "Z", "ı": "I",
    # Currency and letterlike signs that stand in for a letter
    "₮": "T", "₿": "B", "€": "E", "℮": "E", "K": "K", "ℓ": "L",
}

# Digits that stand in for letters. Used only for the near-miss rule, never to
# fold a symbol into a protected ticker, so "USDC" is not read as "USDT".
DIGIT_LOOKALIKES: dict[str, str] = {
    "0": "O", "1": "I", "5": "S", "8": "B", "2": "Z", "6": "G",
}

# Unicode categories that render as nothing or as a mark on the character before:
# combining marks and format characters (zero-width space, joiners, bidi marks).
INVISIBLE_CATEGORIES = frozenset({"Mn", "Me", "Cf"})

# Script names that are Latin or nothing at all; anything else in a ticker is a
# script change a reader will not see.
_NEUTRAL_SCRIPTS = frozenset({"Latin", "Common", "Inherited"})


@dataclass(frozen=True)
class CharacterNote:
    """One character of a symbol, and what a reader would see instead."""

    char: str
    codepoint: str
    name: str
    script: str
    looks_like: str | None
    invisible: bool

    def to_dict(self) -> dict[str, object]:
        return {
            "char": self.char,
            "codepoint": self.codepoint,
            "name": self.name,
            "script": self.script,
            "looks_like": self.looks_like,
            "invisible": self.invisible,
        }


@dataclass(frozen=True)
class Evidence:
    """One checked fact, in the order it should be shown to a reader."""

    kind: str
    label: str
    detail: str
    url: str | None = None

    def to_dict(self) -> dict[str, object]:
        return {"kind": self.kind, "label": self.label, "detail": self.detail, "url": self.url}


@dataclass(frozen=True)
class TokenFacts:
    """What the chain says about one contract. Every field is optional but the address."""

    chain: str
    address: str
    is_contract: bool = True
    symbol: str | None = None
    name: str | None = None
    decimals: int | None = None
    total_supply: str | None = None
    deployer: str | None = None
    deployer_tx: str | None = None
    deployer_source: str | None = None
    explorer_url: str | None = None
    reported_scam: bool = False


@dataclass(frozen=True)
class TokenVerdict:
    verdict: str
    headline: str
    reason: str
    imitated: ProtectedToken | None = None
    characters: tuple[CharacterNote, ...] = ()
    evidence: tuple[Evidence, ...] = ()
    signals: tuple[str, ...] = ()
    notes: tuple[str, ...] = ()

    @property
    def label(self) -> str:
        return VERDICT_LABELS[self.verdict]

    def to_dict(self) -> dict[str, object]:
        return {
            "verdict": self.verdict,
            "label": self.label,
            "headline": self.headline,
            "reason": self.reason,
            "imitated": (
                {
                    "chain": self.imitated.chain,
                    "address": self.imitated.address,
                    "symbol": self.imitated.symbol,
                    "name": self.imitated.name,
                    "decimals": self.imitated.decimals,
                    "note": self.imitated.note,
                }
                if self.imitated
                else None
            ),
            "characters": [note.to_dict() for note in self.characters],
            "evidence": [item.to_dict() for item in self.evidence],
            "signals": list(self.signals),
            "notes": list(self.notes),
        }


# --------------------------------------------------------------------- folding


def script_of(char: str) -> str:
    """A short script name from the character's own Unicode name."""

    if ord(char) < 128:
        return "Latin"
    name = unicodedata.name(char, "")
    if not name:
        return "Unknown"
    head = name.split(" ")[0]
    return head.title()


def character_notes(text: str | None) -> tuple[CharacterNote, ...]:
    """Every character of ``text`` that is not plain ASCII, with what it looks like.

    The notes are the evidence a reader needs to see the trick: the character, its
    codepoint, its Unicode name, the script it comes from and the Latin letter it
    stands in for. Characters that fold to themselves are not listed.
    """

    if not text:
        return ()
    notes: list[CharacterNote] = []
    for char in text:
        if ord(char) < 128:
            continue
        category = unicodedata.category(char)
        invisible = category in INVISIBLE_CATEGORIES or category in {"Zs", "Zl", "Zp"}
        looks_like = CONFUSABLES.get(char)
        if looks_like is None:
            # Fullwidth and mathematical forms carry the letter in their
            # compatibility decomposition, so the fold gives the letter directly.
            compatible = unicodedata.normalize("NFKC", char)
            if compatible != char and compatible.isascii() and compatible.isalnum():
                looks_like = compatible.upper()
        notes.append(
            CharacterNote(
                char=char,
                codepoint=f"U+{ord(char):04X}",
                name=unicodedata.name(char, "unnamed"),
                script=script_of(char),
                looks_like=looks_like,
                invisible=invisible,
            )
        )
    return tuple(notes)


def fold(text: str | None) -> str:
    """Fold a symbol or name to the ASCII a reader would read it as.

    NFKC first, so fullwidth, mathematical and Roman-numeral forms become the
    letters they are drawn as. Then invisible characters and whitespace are
    dropped, and the remaining confusables are mapped to their Latin letter.
    Characters with no mapping are left alone, so an unrecognised script still
    fails to match instead of being silently erased.
    """

    if not text:
        return ""
    out: list[str] = []
    for char in unicodedata.normalize("NFKC", text):
        category = unicodedata.category(char)
        if category in INVISIBLE_CATEGORIES or char.isspace():
            continue
        out.append(CONFUSABLES.get(char, char))
    return "".join(out).upper()


def canonical_key(text: str | None) -> str:
    """The comparison key: the folded text, letters and digits only."""

    return "".join(char for char in fold(text) if char.isalnum())


def digit_key(text: str | None) -> str:
    """The comparison key with digits read as the letters they resemble."""

    return "".join(DIGIT_LOOKALIKES.get(char, char) for char in canonical_key(text))


def has_non_ascii(text: str | None) -> bool:
    return any(ord(char) > 127 for char in text or "")


def scripts_in(text: str | None) -> tuple[str, ...]:
    """Distinct scripts in ``text``, ignoring Latin and the script-neutral ones."""

    found = []
    for char in unicodedata.normalize("NFKC", text or ""):
        script = script_of(char)
        if script in _NEUTRAL_SCRIPTS or script in found:
            continue
        found.append(script)
    return tuple(found)


def within_one_edit(left: str, right: str) -> bool:
    """True when the two keys differ by one insertion, deletion or substitution."""

    if left == right:
        return False
    if abs(len(left) - len(right)) > 1:
        return False
    if len(left) > len(right):
        left, right = right, left
    if len(left) == len(right):
        return sum(1 for a, b in zip(left, right) if a != b) == 1
    # right is one character longer
    for index in range(len(right)):
        if right[:index] + right[index + 1 :] == left:
            return True
    return False


# -------------------------------------------------------------------- registry


def chain_label(chain: str) -> str:
    if chain == TRON_CHAIN:
        return "TRON"
    try:
        return get_chain_config(chain).display_name
    except ChainUnavailableError:
        return chain


def protected_for_chain(chain: str) -> tuple[ProtectedToken, ...]:
    return tuple(token for token in PROTECTED_TOKENS if token.chain == chain)


def normalize_address(chain: str, address: str) -> str:
    """The form addresses are compared in: lower case for EVM, verbatim for TRON.

    TRON's base58check encoding is case-sensitive, so a TRON address is kept
    exactly as given and its checksum is verified by the caller.
    """

    cleaned = (address or "").strip()
    if chain == TRON_CHAIN:
        return cleaned
    return cleaned.lower()


def find_protected(chain: str, address: str) -> ProtectedToken | None:
    target = normalize_address(chain, address)
    for token in PROTECTED_TOKENS:
        if token.chain == chain and normalize_address(token.chain, token.address) == target:
            return token
    return None


def ticker_matches(key: str) -> tuple[ProtectedToken, ...]:
    """Every protected entry whose ticker reads as ``key``."""

    if not key:
        return ()
    hits: list[ProtectedToken] = []
    for token in PROTECTED_TOKENS:
        if key == canonical_key(token.symbol) or key == canonical_key(token.onchain_symbol or ""):
            hits.append(token)
    return tuple(hits)


def name_matches(key: str) -> tuple[ProtectedToken, ...]:
    if not key:
        return ()
    return tuple(token for token in PROTECTED_TOKENS if key == canonical_key(token.name))


def _preferred(hits: tuple[ProtectedToken, ...], chain: str) -> ProtectedToken:
    """The entry an impostor is imitating: the same chain if we have it."""

    for token in hits:
        if token.chain == chain:
            return token
    return hits[0]


# --------------------------------------------------------------------- verdict


def assess(facts: TokenFacts) -> TokenVerdict:
    """Decide what the contract at ``facts.address`` is, and show the working."""

    chain = facts.chain
    label = chain_label(chain)

    if not facts.is_contract:
        return TokenVerdict(
            verdict=VERDICT_NOT_A_CONTRACT,
            headline="No contract at this address",
            reason=(
                f"There is no contract code at this address on {label}. A token contract has "
                "code, so either the address is wrong or it is a wallet rather than a token."
            ),
            evidence=(
                Evidence(
                    kind="contract",
                    label="Contract code",
                    detail=f"No bytecode returned for {facts.address} on {label}.",
                ),
            ),
        )

    characters = character_notes(facts.symbol)
    evidence: list[Evidence] = []
    signals: list[str] = []
    notes: list[str] = []

    if facts.reported_scam:
        signals.append(SIGNAL_REPORTED_SCAM)
        evidence.append(
            Evidence(
                kind="flag",
                label="Reported as a scam",
                detail=(
                    "The address API this check reads flags the contract as a scam. That is that "
                    "source's judgement, reported as it gave it, not a finding of this check."
                ),
            )
        )

    protected = find_protected(chain, facts.address)
    if protected is not None:
        expected_symbol = protected.onchain_symbol or protected.symbol
        evidence.append(
            Evidence(
                kind="address",
                label="Contract address",
                detail=f"{facts.address} is the protected {protected.symbol} contract on {label}.",
                url=facts.explorer_url,
            )
        )
        evidence.append(
            Evidence(
                kind="symbol",
                label="Symbol the contract reports",
                detail=_symbol_detail(facts.symbol, expected_symbol),
            )
        )
        if protected.note:
            notes.append(protected.note)
        if facts.decimals is not None and facts.decimals != protected.decimals:
            signals.append(SIGNAL_DECIMALS_MISMATCH)
            notes.append(
                f"The contract reports {facts.decimals} decimals; {protected.symbol} on {label} "
                f"uses {protected.decimals}. The address is still the protected one."
            )
        if characters:
            notes.append(
                "The real token's own ticker uses characters outside ASCII, so a lookalike "
                "ticker is not evidence of anything by itself. The address is what decides."
            )
        return TokenVerdict(
            verdict=VERDICT_GENUINE,
            headline=f"Real {protected.symbol}",
            reason=(
                f"This is the {protected.symbol} contract on {label}. Anyone can deploy a token "
                f"called {protected.symbol}; only this address is the one that moves real "
                f"{protected.symbol}."
            ),
            imitated=protected,
            characters=characters,
            evidence=tuple(evidence),
            signals=tuple(signals),
            notes=tuple(notes),
        )

    # Not a protected address. Does the symbol or the name claim to be one?
    symbol_key = canonical_key(facts.symbol)
    name_key = canonical_key(facts.name)

    symbol_hits = ticker_matches(symbol_key)
    digit_hits = ticker_matches(digit_key(facts.symbol)) if symbol_key else ()
    name_hits = name_matches(name_key)

    if characters:
        signals.append(SIGNAL_NON_ASCII)
        if any(note.invisible for note in characters):
            signals.append(SIGNAL_INVISIBLE)
        if len(scripts_in(facts.symbol)) >= 2:
            signals.append(SIGNAL_MIXED_SCRIPTS)

    if symbol_hits:
        imitated = _preferred(symbol_hits, chain)
        signals.append(SIGNAL_SYMBOL_MATCH)
        evidence.extend(_character_evidence(facts, imitated, characters))
        return _impersonation(facts, imitated, evidence, characters, signals, notes, via="symbol")

    if digit_hits:
        imitated = _preferred(digit_hits, chain)
        signals.append(SIGNAL_DIGIT_LOOKALIKE)
        evidence.append(
            Evidence(
                kind="symbol",
                label="Symbol the contract reports",
                detail=(
                    f"{facts.symbol!r} reads as {imitated.symbol} once the digits are read as the "
                    "letters they are drawn like."
                ),
            )
        )
        evidence.extend(_character_evidence(facts, imitated, characters))
        return _impersonation(facts, imitated, evidence, characters, signals, notes, via="digits")

    if name_hits:
        imitated = _preferred(name_hits, chain)
        signals.append(SIGNAL_NAME_MATCH)
        evidence.append(
            Evidence(
                kind="name",
                label="Name the contract reports",
                detail=(
                    f"{facts.name!r} reads as {imitated.name}, the name of the protected "
                    f"{imitated.symbol} on {chain_label(imitated.chain)}."
                ),
            )
        )
        evidence.extend(_character_evidence(facts, imitated, characters))
        return _impersonation(facts, imitated, evidence, characters, signals, notes, via="name")

    if not facts.symbol:
        signals.append(SIGNAL_UNREADABLE)
        return TokenVerdict(
            verdict=VERDICT_UNVERIFIED,
            headline="Symbol could not be read",
            reason=(
                "The contract did not return a symbol, so there is nothing to compare with the "
                "protected list. A token that cannot report its own ticker is not a token a "
                "buyer can check by name."
            ),
            characters=characters,
            evidence=tuple(evidence),
            signals=tuple(signals),
            notes=tuple(notes),
        )

    near = _near_miss(symbol_key)
    if near is not None:
        signals.append(SIGNAL_NEAR_MISS)
        return TokenVerdict(
            verdict=VERDICT_SUSPICIOUS,
            headline=f"Not {near.symbol}: one character away",
            reason=(
                f"The symbol {facts.symbol!r} is one character away from {near.symbol} and the "
                f"address is not the protected {near.symbol} contract. A single changed "
                "character in a ticker is how a lookalike is built."
            ),
            imitated=near,
            characters=characters,
            evidence=(
                Evidence(
                    kind="symbol",
                    label="Symbol the contract reports",
                    detail=f"{facts.symbol!r} against the protected ticker {near.symbol!r}.",
                ),
                Evidence(
                    kind="address",
                    label="Contract address",
                    detail=(
                        f"{facts.address} is not the protected {near.symbol} contract on "
                        f"{chain_label(near.chain)}."
                    ),
                    url=facts.explorer_url,
                ),
            ),
            signals=tuple(signals),
            notes=tuple(notes),
        )

    reordered = _reordered_match(symbol_key)
    if reordered is not None:
        signals.append(SIGNAL_REORDERED)
        return TokenVerdict(
            verdict=VERDICT_SUSPICIOUS,
            headline=f"Not {reordered.symbol}: the same letters in another order",
            reason=(
                f"The symbol {facts.symbol!r} holds the letters of {reordered.symbol} in another "
                f"order, and the address is not the protected {reordered.symbol} contract. A "
                "reader scanning the ticker sees the letters they expect."
            ),
            imitated=reordered,
            characters=characters,
            evidence=(
                Evidence(
                    kind="symbol",
                    label="Symbol the contract reports",
                    detail=(
                        f"{facts.symbol!r} is an anagram of the protected ticker "
                        f"{reordered.symbol!r}."
                    ),
                ),
            )
            + tuple(evidence),
            signals=tuple(signals),
            notes=tuple(notes),
        )

    if SIGNAL_NON_ASCII in signals:
        return TokenVerdict(
            verdict=VERDICT_SUSPICIOUS,
            headline="Ticker uses characters that are not the ones they look like",
            reason=(
                "The symbol does not read as a protected ticker, but it is built from characters "
                "from another script or from characters that render as nothing. Read the contract "
                "address, not the ticker."
            ),
            characters=characters,
            evidence=tuple(evidence)
            + (
                Evidence(
                    kind="characters",
                    label="Characters outside ASCII",
                    detail=_character_summary(characters),
                ),
            ),
            signals=tuple(signals),
            notes=tuple(notes),
        )

    return TokenVerdict(
        verdict=VERDICT_UNVERIFIED,
        headline="Not on the protected list",
        reason=(
            f"Nothing about this contract matches the {len(PROTECTED_TOKENS)} protected contracts, "
            "so Cupel has no verdict on whether it is the token its ticker claims. That is not a "
            "clean bill of health: the check only knows the tokens on its list."
        ),
        characters=characters,
        evidence=tuple(evidence),
        signals=tuple(signals),
        notes=tuple(notes),
    )


def _impersonation(
    facts: TokenFacts,
    imitated: ProtectedToken,
    evidence: list[Evidence],
    characters: tuple[CharacterNote, ...],
    signals: list[str],
    notes: list[str],
    *,
    via: str,
) -> TokenVerdict:
    real_chain = chain_label(imitated.chain)
    if via == "symbol":
        headline = f"Not {imitated.symbol}: impostor contract"
        reason = (
            f"The ticker on this contract reads as {imitated.symbol}, but the address is not the "
            f"{imitated.symbol} contract on {real_chain}. A ticker is a claim, not an identity: "
            f"this contract is not {imitated.symbol}."
        )
    elif via == "digits":
        headline = f"Not {imitated.symbol}: digits standing in for letters"
        reason = (
            f"The ticker only reads as {imitated.symbol} if digits are read as letters, and the "
            f"address is not the {imitated.symbol} contract on {real_chain}."
        )
    else:
        headline = f"Not {imitated.symbol}: the name claims it"
        reason = (
            f"The contract's name reads as {imitated.name} while its address is not the "
            f"{imitated.symbol} contract on {real_chain}."
        )
    if facts.decimals is not None and facts.decimals != imitated.decimals:
        signals.append(SIGNAL_DECIMALS_MISMATCH)
        notes.append(
            f"It also reports {facts.decimals} decimals where real {imitated.symbol} on "
            f"{real_chain} reports {imitated.decimals}."
        )
    evidence.append(
        Evidence(
            kind="address",
            label="Contract address",
            detail=(
                f"{facts.address} is not {imitated.address}, the protected {imitated.symbol} "
                f"contract on {real_chain}."
            ),
            url=facts.explorer_url,
        )
    )
    return TokenVerdict(
        verdict=VERDICT_IMPERSONATION,
        headline=headline,
        reason=reason,
        imitated=imitated,
        characters=characters,
        evidence=tuple(evidence),
        signals=tuple(signals),
        notes=tuple(notes),
    )


def _reordered_match(key: str) -> ProtectedToken | None:
    """A symbol holding the letters of a protected ticker in another order."""

    if len(key) < 4 or not key.isascii():
        return None
    for token in PROTECTED_TOKENS:
        ticker = canonical_key(token.symbol)
        if key != ticker and len(key) == len(ticker) and sorted(key) == sorted(ticker):
            return token
    return None


def _near_miss(key: str) -> ProtectedToken | None:
    if not key or not key.isascii() or len(key) < 3:
        return None
    for token in PROTECTED_TOKENS:
        ticker = canonical_key(token.symbol)
        if within_one_edit(key, ticker):
            return token
    return None


def _character_evidence(
    facts: TokenFacts,
    imitated: ProtectedToken,
    characters: tuple[CharacterNote, ...],
) -> list[Evidence]:
    evidence = [
        Evidence(
            kind="symbol",
            label="Symbol the contract reports",
            detail=(
                f"{facts.symbol!r} reads as {imitated.symbol} once the characters are folded, "
                f"which is what a reader does without noticing."
            ),
        )
    ]
    if characters:
        evidence.append(
            Evidence(
                kind="characters",
                label="Characters outside ASCII",
                detail=_character_summary(characters),
            )
        )
    evidence.append(
        Evidence(
            kind="registry",
            label="The real contract",
            detail=(
                f"{imitated.symbol} on {chain_label(imitated.chain)} is {imitated.address}. "
                "That address is the identifier; the ticker is not."
            ),
        )
    )
    return evidence


def _character_summary(characters: tuple[CharacterNote, ...]) -> str:
    parts = []
    for note in characters:
        if note.invisible:
            parts.append(f"{note.codepoint} {note.name} (renders as nothing)")
        elif note.looks_like:
            parts.append(f"{note.char} {note.codepoint} {note.name} (drawn as {note.looks_like})")
        else:
            parts.append(f"{note.char} {note.codepoint} {note.name}")
    return "; ".join(parts)


def _symbol_detail(symbol: str | None, expected: str) -> str:
    if symbol is None:
        return f"The contract did not return a symbol; the protected ticker is {expected!r}."
    if symbol == expected:
        return f"{symbol!r}, as the protected contract reports."
    return f"{symbol!r}, where the protected ticker is {expected!r}."
