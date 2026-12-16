from __future__ import annotations

import logging
import sqlite3
import time
from pathlib import Path
from typing import Any, Callable
from uuid import uuid4

from app.core.addressing import EVM_CODEC, AddressCodec
from app.models.schemas import WatchlistAlert, WatchlistEntry
from app.services.web3_client import EthereumClient


logger = logging.getLogger(__name__)

ALERT_SCAN_LIMIT = 50


class WatchlistStore:
    """Watched wallets and movement alerts, stored alongside the analysis cache."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._initialize()

    def add(self, *, chain: str, address: str, label: str | None = None) -> WatchlistEntry:
        watch_id = uuid4().hex[:12]
        created_at = int(time.time())
        with self._connect() as connection:
            connection.execute(
                "insert into watchlist(watch_id, chain, address, label, created_at, last_checked_block) values (?, ?, ?, ?, ?, null)",
                (watch_id, chain, address, label or "", created_at),
            )
            connection.commit()
        return WatchlistEntry(
            watch_id=watch_id, chain=chain, address=address, label=label,
            created_at=created_at, last_checked_block=None,
        )

    def list(self) -> list[WatchlistEntry]:
        with self._connect() as connection:
            rows = connection.execute(
                "select watch_id, chain, address, label, created_at, last_checked_block from watchlist order by created_at desc"
            ).fetchall()
        return [
            WatchlistEntry(
                watch_id=row[0], chain=row[1], address=row[2], label=row[3] or None,
                created_at=row[4], last_checked_block=row[5],
            )
            for row in rows
        ]

    def delete(self, watch_id: str) -> bool:
        with self._connect() as connection:
            cursor = connection.execute("delete from watchlist where watch_id = ?", (watch_id,))
            connection.execute("delete from watchlist_alerts where watch_id = ?", (watch_id,))
            connection.commit()
        return cursor.rowcount > 0

    def set_checked(self, watch_id: str, block_number: int) -> None:
        with self._connect() as connection:
            connection.execute(
                "update watchlist set last_checked_block = ? where watch_id = ?",
                (block_number, watch_id),
            )
            connection.commit()

    def add_alerts(self, alerts: list[WatchlistAlert]) -> None:
        if not alerts:
            return
        with self._connect() as connection:
            connection.executemany(
                """
                insert or ignore into watchlist_alerts
                    (alert_id, watch_id, chain, watched_address, tx_hash, block_number, direction, counterparty, detected_at)
                values (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        alert.alert_id, alert.watch_id, alert.chain, alert.watched_address,
                        alert.tx_hash, alert.block_number, alert.direction, alert.counterparty,
                        alert.detected_at,
                    )
                    for alert in alerts
                ],
            )
            connection.commit()

    def list_alerts(self, limit: int = 100) -> list[WatchlistAlert]:
        with self._connect() as connection:
            rows = connection.execute(
                """
                select alert_id, watch_id, chain, watched_address, tx_hash, block_number, direction, counterparty, detected_at
                from watchlist_alerts
                order by detected_at desc
                limit ?
                """,
                (limit,),
            ).fetchall()
        return [
            WatchlistAlert(
                alert_id=row[0], watch_id=row[1], chain=row[2], watched_address=row[3],
                tx_hash=row[4], block_number=row[5], direction=row[6], counterparty=row[7],
                detected_at=row[8],
            )
            for row in rows
        ]

    def _initialize(self) -> None:
        with self._connect() as connection:
            connection.execute(
                """
                create table if not exists watchlist (
                    watch_id text primary key,
                    chain text not null,
                    address text not null,
                    label text not null default '',
                    created_at integer not null,
                    last_checked_block integer
                )
                """
            )
            connection.execute(
                """
                create table if not exists watchlist_alerts (
                    alert_id text primary key,
                    watch_id text not null,
                    chain text not null,
                    watched_address text not null,
                    tx_hash text not null,
                    block_number integer not null,
                    direction text not null,
                    counterparty text not null,
                    detected_at integer not null,
                    unique(watch_id, tx_hash, direction, counterparty)
                )
                """
            )
            connection.commit()

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.db_path, timeout=10)
        connection.execute("pragma busy_timeout = 10000")
        return connection


class WatchlistScanner:
    """Checks watched wallets for transfers since their last checked block.

    The first check only sets a baseline block (no alerts) so adding a wallet
    does not trigger a full-history scan.
    """

    def __init__(self, store: WatchlistStore, client_for: Callable[[str], EthereumClient]) -> None:
        self.store = store
        self.client_for = client_for

    def check_all(self) -> dict[str, Any]:
        checked = 0
        new_alerts: list[WatchlistAlert] = []
        warnings: list[str] = []
        for entry in self.store.list():
            try:
                new_alerts.extend(self.check_one(entry))
                checked += 1
            except Exception as exc:
                logger.warning("watchlist_check_failed", extra={"watch_id": entry.watch_id, "error_type": type(exc).__name__})
                warnings.append(f"{entry.address} on {entry.chain}: {type(exc).__name__}")
        return {"checked": checked, "new_alerts": len(new_alerts), "warnings": warnings}

    def check_one(self, entry: WatchlistEntry) -> list[WatchlistAlert]:
        client = self.client_for(entry.chain)
        _, latest = client.resolve_block_range(0, "latest")
        if entry.last_checked_block is None:
            self.store.set_checked(entry.watch_id, latest)
            return []
        from_block = entry.last_checked_block + 1
        if from_block > latest:
            return []
        logs = client.get_transfer_logs_for_participant(entry.address, from_block, latest)
        truncated = len(logs) > ALERT_SCAN_LIMIT
        alerts = [
            alert
            for log in logs[:ALERT_SCAN_LIMIT]
            if (alert := alert_from_log(entry, log, client.address_codec)) is not None
        ]
        self.store.add_alerts(alerts)
        self.store.set_checked(entry.watch_id, latest)
        if truncated:
            logger.warning("watchlist_scan_truncated", extra={"watch_id": entry.watch_id, "log_count": len(logs)})
        return alerts


def alert_from_log(
    entry: WatchlistEntry,
    log: dict[str, Any],
    codec: AddressCodec = EVM_CODEC,
) -> WatchlistAlert | None:
    topics = log.get("topics", [])
    if len(topics) < 3:
        return None
    sender = codec.from_topic(topics[1])
    recipient = codec.from_topic(topics[2])
    watched = entry.address.lower()
    if sender.lower() == watched:
        direction, counterparty = "outgoing", recipient
    elif recipient.lower() == watched:
        direction, counterparty = "incoming", sender
    else:
        return None
    tx_hash = log.get("transactionHash", "0x")
    if not isinstance(tx_hash, str):
        tx_hash = tx_hash.hex()
    return WatchlistAlert(
        alert_id=uuid4().hex[:12],
        watch_id=entry.watch_id,
        chain=entry.chain,
        watched_address=entry.address,
        tx_hash=tx_hash,
        block_number=int(log.get("blockNumber", 0)),
        direction=direction,
        counterparty=counterparty,
        detected_at=int(time.time()),
    )
