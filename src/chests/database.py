"""Project-local player totals and the two saved chest deadlines."""

import sqlite3
import time
from contextlib import closing
from pathlib import Path


class Players:
    def __init__(self, root, *, read_only=False, reset=False):
        path = self.path(root)
        mode = "ro" if read_only else "rwc"
        if not read_only:
            path.parent.mkdir(exist_ok=True)
        self.db = sqlite3.connect(f"{path.as_uri()}?mode={mode}", uri=True)
        try:
            if not read_only:
                self.initialize(path.with_name("attempts.sqlite3"), reset=reset)
        except BaseException:
            self.close()
            raise

    @staticmethod
    def path(root):
        return Path(root).resolve() / ".state/players.sqlite3"

    def close(self):
        self.db.close()

    def initialize(self, legacy, *, reset):
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            version = self.db.execute("PRAGMA user_version").fetchone()[0]
            if version == 1 and not reset:
                return
            if version not in (0, 1):
                raise RuntimeError(f"Unsupported player database version: {version}")
            if reset:
                self.db.execute("DROP TABLE IF EXISTS players")
            self.db.execute("""CREATE TABLE players (
                steam_id TEXT PRIMARY KEY NOT NULL, steam_name TEXT NOT NULL,
                role TEXT NOT NULL CHECK (role IN ('self', 'friend')),
                visits INTEGER NOT NULL DEFAULT 0,
                chest_1_count INTEGER NOT NULL DEFAULT 0, chest_2_count INTEGER NOT NULL DEFAULT 0,
                chest_1_next_at INTEGER, chest_2_next_at INTEGER
            )""")
            if not reset and legacy.is_file():
                self.import_players(legacy)
            self.db.execute("PRAGMA user_version = 1")

    def import_players(self, legacy):
        with closing(sqlite3.connect(f"{legacy.as_uri()}?mode=ro", uri=True)) as old:
            self.db.executemany(
                """INSERT INTO players (steam_id, steam_name, role, visits)
                   VALUES (?, ?, 'friend', ?) ON CONFLICT(steam_id) DO UPDATE SET
                   steam_name = excluded.steam_name, visits = visits + excluded.visits""",
                old.execute("SELECT steam_id, name, visits FROM friends ORDER BY last_seen"),
            )
            now = time.time()
            for kind, prefix in enumerate(("chest_1", "chest_2")):
                for identity, opened, due in old.execute(
                    """SELECT steam_id, SUM(opened), MAX(due_at) FROM friend_chests
                       WHERE category = ? GROUP BY steam_id""", (kind,)
                ):
                    self.db.execute(
                        f"UPDATE players SET {prefix}_count = ?, {prefix}_next_at = ? WHERE steam_id = ?",
                        (opened, int(due) if due is not None and due > now else None, identity),
                    )

    def observe_members(self, users, arrivals):
        if not users:
            return
        with self.db:
            for user in users:
                identity = user["id"]
                if user["local"]:
                    self.db.execute(
                        "UPDATE players SET role = 'friend' WHERE role = 'self' AND steam_id != ?",
                        (identity,),
                    )
                self.db.execute(
                    """INSERT INTO players (steam_id, steam_name, role, visits) VALUES (?, ?, ?, ?)
                       ON CONFLICT(steam_id) DO UPDATE SET steam_name = excluded.steam_name,
                       role = excluded.role, visits = visits + ?""",
                    (
                        identity,
                        user["name"],
                        "self" if user["local"] else "friend",
                        int(not user["local"]),
                        int(identity in arrivals),
                    ),
                )

    def timers(self, identities):
        if not identities:
            return {}
        slots = ",".join("?" for _ in identities)
        return {
            (identity, kind): due
            for identity, first, second in self.db.execute(
                f"SELECT steam_id, chest_1_next_at, chest_2_next_at FROM players WHERE steam_id IN ({slots})",
                identities,
            )
            for kind, due in enumerate((first, second)) if due is not None
        }

    def names(self, identities):
        slots = ",".join("?" for _ in identities)
        return dict(
            self.db.execute(
                f"SELECT steam_id, steam_name FROM players WHERE steam_id IN ({slots})",
                identities,
            )
        )

    def save_timers(self, timers):
        with self.db:
            for (identity, kind), due in timers.items():
                column = ("chest_1_next_at", "chest_2_next_at")[kind]
                self.db.execute(f"UPDATE players SET {column} = ? WHERE steam_id = ?", (due, identity))

    def opened(self, identity, kind, due):
        prefix = ("chest_1", "chest_2")[kind]
        with self.db:
            self.db.execute(
                f"UPDATE players SET {prefix}_count = {prefix}_count + 1, {prefix}_next_at = ? WHERE steam_id = ?",
                (due, identity),
            )

    def statistics(self, limit):
        total = self.db.execute("SELECT COUNT(*) FROM players WHERE role = 'friend'").fetchone()[0]
        rows = self.db.execute("""SELECT steam_name, steam_id, role, visits,
                   chest_1_count, chest_1_next_at, chest_2_count, chest_2_next_at
            FROM players ORDER BY role = 'self' DESC, visits DESC, steam_name, steam_id LIMIT ?""",
            (limit,),
        ).fetchall()
        return total, rows
