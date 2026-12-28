import ipaddress
import os
from dataclasses import dataclass

import geoip2.database
import geoip2.errors
import IP2Proxy
import maxminddb
from rich.progress import (
    BarColumn,
    Progress,
    SpinnerColumn,
    TaskProgressColumn,
    TextColumn,
)

from ..utils.logger import get_logger
from .org_lookup import OrgLookup

logger = get_logger()


@dataclass
class DataSourceCapabilities:
    has_proxy: bool
    has_org: bool
    has_ipinfo: bool = False
    has_greynoise: bool = False


class GeoIPLookup:
    def __init__(
        self,
        city_db_path: str,
        asn_db_path: str,
        proxy_db_path: str,
        org_db_dir: str,
        ipinfo_db_path: str = "",
        greynoise_db_path: str = "",
    ):
        self.city_db_path = city_db_path
        self.asn_db_path = asn_db_path
        self.proxy_db_path = proxy_db_path
        self.org_db_dir = org_db_dir
        self.ipinfo_db_path = ipinfo_db_path
        self.greynoise_db_path = greynoise_db_path
        self.org_lookup = OrgLookup(org_db_dir)

    def lookup_ip(self, city_reader, asn_reader, proxy_db, ipinfo_reader, ip: str, greynoise_reader=None) -> dict:
        logger.debug(f"Looking up IP: {ip}")
        try:
            city_resp = self._find_record(city_reader.city, ip)
            asn_resp = self._find_record(asn_reader.asn, ip)
        except ValueError:
            return {"ip": ip, "error": "Invalid IP format"}
        except Exception as e:
            return {"ip": ip, "error": str(e)}

        result = {
            "ip": ip,
            "domain": None,
            "city": None,
            "region": None,
            "country": None,
            "iso_code": None,
            "postal": None,
            "asn": None,
            "asn_org": None,
            "org_managed": False,
            "org_id": None,
            "platform": None,
            "greynoise_seen": None,
            "greynoise_classification": None,
            "greynoise_3wh": None,
            "error": None,
        }

        if city_resp:
            result["city"] = city_resp.city.name or None
            result["region"] = city_resp.subdivisions.most_specific.name or None
            result["country"] = city_resp.country.name or None
            result["iso_code"] = city_resp.country.iso_code or None
            result["postal"] = city_resp.postal.code or None

        if asn_resp:
            result["asn"] = asn_resp.autonomous_system_number or None
            result["asn_org"] = asn_resp.autonomous_system_organization or None

        if proxy_db:
            self._enrich_proxy(result, proxy_db, ip)

        if ipinfo_reader:
            self._enrich_ipinfo(result, ipinfo_reader, ip)

        if greynoise_reader:
            self._enrich_greynoise(result, greynoise_reader, ip)

        self._enrich_org(result, ip)

        if not city_resp and not asn_resp and not self._has_enrichment(result):
            return {"ip": ip, "error": "IP not found in database"}

        return result

    @staticmethod
    def _find_record(lookup, ip: str):
        """Return the record for an IP, or None if that database has no entry for it."""
        try:
            return lookup(ip)
        except geoip2.errors.AddressNotFoundError:
            return None

    @staticmethod
    def _has_enrichment(result: dict) -> bool:
        return any(
            result.get(field)
            for field in ("org_managed", "domain", "proxy_type", "isp", "usage_type", "greynoise_seen")
        )

    def _enrich_org(self, result: dict, ip: str) -> None:
        if not self.org_lookup.has_org_dbs:
            return
        org_result = self.org_lookup.lookup_ip(ip)
        if org_result:
            result["org_managed"] = org_result["org_managed"]
            result["org_id"] = org_result["org_id"]
            result["platform"] = org_result["platform"]

    def _enrich_proxy(self, result: dict, proxy_db, ip: str) -> None:
        proxy_record = proxy_db.get_all(ip)
        if proxy_record and proxy_record["country_short"] != "-":
            result["proxy_type"] = proxy_record["proxy_type"] if proxy_record["proxy_type"] != "-" else None
            result["isp"] = proxy_record["isp"] if proxy_record["isp"] != "-" else None
            result["usage_type"] = proxy_record["usage_type"] if proxy_record["usage_type"] != "-" else None

    def _enrich_ipinfo(self, result: dict, ipinfo_reader, ip: str) -> None:
        try:
            ipinfo_record = ipinfo_reader.get(ip)
            if ipinfo_record and ipinfo_record.get("as_domain"):
                result["domain"] = ipinfo_record["as_domain"]
        except Exception:
            logger.debug(f"IPinfo lookup failed for {ip}")

    def _enrich_greynoise(self, result: dict, greynoise_reader: maxminddb.Reader, ip: str) -> None:
        if ipaddress.ip_address(ip).version != 4:  # GreyNoise only covers IPv4
            return
        record = greynoise_reader.get(ip)
        if not isinstance(record, dict) or not record.get("seen", True):
            result["greynoise_seen"] = False
            return
        result["greynoise_seen"] = True
        result["greynoise_classification"] = record.get("classification") or "unknown"
        result["greynoise_3wh"] = record.get("handshake_complete")

    def _open_greynoise(self) -> maxminddb.Reader | None:
        if not self.greynoise_db_path or not os.path.exists(self.greynoise_db_path):
            return None
        try:
            return maxminddb.open_database(self.greynoise_db_path)
        except (OSError, maxminddb.InvalidDatabaseError) as e:
            logger.warning(f"GreyNoise results are unavailable: {e}")
            return None

    def lookup_ips(self, ips: list[str]) -> tuple[list[dict], DataSourceCapabilities]:
        logger.debug(f"Starting batch lookup for {len(ips)} IP(s)")
        results = []

        show_progress = len(ips) > 1

        self.org_lookup.load_databases()

        # Re-check file existence here rather than relying on the cached __init__ values —
        # optional DBs may have been downloaded by ensure_databases() after init.
        proxy_db = None
        if self.proxy_db_path and os.path.exists(self.proxy_db_path):
            proxy_db = IP2Proxy.IP2Proxy()
            proxy_db.open(self.proxy_db_path)

        ipinfo_reader = None
        if self.ipinfo_db_path and os.path.exists(self.ipinfo_db_path):
            ipinfo_reader = maxminddb.open_database(self.ipinfo_db_path)

        greynoise_reader = self._open_greynoise()

        capabilities = DataSourceCapabilities(
            has_proxy=proxy_db is not None,
            has_org=self.org_lookup.has_org_dbs,
            has_ipinfo=ipinfo_reader is not None,
            has_greynoise=greynoise_reader is not None,
        )

        try:
            with (
                geoip2.database.Reader(self.city_db_path) as city_reader,
                geoip2.database.Reader(self.asn_db_path) as asn_reader,
            ):
                if show_progress:
                    with Progress(
                        SpinnerColumn(),
                        TextColumn("[bold blue]Looking up IPs..."),
                        BarColumn(),
                        TaskProgressColumn(),
                        TextColumn("[cyan]{task.fields[current_ip]}"),
                        transient=True,
                    ) as progress:
                        task = progress.add_task("lookup", total=len(ips), current_ip="")
                        for ip in ips:
                            progress.update(task, current_ip=ip)
                            result = self.lookup_ip(
                                city_reader, asn_reader, proxy_db, ipinfo_reader, ip, greynoise_reader
                            )
                            results.append(result)
                            progress.advance(task)
                else:
                    for ip in ips:
                        result = self.lookup_ip(city_reader, asn_reader, proxy_db, ipinfo_reader, ip, greynoise_reader)
                        results.append(result)
        finally:
            if proxy_db:
                proxy_db.close()
            if ipinfo_reader:
                ipinfo_reader.close()
            if greynoise_reader:
                greynoise_reader.close()
            self.org_lookup.close()

        return results, capabilities
