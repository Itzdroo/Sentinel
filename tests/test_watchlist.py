from __future__ import annotations

from app.core.addressing import EVM_CODEC
from app.models.schemas import WatchlistEntry
from app.services.watchlist import WatchlistScanner, WatchlistStore, alert_from_log

from conftest import address


class StubClient:
    """Minimal stand-in for EthereumClient: fixed latest block, canned logs."""

    address_codec = EVM_CODEC

    def __init__(self, latest: int, logs: list[dict] | None = None) -> None:
        self.latest = latest
        self.logs = logs or []

    def resolve_block_range(self, from_block, to_block):
        return from_block, self.latest

    def get_transfer_logs_for_participant(self, address, from_block, to_block):
        return [log for log in self.logs if from_block <= int(log["blockNumber"]) <= to_block]


def make_log(*, frm: str, to: str, block: int) -> dict:
    return {
        "topics": ["0xddf252ad", "0x" + frm[2:].rjust(64, "0"), "0x" + to[2:].rjust(64, "0")],
        "transactionHash": "0x" + "ef" * 32,
        "blockNumber": block,
        "logIndex": 0,
    }


def test_store_crud(tmp_path):
    store = WatchlistStore(tmp_path / "w.db")
    entry = store.add(chain="ethereum", address=address("watch"), label="suspect")
    assert entry.last_checked_block is None
    entries = store.list()
    assert len(entries) == 1 and entries[0].label == "suspect"
    store.set_checked(entry.watch_id, 500)
    assert store.list()[0].last_checked_block == 500
    assert store.delete(entry.watch_id) is True
    assert store.list() == []
    assert store.delete(entry.watch_id) is False


def test_first_check_sets_baseline_without_alerts(tmp_path):
    store = WatchlistStore(tmp_path / "w.db")
    entry = store.add(chain="ethereum", address=address("watch"))
    scanner = WatchlistScanner(store, lambda chain: StubClient(latest=1000))
    result = scanner.check_all()
    assert result == {"checked": 1, "new_alerts": 0, "warnings": []}
    assert store.list()[0].last_checked_block == 1000


def test_second_check_produces_alerts(tmp_path):
    store = WatchlistStore(tmp_path / "w.db")
    watched = address("watch")
    entry = store.add(chain="ethereum", address=watched)
    logs = [
        make_log(frm=watched, to=address("dest"), block=1100),
        make_log(frm=address("src"), to=watched, block=1101),
    ]
    clients = {"calls": 0}

    def client_for(chain):
        clients["calls"] += 1
        # first call: baseline at 1000; second call: latest 1200 with logs
        return StubClient(latest=1000 if clients["calls"] == 1 else 1200, logs=logs)

    scanner = WatchlistScanner(store, client_for)
    scanner.check_all()
    result = scanner.check_all()
    assert result["new_alerts"] == 2
    alerts = store.list_alerts()
    directions = {alert.direction for alert in alerts}
    assert directions == {"incoming", "outgoing"}
    assert all(alert.watched_address == watched for alert in alerts)
    assert store.list()[0].last_checked_block == 1200


def test_alert_from_log_direction():
    watched = address("watch")
    entry = WatchlistEntry(watch_id="w1", chain="ethereum", address=watched, created_at=1)
    out = alert_from_log(entry, make_log(frm=watched, to=address("dest"), block=5))
    assert out.direction == "outgoing" and out.counterparty.lower() == address("dest")
    inc = alert_from_log(entry, make_log(frm=address("src"), to=watched, block=5))
    assert inc.direction == "incoming" and inc.counterparty.lower() == address("src")
    none = alert_from_log(entry, make_log(frm=address("aaa"), to=address("bbb"), block=5))
    assert none is None
