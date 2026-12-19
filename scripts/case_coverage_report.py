"""Run one case at several trace depths and report what the fetch reached.

This is the measurement behind the coverage claim: how many wallets a trace
actually asked the chain about, and what share of the case's value sits on the
trail it could build. Run it at two depths and compare.

    python scripts/case_coverage_report.py \
        --address TVvKwC3N8WVenMRjg7Wnx72rVaxsAkFXCe \
        --from-block 88668674 --to-block 88699874 --depths 1,2 \
        --cache-dir /tmp/tron-cache

TRON's public API throttles hard, so every response is cached on disk: a run
that hits its time budget can simply be started again and picks up where it
stopped. Use ``--max-seconds`` to bound one invocation.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import json as jsonlib
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.core.config import Settings  # noqa: E402
from app.models.schemas import AnalyzeRequest  # noqa: E402
from app.services.pipeline import FlowAnalyzer  # noqa: E402
from app.services.tron_client import TronClient  # noqa: E402


class TimeBudgetExceeded(BaseException):
    """Raised to stop a run cleanly; the cache keeps the progress.

    A BaseException on purpose: the chain client catches Exception broadly and
    would turn this into a retryable RPC failure, and a deliberate stop must not
    be retried.
    """


class CachedResponse:
    def __init__(self, payload: dict, status_code: int = 200) -> None:
        self._payload = payload
        self.status_code = status_code

    def json(self) -> dict:
        return self._payload


class CachingSession:
    """A requests-like session that keeps TRON responses on disk."""

    def __init__(self, cache_dir: Path, max_seconds: float | None = None) -> None:
        self.cache_dir = Path(cache_dir)
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.max_seconds = max_seconds
        self.started = time.monotonic()
        self.hits = 0
        self.misses = 0

    def _path(self, method: str, url: str, params: dict | None, body: dict | None) -> Path:
        raw = jsonlib.dumps({"m": method, "u": url, "p": params, "b": body}, sort_keys=True)
        return self.cache_dir / (hashlib.sha256(raw.encode()).hexdigest()[:32] + ".json")

    def request(self, method, url, params=None, json=None, headers=None, timeout=None):  # noqa: A002
        path = self._path(method, url, params, json)
        if path.exists():
            self.hits += 1
            return CachedResponse(jsonlib.loads(path.read_text()))
        if self.max_seconds is not None and time.monotonic() - self.started > self.max_seconds:
            raise TimeBudgetExceeded(path.name)
        import requests

        self.misses += 1
        response = requests.request(method.upper(), url, params=params, json=json, headers=headers, timeout=timeout)
        if response.status_code == 200:
            path.write_text(jsonlib.dumps(response.json()))
        return CachedResponse(response.json() if response.content else {}, response.status_code)


def summarize(payload) -> dict:
    coverage = payload.coverage
    trail = payload.trail
    conservation = payload.conservation
    return {
        "raw_logs": payload.metadata.raw_log_count,
        "decoded_events": payload.metadata.decoded_event_count,
        "wallets_queried": coverage.wallets_queried if coverage else None,
        "wallets_discovered": coverage.wallets_discovered if coverage else None,
        "wallets_not_queried": coverage.wallets_not_queried if coverage else None,
        "depth_reached": coverage.depth_reached if coverage else None,
        "inflow_from_unqueried_share": coverage.inflow_from_unqueried_share if coverage else None,
        "truncated_addresses": len(coverage.truncated) if coverage else 0,
        "trail_hops": len(trail.hops) if trail else 0,
        "trail_value": trail.value_on_trail if trail else None,
        "root_outflow": trail.root_outflow if trail else None,
        "attributed_value": trail.attributed_value if trail else None,
        "attributed_depth": trail.attributed_depth if trail else None,
        "attributed_share_of_root": trail.attributed_share_of_root if trail else None,
        "case_value": trail.case_value if trail else None,
        "trail_value_share": trail.value_share if trail else None,
        "dust_links": len(trail.dust_links) if trail else 0,
        "peel_hops": sum(1 for hop in trail.hops if hop.method == "time_adjacent_peel") if trail else 0,
        "wallets_needing_opening_balance": conservation.wallets_needing_opening_balance if conservation else None,
        "balance_lookups": conservation.balance_lookups if conservation else None,
        "unexplained_wallets": len(conservation.unexplained_wallets) if conservation else None,
        "warnings": len(payload.metadata.warnings),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--address", required=True)
    parser.add_argument("--from-block", type=int, required=True)
    parser.add_argument("--to-block", default="latest")
    parser.add_argument("--depths", default="1,2")
    parser.add_argument("--cache-dir", default="/tmp/tron-cache")
    parser.add_argument("--transport", default="trongrid", choices=["trongrid", "tronscan"])
    parser.add_argument("--max-seconds", type=float, default=None)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()

    settings = Settings.from_env()
    print(
        json.dumps(
            {
                "settings": {
                    "contract_filter": settings.tron_contract_filter,
                    "max_trace_addresses": settings.tron_max_trace_addresses,
                    "max_rows_per_address": settings.tron_max_rows_per_address,
                    "calls_per_second": settings.tron_calls_per_second,
                }
            }
        ),
        flush=True,
    )
    results: dict[str, dict] = {}
    for depth in [int(part) for part in args.depths.split(",")]:
        if args.transport == "tronscan":
            from tronscan_session import TronscanSession

            session = TronscanSession(Path(args.cache_dir))
        else:
            session = CachingSession(Path(args.cache_dir), max_seconds=args.max_seconds)
        analyzer = FlowAnalyzer(settings)
        client = TronClient(settings, api_url=settings.tron_api_url, session=session)
        analyzer._clients["tron"] = client
        analyzer._provider_fingerprints["tron"] = "coverage-report"
        request = AnalyzeRequest(
            target=args.address,
            from_block=args.from_block,
            to_block=int(args.to_block) if str(args.to_block).isdigit() else "latest",
            max_depth=depth,
            chain="tron",
            use_cache=False,
        )
        try:
            payload = analyzer.analyze(request)
        except TimeBudgetExceeded:
            print(
                json.dumps({"depth": depth, "status": "time budget reached", "cache_hits": session.hits, "cache_misses": session.misses}),
                flush=True,
            )
            return 2
        summary = summarize(payload)
        summary["depth_requested"] = depth
        summary["cache_hits"] = getattr(session, "hits", getattr(session, "cache_hits", 0))
        summary["cache_misses"] = getattr(session, "misses", getattr(session, "calls", 0))
        results[str(depth)] = summary
        print(json.dumps(summary) if args.json else f"depth {depth}: {json.dumps(summary)}", flush=True)

    if args.json:
        print(json.dumps(results))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
