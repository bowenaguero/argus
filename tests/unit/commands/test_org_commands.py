"""Tests for OrgCommand class."""

import sqlite3
import tempfile
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
import typer

from argus_cli.commands.org import OrgCommand
from argus_cli.core.exceptions import FileOperationError, ValidationError


@pytest.fixture
def org_dir():
    with tempfile.TemporaryDirectory() as tmpdir:
        yield Path(tmpdir) / "org"


@pytest.fixture
def org_command(mock_console, org_dir):
    cmd = OrgCommand(mock_console)
    cmd.config = MagicMock()
    cmd.config.db_org_dir = str(org_dir)
    return cmd


def _create_org_db(org_dir: Path, name: str, rows: list[tuple]) -> Path:
    """Helper to create a real SQLite org database."""
    org_dir.mkdir(parents=True, exist_ok=True)
    db_path = org_dir / f"{name}.db"
    conn = sqlite3.connect(str(db_path))
    conn.execute("CREATE TABLE data (ip TEXT PRIMARY KEY, org_id TEXT NOT NULL, platform TEXT NOT NULL)")
    conn.executemany("INSERT INTO data (ip, org_id, platform) VALUES (?, ?, ?)", rows)
    conn.commit()
    conn.close()
    return db_path


class TestOrgCommandImport:
    def test_import_csv(self, org_command, org_dir, tmp_path):
        csv_file = tmp_path / "ips.csv"
        csv_file.write_text("ip,org_id,platform\n8.8.8.8,GOOGLE,gcp\n1.1.1.1,CF,cloudflare\n")

        org_command.import_db(csv_file, name=None, force=False)

        assert (org_dir / "ips.db").exists()
        org_command.console.print.assert_called()
        call_str = str(org_command.console.print.call_args_list)
        assert "2 IPs" in call_str

    def test_import_with_custom_name(self, org_command, org_dir, tmp_path):
        csv_file = tmp_path / "data.csv"
        csv_file.write_text("ip,org_id,platform\n8.8.8.8,GOOGLE,gcp\n")

        org_command.import_db(csv_file, name="my_custom_db", force=False)

        assert (org_dir / "my_custom_db.db").exists()

    def test_import_uses_filename_as_default_name(self, org_command, org_dir, tmp_path):
        csv_file = tmp_path / "cloud_ips.csv"
        csv_file.write_text("ip,org_id,platform\n8.8.8.8,GOOGLE,gcp\n")

        org_command.import_db(csv_file, name=None, force=False)

        assert (org_dir / "cloud_ips.db").exists()

    def test_import_shows_skipped_count(self, org_command, org_dir, tmp_path):
        csv_file = tmp_path / "mixed.csv"
        csv_file.write_text("ip,org_id,platform\n8.8.8.8,GOOGLE,gcp\ninvalid,BAD,aws\n")

        org_command.import_db(csv_file, name=None, force=False)

        call_str = str(org_command.console.print.call_args_list)
        assert "Skipped 1" in call_str


class TestOrgCommandList:
    def test_list_empty(self, org_command):
        org_command.list_dbs()

        call_str = str(org_command.console.print.call_args_list)
        assert "No org databases found" in call_str

    def test_list_with_databases(self, org_command, org_dir):
        _create_org_db(org_dir, "cloud", [("8.8.8.8", "GOOGLE", "gcp")])
        _create_org_db(
            org_dir,
            "office",
            [
                ("10.0.0.1", "ACME", "on-prem"),
                ("10.0.0.2", "ACME", "on-prem"),
            ],
        )

        org_command.list_dbs()

        org_command.console.print.assert_called()

    def test_list_no_org_dir(self, org_command):
        org_command.list_dbs()

        call_str = str(org_command.console.print.call_args_list)
        assert "No org databases found" in call_str


class TestOrgCommandExport:
    def test_export_to_default_path(self, org_command, org_dir, tmp_path, monkeypatch):
        _create_org_db(
            org_dir,
            "cloud",
            [
                ("8.8.8.8", "GOOGLE", "gcp"),
                ("1.1.1.1", "CF", "cloudflare"),
            ],
        )
        monkeypatch.chdir(tmp_path)

        org_command.export_db("cloud", output=None)

        out_file = tmp_path / "cloud.csv"
        assert out_file.exists()
        lines = out_file.read_text().strip().splitlines()
        assert lines[0] == "ip,org_id,platform"
        assert len(lines) == 3

    def test_export_to_custom_path(self, org_command, org_dir, tmp_path):
        _create_org_db(org_dir, "office", [("10.0.0.1", "ACME", "aws")])
        out_file = tmp_path / "my_export.csv"

        org_command.export_db("office", output=out_file)

        assert out_file.exists()
        lines = out_file.read_text().strip().splitlines()
        assert lines[0] == "ip,org_id,platform"
        assert "10.0.0.1,ACME,aws" in lines[1]

    def test_export_nonexistent_db(self, org_command, org_dir):
        org_dir.mkdir(parents=True, exist_ok=True)

        with pytest.raises(typer.Exit):
            org_command.export_db("nonexistent", output=None)

    def test_export_preserves_all_rows(self, org_command, org_dir, tmp_path):
        rows = [(f"10.0.0.{i}", "ACME", "aws") for i in range(1, 51)]
        _create_org_db(org_dir, "big", rows)
        out_file = tmp_path / "big.csv"

        org_command.export_db("big", output=out_file)

        lines = out_file.read_text().strip().splitlines()
        assert len(lines) == 51  # header + 50 data rows

    def test_export_prints_summary(self, org_command, org_dir, tmp_path):
        _create_org_db(org_dir, "test", [("8.8.8.8", "GOOGLE", "gcp")])
        out_file = tmp_path / "out.csv"

        org_command.export_db("test", output=out_file)

        call_str = str(org_command.console.print.call_args_list)
        assert "Exported" in call_str
        assert "1 entries" in call_str


class TestOrgCommandRemove:
    def test_remove_nonexistent(self, org_command, org_dir):
        org_dir.mkdir(parents=True, exist_ok=True)

        with pytest.raises(typer.Exit):
            org_command.remove_db("nonexistent", force=True)

    def test_remove_with_force(self, org_command, org_dir):
        db_path = _create_org_db(org_dir, "test_db", [("8.8.8.8", "GOOGLE", "gcp")])
        assert db_path.exists()

        org_command.remove_db("test_db", force=True)

        assert not db_path.exists()
        call_str = str(org_command.console.print.call_args_list)
        assert "Removed" in call_str

    def test_remove_with_confirmation(self, org_command, org_dir):
        db_path = _create_org_db(org_dir, "test_db", [("8.8.8.8", "GOOGLE", "gcp")])

        with patch("argus_cli.commands.org.typer.confirm", return_value=True):
            org_command.remove_db("test_db", force=False)

        assert not db_path.exists()

    def test_remove_cancelled(self, org_command, org_dir):
        db_path = _create_org_db(org_dir, "test_db", [("8.8.8.8", "GOOGLE", "gcp")])

        with patch("argus_cli.commands.org.typer.confirm", return_value=False), pytest.raises(typer.Exit):
            org_command.remove_db("test_db", force=False)

        assert db_path.exists()


class TestOrgCommandHelpers:
    def test_format_size_bytes(self):
        assert OrgCommand._format_size(500) == "500 B"

    def test_format_size_kb(self):
        assert OrgCommand._format_size(2048) == "2 KB"

    def test_format_size_mb(self):
        assert OrgCommand._format_size(2 * 1024 * 1024) == "2.0 MB"

    def test_get_row_count(self, org_dir):
        db_path = _create_org_db(
            org_dir,
            "test",
            [
                ("8.8.8.8", "GOOGLE", "gcp"),
                ("1.1.1.1", "CF", "cloudflare"),
            ],
        )
        assert OrgCommand._get_row_count(db_path) == 2

    def test_get_row_count_bad_file(self, tmp_path):
        bad_file = tmp_path / "bad.db"
        bad_file.write_text("not a database")
        assert OrgCommand._get_row_count(bad_file) == -1


class TestOrgCommandDatabaseNames:
    @pytest.mark.parametrize("name", ["../escaped", "a/b", "a\\b", " "])
    def test_rejects_names_that_are_paths(self, org_command, tmp_path, name):
        csv_file = tmp_path / "ips.csv"
        csv_file.write_text("ip,org_id,platform\n8.8.8.8,GOOGLE,gcp\n")

        with pytest.raises(ValidationError, match="Invalid database name"):
            org_command.import_db(csv_file, name=name, force=False)
        with pytest.raises(ValidationError, match="Invalid database name"):
            org_command.export_db(name, output=None)
        with pytest.raises(ValidationError, match="Invalid database name"):
            org_command.remove_db(name, force=True)


class TestOrgCommandExportOverwrite:
    def test_refuses_to_replace_an_existing_file(self, org_command, org_dir, tmp_path):
        _create_org_db(org_dir, "cloud", [("8.8.8.8", "GOOGLE", "gcp")])
        existing = tmp_path / "cloud.csv"
        existing.write_text("original")

        with pytest.raises(FileOperationError, match="already exists"):
            org_command.export_db("cloud", output=existing)
        assert existing.read_text() == "original"

    def test_force_replaces_an_existing_file(self, org_command, org_dir, tmp_path):
        _create_org_db(org_dir, "cloud", [("8.8.8.8", "GOOGLE", "gcp")])
        existing = tmp_path / "cloud.csv"
        existing.write_text("original")

        org_command.export_db("cloud", output=existing, force=True)

        assert "8.8.8.8,GOOGLE,gcp" in existing.read_text()


class TestOrgCommandImportReport:
    def _import(self, org_command, tmp_path, rows):
        csv_file = tmp_path / "ips.csv"
        csv_file.write_text("ip,org_id,platform\n" + "\n".join(rows))
        org_command.import_db(csv_file, name=None, force=False)
        return "\n".join(str(c.args[0]) for c in org_command.console.print.call_args_list)

    def test_lists_skipped_rows_with_reasons(self, org_command, tmp_path):
        output = self._import(org_command, tmp_path, ["10.0.0.1,WEB,aws", "nope,WEB,aws"])
        assert "row 3: nope: not a valid IP address" in output

    def test_counts_ranges(self, org_command, tmp_path):
        output = self._import(org_command, tmp_path, ["10.0.0.1,WEB,aws", "10.20.0.0/16,CORP,vpc"])
        assert "1 IPs, 1 ranges" in output

    def test_limits_the_list_of_skipped_rows(self, org_command, tmp_path):
        output = self._import(org_command, tmp_path, ["10.0.0.1,WEB,aws", *[f"bad{i},WEB,aws" for i in range(12)]])
        assert "bad9" in output
        assert "bad10" not in output
        assert "and 2 more" in output

    def test_warns_that_ipv6_is_not_looked_up(self, org_command, tmp_path):
        output = self._import(org_command, tmp_path, ["2001:db8::1,WEB,aws"])
        assert "1 IPv6" in output
