from __future__ import annotations

import csv
import hashlib
import io
import logging
import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

logger = logging.getLogger(__name__)

EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}$")

EVENT_VISIT = "visit"
EVENT_ANALYSIS = "analysis"
EVENT_TOKEN_CHECK = "token_check"


def hash_visitor(ip: str | None, user_agent: str | None, salt: str) -> str:
    """Pseudonymous visitor id: salted hash of IP + user agent.

    Raw IPs are never stored, only the hash, so usage can be counted without
    keeping identifiable visitor data.
    """
    raw = f"{salt}|{ip or 'unknown'}|{user_agent or 'unknown'}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


class AnalyticsStore:
    """Anonymous usage events and update-list signups.

    Uses Postgres when DATABASE_URL is set so data survives Render's
    ephemeral filesystem; otherwise falls back to a local SQLite file for
    development and tests.
    """

    def __init__(self, *, database_url: str | None, sqlite_path: Path, salt: str = "sentinel-demo-analytics") -> None:
        self.database_url = self._normalize_url(database_url)
        self.sqlite_path = sqlite_path
        self.salt = salt
        if self.database_url is None:
            self.sqlite_path.parent.mkdir(parents=True, exist_ok=True)
        self._initialize()

    @staticmethod
    def _normalize_url(url: str | None) -> str | None:
        if not url:
            return None
        if url.startswith("postgres://"):
            return "postgresql://" + url[len("postgres://"):]
        return url

    @property
    def backend(self) -> str:
        return "postgres" if self.database_url else "sqlite"

    def visitor_hash(self, ip: str | None, user_agent: str | None) -> str:
        return hash_visitor(ip, user_agent, self.salt)

    # -- storage backends ---------------------------------------------------

    def _sqlite(self) -> sqlite3.Connection:
        return sqlite3.connect(self.sqlite_path)

    def _initialize(self) -> None:
        if self.database_url:
            import psycopg

            with psycopg.connect(self.database_url) as connection:
                connection.execute(
                    """
                    create table if not exists events (
                        id bigserial primary key,
                        event_type text not null,
                        visitor_hash text,
                        created_at timestamptz not null default now()
                    )
                    """
                )
                connection.execute("create index if not exists events_type_created on events (event_type, created_at)")
                connection.execute(
                    """
                    create table if not exists signups (
                        id bigserial primary key,
                        email text not null,
                        consent boolean not null default true,
                        created_at timestamptz not null default now()
                    )
                    """
                )
                connection.execute("create unique index if not exists signups_email_unique on signups (lower(email))")
        else:
            with self._sqlite() as connection:
                connection.execute(
                    """
                    create table if not exists events (
                        id integer primary key autoincrement,
                        event_type text not null,
                        visitor_hash text,
                        created_at text not null
                    )
                    """
                )
                connection.execute("create index if not exists events_type_created on events (event_type, created_at)")
                connection.execute(
                    """
                    create table if not exists signups (
                        id integer primary key autoincrement,
                        email text not null,
                        consent integer not null default 1,
                        created_at text not null
                    )
                    """
                )
                connection.execute("create unique index if not exists signups_email_unique on signups (email collate nocase)")

    # -- events ---------------------------------------------------------------

    def record_event(self, event_type: str, *, visitor_hash: str | None = None) -> None:
        if self.database_url:
            import psycopg

            with psycopg.connect(self.database_url) as connection:
                connection.execute(
                    "insert into events(event_type, visitor_hash) values (%s, %s)",
                    (event_type, visitor_hash),
                )
        else:
            with self._sqlite() as connection:
                connection.execute(
                    "insert into events(event_type, visitor_hash, created_at) values (?, ?, ?)",
                    (event_type, visitor_hash, datetime.now(timezone.utc).isoformat()),
                )

    def safe_record_event(self, event_type: str, *, visitor_hash: str | None = None) -> None:
        """Record an event without ever breaking the request path."""
        try:
            self.record_event(event_type, visitor_hash=visitor_hash)
        except Exception:
            logger.warning(
                "analytics_event_failed",
                extra={"event_name": "analytics", "event_type": event_type},
                exc_info=True,
            )

    # -- signups ----------------------------------------------------------------

    def add_signup(self, *, email: str, consent: bool) -> dict[str, object]:
        email = email.strip().lower()
        if not EMAIL_RE.match(email):
            raise ValueError("invalid email address")
        created = self._insert_signup(email=email, consent=consent)
        return {"ok": True, "already_registered": not created}

    def _insert_signup(self, *, email: str, consent: bool) -> bool:
        """True when a new row was created, False when the email already existed."""
        if self.database_url:
            import psycopg

            with psycopg.connect(self.database_url) as connection:
                row = connection.execute(
                    "insert into signups(email, consent) values (%s, %s) on conflict (lower(email)) do nothing returning id",
                    (email, consent),
                ).fetchone()
                return row is not None
        with self._sqlite() as connection:
            cursor = connection.execute(
                "insert or ignore into signups(email, consent, created_at) values (?, ?, ?)",
                (email, 1 if consent else 0, datetime.now(timezone.utc).isoformat()),
            )
            return cursor.rowcount > 0

    def list_signups(self) -> list[dict[str, object]]:
        if self.database_url:
            import psycopg

            with psycopg.connect(self.database_url) as connection:
                rows = connection.execute("select id, email, consent, created_at from signups order by id").fetchall()
                return [
                    {"id": row[0], "email": row[1], "consent": bool(row[2]), "created_at": row[3].isoformat()}
                    for row in rows
                ]
        with self._sqlite() as connection:
            rows = connection.execute("select id, email, consent, created_at from signups order by id").fetchall()
            return [
                {"id": row[0], "email": row[1], "consent": bool(row[2]), "created_at": row[3]}
                for row in rows
            ]

    def signups_csv(self) -> str:
        buffer = io.StringIO()
        writer = csv.writer(buffer)
        writer.writerow(["id", "email", "consent", "created_at"])
        for row in self.list_signups():
            writer.writerow([row["id"], row["email"], row["consent"], row["created_at"]])
        return buffer.getvalue()

    # -- summary ------------------------------------------------------------------

    def summary(self) -> dict[str, object]:
        visits, unique_visitors = self._count_events(EVENT_VISIT)
        analyses, unique_analysts = self._count_events(EVENT_ANALYSIS)
        token_checks, unique_checkers = self._count_events(EVENT_TOKEN_CHECK)
        return {
            "visits": visits,
            "unique_visitors": unique_visitors,
            "analyses": analyses,
            "unique_analysts": unique_analysts,
            "token_checks": token_checks,
            "unique_token_checkers": unique_checkers,
            "signups": len(self.list_signups()),
            "daily": self._daily_counts(),
            "backend": self.backend,
        }

    def _count_events(self, event_type: str) -> tuple[int, int]:
        if self.database_url:
            import psycopg

            with psycopg.connect(self.database_url) as connection:
                row = connection.execute(
                    "select count(*), count(distinct visitor_hash) from events where event_type = %s",
                    (event_type,),
                ).fetchone()
        else:
            with self._sqlite() as connection:
                row = connection.execute(
                    "select count(*), count(distinct visitor_hash) from events where event_type = ?",
                    (event_type,),
                ).fetchone()
        return int(row[0]), int(row[1])

    def _daily_counts(self, days: int = 14) -> list[dict[str, object]]:
        if self.database_url:
            import psycopg

            with psycopg.connect(self.database_url) as connection:
                rows = connection.execute(
                    """
                    select created_at::date::text as day, event_type, count(*)
                    from events
                    where created_at >= now() - make_interval(days => %s)
                    group by day, event_type
                    order by day
                    """,
                    (days,),
                ).fetchall()
        else:
            with self._sqlite() as connection:
                rows = connection.execute(
                    """
                    select date(created_at) as day, event_type, count(*)
                    from events
                    where created_at >= datetime('now', ?)
                    group by day, event_type
                    order by day
                    """,
                    (f"-{days} days",),
                ).fetchall()
        return [{"day": row[0], "event_type": row[1], "count": int(row[2])} for row in rows]
