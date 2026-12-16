"""Labelled address sources for the risk model, with provenance.

Each loader downloads a public list, keeps a checksum of what it read, and
writes a normalised JSON file under ``app/data/ml/labelled/``. The committed
files hold addresses and provenance only, so the repo carries the label set
without carrying anyone's raw chain data.

What each source is, and what it is not:

``scamsniffer``
    ScamSniffer's public address blacklist. Addresses their detector tied to
    scam and phishing operations. Used as the training positive class.

``etherscan_hack_alerts``
    Etherscan public name tags of the form "Hack Alert", applied to addresses
    tied to a reported hack. Etherscan does not publish whether a tagged
    address is the attacker, an intermediary or a loss address, so this set is
    kept out of training and used only as a cross-provider generalisation test.

``ofac_sanctions``
    ETH addresses on the US Treasury OFAC SDN list. Sanctions, not scam, and a
    different labelling process entirely. Held out as an external test set.

A source that cannot be rebuilt against the wallet feature schema is not used.
The Elliptic Bitcoin dataset is the standard example: its rows are anonymised
transaction ids with precomputed graph features and no address, so no ERC-20
transfer history can be attached to a row. See ``app/data/ml/README.md``.
"""

from __future__ import annotations

import hashlib
import json
import re
import urllib.request
import xml.etree.ElementTree as ET
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
LABEL_DIR = ROOT / "app" / "data" / "ml" / "labelled"

SCAMSNIFFER_URL = "https://raw.githubusercontent.com/scamsniffer/scam-database/main/blacklist/all.json"
ETHERSCAN_LABELS_URL = (
    "https://raw.githubusercontent.com/brianleect/etherscan-labels/main/data/etherscan/combined/combinedAllLabels.json"
)
OFAC_URL = "https://www.treasury.gov/ofac/downloads/sdn.xml"

ETH_ADDRESS = re.compile(r"^0x[0-9a-f]{40}$")


def _download(url: str, cache_dir: Path) -> bytes:
    cache_dir.mkdir(parents=True, exist_ok=True)
    cached = cache_dir / (hashlib.sha256(url.encode()).hexdigest()[:16] + ".bin")
    if cached.exists():
        return cached.read_bytes()
    request = urllib.request.Request(url, headers={"user-agent": "sentinel-ml-pipeline/0.2"})
    with urllib.request.urlopen(request, timeout=120) as response:
        payload = response.read()
    cached.write_bytes(payload)
    return payload


def _write(name: str, payload: dict) -> Path:
    LABEL_DIR.mkdir(parents=True, exist_ok=True)
    path = LABEL_DIR / f"{name}.json"
    path.write_text(json.dumps(payload, indent=2) + "\n")
    return path


def _clean(addresses) -> list[str]:
    seen: dict[str, None] = {}
    for address in addresses:
        key = str(address).strip().lower()
        if ETH_ADDRESS.match(key):
            seen.setdefault(key, None)
    return list(seen)


def scamsniffer(cache_dir: Path) -> dict:
    raw = _download(SCAMSNIFFER_URL, cache_dir)
    payload = json.loads(raw)
    addresses = _clean(payload.get("address") or [])
    return {
        "source": "scamsniffer",
        "label": "scam_or_phishing",
        "role": "train_positive",
        "url": SCAMSNIFFER_URL,
        "retrieved_at": date.today().isoformat(),
        "sha256": hashlib.sha256(raw).hexdigest(),
        "note": (
            "ScamSniffer public address blacklist. Their detector ties these addresses to scam or "
            "phishing operations; the list carries no per-address case detail, so a positive label "
            "means 'publicly reported scam infrastructure', not 'convicted attacker'."
        ),
        "count": len(addresses),
        "addresses": addresses,
    }


def etherscan_hack_alerts(cache_dir: Path) -> dict:
    raw = _download(ETHERSCAN_LABELS_URL, cache_dir)
    payload = json.loads(raw)
    addresses = []
    for address, entry in payload.items():
        name = str((entry or {}).get("name") or "")
        labels = [str(label) for label in (entry or {}).get("labels") or []]
        if "Hack Alert" in name or "hack-alert" in labels:
            addresses.append(address)
    addresses = _clean(addresses)
    return {
        "source": "etherscan_hack_alerts",
        "label": "hack_alert",
        "role": "external_test",
        "url": ETHERSCAN_LABELS_URL,
        "retrieved_at": date.today().isoformat(),
        "sha256": hashlib.sha256(raw).hexdigest(),
        "note": (
            "Addresses carrying an Etherscan 'Hack Alert' public name tag. Etherscan does not publish "
            "whether the tagged address is the attacker, an intermediary or a loss address, so this set "
            "is a cross-provider generalisation test, never training data."
        ),
        "count": len(addresses),
        "addresses": addresses,
    }


def ofac_sanctions(cache_dir: Path) -> dict:
    raw = _download(OFAC_URL, cache_dir)
    root = ET.fromstring(raw)
    addresses: list[str] = []
    # Each <id> block holds an <idType> and an <idNumber>; keep the ETH ones.
    for entry in root.iter():
        if not entry.tag.endswith("id"):
            continue
        id_type = None
        id_number = None
        for child in entry:
            if child.tag.endswith("idType"):
                id_type = (child.text or "").strip()
            elif child.tag.endswith("idNumber"):
                id_number = (child.text or "").strip()
        if id_type and id_type.endswith("ETH") and id_number:
            addresses.append(id_number)
    addresses = _clean(addresses)
    return {
        "source": "ofac_sanctions",
        "label": "sanctioned",
        "role": "external_test",
        "url": OFAC_URL,
        "retrieved_at": date.today().isoformat(),
        "sha256": hashlib.sha256(raw).hexdigest(),
        "note": (
            "ETH addresses on the US Treasury OFAC SDN list. Sanctions are a different labelling "
            "process from scam reports; used only as an external test of whether the model's notion of "
            "illicit wallet behaviour transfers across providers."
        ),
        "count": len(addresses),
        "addresses": addresses,
    }


def build(cache_dir: Path) -> dict[str, Path]:
    written = {}
    for name, loader in (
        ("scamsniffer", scamsniffer),
        ("etherscan_hack_alerts", etherscan_hack_alerts),
        ("ofac_sanctions", ofac_sanctions),
    ):
        payload = loader(cache_dir)
        written[name] = _write(name, payload)
        print(f"{name}: {payload['count']} addresses -> {written[name].relative_to(ROOT)}")
    return written


if __name__ == "__main__":
    build(Path("/tmp/sentinel-ml-cache/raw"))
