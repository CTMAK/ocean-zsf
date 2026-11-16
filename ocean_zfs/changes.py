"""Durable project change cursors shared by backend and scoped FUSE writers.

SQLite and POSIX mutations are not one transaction. A durable intent precedes
mutation; an interrupted/failed attempt emits reset, never a fabricated success.
Consumers reconcile an atomic metadata manifest on reset or retention gaps.
"""
import json
import uuid

from .errors import require


class Changes:
    RETAIN = 10000
    MAX_ENTRIES = 20000

    def __init__(self, db, clock):
        self.db, self.clock = db, clock
        db.executescript("""
            CREATE TABLE IF NOT EXISTS file_heads (
                project TEXT PRIMARY KEY, head INTEGER NOT NULL, floor INTEGER NOT NULL);
            CREATE TABLE IF NOT EXISTS file_changes (
                project TEXT NOT NULL, seq INTEGER NOT NULL, body TEXT NOT NULL,
                created REAL NOT NULL, PRIMARY KEY(project,seq));
            CREATE TABLE IF NOT EXISTS file_intents (
                id TEXT PRIMARY KEY, project TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS snapshot_marks (
                id TEXT PRIMARY KEY, project TEXT NOT NULL, cursor INTEGER NOT NULL,
                created REAL NOT NULL);
        """)
        for row in db.execute("SELECT DISTINCT project FROM file_intents").fetchall():
            self.append(row[0], {"action": "reset", "reason": "interrupted_mutation"})
        db.execute("DELETE FROM file_intents")

    def head(self, project):
        row = self.db.execute("SELECT head FROM file_heads WHERE project=?", (project,)).fetchone()
        return row[0] if row else 0

    def append(self, project, event, intent=None):
        self.db.execute("BEGIN IMMEDIATE")
        try:
            seq = self.head(project) + 1
            floor = max(0, seq - self.RETAIN)
            self.db.execute("INSERT INTO file_heads VALUES(?,?,?) ON CONFLICT(project) DO UPDATE SET head=excluded.head,floor=excluded.floor", (project, seq, floor))
            self.db.execute("INSERT INTO file_changes VALUES(?,?,?,?)", (project, seq, json.dumps(event), self.clock()))
            self.db.execute("DELETE FROM file_changes WHERE project=? AND seq<=?", (project, floor))
            if intent:
                self.db.execute("DELETE FROM file_intents WHERE id=?", (intent,))
            self.db.execute("COMMIT")
        except BaseException:
            if self.db.in_transaction:
                self.db.execute("ROLLBACK")
            raise
        return seq

    def mutate(self, project, event, call):
        intent = str(uuid.uuid4())
        self.db.execute("INSERT INTO file_intents VALUES(?,?)", (intent, project))
        try:
            result = call()
        except BaseException:
            self.append(project, {"action": "reset", "reason": "mutation_not_confirmed"}, intent)
            raise
        if result.get("revision"):
            event = {**event, "revision": result["revision"]}
        self.append(project, event, intent)
        return result

    def read(self, project, data):
        after, limit = data.get("after", 0), data.get("limit", 200)
        require(type(after) is int and after >= 0 and type(limit) is int and 1 <= limit <= 1000,
                "InvalidCursor", "Invalid change cursor or page size")
        row = self.db.execute("SELECT head,floor FROM file_heads WHERE project=?", (project,)).fetchone()
        head, floor = tuple(row) if row else (0, 0)
        if after < floor or after > head:
            return {"reset": True, "cursor": head, "head": head, "changes": [], "has_more": False}
        rows = self.db.execute("SELECT seq,body FROM file_changes WHERE project=? AND seq>? ORDER BY seq LIMIT ?", (project, after, limit)).fetchall()
        cursor = rows[-1][0] if rows else after
        return {"reset": False, "cursor": cursor, "head": head, "has_more": cursor < head,
                "changes": [{"seq": r[0], **json.loads(r[1])} for r in rows]}

    def manifest(self, project, tree):
        entries, pending = [], [""]
        while pending:
            directory = pending.pop()
            for name in tree.list(directory):
                if name == ".agents":
                    continue
                path = (directory + "/" if directory else "") + name
                stat = tree.stat(path)
                entries.append({"path": path, "kind": stat["type"], "size": stat["size"],
                                "version": f"{stat['inode']}:{stat['size']}:{stat['mtime_ns']}:{stat['mode']}"})
                require(len(entries) <= self.MAX_ENTRIES, "ManifestTooLarge", "Project manifest exceeds entry limit", 413)
                if stat["type"] == "directory":
                    pending.append(path)
        return {"cursor": self.head(project), "entries": entries}
