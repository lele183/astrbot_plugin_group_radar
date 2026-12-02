"""Local receipts for remote documents. Pointer swaps and deletion debts commit together."""

from .radar_db import transaction


class CleanupLedger:
    def __init__(self, path, group, name):
        self.path, self.group, self.name = path, group, name
        with transaction(path) as db:
            db.execute("""CREATE TABLE IF NOT EXISTS radar_kb_owner (
                group_key TEXT, notice_id INTEGER, kb TEXT, remote_id TEXT,
                PRIMARY KEY(group_key,notice_id))""")
            db.execute("""CREATE TABLE IF NOT EXISTS radar_kb_cleanup (
                group_key TEXT, kb TEXT, remote_id TEXT, notice_id INTEGER, doc TEXT,
                PRIMARY KEY(group_key,kb,remote_id,notice_id,doc))""")

    def owner(self, nid):
        with transaction(self.path) as db:
            row = db.execute(
                "SELECT kb,remote_id FROM radar_kb_owner WHERE group_key=? AND notice_id=?",
                (self.group, nid),
            ).fetchone()
            return tuple(row) if row else None

    def _owe(self, db, remote, nid, doc):
        db.execute(
            "INSERT OR IGNORE INTO radar_kb_cleanup VALUES(?,?,?,?,?)",
            (self.group, self.name, remote, nid, doc),
        )

    def inactive(self, notice):
        with transaction(self.path) as db:
            nid = notice["id"]
            row = db.execute(
                """SELECT n.kb_doc_id, o.kb,o.remote_id FROM notices n LEFT JOIN radar_kb_owner o
                                ON o.group_key=n.group_key AND o.notice_id=n.id
                                WHERE n.group_key=? AND n.id=? AND n.status != 'active' """,
                (self.group, nid),
            ).fetchone()
            if row and row[0]:
                if row[1] and row[1] != self.name:
                    raise ValueError(
                        f"Notice #{nid} document belongs to a different KB"
                    )
                self._owe(db, row[2] or "", nid, row[0])

    def uploaded(self, nid, doc, remote):
        with transaction(self.path) as db:
            row = db.execute(
                "SELECT kb_doc_id,status FROM notices WHERE group_key=? AND id=?",
                (self.group, nid),
            ).fetchone()
            if row is None:
                self._owe(db, remote, nid, doc)
                return
            if row[0] and row[0] != doc:
                self._owe(db, remote, nid, row[0])
            if row[1] != "active":
                self._owe(db, remote, nid, doc)
            db.execute(
                "INSERT OR REPLACE INTO radar_kb_owner VALUES(?,?,?,?)",
                (self.group, nid, self.name, remote),
            )
            db.execute(
                """UPDATE notices SET kb_doc_id=?,kb_sync_status='synced',kb_sync_error='',updated_at=unixepoch()
                          WHERE group_key=? AND id=?""",
                (doc, self.group, nid),
            )

    def pending(self):
        with transaction(self.path) as db:
            return [
                tuple(row)
                for row in db.execute(
                    """SELECT remote_id,notice_id,doc FROM radar_kb_cleanup
                        WHERE group_key=? AND kb=? ORDER BY rowid""",
                    (self.group, self.name),
                )
            ]

    def active_reference(self, doc):
        with transaction(self.path) as db:
            return bool(
                db.execute(
                    """SELECT 1 FROM notices WHERE group_key=? AND status='active' AND kb_doc_id=?""",
                    (self.group, doc),
                ).fetchone()
            )

    def finish(self, remote, nid, doc):
        with transaction(self.path) as db:
            db.execute(
                """UPDATE notices SET kb_doc_id='',kb_sync_status='removed',kb_sync_error='',updated_at=unixepoch()
                          WHERE group_key=? AND id=? AND status!='active' AND kb_doc_id=?""",
                (self.group, nid, doc),
            )
            db.execute(
                "DELETE FROM radar_kb_cleanup WHERE group_key=? AND kb=? AND remote_id=? AND notice_id=? AND doc=?",
                (self.group, self.name, remote, nid, doc),
            )
