# Labelled address sources

These files are generated, not authored. Run:

```bash
python scripts/ml/sources.py
```

It writes one JSON file per source here: the addresses, the source URL, the
SHA-256 of the bytes it read, the retrieval date, and a note on what the label
does and does not mean.

| Source | Role | What the label means |
| --- | --- | --- |
| `scamsniffer.json` | training positive class | Publicly reported scam or phishing infrastructure |
| `etherscan_hack_alerts.json` | external test only | An Etherscan "Hack Alert" tag; the tag does not say whether the address is the attacker, an intermediary or a loss address |
| `ofac_sanctions.json` | external test only | On the US Treasury SDN list; sanctions, not scam reports |

They are kept out of version control because they are third-party lists that
change without notice: a stale committed copy would quietly become the thing
the model is trained on. The provenance travels with each generated file, and
`models/manifest.json` records the hash of the exact row set each model version
was trained on.
