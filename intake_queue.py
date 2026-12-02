"""Persist burst membership at acceptance, and decisions before applying effects."""

import json
import time
import uuid
from dataclasses import asdict, dataclass

from .radar_db import transaction


@dataclass
class BufferedMessage:
    message_id: str
    text: str
    created_at: int
    sender_openid: str
    sender_name: str
    platform_id: str
    group_id: str


class IntakeQueue:
    def __init__(self, path, group):
        self.path = path
        self.group = group
        with transaction(path) as db:
            db.execute("""CREATE TABLE IF NOT EXISTS radar_bursts (
                group_umo TEXT, id TEXT, sender TEXT, sealed INTEGER, due REAL,
                attempts INTEGER DEFAULT 0, error TEXT DEFAULT '', decision TEXT,
                PRIMARY KEY(group_umo,id))""")
            db.execute(
                """CREATE INDEX IF NOT EXISTS radar_bursts_due ON radar_bursts(group_umo,due)"""
            )
            db.execute("""CREATE TABLE IF NOT EXISTS radar_inbox (
                group_umo TEXT, message_id TEXT, burst TEXT, payload TEXT,
                PRIMARY KEY(group_umo,message_id))""")
            db.execute(
                """CREATE INDEX IF NOT EXISTS radar_inbox_burst ON radar_inbox(group_umo,burst)"""
            )

    def append(self, msg, delay, maximum):
        now = time.time()
        with transaction(self.path) as db:
            if db.execute(
                "SELECT 1 FROM radar_inbox WHERE group_umo=? AND message_id=?",
                (self.group, msg.message_id),
            ).fetchone():
                return
            row = db.execute(
                """SELECT id FROM radar_bursts WHERE group_umo=? AND sender=?
                                AND sealed=0 AND due>? ORDER BY due DESC LIMIT 1""",
                (self.group, msg.sender_openid, now),
            ).fetchone()
            burst = row[0] if row else uuid.uuid4().hex
            if not row:
                db.execute(
                    "INSERT INTO radar_bursts(group_umo,id,sender,sealed,due) VALUES(?,?,?,0,?)",
                    (self.group, burst, msg.sender_openid, now),
                )
            db.execute(
                "INSERT INTO radar_inbox VALUES(?,?,?,?)",
                (
                    self.group,
                    msg.message_id,
                    burst,
                    json.dumps(asdict(msg), ensure_ascii=False),
                ),
            )
            size = db.execute(
                "SELECT COUNT(*) FROM radar_inbox WHERE group_umo=? AND burst=?",
                (self.group, burst),
            ).fetchone()[0]
            sealed = size >= maximum or delay <= 0
            db.execute(
                "UPDATE radar_bursts SET sealed=?, due=? WHERE group_umo=? AND id=?",
                (sealed, now if sealed else now + delay, self.group, burst),
            )

    def next(self, flush_at=None):
        with transaction(self.path) as db:
            if flush_at is not None:
                db.execute(
                    "UPDATE radar_bursts SET due=0,sealed=1 WHERE group_umo=? AND sealed=0",
                    (self.group,),
                )
            row = db.execute(
                "SELECT * FROM radar_bursts WHERE group_umo=? ORDER BY due,rowid LIMIT 1",
                (self.group,),
            ).fetchone()
            if not row:
                return None, None
            delay = row["due"] - (time.time() if flush_at is None else flush_at)
            if delay > 0:
                return None, delay
            key = self.group, row["id"]
            db.execute(
                "UPDATE radar_bursts SET sealed=1 WHERE group_umo=? AND id=?", key
            )
            msgs = db.execute(
                "SELECT payload FROM radar_inbox WHERE group_umo=? AND burst=? ORDER BY rowid",
                key,
            )
            return (
                row["id"],
                [BufferedMessage(**json.loads(m[0])) for m in msgs],
                json.loads(row["decision"]) if row["decision"] else None,
            ), 0

    def save(self, burst, decision):
        with transaction(self.path) as db:
            db.execute(
                "UPDATE radar_bursts SET decision=? WHERE group_umo=? AND id=?",
                (json.dumps(decision, ensure_ascii=False), self.group, burst),
            )

    def retry(self, burst, error, base):
        with transaction(self.path) as db:
            db.execute(
                """UPDATE radar_bursts SET due=? + MIN(900, ? * (1 << MIN(16, attempts))),
                          attempts=attempts+1,error=? WHERE group_umo=? AND id=?""",
                (time.time(), base, str(error)[:300], self.group, burst),
            )

    def finish(self, burst):
        with transaction(self.path) as db:
            key = self.group, burst
            db.execute(
                "UPDATE radar_inbox SET payload=NULL WHERE group_umo=? AND burst=?", key
            )
            db.execute("DELETE FROM radar_bursts WHERE group_umo=? AND id=?", key)
