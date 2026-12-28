import sqlite3
from contextlib import suppress
from pathlib import Path


class OrgLookup:
    def __init__(self, org_db_dir: str):
        self.org_db_dir = Path(org_db_dir)
        self.connections: list[dict] = []
        self.has_org_dbs = False
        self._loaded = False
        self.unreadable: set[str] = set()

    def load_databases(self) -> bool:
        if self._loaded:
            return self.has_org_dbs

        self._loaded = True

        if not self.org_db_dir.exists():
            return False

        with suppress(OSError):
            self.org_db_dir.chmod(0o700)

        db_files = sorted(self.org_db_dir.glob("*.db"))
        if not db_files:
            return False

        loaded_count = 0

        for db_file in db_files:
            try:
                conn = sqlite3.connect(str(db_file), check_same_thread=False)
                conn.row_factory = sqlite3.Row
                # connect() does not read the file, so a damaged one only fails on the first query.
                conn.execute("SELECT ip, org_id, platform FROM data LIMIT 1").fetchone()
                self.connections.append({
                    "name": db_file.stem,
                    "conn": conn,
                })
                loaded_count += 1
            except Exception:
                self.unreadable.add(db_file.stem)

        self.has_org_dbs = loaded_count > 0
        return self.has_org_dbs

    def lookup_ip(self, ip: str) -> dict | None:
        """Return every database entry for an IP. The first database by name sets the main org ID and platform."""
        matches = [match for db in self.connections if (match := self._lookup_in_database(ip, db))]
        if not matches:
            return None

        return {
            "org_managed": True,
            "org_id": matches[0]["org_id"],
            "platform": matches[0]["platform"],
            "org_matches": matches,
        }

    def is_managed(self, ip: str) -> bool:
        """Return True if any org database lists this IP."""
        self.load_databases()
        return self.lookup_ip(ip) is not None

    def _lookup_in_database(self, ip: str, db: dict) -> dict | None:
        try:
            row = db["conn"].execute("SELECT org_id, platform FROM data WHERE ip = ?", (ip,)).fetchone()
        except sqlite3.Error:
            self.unreadable.add(db["name"])
            return None

        return {"database": db["name"], "org_id": row["org_id"], "platform": row["platform"]} if row else None

    def close(self):
        for db in self.connections:
            with suppress(Exception):
                db["conn"].close()
        self.connections = []
        self.has_org_dbs = False
        self._loaded = False

    def __del__(self):
        self.close()
