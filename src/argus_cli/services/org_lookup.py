import ipaddress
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
                prefixes = conn.execute(
                    "SELECT DISTINCT CAST(substr(ip, instr(ip, '/') + 1) AS INTEGER) FROM data WHERE instr(ip, '/')"
                ).fetchall()
                self.connections.append({
                    "name": db_file.stem,
                    "conn": conn,
                    "prefixes": sorted((row[0] for row in prefixes), reverse=True),
                })
                loaded_count += 1
            except Exception:
                self.unreadable.add(db_file.stem)

        self.has_org_dbs = loaded_count > 0
        return self.has_org_dbs

    def lookup_ip(self, ip: str) -> dict | None:
        """Return the closest entry for an IP in each database, most specific first, then by database name."""
        matches = [match for db in self.connections if (match := self._lookup_in_database(ip, db))]
        matches.sort(key=lambda match: self._prefix_length(match["entry"]), reverse=True)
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

    @staticmethod
    def _prefix_length(entry: str) -> int:
        return ipaddress.ip_network(entry).prefixlen

    @staticmethod
    def _candidate_entries(ip: str, prefixes: list[int]) -> list[str]:
        """List the stored values that would cover an IP, most specific first."""
        address = ipaddress.ip_address(ip)
        ranges = (
            str(ipaddress.ip_network((address, prefix), strict=False))
            for prefix in prefixes
            if prefix <= address.max_prefixlen
        )
        return [str(address), *ranges]

    def _lookup_in_database(self, ip: str, db: dict) -> dict | None:
        try:
            for entry in self._candidate_entries(ip, db["prefixes"]):
                row = db["conn"].execute("SELECT org_id, platform FROM data WHERE ip = ?", (entry,)).fetchone()
                if row:
                    return {
                        "database": db["name"],
                        "entry": entry,
                        "org_id": row["org_id"],
                        "platform": row["platform"],
                    }
        except sqlite3.Error:
            self.unreadable.add(db["name"])
        return None

    def close(self):
        for db in self.connections:
            with suppress(Exception):
                db["conn"].close()
        self.connections = []
        self.has_org_dbs = False
        self._loaded = False

    def __del__(self):
        self.close()
