"""Tests for OrgLookup service."""

import pytest

from argus_cli.services.org_import import OrgImporter
from argus_cli.services.org_lookup import OrgLookup


@pytest.fixture
def org_dir(tmp_path):
    return tmp_path / "org"


@pytest.fixture
def add_database(org_dir, tmp_path):
    def add(name, *rows):
        source = tmp_path / f"{name}.csv"
        source.write_text("ip,org_id,platform\n" + "\n".join(rows))
        OrgImporter(str(org_dir)).import_file(source, name)

    return add


@pytest.fixture
def org_lookup(org_dir):
    lookup = OrgLookup(str(org_dir))
    yield lookup
    lookup.close()


def test_returns_every_match_in_database_name_order(add_database, org_lookup):
    add_database("office", "10.0.0.1,DB,on-prem")
    add_database("cloud", "10.0.0.1,WEB,aws")
    org_lookup.load_databases()

    assert org_lookup.lookup_ip("10.0.0.1") == {
        "org_managed": True,
        "org_id": "WEB",
        "platform": "aws",
        "org_matches": [
            {"database": "cloud", "org_id": "WEB", "platform": "aws"},
            {"database": "office", "org_id": "DB", "platform": "on-prem"},
        ],
    }


def test_returns_none_for_an_unlisted_ip(add_database, org_lookup):
    add_database("cloud", "10.0.0.1,WEB,aws")
    org_lookup.load_databases()
    assert org_lookup.lookup_ip("10.0.0.2") is None


def test_names_unreadable_databases_and_uses_the_rest(add_database, org_lookup, org_dir):
    add_database("cloud", "10.0.0.1,WEB,aws")
    (org_dir / "broken.db").write_text("not a database")

    assert org_lookup.is_managed("10.0.0.1")
    org_lookup.close()
    assert org_lookup.unreadable == {"broken"}


def test_names_a_database_that_fails_during_lookup(add_database, org_lookup):
    add_database("cloud", "10.0.0.1,WEB,aws")
    org_lookup.load_databases()
    org_lookup.connections[0]["conn"].close()

    assert org_lookup.lookup_ip("10.0.0.1") is None
    assert org_lookup.unreadable == {"cloud"}
