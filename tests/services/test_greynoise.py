import ipaddress
import struct
from datetime import datetime, timedelta, timezone
from typing import ClassVar
from unittest.mock import MagicMock, Mock, patch

import pytest
import requests
from rich.console import Console

from argus_cli.core.config import Config
from argus_cli.services.database import DatabaseManager
from argus_cli.services.greynoise import GreyNoiseReader
from argus_cli.services.lookup import DataSourceCapabilities, GeoIPLookup
from argus_cli.utils.formatter import ResultFormatter

SCANNER_RANGE = [f"71.6.135.{i}" for i in range(200)]
SPREAD_OUT = [f"{a}.{b}.3.4" for a in range(20, 40) for b in (1, 7)]
DENSE = [str(ipaddress.IPv4Address(int(ipaddress.IPv4Address("45.148.0.0")) + i)) for i in range(0, 12000, 2)]


def _runs(values: list[int]) -> list[tuple[int, int]]:
    runs: list[tuple[int, int]] = []
    for value in values:
        if runs and value == runs[-1][0] + runs[-1][1] + 1:
            runs[-1] = (runs[-1][0], runs[-1][1] + 1)
        else:
            runs.append((value, 0))
    return runs


def _container(values: list[int], as_runs: bool) -> bytes:
    if as_runs:
        runs = _runs(values)
        return struct.pack("<H", len(runs)) + b"".join(struct.pack("<HH", *run) for run in runs)
    if len(values) <= 4096:
        return struct.pack(f"<{len(values)}H", *values)
    bits = bytearray(8192)
    for value in values:
        bits[value >> 3] |= 1 << (value & 7)
    return bytes(bits)


def roaring(ips: list[str], use_runs: bool) -> bytes:
    """Serialize IPs per https://github.com/RoaringBitmap/RoaringFormatSpec."""
    groups: dict[int, list[int]] = {}
    for number in sorted({int(ipaddress.IPv4Address(ip)) for ip in ips}):
        groups.setdefault(number >> 16, []).append(number & 0xFFFF)

    count = len(groups)
    run_flags = [use_runs and len(_runs(v)) * 4 + 2 < min(len(v) * 2, 8192) for v in groups.values()]
    has_runs = any(run_flags)
    if has_runs:
        flags = sum(1 << i for i, is_run in enumerate(run_flags) if is_run)
        head = struct.pack("<I", 12347 | (count - 1) << 16) + flags.to_bytes((count + 7) // 8, "little")
    else:
        head = struct.pack("<II", 12346, count)
    head += b"".join(struct.pack("<HH", key, len(values) - 1) for key, values in groups.items())

    bodies = [_container(v, is_run) for v, is_run in zip(groups.values(), run_flags, strict=True)]
    if not has_runs or count >= 4:
        position = len(head) + 4 * count
        for body in bodies:
            head += struct.pack("<I", position)
            position += len(body)
    return head + b"".join(bodies)


def psychic_file(days: list[dict[str, list[str]]], version: int = 2, model: int = 2, use_runs: bool = True) -> bytes:
    header = b"GN" + bytes([model - 1, version]) + struct.pack(">HHH", 3000, 800, 800 + len(days) - 1)
    header += bytes(16) + struct.pack(">Q", 1_700_000_000)
    if version == 2:
        header += struct.pack(f">H{len(days)}H", len(days), *range(800, 800 + len(days)))
    names = ("seen", "benign", "malicious", "suspicious", "3wh")
    return header + b"".join(roaring(day.get(name, []), use_runs) for day in days for name in names)


@pytest.fixture
def open_reader(tmp_path):
    readers = []

    def _open(content: bytes) -> GreyNoiseReader:
        path = tmp_path / "greynoise.bin"
        path.write_bytes(content)
        readers.append(GreyNoiseReader(str(path)))
        return readers[-1]

    yield _open
    for reader in readers:
        reader.close()


DAY = {
    "seen": [*SPREAD_OUT, *SCANNER_RANGE, *DENSE, "9.9.9.9", "8.8.4.4", "185.220.101.1"],
    "benign": SCANNER_RANGE,
    "malicious": [*DENSE, "185.220.101.1"],
    "suspicious": ["9.9.9.9"],
    "3wh": [*SCANNER_RANGE, "185.220.101.1"],
}


class TestGreyNoiseReader:
    @pytest.mark.parametrize("version", [0, 2])
    @pytest.mark.parametrize("use_runs", [True, False])
    def test_every_container_type(self, open_reader, version, use_runs):
        reader = open_reader(psychic_file([DAY], version=version, use_runs=use_runs))

        assert reader.lookup("71.6.135.199") == {"classification": "benign", "3wh": True}
        assert reader.lookup("185.220.101.1") == {"classification": "malicious", "3wh": True}
        assert reader.lookup("45.148.0.2") == {"classification": "malicious", "3wh": False}
        assert reader.lookup("9.9.9.9") == {"classification": "suspicious", "3wh": False}
        assert reader.lookup("8.8.4.4") == {"classification": "unknown", "3wh": False}
        for absent in ("71.6.135.200", "45.148.0.1", "9.9.9.8", "1.1.1.1", "255.255.255.255", "0.0.0.0"):  # noqa: S104
            assert reader.lookup(absent) is None

    def test_all_days_are_searched_and_the_most_severe_class_wins(self, open_reader):
        reader = open_reader(
            psychic_file([
                {"seen": ["1.2.3.4"], "malicious": ["1.2.3.4"], "3wh": ["1.2.3.4"]},
                {},
                {"seen": ["1.2.3.4", "5.6.7.8"], "benign": ["1.2.3.4"]},
            ])
        )
        assert reader.lookup("1.2.3.4") == {"classification": "malicious", "3wh": True}
        assert reader.lookup("5.6.7.8") == {"classification": "unknown", "3wh": False}

    def test_ipv6_is_not_covered(self, open_reader):
        assert open_reader(psychic_file([DAY])).lookup("2001:4860:4860::8888") is None

    @pytest.mark.parametrize(
        ("content", "message"),
        [
            (b"<html>nope</html>" * 10, "not a GreyNoise"),
            (b"GN", "not a GreyNoise"),
            (psychic_file([DAY], model=3), "model 3"),
            (psychic_file([DAY], version=2).replace(b"GN\x01\x02", b"GN\x01\x07"), "version 7"),
            (psychic_file([DAY])[:-20], "truncated"),
            (psychic_file([DAY])[:60], "truncated"),
            (psychic_file([{}, {}]), "no IPs"),
        ],
    )
    def test_unusable_file_is_rejected(self, open_reader, content, message):
        with pytest.raises(ValueError, match=message):
            open_reader(content)

    def test_unknown_bitmap_encoding_is_rejected(self, open_reader):
        content = bytearray(psychic_file([DAY]))
        content[34 + 4 : 34 + 8] = b"\xde\xad\xbe\xef"
        with pytest.raises(ValueError, match="encoding"):
            open_reader(bytes(content))


@pytest.fixture
def manager(tmp_path):
    with patch.object(Config, "_get_data_dir", return_value=tmp_path):
        config = Config()
    return DatabaseManager(config, Console(record=True, width=300))


def _response(status: int = 200, content: bytes = b"", reason: str = "OK"):
    response = MagicMock(status_code=status, reason=reason, text=content.decode("latin-1"))
    response.headers = {"content-type": "application/octet-stream"}
    response.iter_content.return_value = [content]
    response.__enter__.return_value = response
    return response


class TestGreyNoiseDownload:
    KEY = "gn-secret-key"

    def _download(self, manager, response) -> tuple[bool, MagicMock]:
        with patch("argus_cli.services.database.requests.get", return_value=response) as get:
            return manager.download_greynoise_database(self.KEY, manager.config.db_greynoise), get

    def test_downloads_thirty_days_once(self, manager):
        ok, get = self._download(manager, _response(content=psychic_file([DAY])))

        today = datetime.now(timezone.utc).date()
        assert ok
        assert get.call_args.args[0].endswith(f"/generate/{today - timedelta(days=29)}/{today}/2")
        assert get.call_args.kwargs["headers"] == {"key": self.KEY}
        assert get.call_args.kwargs["timeout"] >= 300

        ok, get = self._download(manager, _response(500))
        assert ok
        get.assert_not_called()

    def test_unreadable_download_keeps_the_working_database_and_is_retried(self, manager):
        self._download(manager, _response(content=psychic_file([DAY])))
        manager.save_state({})

        ok, _ = self._download(manager, _response(content=psychic_file([DAY])[:-20]))

        assert ok
        assert manager.needs_download("greynoise_psychic")
        GreyNoiseReader(manager.config.db_greynoise).close()
        assert "truncated" in manager.console.export_text()

    def test_error_shows_the_reason_but_not_the_key(self, manager):
        body = f'{{"code":"missingEntitlement","key":"{self.KEY}"}}'.encode()
        ok, _ = self._download(manager, _response(403, body, "Forbidden"))

        output = manager.console.export_text()
        assert not ok
        assert "missingEntitlement" in output
        assert self.KEY not in output

    def test_timeout_is_reported(self, manager):
        with patch("argus_cli.services.database.requests.get", side_effect=requests.exceptions.ReadTimeout("slow")):
            assert manager.download_greynoise_database(self.KEY, manager.config.db_greynoise) is False


class TestGreyNoiseLookup:
    def _readers(self):
        city, asn = MagicMock(), MagicMock()
        for reader in (city, asn):
            reader.__enter__.return_value = reader
        city.city.return_value.city.name = "Berlin"
        asn.asn.return_value.autonomous_system_number = 1
        return [city, asn]

    def _lookup(self, tmp_path, ips):
        service = GeoIPLookup("city", "asn", "", str(tmp_path / "org"), "", str(tmp_path / "greynoise.bin"))
        (tmp_path / "greynoise.bin").write_bytes(psychic_file([DAY]))  # arrives after the service is created
        with patch("argus_cli.services.lookup.geoip2.database.Reader", side_effect=self._readers()):
            return service.lookup_ips(ips)

    def test_first_run_after_download_is_enriched(self, tmp_path):
        results, capabilities = self._lookup(tmp_path, ["185.220.101.1", "1.1.1.1"])

        assert capabilities.has_greynoise
        assert results[0]["greynoise_seen"] is True
        assert results[0]["greynoise_classification"] == "malicious"
        assert results[0]["greynoise_3wh"] is True
        assert results[1]["greynoise_seen"] is False
        assert results[1]["greynoise_classification"] is None

    def test_unreadable_database_does_not_break_other_sources(self, tmp_path):
        (tmp_path / "greynoise.bin").write_bytes(b"garbage")
        service = GeoIPLookup("city", "asn", "", str(tmp_path / "org"), "", str(tmp_path / "greynoise.bin"))
        with patch("argus_cli.services.lookup.geoip2.database.Reader", side_effect=self._readers()):
            results, capabilities = service.lookup_ips(["185.220.101.1"])

        assert not capabilities.has_greynoise
        assert results[0]["city"] == "Berlin"
        assert results[0]["greynoise_seen"] is None

    def test_ip_known_only_to_greynoise_is_not_an_error(self):
        import geoip2.errors

        missing = geoip2.errors.AddressNotFoundError("not found")
        greynoise = Mock()
        greynoise.lookup.return_value = {"classification": "malicious", "3wh": False}
        result = GeoIPLookup("", "", "", "").lookup_ip(
            Mock(city=Mock(side_effect=missing)), Mock(asn=Mock(side_effect=missing)), None, None, "5.9.1.1", greynoise
        )
        assert result["error"] is None
        assert result["greynoise_classification"] == "malicious"


class TestGreyNoiseOutput:
    SEEN: ClassVar[dict] = {
        "ip": "1.2.3.4",
        "greynoise_seen": True,
        "greynoise_classification": "benign",
        "greynoise_3wh": True,
    }
    UNSEEN: ClassVar[dict] = {
        "ip": "1.1.1.1",
        "greynoise_seen": False,
        "greynoise_classification": None,
        "greynoise_3wh": None,
    }

    def _render(self, renderable) -> str:
        console = Console(record=True, width=200)
        console.print(renderable)
        return console.export_text()

    def test_table_shows_the_column_only_when_available(self):
        formatter = ResultFormatter(Console())
        with_source = DataSourceCapabilities(has_proxy=False, has_org=False, has_greynoise=True)
        without = DataSourceCapabilities(has_proxy=False, has_org=False)

        assert "benign" in self._render(formatter.format_table([self.SEEN, self.UNSEEN], with_source))
        assert "GreyNoise" not in self._render(formatter.format_table([self.SEEN, self.UNSEEN], without))

    def test_panel_distinguishes_unseen_from_unavailable(self):
        formatter = ResultFormatter(Console())
        assert "benign" in self._render(formatter.format_table([self.SEEN]))
        assert "GreyNoise: not seen" in self._render(formatter.format_table([self.UNSEEN]))
        assert "GreyNoise" not in self._render(formatter.format_table([{"ip": "1.1.1.1", "city": "x"}]))

    def test_csv_includes_the_fields(self):
        source = DataSourceCapabilities(has_proxy=False, has_org=False, has_greynoise=True)
        header, row = ResultFormatter(Console()).format_csv([self.SEEN], source).splitlines()
        assert '"greynoise_seen","greynoise_classification","greynoise_3wh"' in header
        assert '"True","benign","True"' in row
