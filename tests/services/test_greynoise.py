from pathlib import Path
from typing import ClassVar
from unittest.mock import MagicMock, Mock, patch

import geoip2.errors
import maxminddb
import pytest
import requests
from rich.console import Console

from argus_cli.core.config import Config
from argus_cli.services.database import DatabaseManager
from argus_cli.services.lookup import DataSourceCapabilities, GeoIPLookup
from argus_cli.utils.formatter import ResultFormatter

# Synthetic database using the model 2 fields listed at https://docs.greynoise.io/docs/psychic
DATABASE = (Path(__file__).parent.parent / "fixtures" / "greynoise.mmdb").read_bytes()
LOOKBACK_EXCEEDED = b'{"error":"lookback date exceeds entitlement"}'


@pytest.fixture
def manager(tmp_path):
    with patch.object(Config, "_get_data_dir", return_value=tmp_path):
        config = Config()
    return DatabaseManager(config, Console(record=True, width=300))


def _response(status: int = 200, content: bytes = DATABASE):
    response = MagicMock(status_code=status, reason="reason", text=content.decode("latin-1"))
    response.headers = {"content-type": "application/vnd.maxmind.maxmind-db"}
    response.iter_content.return_value = [content]
    response.__enter__.return_value = response
    response.__exit__.return_value = False
    return response


class TestGreyNoiseDownload:
    KEY = "gn-secret-key"

    def _download(self, manager, *responses) -> tuple[bool, MagicMock]:
        with patch("argus_cli.services.database.requests.post", side_effect=responses) as post:
            return manager.download_greynoise_database(self.KEY, manager.config.db_greynoise), post

    def test_downloads_the_snapshot_once(self, manager):
        ok, post = self._download(manager, _response())

        assert ok
        assert post.call_args.args == ("https://api.greynoise.io/v1/psychic/snapshots",)
        assert post.call_args.kwargs["headers"] == {"key": self.KEY}
        assert post.call_args.kwargs["json"] == {"model": "2", "days": 30, "format": "mmdb"}

        ok, post = self._download(manager)
        assert ok
        post.assert_not_called()

    def test_falls_back_to_seven_days_when_the_plan_has_less_history(self, manager):
        ok, post = self._download(manager, _response(403, LOOKBACK_EXCEEDED), _response())

        assert ok
        assert [call.kwargs["json"]["days"] for call in post.call_args_list] == [30, 7]

    def test_seven_days_refused_is_an_error(self, manager):
        refused = _response(403, LOOKBACK_EXCEEDED)
        ok, _ = self._download(manager, refused, refused)

        assert not ok
        assert "lookback date exceeds entitlement" in manager.console.export_text()

    def test_account_without_access_is_explained_without_showing_the_key(self, manager):
        body = f'{{"error":"feature not allowed","key":"{self.KEY}"}}'.encode()
        ok, post = self._download(manager, _response(403, body))

        output = manager.console.export_text()
        assert not ok
        assert post.call_count == 1
        assert "business or student email" in output
        assert self.KEY not in output

    def test_corrupt_download_keeps_the_working_database_and_is_retried(self, manager):
        self._download(manager, _response())
        manager.save_state({})

        ok, _ = self._download(manager, _response(content=DATABASE[:200]))

        assert ok
        assert manager.needs_download("greynoise_psychic")
        maxminddb.open_database(manager.config.db_greynoise).close()

    def test_missing_file_is_downloaded_even_if_state_is_recent(self, manager):
        manager._update_state("greynoise_psychic")
        ok, post = self._download(manager, _response())
        assert ok
        post.assert_called_once()

    def test_timeout_is_reported(self, manager):
        ok, _ = self._download(manager, requests.exceptions.ReadTimeout("slow"))
        assert not ok


class TestGreyNoiseLookup:
    IPS = ("71.6.135.9", "185.220.101.1", "45.148.10.5", "8.8.4.4", "1.1.1.1", "2001:4860:4860::8888")

    def _lookup(self, tmp_path, content: bytes):
        readers = [MagicMock(), MagicMock()]
        for reader in readers:
            reader.__enter__.return_value = reader
        readers[0].city.return_value.city.name = "Berlin"

        path = tmp_path / "greynoise.mmdb"
        service = GeoIPLookup("city", "asn", "", str(tmp_path / "org"), "", str(path))
        path.write_bytes(content)  # arrives after the service is created, as on a first run
        with patch("argus_cli.services.lookup.geoip2.database.Reader", side_effect=readers):
            return service.lookup_ips(list(self.IPS))

    def test_classifications(self, tmp_path):
        results, capabilities = self._lookup(tmp_path, DATABASE)

        assert capabilities.has_greynoise
        assert [(r["greynoise_seen"], r["greynoise_classification"], r["greynoise_3wh"]) for r in results] == [
            (True, "benign", True),
            (True, "malicious", True),
            (True, "suspicious", False),
            (True, "unknown", False),
            (False, None, None),
            (None, None, None),
        ]

    def test_unreadable_database_does_not_break_other_sources(self, tmp_path):
        results, capabilities = self._lookup(tmp_path, b"garbage")

        assert not capabilities.has_greynoise
        assert results[0]["city"] == "Berlin"
        assert results[0]["greynoise_seen"] is None

    def test_ip_known_only_to_greynoise_is_not_an_error(self):
        missing = geoip2.errors.AddressNotFoundError("not found")
        greynoise = Mock()
        greynoise.get.return_value = {"seen": True, "classification": "malicious", "handshake_complete": False}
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
