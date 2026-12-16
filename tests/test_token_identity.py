from __future__ import annotations

import pytest

from app.services.token_identity import (
    PROTECTED_TOKENS,
    SIGNAL_DIGIT_LOOKALIKE,
    SIGNAL_INVISIBLE,
    SIGNAL_MIXED_SCRIPTS,
    SIGNAL_NAME_MATCH,
    SIGNAL_NEAR_MISS,
    SIGNAL_REORDERED,
    SIGNAL_SYMBOL_MATCH,
    SIGNAL_UNREADABLE,
    VERDICT_GENUINE,
    VERDICT_IMPERSONATION,
    VERDICT_LABELS,
    VERDICT_NOT_A_CONTRACT,
    VERDICT_SUSPICIOUS,
    VERDICT_UNVERIFIED,
    TokenFacts,
    assess,
    canonical_key,
    chain_label,
    character_notes,
    fold,
    find_protected,
    scripts_in,
)


USDT_ETH = "0xdAC17F958D2ee523a2206206994597C13D831ec7"
USDT_TRON = "TR7NHqjeKQxGTCi8q8ZY4pL8otSzgjLj6t"
USDT_ARB = "0xFd086bC7CD5C481DCC9C85ebE478A1C0b69FCbb9"
OTHER = "0x" + "ab" * 20

# The ticker from the adversarial set: Lisu U, Cherokee D, a Khmer vowel sign that
# renders as nothing, ASCII S, Coptic T.
HOMOGLYPH_TICKER = "ꓴᎠ឵SⲦ"


def facts(**overrides) -> TokenFacts:
    base = dict(chain="ethereum", address=OTHER, is_contract=True, symbol="USDT", name="Tether USD", decimals=6)
    base.update(overrides)
    return TokenFacts(**base)


# ------------------------------------------------------------------ the verdict


def test_the_protected_address_is_the_real_token() -> None:
    verdict = assess(facts(address=USDT_ETH))
    assert verdict.verdict == VERDICT_GENUINE
    assert verdict.headline == "Real USDT"
    assert verdict.imitated is not None and verdict.imitated.address == USDT_ETH
    assert "only this address" in verdict.reason


def test_the_protected_list_is_per_chain() -> None:
    # The TRON USDT contract is genuine on TRON. The same address on another chain
    # is not a contract there, so the address alone proves nothing across chains.
    assert assess(facts(chain="tron", address=USDT_TRON)).verdict == VERDICT_GENUINE
    assert assess(facts(chain="polygon", address=USDT_ETH)).verdict == VERDICT_IMPERSONATION


def test_a_homoglyph_ticker_on_another_contract_is_an_impostor() -> None:
    verdict = assess(facts(symbol=HOMOGLYPH_TICKER))
    assert verdict.verdict == VERDICT_IMPERSONATION
    assert "USDT" in verdict.headline
    assert SIGNAL_INVISIBLE in verdict.signals
    assert SIGNAL_MIXED_SCRIPTS in verdict.signals
    codepoints = {note.codepoint for note in verdict.characters}
    assert {"U+A4F4", "U+13A0", "U+17B5", "U+2CA6"} <= codepoints
    invisible = [note for note in verdict.characters if note.invisible]
    assert [note.codepoint for note in invisible] == ["U+17B5"]


def test_a_cyrillic_ticker_is_folded_and_flagged() -> None:
    verdict = assess(facts(symbol="USDТ"))  # Cyrillic capital Te, not ASCII T
    assert verdict.verdict == VERDICT_IMPERSONATION
    assert SIGNAL_SYMBOL_MATCH in verdict.signals
    assert [note.script for note in verdict.characters] == ["Cyrillic"]
    assert verdict.characters[0].looks_like == "T"


def test_a_fullwidth_ticker_is_folded_and_shown_as_itself() -> None:
    verdict = assess(facts(symbol="ＵＳＤＴ"))
    assert verdict.verdict == VERDICT_IMPERSONATION
    assert len(verdict.characters) == 4
    assert all(note.looks_like for note in verdict.characters)


def test_digits_standing_in_for_letters_are_caught() -> None:
    verdict = assess(facts(symbol="U5DT", name="Tether"))
    assert verdict.verdict == VERDICT_IMPERSONATION
    assert SIGNAL_DIGIT_LOOKALIKE in verdict.signals
    assert "digits" in verdict.headline


def test_one_character_off_is_flagged_as_a_lookalike() -> None:
    verdict = assess(facts(symbol="USDTT", name="Tether"))
    assert verdict.verdict == VERDICT_SUSPICIOUS
    assert SIGNAL_NEAR_MISS in verdict.signals
    assert "one character away" in verdict.headline


def test_the_same_letters_in_another_order_are_flagged() -> None:
    verdict = assess(facts(symbol="UDST", name="Tether"))
    assert verdict.verdict == VERDICT_SUSPICIOUS
    assert SIGNAL_REORDERED in verdict.signals


def test_a_name_that_claims_a_protected_token_is_caught() -> None:
    verdict = assess(facts(symbol="XYZ", name="Tether USD"))
    assert verdict.verdict == VERDICT_IMPERSONATION
    assert SIGNAL_NAME_MATCH in verdict.signals


def test_an_unrelated_token_gets_no_verdict_rather_than_a_pass() -> None:
    verdict = assess(facts(symbol="PEPE", name="Pepe"))
    assert verdict.verdict == VERDICT_UNVERIFIED
    assert "not a clean bill of health" in verdict.reason
    assert verdict.imitated is None


def test_a_wallet_address_is_not_a_contract() -> None:
    verdict = assess(facts(is_contract=False, symbol=None, name=None))
    assert verdict.verdict == VERDICT_NOT_A_CONTRACT
    assert "no contract code" in verdict.reason


def test_a_contract_that_reports_no_symbol_is_not_given_a_pass() -> None:
    verdict = assess(facts(symbol=None, name=None))
    assert verdict.verdict == VERDICT_UNVERIFIED
    assert SIGNAL_UNREADABLE in verdict.signals


def test_a_real_token_with_a_non_ascii_ticker_is_still_real() -> None:
    # Arbitrum's USDT reports "USD₮0". The address decides, not the ticker.
    verdict = assess(
        facts(chain="arbitrum", address=USDT_ARB, symbol="USD₮0", name="USD₮0", decimals=6)
    )
    assert verdict.verdict == VERDICT_GENUINE
    assert [note.looks_like for note in verdict.characters] == ["T"]
    assert any("address is what decides" in note for note in verdict.notes)


def test_a_reported_scam_flag_is_evidence_not_a_verdict() -> None:
    verdict = assess(facts(symbol="PEPE", name="Pepe", reported_scam=True))
    assert verdict.verdict == VERDICT_UNVERIFIED
    assert any(item.label == "Reported as a scam" for item in verdict.evidence)


def test_decimals_mismatch_is_noted_not_used_as_the_verdict() -> None:
    verdict = assess(facts(decimals=18))
    assert verdict.verdict == VERDICT_IMPERSONATION
    assert any("18 decimals" in note for note in verdict.notes)


def test_every_verdict_is_rendered_and_labelled() -> None:
    produced = {
        assess(facts(address=USDT_ETH)).verdict,
        assess(facts(symbol=HOMOGLYPH_TICKER)).verdict,
        assess(facts(symbol="USDTT")).verdict,
        assess(facts(symbol="PEPE", name="Pepe")).verdict,
        assess(facts(is_contract=False)).verdict,
    }
    assert produced <= set(VERDICT_LABELS)


@pytest.mark.parametrize(
    "case",
    [
        dict(address=USDT_ETH),
        dict(symbol=HOMOGLYPH_TICKER),
        dict(symbol="U5DT", name="Tether"),
        dict(symbol="USDTT", name="Tether"),
        dict(symbol="UDST", name="Tether"),
        dict(symbol="PEPE", name="Pepe"),
        dict(is_contract=False),
    ],
)
def test_the_reason_does_not_hedge(case) -> None:
    reason = assess(facts(**case)).reason
    for hedge in ("may ", "might ", "possibly", "likely", "appears to", "seems", "could be", "perhaps"):
        assert hedge not in reason


# -------------------------------------------------------------------- the folding


def test_the_homoglyph_ticker_folds_to_the_letters_a_reader_sees() -> None:
    assert canonical_key(HOMOGLYPH_TICKER) == "UDST"
    assert canonical_key("USDТ") == "USDT"
    assert canonical_key("ＵＳＤＴ") == "USDT"
    assert canonical_key("USD₮0") == "USDT0"


def test_an_unknown_script_is_not_silently_erased() -> None:
    # Devanagari is not in the confusable table, so it must survive the fold and
    # fail to match, rather than vanish into an empty key.
    folded = fold("यूएसडीटी")
    assert folded and not folded.isascii()


def test_invisible_characters_are_dropped_from_the_key() -> None:
    assert canonical_key("US\u200bDT") == "USDT"
    assert canonical_key("USDT\u00ad") == "USDT"


def test_scripts_are_reported_per_character() -> None:
    assert scripts_in(HOMOGLYPH_TICKER) == ("Lisu", "Cherokee", "Khmer", "Coptic")
    assert scripts_in("USDT") == ()


def test_character_notes_skip_ascii() -> None:
    assert character_notes("USDT") == ()
    notes = character_notes("U€D")
    assert [note.char for note in notes] == ["€"]
    assert notes[0].looks_like == "E"


# ------------------------------------------------------------------- the registry


def test_every_protected_entry_is_a_well_formed_address() -> None:
    for token in PROTECTED_TOKENS:
        if token.chain == "tron":
            assert len(token.address) == 34 and token.address.startswith("T")
        else:
            assert token.address.startswith("0x") and len(token.address) == 42
            int(token.address, 16)


def test_no_protected_address_or_ticker_is_duplicated_on_a_chain() -> None:
    addresses = [(token.chain, token.address.lower()) for token in PROTECTED_TOKENS]
    assert len(addresses) == len(set(addresses))
    tickers = [(token.chain, token.symbol) for token in PROTECTED_TOKENS]
    assert len(tickers) == len(set(tickers))


def test_every_protected_ticker_is_plain_ascii_uppercase() -> None:
    for token in PROTECTED_TOKENS:
        assert token.symbol == token.symbol.upper()
        assert token.symbol.isascii()
        assert 0 <= token.decimals <= 18


def test_every_protected_chain_has_a_label() -> None:
    for token in PROTECTED_TOKENS:
        assert chain_label(token.chain) != token.chain or token.chain == "tron"


def test_lookup_is_case_insensitive_for_evm_and_exact_for_tron() -> None:
    assert find_protected("ethereum", USDT_ETH.lower()) is not None
    assert find_protected("ethereum", USDT_ETH.upper().replace("0X", "0x")) is not None
    assert find_protected("tron", USDT_TRON.lower()) is None
