"""End-to-end CLI tests that use a temporary data folder and stand-in MaxMind readers."""

import json
import logging
from unittest.mock import MagicMock

import geoip2.errors
import pytest
from typer.testing import CliRunner

from argus_cli.argus import app
from argus_cli.core.config import Config
from argus_cli.services.updater import UpdateChecker


class EmptyReader:
    def __init__(self, _path):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        pass

    def city(self, ip):
        raise geoip2.errors.AddressNotFoundError(ip)

    asn = city


@pytest.fixture
def data_dir(tmp_path, monkeypatch):
    data = tmp_path / "data"
    data.mkdir()
    (data / "GeoLite2-City.mmdb").touch()
    (data / "GeoLite2-ASN.mmdb").touch()
    monkeypatch.setattr(Config, "_get_data_dir", lambda _self: data)
    monkeypatch.setattr(UpdateChecker, "notify_if_update_available", MagicMock())
    monkeypatch.setattr("geoip2.database.Reader", EmptyReader)
    monkeypatch.chdir(tmp_path)
    return data


@pytest.fixture
def run(data_dir):
    def run(*args, **kwargs):
        return CliRunner().invoke(app, [str(a) for a in args], **kwargs)

    return run


@pytest.fixture
def import_rows(run, tmp_path):
    def import_rows(name, *rows):
        source = tmp_path / f"{name}.csv"
        source.write_text("ip,org_id,platform\n" + "\n".join(rows))
        result = run("org", "import", source)
        assert result.exit_code == 0, result.output

    return import_rows


@pytest.fixture(autouse=True)
def only_warnings(caplog):
    caplog.handler.setLevel(logging.WARNING)


def test_declining_removal_is_a_clean_exit(run, import_rows, caplog):
    import_rows("cloud", "10.0.0.1,WEB,aws")
    result = run("org", "remove", "cloud", input="n\n")
    assert result.exit_code == 0
    assert not caplog.records


def test_unknown_database_prints_one_error(run, caplog):
    result = run("org", "export", "nope")
    assert result.exit_code == 1
    assert "not found" in result.output
    assert not caplog.records


def test_expected_errors_print_no_traceback(run, tmp_path, caplog):
    (tmp_path / "bad.csv").write_text("ip,name\n10.0.0.1,x\n")
    result = run("org", "import", "bad.csv")
    assert result.exit_code == 1
    assert "missing required columns" in result.output
    assert not caplog.records


def test_invalid_ip_prints_no_traceback(run, caplog):
    result = run("lookup", "nope")
    assert result.exit_code == 1
    assert "Invalid IP address: nope" in result.output
    assert not caplog.records


def test_lookup_warns_about_a_damaged_database(run, data_dir, tmp_path):
    (data_dir / "org").mkdir()
    (data_dir / "org" / "broken.db").write_text("not a database")
    (tmp_path / "ips.txt").write_text("10.0.0.1")

    for args in (["lookup", "10.0.0.1"], ["lookup", "-f", "ips.txt"]):
        output = run(*args).output
        assert output.count("Org database 'broken' could not be read") == 1


def test_lookup_shows_conflicting_databases(run, import_rows, tmp_path):
    import_rows("cloud", "10.0.0.1,WEB,aws")
    import_rows("office", "10.0.0.1,DB,on-prem")
    output = run("lookup", "10.0.0.1", "-o", "out.json").output

    assert "WEB (aws) in cloud, DB (on-prem) in office" in output
    assert [m["database"] for m in json.loads((tmp_path / "out.json").read_text())[0]["org_matches"]] == [
        "cloud",
        "office",
    ]


def test_ranges_tag_private_ips_from_files_and_cidr_blocks(run, import_rows, tmp_path):
    import_rows("cloud", "10.20.0.0/16,CORP,vpc")
    (tmp_path / "ips.txt").write_text("10.20.3.4 10.99.0.1")

    run("lookup", "-f", "ips.txt", "-o", "file.json")
    run("lookup", "10.20.3.0/30", "-o", "block.json")

    assert [r["ip"] for r in json.loads((tmp_path / "file.json").read_text())] == ["10.20.3.4"]
    assert [r["org_id"] for r in json.loads((tmp_path / "block.json").read_text())] == ["CORP", "CORP"]


def test_single_lookup_shows_the_matching_range(run, import_rows):
    import_rows("cloud", "10.20.0.0/16,CORP,vpc")
    assert "Org Range: 10.20.0.0/16" in run("lookup", "10.20.3.4").output


def test_exported_ranges_can_be_imported_again(run, import_rows, tmp_path):
    import_rows("cloud", "10.20.0.0/16,CORP,vpc")
    run("org", "export", "cloud", "-o", "copy.csv")
    assert run("org", "import", "copy.csv").exit_code == 0
    assert "CORP" in run("lookup", "10.20.3.4").output
