"""SQLite storage layer for the group radar plugin."""

from __future__ import annotations

import json
import re
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any

SCHEMA_VERSION = 2

BUG_STATUSES = ("open", "resolved", "wontfix")
FEATURE_STATUSES = ("open", "accepted", "implemented", "wontfix")
NOTICE_STATUSES = ("active", "superseded", "archived")

_ASCII_TOKEN_RE = re.compile(r"[a-z0-9_+#.-]{2,}")


def valid_statuses_for(category: str) -> tuple[str, ...]:
    if category == "bug":
        return BUG_STATUSES
    if category == "feature":
        return FEATURE_STATUSES
    return ()


def extract_search_tokens(text: str) -> set[str]:
    """Extract Chinese-friendly character bigrams and normalized ASCII tokens."""
    if not text:
        return set()
    lowered = text.lower()
    tokens: set[str] = set(_ASCII_TOKEN_RE.findall(lowered))
    cjk_runs = re.findall(r"[\u4e00-\u9fff]+", lowered)
    for run in cjk_runs:
        if len(run) == 1:
            tokens.add(run)
        else:
            for i in range(len(run) - 1):
                tokens.add(run[i : i + 2])
    return tokens


def _row_to_dict(row: sqlite3.Row | None) -> dict[str, Any] | None:
    if row is None:
        return None
    return dict(row)


LEGACY_TOPICS = [
    {
        "key": "bug",
        "label": "Bug",
        "statuses": BUG_STATUSES,
        "default_status": "open",
        "auto_resolve_on_notice": True,
    },
    {
        "key": "feature",
        "label": "需求",
        "statuses": FEATURE_STATUSES,
        "default_status": "open",
        "auto_resolve_on_notice": False,
    },
]
TABLES = (
    "notices",
    "feedback_items",
    "feedback_mentions",
    "digest_deliveries",
    "audit_logs",
    "kv_state",
)
SCHEMA = """
CREATE TABLE IF NOT EXISTS notices (
    group_key TEXT NOT NULL,
    id INTEGER NOT NULL,
    group_umo TEXT NOT NULL,
    author_openid TEXT NOT NULL,
    author_name TEXT NOT NULL DEFAULT '',
    source_message_id TEXT NOT NULL DEFAULT '',
    raw_text TEXT NOT NULL,
    summary TEXT NOT NULL,
    game_version TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'active'
        CHECK(status IN ('active', 'superseded', 'archived')),
    supersedes_notice_id INTEGER,
    kb_doc_id TEXT NOT NULL DEFAULT '',
    kb_sync_status TEXT NOT NULL DEFAULT 'pending'
        CHECK(kb_sync_status IN ('pending', 'synced', 'failed', 'removed')),
    kb_sync_error TEXT NOT NULL DEFAULT '',
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL,
    digest_id INTEGER, legacy_closed INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY(group_key, id)
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_notices_source_msg
    ON notices(group_key, group_umo, source_message_id)
    WHERE source_message_id != '';

CREATE INDEX IF NOT EXISTS idx_notices_group_status_created
    ON notices(group_key, group_umo, status, created_at DESC);

CREATE TABLE IF NOT EXISTS feedback_items (
    group_key TEXT NOT NULL,
    id INTEGER NOT NULL,
    group_umo TEXT NOT NULL,
    category TEXT NOT NULL,
    title TEXT NOT NULL,
    summary TEXT NOT NULL,
    module_or_char TEXT NOT NULL DEFAULT '',
    game_version TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL,
    extra_json TEXT NOT NULL DEFAULT '{}',
    mention_count INTEGER NOT NULL DEFAULT 1,
    unique_reporter_count INTEGER NOT NULL DEFAULT 1,
    first_seen_at INTEGER NOT NULL,
    last_seen_at INTEGER NOT NULL,
    resolved_by_notice_id INTEGER,
    PRIMARY KEY(group_key, id)
);

CREATE INDEX IF NOT EXISTS idx_feedback_group_cat_status
    ON feedback_items(group_key, group_umo, category, status, last_seen_at DESC);

CREATE TABLE IF NOT EXISTS feedback_mentions (
    group_key TEXT NOT NULL,
    id INTEGER NOT NULL,
    item_id INTEGER NOT NULL,
    platform_id TEXT NOT NULL,
    group_id TEXT NOT NULL,
    message_id TEXT NOT NULL,
    burst_id TEXT NOT NULL DEFAULT '',
    sender_openid TEXT NOT NULL,
    sender_name TEXT NOT NULL DEFAULT '',
    raw_text TEXT NOT NULL,
    created_at INTEGER NOT NULL,
    digest_id INTEGER, legacy_closed INTEGER NOT NULL DEFAULT 0,
    FOREIGN KEY(group_key,item_id) REFERENCES feedback_items(group_key,id),
    UNIQUE(group_key, platform_id, group_id, message_id),
    PRIMARY KEY(group_key, id)
);

CREATE INDEX IF NOT EXISTS idx_mentions_item_created
    ON feedback_mentions(group_key, item_id, created_at DESC);

CREATE INDEX IF NOT EXISTS idx_mentions_created
    ON feedback_mentions(group_key, created_at DESC);

CREATE VIEW IF NOT EXISTS watch_items AS
    SELECT *, category AS topic_key, module_or_char AS entity_tag, game_version AS version_tag
    FROM feedback_items;
CREATE VIEW IF NOT EXISTS watch_mentions AS SELECT * FROM feedback_mentions;

CREATE TABLE IF NOT EXISTS digest_deliveries (
    group_key TEXT NOT NULL,
    id INTEGER NOT NULL,
    window_start_ts INTEGER NOT NULL,
    window_end_ts INTEGER NOT NULL,
    digest_date TEXT NOT NULL,
    digest_text TEXT NOT NULL,
    item_count INTEGER NOT NULL DEFAULT 0,
    notice_count INTEGER NOT NULL DEFAULT 0,
    qq_status TEXT NOT NULL,
    recipient TEXT, claim_token TEXT, passive_status TEXT, confirmed_at INTEGER,
    discord_fallback_status TEXT NOT NULL DEFAULT 'not_needed',
    passive_delivered_at INTEGER,
    last_error TEXT NOT NULL DEFAULT '',
    created_at INTEGER NOT NULL,
    PRIMARY KEY(group_key, id)
);

CREATE INDEX IF NOT EXISTS idx_digest_window
    ON digest_deliveries(group_key, window_end_ts DESC);

CREATE INDEX IF NOT EXISTS idx_digest_pending_passive
    ON digest_deliveries(group_key, qq_status, passive_delivered_at);

CREATE TABLE IF NOT EXISTS audit_logs (
    group_key TEXT NOT NULL,
    id INTEGER NOT NULL,
    operator_umo TEXT NOT NULL,
    operator_id TEXT NOT NULL,
    action TEXT NOT NULL,
    target_type TEXT NOT NULL,
    target_id INTEGER NOT NULL,
    before_json TEXT NOT NULL,
    after_json TEXT NOT NULL,
    created_at INTEGER NOT NULL,
    PRIMARY KEY(group_key, id)
);

CREATE TABLE IF NOT EXISTS kv_state (
    group_key TEXT NOT NULL, key TEXT NOT NULL,
    value TEXT NOT NULL, PRIMARY KEY(group_key,key)
);
CREATE TABLE IF NOT EXISTS legacy_imports (group_key TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS legacy_sequences (
    group_key TEXT NOT NULL, name TEXT NOT NULL, seq INTEGER NOT NULL, PRIMARY KEY(group_key,name)
);
CREATE INDEX IF NOT EXISTS idx_mention_digest ON feedback_mentions(group_key,digest_id,created_at);
CREATE INDEX IF NOT EXISTS idx_notice_digest ON notices(group_key,digest_id,created_at);
"""


class RadarStorage:
    """One tenant connection. local_* views scope reads, writes specify the tenant explicitly."""

    def __init__(
        self, db_path: Path, profile: dict[str, Any], legacy_db_path: Path | None = None
    ):
        self.db_path = Path(db_path)
        self.profile = dict(profile)
        self.group_key = str(profile["group_key"]).strip()
        if not self.group_key:
            raise ValueError("group_key must be nonempty")
        self.topics = {
            topic["key"]: topic for topic in profile.get("watch_topics", LEGACY_TOPICS)
        }
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(
            self.db_path, check_same_thread=False, isolation_level=None, timeout=15
        )
        self._conn.row_factory = sqlite3.Row
        self._conn.create_function(
            "radar_group", 0, lambda key=self.group_key: key, deterministic=True
        )
        try:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA foreign_keys=ON")
            with self._transaction():
                version = self._conn.execute("PRAGMA user_version").fetchone()[0]
                if version not in (0, SCHEMA_VERSION):
                    raise ValueError(
                        f"Unexpected group radar database version {version} in {db_path}"
                    )
                if version == 0:
                    for statement in SCHEMA.split(";"):
                        if statement.strip():
                            self._conn.execute(statement)
                    self._conn.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
                for table in TABLES:
                    self._conn.execute(
                        f"CREATE TEMP VIEW local_{table} AS SELECT * FROM main.{table} "
                        "WHERE group_key=radar_group()"
                    )
                self._conn.execute(
                    "CREATE TEMP TABLE allowed_topics(category,status,PRIMARY KEY(category,status))"
                )
                self._conn.executemany(
                    "INSERT OR IGNORE INTO allowed_topics VALUES (?,?)",
                    (
                        (key, st)
                        for key, topic in self.topics.items()
                        for st in topic["statuses"]
                    ),
                )
                self._conn.execute("""
                    CREATE TEMP VIEW feedback_reports AS
                    SELECT m.item_id, COUNT(DISTINCT d.id) AS reported_count,
                           MAX(d.confirmed_at) AS last_reported_at
                    FROM local_feedback_mentions m JOIN local_digest_deliveries d ON d.id=m.digest_id
                    WHERE d.confirmed_at IS NOT NULL GROUP BY m.item_id
                """)
                if legacy_db_path and Path(legacy_db_path).is_file():
                    self._import_legacy(Path(legacy_db_path))
        except BaseException:
            self._conn.close()
            raise

    @contextmanager
    def _transaction(self):
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                yield
                self._conn.execute("COMMIT")
            except BaseException:
                self._conn.execute("ROLLBACK")
                raise

    def _import_legacy(self, path: Path) -> None:
        if self._conn.execute(
            "SELECT 1 FROM legacy_imports WHERE group_key='xuandou'"
        ).fetchone():
            return
        if path.resolve() == self.db_path.resolve():
            raise ValueError("Legacy source and destination must be distinct")
        source = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
        try:
            source.execute("BEGIN")  # One source snapshot, even with a live WAL writer.
            for table in TABLES:
                rows = source.execute(f"SELECT * FROM {table}")
                columns = [col[0] for col in rows.description]
                # Only copy columns known to the legacy schema. Missing evidence stays NULL.
                if (
                    any(not col.isidentifier() for col in columns)
                    or "group_key" in columns
                ):
                    raise ValueError(f"Unexpected legacy columns in {table}")
                names = ",".join(f'"{col}"' for col in columns)
                marks = ",".join("?" for _ in columns)
                self._conn.executemany(
                    f"INSERT INTO {table}(group_key,{names}) VALUES ('xuandou',{marks})",
                    rows,
                )
            if source.execute(
                "SELECT 1 FROM sqlite_master WHERE name='sqlite_sequence'"
            ).fetchone():
                self._conn.executemany(
                    "INSERT INTO legacy_sequences VALUES ('xuandou',?,?)",
                    source.execute("SELECT name,seq FROM sqlite_sequence"),
                )
            cutoff = source.execute(
                "SELECT value FROM kv_state WHERE key='last_cutoff_ts'"
            ).fetchone()
            if cutoff:
                for table in ("notices", "feedback_mentions"):
                    self._conn.execute(
                        f"UPDATE {table} SET legacy_closed=1 WHERE group_key='xuandou' "
                        "AND created_at<=?",
                        (int(cutoff[0]),),
                    )
            self._conn.execute("INSERT INTO legacy_imports VALUES ('xuandou')")
        finally:
            source.close()

    def _next_id(self, table: str) -> int:
        # Called under BEGIN IMMEDIATE. Preserve legacy high water marks after deleted rows.
        return self._conn.execute(
            f"SELECT MAX(COALESCE(MAX(id),0), COALESCE((SELECT seq FROM "
            f"legacy_sequences WHERE group_key=radar_group() AND name=?),0))+1 "
            f"FROM local_{table}",
            (table,),
        ).fetchone()[0]

    def valid_statuses_for(self, category: str) -> tuple[str, ...]:
        return tuple(self.topics.get(category, {}).get("statuses", ()))

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    # --- KV state helpers ---

    def get_kv(self, key: str, default: str | None = None) -> str | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT value FROM local_kv_state WHERE key = ?",
                (key,),
            ).fetchone()
            return str(row["value"]) if row is not None else default

    def set_kv(self, key: str, value: str) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO kv_state(group_key,key,value) VALUES (radar_group(),?,?)
                ON CONFLICT(group_key,key) DO UPDATE SET value = excluded.value
                """,
                (key, str(value)),
            )

    def get_last_cutoff_ts(self) -> int | None:
        raw = self.get_kv("last_cutoff_ts")
        if raw is None:
            return None
        try:
            return int(raw)
        except ValueError:
            return None

    def set_last_cutoff_ts(self, ts: int) -> None:
        self.set_kv("last_cutoff_ts", str(int(ts)))

    # --- Notice operations ---

    def create_notice(
        self,
        *,
        group_umo: str,
        author_openid: str,
        author_name: str,
        source_message_id: str,
        raw_text: str,
        summary: str,
        game_version: str = "",
        supersedes_notice_ids: list[int] | None = None,
        created_at: int | None = None,
        operator_umo: str = "",
        operator_id: str = "",
    ) -> dict[str, Any]:
        now = int(created_at if created_at is not None else time.time())
        clean_sup_ids = sorted(
            {int(x) for x in (supersedes_notice_ids or []) if int(x) > 0}
        )
        superseded_docs: list[dict[str, Any]] = []

        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE;")
            try:
                if source_message_id:
                    existing = self._conn.execute(
                        "SELECT * FROM local_notices WHERE group_umo = ? AND source_message_id = ?",
                        (group_umo, source_message_id),
                    ).fetchone()
                    if existing is not None:
                        self._conn.execute("COMMIT;")
                        return {
                            "created": False,
                            "notice": _row_to_dict(existing),
                            "superseded_docs": [],
                        }

                primary_sup_id = next(
                    (
                        old_id
                        for old_id in clean_sup_ids
                        if self._conn.execute(
                            "SELECT 1 FROM local_notices WHERE id=? AND group_umo=? AND status='active'",
                            (old_id, group_umo),
                        ).fetchone()
                    ),
                    None,
                )
                notice_id = self._next_id("notices")
                self._conn.execute(
                    """
                    INSERT INTO notices(group_key, id,
                        group_umo, author_openid, author_name, source_message_id,
                        raw_text, summary, game_version, status, supersedes_notice_id,
                        kb_doc_id, kb_sync_status, kb_sync_error, created_at, updated_at
                    ) VALUES (radar_group(), ?, ?, ?, ?, ?, ?, ?, ?, 'active', ?, '', 'pending', '', ?, ?)
                    """,
                    (
                        notice_id,
                        group_umo,
                        author_openid,
                        author_name,
                        source_message_id,
                        raw_text,
                        summary,
                        game_version,
                        primary_sup_id,
                        now,
                        now,
                    ),
                )

                for old_id in clean_sup_ids:
                    if old_id == notice_id:
                        continue
                    old_row = self._conn.execute(
                        "SELECT * FROM local_notices WHERE id = ? AND group_umo = ? AND status = 'active'",
                        (old_id, group_umo),
                    ).fetchone()
                    if old_row is None:
                        continue
                    before = _row_to_dict(old_row) or {}
                    self._conn.execute(
                        "UPDATE notices SET status = 'superseded', updated_at = ? WHERE group_key=radar_group() AND id = ?",
                        (now, old_id),
                    )
                    if old_row["kb_doc_id"]:
                        superseded_docs.append(
                            {
                                "notice_id": old_id,
                                "kb_doc_id": str(old_row["kb_doc_id"]),
                            }
                        )
                    after = dict(before)
                    after["status"] = "superseded"
                    after["updated_at"] = now
                    self._insert_audit_locked(
                        operator_umo=operator_umo or group_umo,
                        operator_id=operator_id or author_openid,
                        action="supersede_notice",
                        target_type="notice",
                        target_id=old_id,
                        before=before,
                        after=after,
                        created_at=now,
                    )

                new_row = self._conn.execute(
                    "SELECT * FROM local_notices WHERE id = ?",
                    (notice_id,),
                ).fetchone()
                notice_dict = _row_to_dict(new_row) or {}
                self._insert_audit_locked(
                    operator_umo=operator_umo or group_umo,
                    operator_id=operator_id or author_openid,
                    action="create_notice",
                    target_type="notice",
                    target_id=notice_id,
                    before={},
                    after=notice_dict,
                    created_at=now,
                )
                self._conn.execute("COMMIT;")
                return {
                    "created": True,
                    "notice": notice_dict,
                    "superseded_docs": superseded_docs,
                }
            except Exception:
                self._conn.execute("ROLLBACK;")
                raise

    def update_notice_kb_sync(
        self,
        notice_id: int,
        *,
        kb_doc_id: str | None = None,
        kb_sync_status: str,
        kb_sync_error: str = "",
    ) -> None:
        now = int(time.time())
        with self._lock:
            if kb_doc_id is not None:
                self._conn.execute(
                    """
                    UPDATE notices
                    SET kb_doc_id = ?, kb_sync_status = ?, kb_sync_error = ?, updated_at = ?
                    WHERE group_key=radar_group() AND id = ?
                    """,
                    (
                        kb_doc_id,
                        kb_sync_status,
                        kb_sync_error[:500],
                        now,
                        int(notice_id),
                    ),
                )
            else:
                self._conn.execute(
                    """
                    UPDATE notices
                    SET kb_sync_status = ?, kb_sync_error = ?, updated_at = ?
                    WHERE group_key=radar_group() AND id = ?
                    """,
                    (kb_sync_status, kb_sync_error[:500], now, int(notice_id)),
                )

    def update_notice_status(
        self,
        notice_id: int,
        new_status: str,
        *,
        operator_umo: str,
        operator_id: str,
    ) -> dict[str, Any] | None:
        if new_status not in NOTICE_STATUSES:
            raise ValueError(f"Invalid notice status: {new_status}")
        now = int(time.time())
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE;")
            try:
                row = self._conn.execute(
                    "SELECT * FROM local_notices WHERE id = ?",
                    (int(notice_id),),
                ).fetchone()
                if row is None:
                    self._conn.execute("ROLLBACK;")
                    return None
                before = _row_to_dict(row) or {}
                self._conn.execute(
                    "UPDATE notices SET status = ?, updated_at = ? WHERE group_key=radar_group() AND id = ?",
                    (new_status, now, int(notice_id)),
                )
                updated = (
                    _row_to_dict(
                        self._conn.execute(
                            "SELECT * FROM local_notices WHERE id = ?",
                            (int(notice_id),),
                        ).fetchone()
                    )
                    or {}
                )
                self._insert_audit_locked(
                    operator_umo=operator_umo,
                    operator_id=operator_id,
                    action="update_notice_status",
                    target_type="notice",
                    target_id=int(notice_id),
                    before=before,
                    after=updated,
                    created_at=now,
                )
                self._conn.execute("COMMIT;")
                return updated
            except Exception:
                self._conn.execute("ROLLBACK;")
                raise

    def get_notice(self, notice_id: int) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM local_notices WHERE id = ?",
                (int(notice_id),),
            ).fetchone()
            return _row_to_dict(row)

    def list_notices(
        self,
        *,
        group_umo: str | None = None,
        status: str = "active",
        keyword: str = "",
        limit: int = 20,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if group_umo:
            clauses.append("group_umo = ?")
            params.append(group_umo)
        if status and status != "all":
            clauses.append("status = ?")
            params.append(status)
        if keyword.strip():
            like = f"%{keyword.strip()}%"
            clauses.append("(summary LIKE ? OR raw_text LIKE ? OR game_version LIKE ?)")
            params.extend([like, like, like])
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        sql = f"SELECT * FROM local_notices {where} ORDER BY created_at DESC, id DESC LIMIT ? OFFSET ?"
        params.extend([max(1, min(int(limit), 100)), max(0, int(offset))])
        with self._lock:
            rows = self._conn.execute(sql, params).fetchall()
            return [_row_to_dict(r) or {} for r in rows]

    def list_notices_needing_kb_sync(
        self,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """Return (active_unsynced_notices, inactive_notices_with_kb_doc)."""
        with self._lock:
            to_upload = [
                _row_to_dict(r) or {}
                for r in self._conn.execute(
                    """
                    SELECT * FROM local_notices
                    WHERE status = 'active' AND (kb_sync_status != 'synced' OR kb_doc_id = '')
                    ORDER BY created_at ASC, id ASC
                    """
                ).fetchall()
            ]
            to_remove = [
                _row_to_dict(r) or {}
                for r in self._conn.execute(
                    """
                    SELECT * FROM local_notices
                    WHERE status != 'active' AND kb_doc_id != ''
                    ORDER BY updated_at ASC, id ASC
                    """
                ).fetchall()
            ]
            return to_upload, to_remove

    # --- Feedback operations ---

    def has_processed_messages(
        self, platform_id: str, group_id: str, message_ids: list[str]
    ) -> set[str]:
        clean_ids = [m for m in message_ids if m]
        if not clean_ids:
            return set()
        placeholders = ",".join("?" for _ in clean_ids)
        with self._lock:
            rows = self._conn.execute(
                f"""
                SELECT message_id FROM local_feedback_mentions
                WHERE platform_id = ? AND group_id = ? AND message_id IN ({placeholders})
                """,
                [platform_id, group_id, *clean_ids],
            ).fetchall()
            return {str(r["message_id"]) for r in rows}

    def find_candidate_feedback(
        self,
        *,
        group_umo: str,
        query_text: str,
        category: str | None = None,
        limit: int = 12,
    ) -> list[dict[str, Any]]:
        """Retrieve candidate open/recent feedback items using Chinese bigram overlap + recency."""
        clauses = [
            "group_umo = ?",
            "(category,status) IN (SELECT category,status FROM allowed_topics)",
        ]
        params: list[Any] = [group_umo]
        if category and category != "all":
            clauses.append("category = ?")
            params.append(category)
        where = " AND ".join(clauses)
        with self._lock:
            rows = self._conn.execute(
                f"""
                SELECT * FROM local_feedback_items
                WHERE {where}
                ORDER BY last_seen_at DESC, id DESC
                LIMIT 120
                """,
                params,
            ).fetchall()

        q_tokens = extract_search_tokens(query_text)
        q_lower = query_text.lower().strip()
        scored: list[tuple[float, dict[str, Any]]] = []
        for idx, row in enumerate(rows):
            item = _row_to_dict(row) or {}
            haystack = " ".join(
                [
                    str(item.get("title", "")),
                    str(item.get("summary", "")),
                    str(item.get("module_or_char", "")),
                ]
            )
            h_tokens = extract_search_tokens(haystack)
            overlap = len(q_tokens & h_tokens) if (q_tokens and h_tokens) else 0
            substring_bonus = 0.0
            mod = str(item.get("module_or_char", "")).strip().lower()
            if mod and mod in q_lower:
                substring_bonus += 3.0
            open_bonus = (
                1.5
                if item.get("status")
                == self.topics.get(item["category"], {}).get("default_status")
                else 0.0
            )
            recency_bonus = max(0.0, 1.0 - idx * 0.03)
            score = overlap * 2.0 + substring_bonus + open_bonus + recency_bonus
            scored.append((score, item))

        scored.sort(key=lambda pair: pair[0], reverse=True)
        return [item for _, item in scored[: max(1, int(limit))]]

    def record_feedback_burst(
        self,
        *,
        group_umo: str,
        category: str,
        title: str,
        summary: str,
        module_or_char: str,
        game_version: str,
        duplicate_of_id: int | None,
        platform_id: str,
        group_id: str,
        sender_openid: str,
        sender_name: str,
        burst_id: str,
        messages: list[dict[str, Any]],
    ) -> dict[str, Any]:
        """Atomically persist a classified player feedback burst with per-message idempotency."""
        if not messages:
            return {"inserted_mentions": 0, "created_item": False, "item": None}

        timestamps = [int(m.get("created_at") or time.time()) for m in messages]
        first_ts = min(timestamps)
        last_ts = max(timestamps)

        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE;")
            try:
                if category not in self.topics:
                    raise ValueError(f"Unsupported category: {category}")
                default_status = self.topics[category]["default_status"]
                fresh_messages: list[dict[str, Any]] = []
                seen_in_batch: set[str] = set()
                for m in messages:
                    mid = str(m.get("message_id") or "").strip()
                    if not mid:
                        mid = f"synthetic:{burst_id}:{len(fresh_messages)}"
                    if mid in seen_in_batch:
                        continue
                    exists = self._conn.execute(
                        """
                        SELECT 1 FROM local_feedback_mentions
                        WHERE platform_id = ? AND group_id = ? AND message_id = ?
                        """,
                        (platform_id, group_id, mid),
                    ).fetchone()
                    if exists is not None:
                        continue
                    seen_in_batch.add(mid)
                    fresh_messages.append({**m, "message_id": mid})

                if not fresh_messages:
                    self._conn.execute("COMMIT;")
                    return {"inserted_mentions": 0, "created_item": False, "item": None}

                target_item_id: int | None = None
                created_item = False
                if duplicate_of_id is not None:
                    row = self._conn.execute(
                        "SELECT id, category FROM local_feedback_items WHERE id = ? AND group_umo = ?",
                        (int(duplicate_of_id), group_umo),
                    ).fetchone()
                    if row is not None and str(row["category"]) == category:
                        target_item_id = int(row["id"])

                if target_item_id is None:
                    target_item_id = self._next_id("feedback_items")
                    self._conn.execute(
                        """
                        INSERT INTO feedback_items(group_key, id,
                            group_umo, category, title, summary, module_or_char,
                            game_version, status, mention_count, unique_reporter_count,
                            first_seen_at, last_seen_at, resolved_by_notice_id
                        ) VALUES (radar_group(), ?, ?, ?, ?, ?, ?, ?, ?, 0, 0, ?, ?, NULL)
                        """,
                        (
                            target_item_id,
                            group_umo,
                            category,
                            title[:120],
                            summary[:500],
                            module_or_char[:80],
                            game_version[:60],
                            default_status,
                            first_ts,
                            last_ts,
                        ),
                    )

                    created_item = True

                for m in fresh_messages:
                    self._conn.execute(
                        """
                        INSERT INTO feedback_mentions(group_key, id,
                            item_id, platform_id, group_id, message_id, burst_id,
                            sender_openid, sender_name, raw_text, created_at
                        ) VALUES (radar_group(), ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            self._next_id("feedback_mentions"),
                            target_item_id,
                            platform_id,
                            group_id,
                            str(m["message_id"]),
                            burst_id,
                            sender_openid,
                            sender_name,
                            str(m.get("raw_text") or ""),
                            int(m.get("created_at") or last_ts),
                        ),
                    )

                counts = self._conn.execute(
                    """
                    SELECT
                        COUNT(DISTINCT CASE WHEN burst_id != '' THEN burst_id ELSE CAST(id AS TEXT) END) AS m_cnt,
                        COUNT(DISTINCT sender_openid) AS u_cnt,
                        MIN(created_at) AS min_ts,
                        MAX(created_at) AS max_ts
                    FROM local_feedback_mentions
                    WHERE item_id = ?
                    """,
                    (target_item_id,),
                ).fetchone()

                self._conn.execute(
                    """
                    UPDATE feedback_items
                    SET mention_count = ?,
                        unique_reporter_count = ?,
                        first_seen_at = MIN(first_seen_at, ?),
                        last_seen_at = MAX(last_seen_at, ?),
                        module_or_char = CASE
                            WHEN module_or_char = '' AND ? != '' THEN ?
                            ELSE module_or_char
                        END,
                        game_version = CASE
                            WHEN game_version = '' AND ? != '' THEN ?
                            ELSE game_version
                        END
                    WHERE group_key=radar_group() AND id = ?
                    """,
                    (
                        int(counts["m_cnt"]),
                        int(counts["u_cnt"]),
                        int(counts["min_ts"] or first_ts),
                        int(counts["max_ts"] or last_ts),
                        module_or_char[:80],
                        module_or_char[:80],
                        game_version[:60],
                        game_version[:60],
                        target_item_id,
                    ),
                )

                item = _row_to_dict(
                    self._conn.execute(
                        "SELECT * FROM local_feedback_items WHERE id = ?",
                        (target_item_id,),
                    ).fetchone()
                )
                self._conn.execute("COMMIT;")
                return {
                    "inserted_mentions": len(fresh_messages),
                    "created_item": created_item,
                    "item": item,
                }
            except Exception:
                self._conn.execute("ROLLBACK;")
                raise

    def get_feedback_item(self, item_id: int) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                """SELECT f.*, COALESCE(r.reported_count,0) AS reported_count, r.last_reported_at
                   FROM local_feedback_items f LEFT JOIN feedback_reports r ON r.item_id=f.id
                   WHERE f.id=?""",
                (int(item_id),),
            ).fetchone()
            return _row_to_dict(row)

    def update_feedback_status(
        self,
        item_id: int,
        new_status: str,
        *,
        operator_umo: str,
        operator_id: str,
        resolved_by_notice_id: int | None = None,
        expected_status: str | None = None,
    ) -> dict[str, Any] | None:
        now = int(time.time())
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE;")
            try:
                row = self._conn.execute(
                    "SELECT * FROM local_feedback_items WHERE id = ?",
                    (int(item_id),),
                ).fetchone()
                if row is None:
                    self._conn.execute("ROLLBACK;")
                    return None
                before = _row_to_dict(row) or {}
                if expected_status is not None and before["status"] != expected_status:
                    self._conn.execute("COMMIT")
                    return None
                allowed = self.valid_statuses_for(before["category"])
                if new_status not in allowed:
                    raise ValueError(
                        f"Status '{new_status}' is invalid for category '{before['category']}'; allowed: {allowed}"
                    )
                if resolved_by_notice_id is not None and not self.get_notice(
                    resolved_by_notice_id
                ):
                    raise ValueError("Unknown resolving notice")
                self._conn.execute(
                    """
                    UPDATE feedback_items
                    SET status = ?,
                        resolved_by_notice_id = COALESCE(?, resolved_by_notice_id)
                    WHERE group_key=radar_group() AND id = ?
                    """,
                    (new_status, resolved_by_notice_id, int(item_id)),
                )
                updated = (
                    _row_to_dict(
                        self._conn.execute(
                            "SELECT * FROM local_feedback_items WHERE id = ?",
                            (int(item_id),),
                        ).fetchone()
                    )
                    or {}
                )
                self._insert_audit_locked(
                    operator_umo=operator_umo,
                    operator_id=operator_id,
                    action="update_feedback_status",
                    target_type="feedback_item",
                    target_id=int(item_id),
                    before=before,
                    after=updated,
                    created_at=now,
                )
                self._conn.execute("COMMIT;")
                return updated
            except Exception:
                self._conn.execute("ROLLBACK;")
                raise

    def query_feedback(
        self,
        *,
        group_umo: str | None = None,
        category: str = "all",
        status: str = "all",
        keyword: str = "",
        since_ts: int | None = None,
        until_ts: int | None = None,
        limit: int = 20,
        offset: int = 0,
        include_sample_mentions: int = 2,
        reported: bool | None = None,
    ) -> list[dict[str, Any]]:
        clauses = [
            "(f.category,f.status) IN (SELECT category,status FROM allowed_topics)"
        ]
        params: list[Any] = []
        if group_umo:
            clauses.append("f.group_umo = ?")
            params.append(group_umo)
        if reported is not None:
            clauses.append("r.item_id IS NOT NULL" if reported else "r.item_id IS NULL")
        if category and category != "all":
            clauses.append("f.category = ?")
            params.append(category)
        if status and status != "all":
            clauses.append("f.status = ?")
            params.append(status)
        if since_ts is not None:
            clauses.append("f.last_seen_at >= ?")
            params.append(int(since_ts))
        if until_ts is not None:
            clauses.append("f.first_seen_at <= ?")
            params.append(int(until_ts))
        if keyword.strip():
            like = f"%{keyword.strip()}%"
            clauses.append(
                """(
                    f.title LIKE ? OR f.summary LIKE ? OR f.module_or_char LIKE ?
                    OR f.game_version LIKE ?
                    OR EXISTS (
                        SELECT 1 FROM local_feedback_mentions fm
                        WHERE fm.item_id = f.id AND fm.raw_text LIKE ?
                    )
                )"""
            )
            params.extend([like, like, like, like, like])
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        sql = f"""
            SELECT f.*, COALESCE(r.reported_count,0) AS reported_count, r.last_reported_at
            FROM local_feedback_items f LEFT JOIN feedback_reports r ON r.item_id=f.id
            {where}
            ORDER BY f.last_seen_at DESC, f.id DESC
            LIMIT ? OFFSET ?
        """
        params.extend([max(1, min(int(limit), 50)), max(0, int(offset))])

        with self._lock:
            rows = self._conn.execute(sql, params).fetchall()
            results: list[dict[str, Any]] = []
            for row in rows:
                item = _row_to_dict(row) or {}
                if include_sample_mentions > 0:
                    m_rows = self._conn.execute(
                        """
                        SELECT sender_name, sender_openid, raw_text, created_at
                        FROM local_feedback_mentions
                        WHERE item_id = ?
                        ORDER BY created_at DESC, id DESC
                        LIMIT ?
                        """,
                        (item["id"], include_sample_mentions),
                    ).fetchall()
                    item["recent_mentions"] = [_row_to_dict(mr) or {} for mr in m_rows]
                results.append(item)
            return results

    def list_audit_logs(self, limit: int = 20) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM local_audit_logs ORDER BY created_at DESC, id DESC LIMIT ?",
                (max(1, min(int(limit), 100)),),
            ).fetchall()
            return [_row_to_dict(r) or {} for r in rows]

    def initialize_cutoff(self, ts: int) -> int:
        with self._transaction():
            previous = self.get_last_cutoff_ts()
            if previous is None:
                self.set_last_cutoff_ts(ts)
                return ts
            return previous

    def get_window_activity(
        self, group_umo: str, start_ts: int, end_ts: int
    ) -> dict[str, Any]:
        """Read-only calendar preview. Scheduled snapshots also pick up late arrivals."""
        with self._lock:
            return self._activity(group_umo, start_ts, end_ts, scheduled=False)

    def _activity(
        self, group_umo: str, start: int, end: int, *, scheduled: bool
    ) -> dict[str, Any]:
        def bounds(alias: str) -> str:
            if scheduled:
                return f"{alias}.digest_id IS NULL AND {alias}.legacy_closed=0 AND {alias}.created_at<=:end"
            return f"{alias}.created_at>:start AND {alias}.created_at<=:end"

        params = {"umo": group_umo, "start": start, "end": end}
        notices = self._conn.execute(
            f"SELECT n.* FROM local_notices n WHERE n.group_umo=:umo AND {bounds('n')} "
            "ORDER BY n.created_at,n.id",
            params,
        )
        items = self._conn.execute(
            f"""
            SELECT f.*, COUNT(DISTINCT CASE WHEN m.burst_id='' THEN m.id ELSE m.burst_id END)
                       AS window_mentions, COUNT(DISTINCT m.sender_openid) AS window_reporters,
                       MIN(m.created_at) AS earliest_mention
            FROM local_feedback_items f JOIN local_feedback_mentions m ON m.item_id=f.id
            WHERE f.group_umo=:umo AND {bounds("m")}
                  AND (f.category,f.status) IN (SELECT category,status FROM allowed_topics)
            GROUP BY f.id ORDER BY earliest_mention,f.id
        """,
            params,
        )
        counts = self._topic_counts(group_umo)
        return {
            "notices": [dict(n) for n in notices],
            "items": [dict(i) for i in items],
            "topic_counts": counts,
            "open_bug_count": counts.get("bug", {}).get("open", 0),
            "open_feature_count": counts.get("feature", {}).get("open", 0),
        }

    def prepare_digest(
        self, group_umo, start, end, digest_date, recipient, render, skip_empty=True
    ):
        """Commit the exact rendered membership, body and cutoff together, before any send.

        render(activity,start,end) returns (text, included item IDs, included notice IDs).
        All as-yet-unassigned mentions of each rendered item through end are frozen here.
        """
        if end <= start:
            raise ValueError("Digest end must follow start")
        with self._transaction():
            if self.get_last_cutoff_ts() != start:
                return None
            activity = self._activity(group_umo, start, end, scheduled=True)
            text, item_ids, notice_ids = render(activity, start, end)
            if not (item_ids or notice_ids) and (
                activity["items"] or activity["notices"]
            ):
                raise ValueError("Digest budget too small to include a record")
            status = (
                "skipped_empty"
                if skip_empty and not (item_ids or notice_ids)
                else "pending"
            )
            row = self._insert_digest(
                start,
                end,
                digest_date,
                text,
                len(item_ids),
                len(notice_ids),
                status,
                "not_needed",
                "",
                int(time.time()),
                recipient,
            )
            self._conn.executemany(
                """UPDATE feedback_mentions SET digest_id=? WHERE group_key=radar_group() AND item_id=?
                   AND digest_id IS NULL AND legacy_closed=0 AND created_at<=?""",
                ((row["id"], i, end) for i in item_ids),
            )
            self._conn.executemany(
                "UPDATE notices SET digest_id=? WHERE group_key=radar_group() AND id=? AND digest_id IS NULL",
                ((row["id"], i) for i in notice_ids),
            )
            self.set_last_cutoff_ts(end)
            return row

    def _insert_digest(
        self,
        start,
        end,
        date,
        text,
        items,
        notices,
        status,
        fallback,
        error,
        now,
        recipient,
    ):
        digest_id = self._next_id("digest_deliveries")
        self._conn.execute(
            """
            INSERT INTO digest_deliveries(group_key,id,window_start_ts,window_end_ts,digest_date,
                digest_text,item_count,notice_count,qq_status,discord_fallback_status,last_error,
                created_at,recipient) VALUES (radar_group(),?,?,?,?,?,?,?,?,?,?,?,?)
        """,
            (
                digest_id,
                start,
                end,
                date,
                text,
                items,
                notices,
                status,
                fallback,
                error[:500],
                now,
                recipient,
            ),
        )
        return self.get_digest(digest_id)

    def record_digest_delivery(
        self,
        *,
        window_start_ts,
        window_end_ts,
        digest_date,
        digest_text,
        item_count,
        notice_count,
        qq_status,
        discord_fallback_status="not_needed",
        last_error="",
        created_at=None,
    ):
        """Compatibility ledger entry. Callers supplying text alone cannot establish item membership."""
        with self._transaction():
            return self._insert_digest(
                window_start_ts,
                window_end_ts,
                digest_date,
                digest_text,
                item_count,
                notice_count,
                qq_status,
                discord_fallback_status,
                last_error,
                int(time.time() if created_at is None else created_at),
                self.profile.get("daily_report_target_umo"),
            )

    def get_digest(self, digest_id):
        with self._lock:
            return _row_to_dict(
                self._conn.execute(
                    "SELECT * FROM local_digest_deliveries WHERE id=?", (digest_id,)
                ).fetchone()
            )

    def get_latest_digest(self):
        with self._lock:
            return _row_to_dict(
                self._conn.execute(
                    "SELECT * FROM local_digest_deliveries ORDER BY window_end_ts DESC,id DESC LIMIT 1"
                ).fetchone()
            )

    def get_digests_by_date(self, digest_date):
        with self._lock:
            return [
                dict(r)
                for r in self._conn.execute(
                    "SELECT * FROM local_digest_deliveries WHERE digest_date=? ORDER BY window_end_ts DESC,id DESC",
                    (digest_date,),
                )
            ]

    def pending_active(self):
        with self._lock:
            return [
                dict(r)
                for r in self._conn.execute(
                    "SELECT * FROM local_digest_deliveries WHERE qq_status='pending' ORDER BY window_end_ts,id"
                )
            ]

    def claim_active(self, digest_id):
        # A process can die immediately after handing the message to the adapter. Persist the
        # uncertain outcome *before* I/O so another worker or reboot never replays that attempt.
        token = uuid.uuid4().hex
        with self._lock:
            changed = self._conn.execute(
                """
                UPDATE digest_deliveries SET qq_status='unknown',claim_token=?,last_error='active attempt interrupted',
                discord_fallback_status='pending'
                WHERE group_key=radar_group() AND id=? AND qq_status='pending'
            """,
                (token, digest_id),
            ).rowcount
            return token if changed else None

    def finish_active(self, digest_id, token, status, error=""):
        if status not in ("adapter_returned", "failed_pending_passive", "unknown"):
            raise ValueError(f"Invalid active outcome {status}")
        with self._lock:
            return (
                self._conn.execute(
                    """
                UPDATE digest_deliveries SET qq_status=?,claim_token=NULL,last_error=?,confirmed_at=?,
                discord_fallback_status=?
                WHERE group_key=radar_group() AND id=? AND qq_status='unknown' AND claim_token=?
            """,
                    (
                        status,
                        error[:500],
                        int(time.time()) if status == "adapter_returned" else None,
                        "not_needed" if status == "adapter_returned" else "pending",
                        digest_id,
                        token,
                    ),
                ).rowcount
                == 1
            )

    def pending_alerts(self):
        with self._lock:
            return [
                dict(r)
                for r in self._conn.execute(
                    "SELECT * FROM local_digest_deliveries WHERE discord_fallback_status='pending' "
                    "AND qq_status IN ('failed_pending_passive','unknown') ORDER BY id"
                )
            ]

    def claim_alert(self, digest_id):
        with self._lock:
            return (
                self._conn.execute(
                    "UPDATE digest_deliveries SET discord_fallback_status='unknown' "
                    "WHERE group_key=radar_group() AND id=? AND discord_fallback_status='pending'",
                    (digest_id,),
                ).rowcount
                == 1
            )

    def set_fallback_status(self, digest_id, status):
        with self._lock:
            self._conn.execute(
                "UPDATE digest_deliveries SET discord_fallback_status=? "
                "WHERE group_key=radar_group() AND id=?",
                (status, digest_id),
            )

    def get_pending_passive_digests(self):
        with self._lock:
            return [
                dict(r)
                for r in self._conn.execute("""
                SELECT * FROM local_digest_deliveries WHERE qq_status='failed_pending_passive'
                AND passive_delivered_at IS NULL AND passive_status IS NULL ORDER BY window_end_ts,id
            """)
            ]

    def claim_passive(self, digest_id, token):
        with self._lock:
            return (
                self._conn.execute(
                    """
                UPDATE digest_deliveries SET passive_status='unknown',claim_token=?
                WHERE group_key=radar_group() AND id=? AND qq_status='failed_pending_passive'
                AND passive_status IS NULL AND passive_delivered_at IS NULL
            """,
                    (token, digest_id),
                ).rowcount
                == 1
            )

    def finish_passive(self, digest_ids, token, *, success, delivered_at=None):
        # False is an explicit rejection. Exceptions/timeouts leave the pre-send unknown marker.
        stamp = (
            int(time.time() if delivered_at is None else delivered_at)
            if success
            else None
        )
        with self._transaction():
            self._conn.executemany(
                """
                UPDATE digest_deliveries SET passive_status=?,passive_delivered_at=?,confirmed_at=?,claim_token=NULL
                WHERE group_key=radar_group() AND id=? AND passive_status='unknown' AND claim_token=?
            """,
                (
                    ("delivered" if success else None, stamp, stamp, i, token)
                    for i in digest_ids
                ),
            )

    def mark_passive_digests_delivered(self, digest_ids, delivered_at=None):
        """Legacy callback after confirmed send. Only previously unclaimed failed rows qualify."""
        token = uuid.uuid4().hex
        with self._transaction():
            stamp = int(time.time() if delivered_at is None else delivered_at)
            for i in digest_ids:
                if self.claim_passive(i, token):
                    self._conn.execute(
                        """
                        UPDATE digest_deliveries SET passive_status='delivered',passive_delivered_at=?,
                            confirmed_at=?,claim_token=NULL WHERE group_key=radar_group() AND id=?
                    """,
                        (stamp, stamp, i),
                    )

    def _topic_counts(self, group_umo):
        counts = {key: {"open": 0, "total": 0} for key in self.topics}
        for r in self._conn.execute(
            "SELECT category,status,COUNT(*) AS n FROM local_feedback_items "
            "WHERE group_umo=? GROUP BY category,status",
            (group_umo,),
        ):
            topic = counts.setdefault(r["category"], {"open": 0, "total": 0})
            topic["total"] += r["n"]
            if r["status"] == self.topics.get(r["category"], {}).get("default_status"):
                topic["open"] += r["n"]
        return counts

    def get_stats(self, group_umo):
        with self._lock:
            stats = dict(
                self._conn.execute(
                    """
                SELECT COUNT(*) AS notice_total, COUNT(CASE WHEN status='active' THEN 1 END) AS notice_active,
                    COUNT(CASE WHEN status='active' AND kb_sync_status!='synced' THEN 1 END) AS notice_unsynced
                FROM local_notices WHERE group_umo=?
            """,
                    (group_umo,),
                ).fetchone()
            )
            for key, table in (
                ("mentions_total", "feedback_mentions"),
                ("audit_total", "audit_logs"),
            ):
                stats[key] = self._conn.execute(
                    f"SELECT COUNT(*) FROM local_{table}"
                ).fetchone()[0]
            stats["pending_passive_digests"] = len(self.get_pending_passive_digests())
            counts = stats["topic_counts"] = self._topic_counts(group_umo)
            for key in ("bug", "feature"):
                for field in ("total", "open"):
                    stats[f"{key}_{field}"] = counts.get(key, {}).get(field, 0)
            return stats

    def _insert_audit_locked(
        self,
        *,
        operator_umo: str,
        operator_id: str,
        action: str,
        target_type: str,
        target_id: int,
        before: dict[str, Any],
        after: dict[str, Any],
        created_at: int,
    ) -> None:
        self._conn.execute(
            """
            INSERT INTO audit_logs(group_key, id,
                operator_umo, operator_id, action, target_type, target_id,
                before_json, after_json, created_at
            ) VALUES (radar_group(), ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                self._next_id("audit_logs"),
                operator_umo,
                operator_id,
                action,
                target_type,
                int(target_id),
                json.dumps(before, ensure_ascii=False),
                json.dumps(after, ensure_ascii=False),
                int(created_at),
            ),
        )


# Legacy type import used by the intake and KB collaborators.
XuandouStorage = RadarStorage
