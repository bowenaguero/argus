import csv
import ipaddress
import json
import os
import sqlite3
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path

from ..core.exceptions import FileOperationError, ValidationError

REQUIRED_COLUMNS = {"ip", "org_id", "platform"}


@dataclass
class SkippedRow:
    position: str
    ip: str
    reason: str

    def __str__(self) -> str:
        return f"{self.position}: {self.ip or '(no IP)'}: {self.reason}"


@dataclass
class ImportResult:
    imported: int = 0
    skipped: int = 0
    skipped_rows: list[SkippedRow] = field(default_factory=list)
    ranges: int = 0
    ipv6: int = 0
    db_path: str = ""


def _text(value: object) -> str:
    return "" if value is None else str(value).strip()


def _normalize_keys(row: dict) -> dict:
    return {key.strip().lower(): value for key, value in row.items() if isinstance(key, str)}


class OrgImporter:
    def __init__(self, org_db_dir: str):
        self.org_db_dir = Path(org_db_dir)

    def import_file(self, file_path: Path, db_name: str, force: bool = False) -> ImportResult:
        db_path = self.org_db_dir / f"{db_name}.db"

        if db_path.exists() and not force:
            raise FileOperationError(  # noqa: TRY003
                f"Org database '{db_name}' already exists. Use --force to overwrite.",
            )

        rows = self._parse_file(file_path)
        result = self._validate_rows(rows)

        self.org_db_dir.mkdir(parents=True, exist_ok=True)
        with suppress(OSError):
            self.org_db_dir.chmod(0o700)
        self._write_sqlite(db_path, result.valid_rows)

        return ImportResult(
            imported=len(result.valid_rows),
            skipped=len(result.skipped_rows),
            skipped_rows=result.skipped_rows,
            ranges=sum("/" in row["ip"] for row in result.valid_rows),
            ipv6=sum(":" in row["ip"] for row in result.valid_rows),
            db_path=str(db_path),
        )

    def _parse_file(self, file_path: Path) -> list[tuple[str, object]]:
        ext = file_path.suffix.lower()
        if ext == ".csv":
            return self._parse_csv(file_path)
        elif ext == ".json":
            return self._parse_json(file_path)
        else:
            raise ValidationError(f"Unsupported file format: {ext}. Use .csv or .json")  # noqa: TRY003

    def _parse_csv(self, file_path: Path) -> list[tuple[str, object]]:
        try:
            # utf-8-sig drops the byte order mark that Excel puts at the start of "CSV UTF-8" files.
            with open(file_path, encoding="utf-8-sig", newline="") as f:
                reader = csv.DictReader(f)
                fieldnames = reader.fieldnames
                rows: list[tuple[str, object]] = [(f"row {reader.line_num}", row) for row in reader]
        except Exception as e:
            raise FileOperationError(f"Error reading CSV file: {e}") from e  # noqa: TRY003

        if fieldnames is None:
            raise ValidationError("CSV file is empty")  # noqa: TRY003

        missing = REQUIRED_COLUMNS - {name.strip().lower() for name in fieldnames}
        if missing:
            raise ValidationError(  # noqa: TRY003
                f"CSV missing required columns: {', '.join(sorted(missing))}. Required: ip, org_id, platform",
            )

        return rows

    def _parse_json(self, file_path: Path) -> list[tuple[str, object]]:
        try:
            with open(file_path, encoding="utf-8-sig") as f:
                data = json.load(f)
        except json.JSONDecodeError as e:
            raise FileOperationError(f"Invalid JSON: {e}") from e  # noqa: TRY003
        except Exception as e:
            raise FileOperationError(f"Error reading JSON file: {e}") from e  # noqa: TRY003

        if not isinstance(data, list):
            raise ValidationError("JSON must be an array of objects")  # noqa: TRY003

        if not data:
            raise ValidationError("JSON array is empty")  # noqa: TRY003

        first = data[0]
        if not isinstance(first, dict):
            raise ValidationError("JSON array must contain objects with ip, org_id, platform keys")  # noqa: TRY003

        missing = REQUIRED_COLUMNS - set(_normalize_keys(first))
        if missing:
            raise ValidationError(  # noqa: TRY003
                f"JSON objects missing required keys: {', '.join(sorted(missing))}. Required: ip, org_id, platform",
            )

        return [(f"entry {number}", entry) for number, entry in enumerate(data, 1)]

    def _validate_rows(self, rows: list[tuple[str, object]]) -> "_ValidationResult":
        kept: dict[str, tuple[str, dict]] = {}
        skipped_rows = []

        for position, row in rows:
            parsed, reason = self._parse_row(row)
            if not reason and parsed["ip"] in kept:
                kept_position, kept_row = kept[parsed["ip"]]
                reason = (
                    f"duplicate of {kept_position}"
                    if parsed == kept_row
                    else f"conflicts with {kept_position}, which was kept"
                )
            if reason:
                skipped_rows.append(SkippedRow(position, parsed["ip"], reason))
            else:
                kept[parsed["ip"]] = (position, parsed)

        if not kept:
            first = f" First problem: {skipped_rows[0]}" if skipped_rows else ""
            raise ValidationError(f"No valid rows found.{first}")  # noqa: TRY003

        return _ValidationResult(valid_rows=[row for _, row in kept.values()], skipped_rows=skipped_rows)

    @staticmethod
    def _parse_row(row: object) -> tuple[dict[str, str], str | None]:
        """Return the cleaned row and, if it cannot be imported, the reason."""
        if not isinstance(row, dict):
            return {"ip": ""}, "not an object"

        values = _normalize_keys(row)
        parsed = {column: _text(values.get(column)) for column in ("ip", "org_id", "platform")}

        missing = [column for column, value in parsed.items() if not value]
        if missing:
            return parsed, f"missing {', '.join(missing)}"

        try:
            network = ipaddress.ip_network(parsed["ip"], strict=False)
        except ValueError:
            return parsed, "not a valid IP address or CIDR range"

        address = ipaddress.ip_address(parsed["ip"].split("/")[0])
        if network.prefixlen == 0:
            return parsed, "covers every address"
        if address != network.network_address:
            return parsed, f"not the start of a range, use {network} or {address}"

        parsed["ip"] = str(address if network.num_addresses == 1 else network)
        return parsed, None

    def _write_sqlite(self, db_path: Path, rows: list[dict]) -> None:
        # Write beside the database and swap it in, so a failed import cannot damage the current copy.
        partial_path = db_path.with_name(f"{db_path.name}.partial")
        partial_path.unlink(missing_ok=True)

        try:
            os.close(os.open(partial_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
            conn = sqlite3.connect(str(partial_path))
            try:
                conn.execute("CREATE TABLE data (ip TEXT PRIMARY KEY, org_id TEXT NOT NULL, platform TEXT NOT NULL)")
                conn.executemany("INSERT INTO data (ip, org_id, platform) VALUES (:ip, :org_id, :platform)", rows)
                conn.commit()
            finally:
                conn.close()
            os.replace(partial_path, db_path)
        except Exception as e:
            partial_path.unlink(missing_ok=True)
            raise FileOperationError(f"Error creating database: {e}") from e  # noqa: TRY003


@dataclass
class _ValidationResult:
    valid_rows: list[dict]
    skipped_rows: list[SkippedRow]
