# Cupel

Cupel traces stolen crypto and tells an investigator where it went.

> The project was called Sentinel until 16 Dec 2026. The repository was renamed (GitHub redirects the old links) and the demo moved from `sentinel-avfp.onrender.com` to `cupel.onrender.com`.

Give it an address and a block range. It pulls every token and NFT transfer in that window, draws the money flow, runs rule checks, ranks the wallets downstream of the theft, and writes a report that a cyber-crime cell, a lawyer or a compliance team can hand to someone else.

Ethereum and TRON are both traced today. TRON is where Indian scam and laundering flow actually moves, as USDT on TRC-20, so it is traced with the same graph, the same exit hop and the same explainable ranking as Ethereum.

Live demo: <https://cupel.onrender.com/> (free tier, it sleeps when idle, first load takes about a minute)

## What it does

- **Trace.** Ingests historical ERC-20 and ERC-721 transfer logs from an EVM RPC provider, or TRC-20 transfers from TRON's HTTP API, decodes them with ABI-aware fallback, and builds a wallet-to-wallet flow graph.
- **Draw.** Renders the flow as an interactive Sankey or node-link graph, opening on the wallet you entered and its neighbours.
- **Check.** Rule checks flag peeling chains, splitter and mixer behaviour, fan-out, liquidity drains, flash loans, burn addresses and exchange touchpoints.
- **Rank.** A logistic model scores the wallets downstream of the exit hop, with the features that drove each score listed next to it.
- **Report.** Export the case as JSON or a print-ready PDF: plain-language summary, transfer timeline, suspected wallets, and a draft freeze / KYC-preservation request per exchange touchpoint.

The **exit hop** is the first transfer out of the traced wallet that does not land on a known exchange, a token contract, a protocol contract or a burn address. Everything after it is where the money is going, which is the part an investigator actually needs.

## Who it is for

Small and mid-size investigators. A state cyber-crime cell taking a crypto complaint with no tooling. A lawyer or insolvency practitioner tracing funds for a client. A compliance desk at a small exchange. They cannot buy Chainalysis, TRM or Elliptic, and most of them cannot read a raw block explorer. Cupel turns a block range into something they can act on, in plain language.

## What is free, what will be paid

The line: **free trace, explained risk, and the last mile.** The trace and the reasoning behind it stay open. What gets charged for later is running it at volume for a team, and the parts that need curated data or someone accountable behind the service.

**Free now**

| | |
| --- | --- |
| The trace engine | log ingestion, decoding, graph building, caching |
| The graph UI | Sankey and node-link views, focus, JSON and PDF export |
| The rule checks | the heuristics above, with thresholds you can tune per case |
| The risk model, as it stands | v0.2.0, provisional, described below |
| The demo | the hosted instance, free to use in a browser |
| The source | read it, run it locally, modify it (see [Licence](#licence)) |

**Paid later**

| | |
| --- | --- |
| Hosted runs at volume | larger block ranges, queued runs, no shared-demo limits |
| The label corpus | curated scam and benign labels, case outcomes, refreshed |
| The action layer | freeze requests, filings and exchange escalation with tracked follow-up |
| Team case management | shared cases, roles and an audit trail across an investigation team |
| API with an SLA | programmatic access with uptime and support commitments |

None of the paid tiers exist yet. There are no users, no pilots and no invoices.

## Where it actually is

Written plainly, because the demo is public and people will check:

- **Ethereum works.** The other EVM chains (Polygon, BNB Smart Chain, Arbitrum, Base) are wired through the same registry but have not been run against live RPC beyond a smoke test. Treat them as untested.
- **TRON works, TRC-20 only.** USDT and other TRC-20 tokens are traced from a wallet address. TRC-721 (NFT) transfers are not read, and a token contract as the trace root returns nothing: on TRON the trace starts from a wallet. See [TRON](#tron).
- **Block ranges are capped at 5 blocks by default** (`MAX_BLOCK_RANGE`). Wider ranges need a paid RPC plan; the cap is there so a demo request cannot burn a month of quota. Raise it deliberately.
- **The demo is demo-grade.** Render free tier sleeps after idle, saved cases and watchlists are locked on the public instance, and anything stored may be wiped.
- **The risk model is provisional** and the app says so wherever a score appears. See the next section.
- **The exchange registry is partial.** `app/data/exchanges.json` ships 41 Ethereum and 39 TRON wallets
  that explorers tag as belonging to an exchange, each with its tag and the URL it was read from. A wallet
  that is not in the file is unknown, not cleared: it can be an exchange the file does not cover.
- **No case has ever been used for training.** There are no solved cases yet.
- **The rule findings are the evidence.** The model only tells an investigator which wallet to read first.

## TRON

TRON is a first-class chain here, not a bolt-on. A trace takes a TRON wallet, a block range and returns the same graph, rule findings, exit hop and ranked wallets as an Ethereum case.

- **What is traced.** TRC-20 token transfers involving the address, in both directions, decoded with the same decoder as the EVM path. USDT is the case that matters: almost all Indian scam flow settles as USDT on TRON.
- **Addresses stay in their own form.** TRON addresses are base58 (`T...`). They are compared case-insensitively and always displayed exactly as the chain writes them.
- **Block ranges are wider.** TRON blocks are 3 seconds, so the same wall-clock window is about 4x the block count. `TRON_MAX_BLOCK_RANGE` defaults to 50,000 blocks (about 42 hours) instead of the 5-block EVM cap, because a TRON query is address-scoped and costs the same whatever the range.
- **The "Window" is a duration, not a block count.** The rule is "did this happen quickly", so the input is seconds: the default 24s is 2 blocks on Ethereum and 8 on TRON. Before this, the same 2-block window asked for 24s on Ethereum and 6s on TRON, and TRON carried a separate 20-block default to compensate. One conversion in `app/core/chains.py` turns the duration into the chain's blocks for every rule and every feature, capped at 60 blocks; when the cap binds, the payload says so.
- **What differs under the hood.** TRON has no `eth_getLogs`; the trace uses the address-scoped TRC-20 transfer endpoint, which returns no block number and no log index. Block numbers are derived from TRON's fixed 3-second slot grid and checked against `getblockbynum`; the log index is derived from the transfer itself so de-duplication still works. The adapter produces the same log shape the rest of the pipeline already consumes, which is why the graph builder, the rule engine, the feature builder and the risk model are not forked.
- **The model is the same model.** One feature schema (`cupel.ml.v2`), the same weights, the same per-wallet drivers. The scores were fitted on Ethereum wallet behaviour, so on TRON the note next to the ranking says the scores order the triage rather than calibrating a probability.

To try it, run locally with no extra configuration (the public TRON API is the default endpoint) and enter:

- Address: `TVvKwC3N8WVenMRjg7Wnx72rVaxsAkFXCe`
- Chain: TRON
- From block `88668674`, to block `88699874` (about 26 hours of a dispersal)

That address was named in a public Chainabuse report of an advance-fee fraud; the window covers the incoming payment and the split that followed. A `TRON_API_KEY` from TronGrid raises the rate limit; without one the public endpoint suspends for a few seconds when the free credit budget is exceeded, which makes wide traces slower.

## The risk model is provisional

The shipped model (`app/data/ml/risk_model.json`, version 0.2.0, trained 2026-12-15) is a logistic model over wallet behaviour. It is a ranking signal, not a probability, and the app prints that line next to every ranked list.

- Trained on 147 wallets from the public ScamSniffer scam and phishing blacklist against 135 ordinary wallets whose activity spread was matched to theirs, rebuilt from public Blockscout transfer history.
- Held-out ROC AUC 0.872, PR AUC 0.904, on 84 held-out wallets; both are upper bounds, because the busiest wallets were dropped when their history ran past the fetch page cap and the ones dropped were mostly ordinary. Full metrics and the limits in [`app/data/ml/MODEL_CARD.md`](app/data/ml/MODEL_CARD.md).
- It has been scored against two lists it never saw (Etherscan hack tags, OFAC sanctions) and separates them from ordinary wallets, which is the only evidence so far that it transfers.
- It will flag a legitimate wallet that moves value straight through, such as a trader or a bridge user, as suspicious. The sample is small and the negative class is assumed benign, not verified.
- The caveat text ships inside the model artifact, so the API note and the on-screen note always belong to the model that is actually loaded.

## Run it locally

Python 3.10 or newer, and an RPC URL with `eth_getLogs` (an Alchemy, Infura or QuickNode endpoint).

```bash
git clone https://github.com/Itzdroo/cupel.git
cd cupel
git checkout main                # the trunk the demo deploys from
python -m venv .venv
source .venv/bin/activate        # Windows: .\.venv\Scripts\Activate.ps1
pip install -r requirements.txt

export ETHEREUM_RPC_URL="https://eth-mainnet.g.alchemy.com/v2/YOUR_KEY"
python -m uvicorn app.main:app --reload
```

Open <http://127.0.0.1:8000>. The API docs are at `/docs` unless you set `PUBLIC_DEMO=true`, which turns them off along with cases, watchlists and complaint reports.

With Docker:

```bash
export ETHEREUM_RPC_URL="https://eth-mainnet.g.alchemy.com/v2/YOUR_KEY"
docker compose up --build
```

Settings are environment variables, read at startup:

| Variable | Default | What it does |
| --- | --- | --- |
| `ETHEREUM_RPC_URL` | `http://localhost:8545` | RPC endpoint for Ethereum |
| `POLYGON_RPC_URL`, `BSC_RPC_URL`, `ARBITRUM_RPC_URL`, `BASE_RPC_URL` | unset | Additional chains; unset means the chain is disabled |
| `MAX_BLOCK_RANGE` | `5` | Hard cap on blocks per request (EVM chains) |
| `TRON_API_URL` | `https://api.trongrid.io` | TRON HTTP API base URL |
| `TRON_API_KEY` | unset | TronGrid API key; raises the rate limit |
| `TRON_MAX_BLOCK_RANGE` | `50000` | Hard cap on blocks per TRON request |
| `TRON_MAX_TRACE_ADDRESSES` | `30` | Addresses followed per TRON trace |
| `TRON_MAX_ROWS_PER_ADDRESS` | `400` | TRC-20 transfers read per address before the trace says it truncated |
| `TRON_CALLS_PER_SECOND` | `5` | Client-side ceiling on TRON API calls |
| `ML_HISTORY_PAGES` | `2` | Pages of each ranked wallet's history fetched for scoring; `0` disables widening |
| `ML_HISTORY_WALLETS` | `25` | Most wallets widened per case, chosen by their case-window score; `0` disables widening |
| `BLOCK_CHUNK_SIZE` | `5000` | Log query size; large ranges split and retry automatically |
| `MAX_TOTAL_LOGS` | `20000` | Ceiling on decoded logs per request |
| `CACHE_ENABLED`, `CACHE_TTL_SECONDS` | `true`, `900` | SQLite result cache |
| `PERSISTENCE_PATH` | `data/analyzer_cache.sqlite3` | Where the cache lives |
| `ETHERSCAN_API_KEY` | unset | Better ABI decoding when set |
| `PUBLIC_DEMO` | `false` | Locks case, watchlist and complaint endpoints, hides `/docs` |
| `DATABASE_URL` | unset | Postgres for the optional usage analytics |

Run the tests:

```bash
pip install -r requirements-dev.txt
pytest
```

A first request that produces everything, including the risk panel:

- Address: `0x30dadfcbcf672a3be8fb67aacf001d56929ff7ea`
- From block `16905890`, to block `16905894`
- Mode: Automated Exploit Reconstruction

A first request on TRON, which needs no RPC key at all:

- Chain: TRON
- Address: `TVvKwC3N8WVenMRjg7Wnx72rVaxsAkFXCe`
- From block `88668674`, to block `88699874`
- Mode: Automated Exploit Reconstruction

## Run it on the demo

<https://cupel.onrender.com/> runs `main`, deployed by Render on every push to it.

- Free tier: the instance sleeps when nobody is using it. The first load can take a minute, and a request may time out while it wakes.
- The demo banner on the page is not decoration: the instance is shared, analyses are not private, and stored data can be wiped.
- Cases, watchlists and complaint reports are switched off there. Run it locally to use those.
- Block ranges are capped at 5 blocks, so pick a window where something happened.

## API

| Endpoint | What it does |
| --- | --- |
| `POST /api/analyze` | Run a trace and return the graph, findings and risk assessment |
| `GET /api/chains` | Which chains are configured, with address hint and default window |
| `POST /api/cases`, `GET /api/cases` | Save and reload analyses (local installs) |
| `POST /api/complaint-report` | Police-ready package with freeze request drafts (local installs) |
| `POST /api/watchlist`, `POST /api/watchlist/check` | Follow a wallet, record movements since the last check (local installs) |
| `GET /api/health` | Liveness |

## Licence

Source-available under the **Business Source License 1.1** (see [`LICENSE`](LICENSE), and [`LICENSE-SUMMARY.md`](LICENSE-SUMMARY.md) for the short version).

You can read the code, run it, change it and share it. You can run it in production to work the cases you or your organisation handle, including commercial and law-enforcement work. What you cannot do is offer Cupel, or a product built mainly on it, to other people on a paid or hosted basis as an alternative to ours. That restriction ends on the change date, **2030-12-16**, when the licence converts to the Mozilla Public License 2.0.

The Business Source License is not an open source licence. It is source-available, and it becomes open source on the change date.

## Status

Built by Dhruv Rajagopalan and Lakshya Budhauliya, with Kshitij Prabhu and Sinchana K. Not a registered company yet, no users yet. If you are an investigator who wants to try it on a real case, or you have a solved case you would let it learn from, that is the most useful thing you could send.
