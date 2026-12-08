"""Immich album mover.

Keeps each photo only in the album it was added to most recently. When a
photo is in several of your albums, it is removed from all but the newest
one, so moving a photo between folders on the phone moves it between
albums in Immich too (the Immich app only ever adds photos to albums).

Reads album membership and the time each photo was added to each album
from Immich's database (read-only), and removes photos from albums through
the Immich API, like the web app does. Photos themselves are never deleted.
"""

from __future__ import annotations

import json
import logging
import os
import signal
import sys
import time
import urllib.error
import urllib.request
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

import psycopg

log = logging.getLogger("album-mover")


def _env_bool(name: str, default: bool) -> bool:
    value = os.environ.get(name)
    if value is None or value.strip() == "":
        return default
    return value.strip().lower() in ("1", "true", "yes", "on")


def _env_list(name: str) -> list[str]:
    value = os.environ.get(name, "")
    return [item.strip() for item in value.split(",") if item.strip()]


@dataclass
class Config:
    immich_url: str
    api_key: str
    db_host: str
    db_port: int
    db_user: str
    db_password: str
    db_name: str
    interval: int = 15
    dry_run: bool = True
    ignore_albums: list[str] = field(default_factory=list)
    only_albums: list[str] = field(default_factory=list)
    skip_shared: bool = True
    bounce_hours: float = 48
    max_removals: int = 200
    state_file: Path = Path("/data/state.json")

    @classmethod
    def from_env(cls) -> "Config":
        missing = [
            name
            for name in ("IMMICH_URL", "IMMICH_API_KEY", "DB_HOSTNAME", "DB_PASSWORD")
            if not os.environ.get(name)
        ]
        if missing:
            sys.exit(f"Missing required settings: {', '.join(missing)}")
        return cls(
            immich_url=os.environ["IMMICH_URL"].rstrip("/"),
            api_key=os.environ["IMMICH_API_KEY"],
            db_host=os.environ["DB_HOSTNAME"],
            db_port=int(os.environ.get("DB_PORT", "5432")),
            db_user=os.environ.get("DB_USERNAME", "postgres"),
            db_password=os.environ["DB_PASSWORD"],
            db_name=os.environ.get("DB_DATABASE_NAME", "immich"),
            interval=int(os.environ.get("INTERVAL_SECONDS", "15")),
            dry_run=_env_bool("DRY_RUN", True),
            ignore_albums=_env_list("IGNORE_ALBUMS"),
            only_albums=_env_list("ONLY_ALBUMS"),
            skip_shared=_env_bool("SKIP_SHARED_ALBUMS", True),
            bounce_hours=float(os.environ.get("BOUNCE_WINDOW_HOURS", "48")),
            max_removals=int(os.environ.get("MAX_REMOVALS_PER_RUN", "200")),
            state_file=Path(os.environ.get("STATE_FILE", "/data/state.json")),
        )


class ImmichApi:
    def __init__(self, base_url: str, api_key: str):
        # Accept both http://host:2283 and http://host:2283/api.
        self.base = base_url if base_url.endswith("/api") else base_url + "/api"
        self.api_key = api_key

    def _request(self, method: str, path: str, body: object | None = None) -> object:
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.base + path, data=data, method=method)
        req.add_header("x-api-key", self.api_key)
        req.add_header("Accept", "application/json")
        if data is not None:
            req.add_header("Content-Type", "application/json")
        with urllib.request.urlopen(req, timeout=30) as resp:
            raw = resp.read()
        return json.loads(raw) if raw else None

    def me(self) -> dict:
        return self._request("GET", "/users/me")  # type: ignore[return-value]

    def remove_from_album(self, album_id: str, asset_ids: list[str]) -> list[dict]:
        return self._request("DELETE", f"/albums/{album_id}/assets", {"ids": asset_ids})  # type: ignore[return-value]


# Every album membership of the user's own photos, in albums the user owns,
# for photos that are in two or more of those albums. Oldest first.
MEMBERSHIP_SQL = """
WITH eligible AS (
    SELECT aa."assetId" AS asset_id,
           aa."albumId" AS album_id,
           al."albumName" AS album_name,
           aa."createdAt" AS added_at
    FROM album_asset aa
    JOIN album al ON al.id = aa."albumId" AND al."deletedAt" IS NULL
    JOIN album_user owner_row
      ON owner_row."albumId" = al.id
     AND owner_row.role = 'owner'
     AND owner_row."userId" = %(user_id)s
    JOIN asset a ON a.id = aa."assetId"
     AND a."ownerId" = %(user_id)s
     AND a."deletedAt" IS NULL
    WHERE NOT (lower(al."albumName") = ANY(%(ignore)s))
      AND (%(all_albums)s OR lower(al."albumName") = ANY(%(only)s))
      AND (NOT %(skip_shared)s OR NOT EXISTS (
            SELECT 1 FROM album_user other
            WHERE other."albumId" = al.id AND other.role <> 'owner'))
)
SELECT asset_id::text, album_id::text, album_name, added_at
FROM eligible
WHERE asset_id IN (
    SELECT asset_id FROM eligible GROUP BY asset_id HAVING count(*) > 1)
ORDER BY asset_id, added_at
"""


@dataclass
class Membership:
    asset_id: str
    album_id: str
    album_name: str
    added_at: datetime


@dataclass
class Plan:
    # album_id -> asset ids to remove from it
    removals: dict[str, list[str]]
    album_names: dict[str, str]
    # photos left alone because they keep coming back (copy on the phone)
    bouncing: list[str]
    # photos left alone because two albums share the newest timestamp
    ties: list[str]


class State:
    """Remembers which photos were removed from which albums, and when.

    If the same photo has to be removed from the same album a second time
    within the window, a copy of it is still in that folder on the phone and
    the Immich app keeps adding it back. Such photos are left alone.
    """

    def __init__(self, path: Path, window: timedelta):
        self.path = path
        self.window = window
        self.removed: dict[str, dict[str, str]] = {}
        self.reported_bounces: set[str] = set()
        if path.exists():
            try:
                self.removed = json.loads(path.read_text()).get("removed", {})
            except (OSError, ValueError) as err:
                log.warning("Could not read %s, starting fresh: %s", path, err)

    def prune(self, now: datetime) -> None:
        cutoff = now - self.window
        for asset_id in list(self.removed):
            albums = {
                album_id: when
                for album_id, when in self.removed[asset_id].items()
                if datetime.fromisoformat(when) > cutoff
            }
            if albums:
                self.removed[asset_id] = albums
            else:
                del self.removed[asset_id]
        self.reported_bounces &= set(self.removed)

    def was_removed(self, asset_id: str, album_id: str) -> bool:
        return album_id in self.removed.get(asset_id, {})

    def record(self, asset_id: str, album_id: str, now: datetime) -> None:
        self.removed.setdefault(asset_id, {})[album_id] = now.isoformat()

    def save(self) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps({"removed": self.removed}))
            tmp.replace(self.path)
        except OSError as err:
            log.warning("Could not save %s: %s", self.path, err)


def build_plan(rows: list[Membership], state: State) -> Plan:
    by_asset: dict[str, list[Membership]] = defaultdict(list)
    for row in rows:
        by_asset[row.asset_id].append(row)

    removals: dict[str, list[str]] = defaultdict(list)
    names: dict[str, str] = {}
    bouncing: list[str] = []
    ties: list[str] = []

    for asset_id, memberships in by_asset.items():
        memberships.sort(key=lambda m: m.added_at)
        newest = memberships[-1]
        if len(memberships) > 1 and memberships[-2].added_at == newest.added_at:
            ties.append(asset_id)
            continue
        older = memberships[:-1]
        if any(state.was_removed(asset_id, m.album_id) for m in older):
            bouncing.append(asset_id)
            continue
        for m in older:
            removals[m.album_id].append(asset_id)
            names[m.album_id] = m.album_name
        names[newest.album_id] = newest.album_name

    return Plan(dict(removals), names, bouncing, ties)


class Mover:
    def __init__(self, config: Config, api: ImmichApi | None = None):
        self.config = config
        self.api = api or ImmichApi(config.immich_url, config.api_key)
        self.state = State(config.state_file, timedelta(hours=config.bounce_hours))
        self.user_id: str | None = None
        self.conn: psycopg.Connection | None = None
        self._last_logged: str | None = None

    def _connect(self) -> psycopg.Connection:
        if self.conn is None or self.conn.closed:
            self.conn = psycopg.connect(
                host=self.config.db_host,
                port=self.config.db_port,
                user=self.config.db_user,
                password=self.config.db_password,
                dbname=self.config.db_name,
                # Never write to Immich's database.
                options="-c default_transaction_read_only=on",
                connect_timeout=10,
                autocommit=True,
            )
        return self.conn

    def _load(self) -> list[Membership]:
        assert self.user_id
        params = {
            "user_id": self.user_id,
            "ignore": [name.lower() for name in self.config.ignore_albums],
            "only": [name.lower() for name in self.config.only_albums],
            "all_albums": not self.config.only_albums,
            "skip_shared": self.config.skip_shared,
        }
        try:
            with self._connect().cursor() as cur:
                cur.execute(MEMBERSHIP_SQL, params)
                return [Membership(*row) for row in cur.fetchall()]
        except psycopg.Error:
            if self.conn is not None:
                self.conn.close()
            self.conn = None
            raise

    def run_once(self) -> Plan:
        if self.user_id is None:
            me = self.api.me()
            self.user_id = me["id"]
            log.info("Working on albums of %s", me.get("email") or me.get("name") or self.user_id)

        now = datetime.now(timezone.utc)
        self.state.prune(now)
        plan = build_plan(self._load(), self.state)

        for asset_id in plan.bouncing:
            if asset_id not in self.state.reported_bounces:
                self.state.reported_bounces.add(asset_id)
                log.warning(
                    "Photo %s keeps coming back to an album it was removed from "
                    "(probably a copy still in that folder on the phone); leaving it alone",
                    asset_id,
                )
        if plan.ties:
            log.debug("%d photos added to two albums at the same moment, skipped", len(plan.ties))

        total = sum(len(ids) for ids in plan.removals.values())
        if total == 0:
            return plan
        if total > self.config.max_removals:
            if self._log_plan(plan, prefix="Would remove"):
                log.error(
                    "That is %d removals in one run, more than MAX_REMOVALS_PER_RUN=%d, so nothing "
                    "was changed. If this is expected, raise the limit.",
                    total,
                    self.config.max_removals,
                )
            return plan

        if self.config.dry_run:
            self._log_plan(plan, prefix="DRY RUN, would remove")
            return plan

        for album_id, asset_ids in plan.removals.items():
            for start in range(0, len(asset_ids), 500):
                batch = asset_ids[start : start + 500]
                results = self.api.remove_from_album(album_id, batch)
                ok = [r["id"] for r in results or [] if r.get("success")]
                failed = [r for r in results or [] if not r.get("success")]
                for asset_id in ok:
                    self.state.record(asset_id, album_id, now)
                log.info("Removed %d photos from album '%s'", len(ok), plan.album_names[album_id])
                for r in failed:
                    if r.get("error") != "not_found":
                        log.warning(
                            "Could not remove %s from '%s': %s",
                            r.get("id"),
                            plan.album_names[album_id],
                            r.get("error"),
                        )
        self.state.save()
        return plan

    def _log_plan(self, plan: Plan, prefix: str) -> bool:
        # In dry run, or when over the limit, the same plan comes back every
        # few seconds: log it only when it changes.
        signature = json.dumps(plan.removals, sort_keys=True)
        if signature == self._last_logged:
            return False
        self._last_logged = signature
        for album_id, asset_ids in plan.removals.items():
            log.info("%s %d photos from album '%s'", prefix, len(asset_ids), plan.album_names[album_id])
        return True


def main() -> None:
    logging.basicConfig(
        level=os.environ.get("LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s %(levelname)s %(message)s",
    )
    config = Config.from_env()
    log.info(
        "Starting: every %ds, dry run %s, ignored albums %s, only albums %s, shared albums %s",
        config.interval,
        "ON (nothing is changed)" if config.dry_run else "off",
        config.ignore_albums or "none",
        config.only_albums or "all",
        "skipped" if config.skip_shared else "included",
    )
    mover = Mover(config)

    stopping = False

    def stop(*_: object) -> None:
        nonlocal stopping
        stopping = True

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)

    while not stopping:
        try:
            mover.run_once()
        except (urllib.error.URLError, psycopg.Error, OSError, KeyError, ValueError) as err:
            log.error("Run failed, will retry: %s", err)
        for _ in range(config.interval * 10):
            if stopping:
                break
            time.sleep(0.1)
    log.info("Stopped")


if __name__ == "__main__":
    main()
