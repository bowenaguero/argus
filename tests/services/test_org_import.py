"""Tests for OrgImporter service."""

import json
import sqlite3
import tempfile
from pathlib import Path

import pytest

from argus_cli.core.exceptions import FileOperationError, ValidationError
from argus_cli.services.org_import import OrgImporter


@pytest.fixture
def org_dir():
    with tempfile.TemporaryDirectory() as tmpdir:
        yield Path(tmpdir) / "org"


@pytest.fixture
def importer(org_dir):
    return OrgImporter(str(org_dir))


@pytest.fixture
def csv_file(tmp_path):
    f = tmp_path / "test.csv"
    f.write_text("ip,org_id,platform\n8.8.8.8,GOOGLE,gcp\n1.1.1.1,CLOUDFLARE,cloudflare\n")
    return f


@pytest.fixture
def json_file(tmp_path):
    f = tmp_path / "test.json"
    data = [
        {"ip": "8.8.8.8", "org_id": "GOOGLE", "platform": "gcp"},
        {"ip": "1.1.1.1", "org_id": "CLOUDFLARE", "platform": "cloudflare"},
    ]
    f.write_text(json.dumps(data))
    return f


class TestOrgImporterCSV:
    def test_import_csv_success(self, importer, csv_file, org_dir):
        result = importer.import_file(csv_file, "test_org")
        assert result.imported == 2
        assert result.skipped == 0
        assert (org_dir / "test_org.db").exists()

    def test_import_csv_creates_valid_sqlite(self, importer, csv_file, org_dir):
        importer.import_file(csv_file, "test_org")

        conn = sqlite3.connect(str(org_dir / "test_org.db"))
        conn.row_factory = sqlite3.Row
        rows = conn.execute("SELECT ip, org_id, platform FROM data ORDER BY ip").fetchall()
        conn.close()

        assert len(rows) == 2
        assert rows[0]["ip"] == "1.1.1.1"
        assert rows[0]["org_id"] == "CLOUDFLARE"
        assert rows[1]["ip"] == "8.8.8.8"
        assert rows[1]["platform"] == "gcp"

    def test_import_csv_missing_columns(self, importer, tmp_path):
        f = tmp_path / "bad.csv"
        f.write_text("ip,name\n8.8.8.8,test\n")

        with pytest.raises(ValidationError, match="missing required columns"):
            importer.import_file(f, "bad")

    def test_import_csv_empty(self, importer, tmp_path):
        f = tmp_path / "empty.csv"
        f.write_text("")

        with pytest.raises(ValidationError, match="CSV file is empty"):
            importer.import_file(f, "empty")

    def test_import_csv_skips_invalid_ips(self, importer, tmp_path):
        f = tmp_path / "mixed.csv"
        f.write_text(
            "ip,org_id,platform\n"
            "8.8.8.8,GOOGLE,gcp\n"
            "not_an_ip,BAD,aws\n"
            "999.999.999.999,BAD,azure\n"
            "1.1.1.1,CF,cloudflare\n"
        )
        result = importer.import_file(f, "mixed")
        assert result.imported == 2
        assert result.skipped == 2
        assert [(r.position, r.ip) for r in result.skipped_rows] == [
            ("row 3", "not_an_ip"),
            ("row 4", "999.999.999.999"),
        ]

    def test_import_csv_extra_columns_ignored(self, importer, tmp_path):
        f = tmp_path / "extra.csv"
        f.write_text("ip,org_id,platform,notes,owner\n8.8.8.8,GOOGLE,gcp,dns,infra\n")
        result = importer.import_file(f, "extra")
        assert result.imported == 1


class TestOrgImporterJSON:
    def test_import_json_success(self, importer, json_file, org_dir):
        result = importer.import_file(json_file, "test_org")
        assert result.imported == 2
        assert result.skipped == 0
        assert (org_dir / "test_org.db").exists()

    def test_import_json_missing_keys(self, importer, tmp_path):
        f = tmp_path / "bad.json"
        f.write_text(json.dumps([{"ip": "8.8.8.8", "name": "test"}]))

        with pytest.raises(ValidationError, match="missing required keys"):
            importer.import_file(f, "bad")

    def test_import_json_not_array(self, importer, tmp_path):
        f = tmp_path / "obj.json"
        f.write_text(json.dumps({"ip": "8.8.8.8"}))

        with pytest.raises(ValidationError, match="must be an array"):
            importer.import_file(f, "obj")

    def test_import_json_empty_array(self, importer, tmp_path):
        f = tmp_path / "empty.json"
        f.write_text("[]")

        with pytest.raises(ValidationError, match="array is empty"):
            importer.import_file(f, "empty")

    def test_import_json_invalid_json(self, importer, tmp_path):
        f = tmp_path / "bad.json"
        f.write_text("{not valid json")

        with pytest.raises(FileOperationError, match="Invalid JSON"):
            importer.import_file(f, "bad")

    def test_import_json_skips_invalid_ips(self, importer, tmp_path):
        f = tmp_path / "mixed.json"
        data = [
            {"ip": "8.8.8.8", "org_id": "GOOGLE", "platform": "gcp"},
            {"ip": "invalid", "org_id": "BAD", "platform": "aws"},
        ]
        f.write_text(json.dumps(data))

        result = importer.import_file(f, "mixed")
        assert result.imported == 1
        assert result.skipped == 1


class TestOrgImporterOverwrite:
    def test_import_refuses_overwrite_by_default(self, importer, csv_file, org_dir):
        importer.import_file(csv_file, "test_org")

        with pytest.raises(FileOperationError, match="already exists"):
            importer.import_file(csv_file, "test_org")

    def test_import_force_overwrites(self, importer, csv_file, org_dir):
        importer.import_file(csv_file, "test_org")
        result = importer.import_file(csv_file, "test_org", force=True)
        assert result.imported == 2


class TestOrgImporterUnsupportedFormat:
    def test_import_unsupported_extension(self, importer, tmp_path):
        f = tmp_path / "data.xml"
        f.write_text("<data/>")

        with pytest.raises(ValidationError, match="Unsupported file format"):
            importer.import_file(f, "data")


def _read_rows(org_dir, name):
    conn = sqlite3.connect(str(org_dir / f"{name}.db"))
    rows = conn.execute("SELECT ip, org_id, platform FROM data ORDER BY ip").fetchall()
    conn.close()
    return rows


class TestOrgImporterFileVariants:
    def test_accepts_excel_utf8_csv(self, importer, org_dir, tmp_path):
        f = tmp_path / "excel.csv"
        f.write_text("ip,org_id,platform\n10.0.0.1,WEB,aws\n", encoding="utf-8-sig")
        importer.import_file(f, "excel")
        assert _read_rows(org_dir, "excel") == [("10.0.0.1", "WEB", "aws")]

    def test_accepts_any_header_case_and_padding(self, importer, org_dir, tmp_path):
        f = tmp_path / "caps.csv"
        f.write_text("IP, Org_ID ,PLATFORM\n10.0.0.1,WEB,aws\n")
        importer.import_file(f, "caps")
        assert _read_rows(org_dir, "caps") == [("10.0.0.1", "WEB", "aws")]

    def test_accepts_any_json_key_case(self, importer, org_dir, tmp_path):
        f = tmp_path / "caps.json"
        f.write_text(json.dumps([{"IP": "10.0.0.1", "Org_ID": "WEB", "Platform": "aws"}]))
        importer.import_file(f, "caps")
        assert _read_rows(org_dir, "caps") == [("10.0.0.1", "WEB", "aws")]

    def test_reports_undecodable_csv(self, importer, tmp_path):
        f = tmp_path / "latin.csv"
        f.write_bytes(b"ip,org_id,platform\n10.0.0.1,caf\xe9,aws\n")
        with pytest.raises(FileOperationError, match="Error reading CSV"):
            importer.import_file(f, "latin")


class TestOrgImporterSkippedRows:
    def test_skips_csv_row_with_missing_column(self, importer, org_dir, tmp_path):
        f = tmp_path / "short.csv"
        f.write_text("ip,org_id,platform\n10.0.0.1,WEB\n10.0.0.2,WEB,aws\n")
        result = importer.import_file(f, "short")
        assert _read_rows(org_dir, "short") == [("10.0.0.2", "WEB", "aws")]
        assert result.skipped_rows[0].reason == "missing platform"

    def test_skips_json_null(self, importer, org_dir, tmp_path):
        f = tmp_path / "null.json"
        f.write_text(
            json.dumps([
                {"ip": "10.0.0.1", "org_id": None, "platform": "aws"},
                {"ip": "10.0.0.2", "org_id": 0, "platform": "aws"},
            ])
        )
        result = importer.import_file(f, "null")
        assert _read_rows(org_dir, "null") == [("10.0.0.2", "0", "aws")]
        assert (result.skipped_rows[0].position, result.skipped_rows[0].reason) == ("entry 1", "missing org_id")

    def test_skips_json_entry_that_is_not_an_object(self, importer, tmp_path):
        f = tmp_path / "mixed.json"
        f.write_text(json.dumps([{"ip": "10.0.0.1", "org_id": "WEB", "platform": "aws"}, "oops"]))
        result = importer.import_file(f, "mixed")
        assert result.imported == 1
        assert result.skipped_rows[0].reason == "not an object"

    def test_reports_duplicates_and_keeps_the_first(self, importer, org_dir, tmp_path):
        f = tmp_path / "dup.csv"
        f.write_text("ip,org_id,platform\n10.0.0.1,WEB,aws\n10.0.0.1,DB,azure\n10.0.0.1,WEB,aws\n")
        result = importer.import_file(f, "dup")
        assert result.imported == 1
        assert _read_rows(org_dir, "dup") == [("10.0.0.1", "WEB", "aws")]
        assert [r.reason for r in result.skipped_rows] == ["conflicts with row 2, which was kept", "duplicate of row 2"]

    def test_error_explains_why_no_row_was_valid(self, importer, tmp_path):
        f = tmp_path / "none.csv"
        f.write_text("ip,org_id,platform\nnope,WEB,aws\n")
        with pytest.raises(
            ValidationError,
            match=r"No valid rows found\. First problem: row 2: nope: not a valid IP address or CIDR range",
        ):
            importer.import_file(f, "none")

    def test_counts_ipv6_addresses(self, importer, org_dir, tmp_path):
        f = tmp_path / "v6.csv"
        f.write_text("ip,org_id,platform\n2001:DB8:0:0::1,WEB,aws\n10.0.0.1,WEB,aws\n")
        assert importer.import_file(f, "v6").ipv6 == 1
        assert ("2001:db8::1", "WEB", "aws") in _read_rows(org_dir, "v6")


class TestOrgImporterStorage:
    def test_failed_force_import_keeps_the_old_database(self, importer, csv_file, org_dir, tmp_path):
        importer.import_file(csv_file, "test_org")
        bad = tmp_path / "bad.json"
        bad.write_text('[{"ip": "10.0.0.1", "org_id": "\\ud800", "platform": "aws"}]')

        with pytest.raises(FileOperationError, match="Error creating database"):
            importer.import_file(bad, "test_org", force=True)

        assert len(_read_rows(org_dir, "test_org")) == 2
        assert [p.name for p in org_dir.iterdir()] == ["test_org.db"]

    def test_database_is_readable_by_owner_only(self, importer, csv_file, org_dir):
        importer.import_file(csv_file, "test_org")
        assert (org_dir / "test_org.db").stat().st_mode & 0o777 == 0o600
        assert org_dir.stat().st_mode & 0o777 == 0o700


class TestOrgImporterRanges:
    def _import(self, importer, tmp_path, *entries):
        f = tmp_path / "ranges.csv"
        f.write_text("ip,org_id,platform\n" + "".join(f"{entry},CORP,vpc\n" for entry in entries))
        return importer.import_file(f, "ranges")

    def test_imports_ranges(self, importer, org_dir, tmp_path):
        result = self._import(importer, tmp_path, "10.20.0.0/16", "10.0.0.1")
        assert (result.imported, result.ranges) == (2, 1)
        assert [row[0] for row in _read_rows(org_dir, "ranges")] == ["10.0.0.1", "10.20.0.0/16"]

    def test_stores_a_single_address_range_as_an_ip(self, importer, org_dir, tmp_path):
        result = self._import(importer, tmp_path, "10.0.0.1/32")
        assert result.ranges == 0
        assert _read_rows(org_dir, "ranges")[0][0] == "10.0.0.1"

    @pytest.mark.parametrize(
        ("entry", "reason"),
        [
            ("10.0.0.5/24", "not the start of a range, use 10.0.0.0/24 or 10.0.0.5"),
            ("10.0.0.0/33", "not a valid IP address or CIDR range"),
            ("0.0.0.0/0", "covers every address"),
        ],
    )
    def test_skips_unusable_ranges(self, importer, tmp_path, entry, reason):
        result = self._import(importer, tmp_path, "10.0.0.1", entry)
        assert [row.reason for row in result.skipped_rows] == [reason]
