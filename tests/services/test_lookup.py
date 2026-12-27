from unittest.mock import Mock

import geoip2.errors

from argus_cli.services.lookup import GeoIPLookup


class TestLookupIP:
    def test_successful_lookup(self):
        city_reader = Mock()
        city_response = Mock()
        city_response.city.name = "Mountain View"
        city_response.subdivisions.most_specific.name = "California"
        city_response.country.name = "United States"
        city_response.country.iso_code = "US"
        city_response.postal.code = "94035"
        city_reader.city.return_value = city_response

        asn_reader = Mock()
        asn_response = Mock()
        asn_response.autonomous_system_number = 15169
        asn_response.autonomous_system_organization = "GOOGLE"
        asn_reader.asn.return_value = asn_response

        proxy_db = Mock()
        proxy_db.get_all.return_value = {
            "proxy_type": "DCH",
            "country_short": "US",
            "isp": "Google LLC",
            "domain": "google.com",
            "usage_type": "DCH",
        }

        lookup_service = GeoIPLookup("", "", "", "")
        lookup_service.has_proxy_db = True
        result = lookup_service.lookup_ip(city_reader, asn_reader, proxy_db, None, "8.8.8.8")

        assert result["ip"] == "8.8.8.8"
        assert result["city"] == "Mountain View"
        assert result["country"] == "United States"
        assert result["iso_code"] == "US"
        assert result["asn"] == 15169
        assert result["asn_org"] == "GOOGLE"
        assert result["proxy_type"] == "DCH"
        assert result["usage_type"] == "DCH"
        assert result["org_managed"] is False
        assert result["org_id"] is None
        assert result["platform"] is None
        assert result["error"] is None

    def test_ip_not_found(self):
        city_reader = Mock()
        asn_reader = Mock()

        city_reader.city.side_effect = geoip2.errors.AddressNotFoundError("IP not found")
        asn_reader.asn.side_effect = geoip2.errors.AddressNotFoundError("IP not found")

        lookup_service = GeoIPLookup("", "", "", "")
        result = lookup_service.lookup_ip(city_reader, asn_reader, None, None, "1.2.3.4")

        assert result["ip"] == "1.2.3.4"
        assert result["error"] == "IP not found in database"

    def test_invalid_ip_format(self):
        city_reader = Mock()
        asn_reader = Mock()
        city_reader.city.side_effect = ValueError("Invalid IP")

        lookup_service = GeoIPLookup("", "", "", "")
        result = lookup_service.lookup_ip(city_reader, asn_reader, None, None, "invalid")

        assert result["ip"] == "invalid"
        assert result["error"] == "Invalid IP format"

    def test_ipinfo_domain_enrichment(self):
        city_reader = Mock()
        city_response = Mock()
        city_response.city.name = "Mountain View"
        city_response.subdivisions.most_specific.name = "California"
        city_response.country.name = "United States"
        city_response.country.iso_code = "US"
        city_response.postal.code = "94035"
        city_reader.city.return_value = city_response

        asn_reader = Mock()
        asn_response = Mock()
        asn_response.autonomous_system_number = 15169
        asn_response.autonomous_system_organization = "GOOGLE"
        asn_reader.asn.return_value = asn_response

        ipinfo_reader = Mock()
        ipinfo_reader.get.return_value = {"as_domain": "google.com", "asn": "AS15169"}

        lookup_service = GeoIPLookup("", "", "", "")
        lookup_service.has_ipinfo_db = True
        result = lookup_service.lookup_ip(city_reader, asn_reader, None, ipinfo_reader, "8.8.8.8")

        assert result["domain"] == "google.com"

    def test_ipinfo_failure_does_not_break_lookup(self):
        city_reader = Mock()
        city_response = Mock()
        city_response.city.name = "Mountain View"
        city_response.subdivisions.most_specific.name = "California"
        city_response.country.name = "United States"
        city_response.country.iso_code = "US"
        city_response.postal.code = "94035"
        city_reader.city.return_value = city_response

        asn_reader = Mock()
        asn_response = Mock()
        asn_response.autonomous_system_number = 15169
        asn_response.autonomous_system_organization = "GOOGLE"
        asn_reader.asn.return_value = asn_response

        ipinfo_reader = Mock()
        ipinfo_reader.get.side_effect = Exception("DB read error")

        lookup_service = GeoIPLookup("", "", "", "")
        lookup_service.has_ipinfo_db = True
        result = lookup_service.lookup_ip(city_reader, asn_reader, None, ipinfo_reader, "8.8.8.8")

        assert result["domain"] is None
        assert result["error"] is None
        assert result["ip"] == "8.8.8.8"


class TestPartialRecords:
    """A database with no entry for an IP must not hide what the other sources know."""

    NOT_FOUND = geoip2.errors.AddressNotFoundError("IP not found")

    def _readers(self, city_found: bool, asn_found: bool):
        city_reader, asn_reader = Mock(), Mock()
        if city_found:
            city_reader.city.return_value.city.name = "Berlin"
            city_reader.city.return_value.country.name = "Germany"
        else:
            city_reader.city.side_effect = self.NOT_FOUND
        if asn_found:
            asn_reader.asn.return_value.autonomous_system_number = 24940
            asn_reader.asn.return_value.autonomous_system_organization = "Hetzner"
        else:
            asn_reader.asn.side_effect = self.NOT_FOUND
        return city_reader, asn_reader

    def test_missing_asn_keeps_location_and_proxy(self):
        proxy_db = Mock()
        proxy_db.get_all.return_value = {
            "proxy_type": "VPN",
            "country_short": "DE",
            "isp": "Example",
            "usage_type": "DCH",
        }
        service = GeoIPLookup("", "", "", "")
        service.has_proxy_db = True

        city_reader, asn_reader = self._readers(True, False)
        result = service.lookup_ip(city_reader, asn_reader, proxy_db, None, "5.9.1.1")

        assert result["error"] is None
        assert result["city"] == "Berlin"
        assert result["proxy_type"] == "VPN"
        assert result["asn"] is None

    def test_missing_city_keeps_asn(self):
        service = GeoIPLookup("", "", "", "")

        city_reader, asn_reader = self._readers(False, True)
        result = service.lookup_ip(city_reader, asn_reader, None, None, "5.9.1.1")

        assert result["error"] is None
        assert result["asn"] == 24940
        assert result["country"] is None

    def test_org_match_survives_missing_city_and_asn(self):
        service = GeoIPLookup("", "", "", "")
        service.org_lookup = Mock(has_org_dbs=True)
        service.org_lookup.lookup_ip.return_value = {"org_managed": True, "org_id": "org-1", "platform": "aws"}

        city_reader, asn_reader = self._readers(False, False)
        result = service.lookup_ip(city_reader, asn_reader, None, None, "10.0.0.1")

        assert result["error"] is None
        assert result["org_managed"] is True
        assert result["org_id"] == "org-1"

    def test_no_source_has_the_ip(self):
        service = GeoIPLookup("", "", "", "")
        service.org_lookup = Mock(has_org_dbs=True)
        service.org_lookup.lookup_ip.return_value = None

        city_reader, asn_reader = self._readers(False, False)
        result = service.lookup_ip(city_reader, asn_reader, None, None, "10.0.0.1")

        assert result == {"ip": "10.0.0.1", "error": "IP not found in database"}
