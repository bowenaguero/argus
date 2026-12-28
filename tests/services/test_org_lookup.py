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
            {"database": "cloud", "entry": "10.0.0.1", "org_id": "WEB", "platform": "aws"},
            {"database": "office", "entry": "10.0.0.1", "org_id": "DB", "platform": "on-prem"},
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


def test_matches_an_ip_inside_a_range(add_database, org_lookup):
    add_database("cloud", "10.20.0.0/16,CORP,vpc")

    assert org_lookup.is_managed("10.20.0.0")
    assert org_lookup.is_managed("10.20.255.255")
    assert not org_lookup.is_managed("10.21.0.0")
    assert org_lookup.lookup_ip("10.20.3.4")["org_matches"] == [
        {"database": "cloud", "entry": "10.20.0.0/16", "org_id": "CORP", "platform": "vpc"}
    ]


def test_most_specific_entry_wins_within_a_database(add_database, org_lookup):
    add_database("cloud", "10.0.0.0/8,CORP,all", "10.20.0.0/16,TEAM,vpc", "10.20.3.4,HOST,vm")
    org_lookup.load_databases()

    assert org_lookup.lookup_ip("10.20.3.4")["org_id"] == "HOST"
    assert org_lookup.lookup_ip("10.20.3.5")["org_id"] == "TEAM"
    assert org_lookup.lookup_ip("10.99.0.1")["org_id"] == "CORP"


def test_most_specific_entry_leads_across_databases(add_database, org_lookup):
    add_database("all", "10.0.0.0/8,CORP,all")
    add_database("cloud", "10.20.3.4,HOST,vm")
    org_lookup.load_databases()

    result = org_lookup.lookup_ip("10.20.3.4")
    assert result["org_id"] == "HOST"
    assert [match["database"] for match in result["org_matches"]] == ["cloud", "all"]


def test_ipv6_ranges_do_not_disturb_ipv4_lookups(add_database, org_lookup):
    add_database("cloud", "2001:db8::/64,SIX,vpc", "10.20.0.0/16,CORP,vpc")
    org_lookup.load_databases()

    assert org_lookup.lookup_ip("10.20.3.4")["org_id"] == "CORP"
