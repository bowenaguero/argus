import io
import zipfile
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
import requests
from rich.console import Console

from argus_cli.core.config import Config
from argus_cli.services.database import DatabaseManager, redact_secrets


class TestNeedsDownload:
    @patch("argus_cli.services.database.DatabaseManager.load_state")
    def test_needs_download_no_state(self, mock_load_state):
        mock_load_state.return_value = {}
        config = Config()
        db_manager = DatabaseManager(config, Console())
        assert db_manager.needs_download("GeoLite2-City") is True

    @patch("argus_cli.services.database.DatabaseManager.load_state")
    def test_needs_download_old_data(self, mock_load_state):
        from datetime import datetime, timedelta

        old_time = (datetime.now() - timedelta(hours=48)).isoformat()
        mock_load_state.return_value = {"GeoLite2-City": old_time}
        config = Config()
        db_manager = DatabaseManager(config, Console())
        assert db_manager.needs_download("GeoLite2-City") is True

    @patch("argus_cli.services.database.DatabaseManager.load_state")
    def test_no_download_needed_recent(self, mock_load_state):
        from datetime import datetime, timedelta

        recent_time = (datetime.now() - timedelta(hours=12)).isoformat()
        mock_load_state.return_value = {"GeoLite2-City": recent_time}
        config = Config()
        db_manager = DatabaseManager(config, Console())
        assert db_manager.needs_download("GeoLite2-City") is False

    @patch("argus_cli.services.database.DatabaseManager.load_state")
    def test_needs_download_invalid_format(self, mock_load_state):
        mock_load_state.return_value = {"GeoLite2-City": "invalid-date"}
        config = Config()
        db_manager = DatabaseManager(config, Console())
        assert db_manager.needs_download("GeoLite2-City") is True


class TestDownloadIpinfoDatabase:
    @patch("argus_cli.services.database.shutil.move")
    @patch("argus_cli.services.database.DatabaseManager._update_state")
    @patch("argus_cli.services.database.DatabaseManager._download_file")
    @patch("argus_cli.services.database.DatabaseManager.needs_download")
    def test_download_ipinfo_database_success(self, mock_needs, mock_dl, mock_state, mock_move, tmp_path):
        mock_needs.return_value = True
        config = Config()
        console = MagicMock(spec=Console)
        db_manager = DatabaseManager(config, console)
        db_path = tmp_path / "ipinfo_lite.mmdb"

        result = db_manager.download_ipinfo_database("test_token", str(db_path))

        assert result is True
        mock_dl.assert_called_once()
        mock_move.assert_called_once()
        mock_state.assert_called_once_with("ipinfo_lite")

    @patch("argus_cli.services.database.DatabaseManager.needs_download")
    def test_download_ipinfo_database_skips_when_fresh(self, mock_needs, tmp_path):
        mock_needs.return_value = False
        config = Config()
        console = MagicMock(spec=Console)
        db_manager = DatabaseManager(config, console)
        db_path = tmp_path / "ipinfo_lite.mmdb"

        result = db_manager.download_ipinfo_database("test_token", str(db_path))

        assert result is True


class TestSecretRedaction:
    KEY = "SECRETKEY123"

    def _response(self, url, status, content_type="application/gzip", body=b""):
        response = requests.Response()
        response.status_code = status
        response.reason = "Reason"
        response.url = url
        response.headers["content-type"] = content_type
        response.raw = io.BytesIO(body)
        return response

    def _offline(self, url):
        path = url.split("/", 3)[3]
        raise requests.ConnectionError(f"Max retries exceeded with url: /{path} (Caused by ProxyError())")  # noqa: TRY003

    @pytest.mark.parametrize("failure", ["http_error", "offline", "text_body"])
    @pytest.mark.parametrize("source", ["maxmind", "ip2proxy", "ipinfo"])
    def test_download_errors_do_not_print_keys(self, source, failure, tmp_path):
        output = io.StringIO()
        config = MagicMock(data_dir=tmp_path, state_file=str(tmp_path / "state.json"))
        manager = DatabaseManager(config, Console(file=output, width=500))
        db_path = str(tmp_path / "db")

        def fake_get(url, **kwargs):
            if failure == "offline":
                self._offline(url)
            if failure == "text_body":
                return self._response(url, 200, "text/plain", f"Bad token {self.KEY}".encode())
            return self._response(url, 429)

        with patch("argus_cli.services.database.requests.get", side_effect=fake_get) as mock_get:
            if source == "maxmind":
                ok = manager.download_maxmind_database(self.KEY, "GeoLite2-City", db_path)
            elif source == "ip2proxy":
                ok = manager.download_ip2proxy_database(self.KEY, "PX11LITEBIN", db_path)
            else:
                ok = manager.download_ipinfo_database(self.KEY, db_path)

        assert ok is False
        assert self.KEY in mock_get.call_args.args[0]
        assert "Error" in output.getvalue()
        assert self.KEY not in output.getvalue()

    def test_redacts_percent_encoded_secret(self):
        url = "https://example.com/?token=a%2Fb%2Bc"
        assert redact_secrets("failed: a/b+c and a%2Fb%2Bc", url) == "failed: *** and ***"


class TestIp2proxyExtraction:
    def _download(self, tmp_path, archive: bytes) -> bool:
        config = MagicMock(data_dir=tmp_path, state_file=str(tmp_path / "state.json"))
        manager = DatabaseManager(config, MagicMock(spec=Console))
        with patch.object(manager, "_download_file", side_effect=lambda url, path, _: Path(path).write_bytes(archive)):
            return manager.download_ip2proxy_database("token", "PX11LITEBIN", str(tmp_path / "proxy.bin"))

    def _archive(self, content: bytes) -> bytes:
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w", zipfile.ZIP_STORED) as archive:
            archive.writestr("IP2PROXY.BIN", content)
        return buffer.getvalue()

    def test_corrupt_archive_keeps_existing_database(self, tmp_path):
        (tmp_path / "proxy.bin").write_bytes(b"working copy")
        archive = bytearray(self._archive(b"N" * 5000))
        archive[1000] ^= 0xFF  # breaks the CRC check

        assert self._download(tmp_path, bytes(archive)) is True
        assert [p.name for p in tmp_path.iterdir()] == ["proxy.bin"]
        assert (tmp_path / "proxy.bin").read_bytes() == b"working copy"

    def test_valid_archive_replaces_existing_database(self, tmp_path):
        (tmp_path / "proxy.bin").write_bytes(b"old")

        assert self._download(tmp_path, self._archive(b"new")) is True
        assert (tmp_path / "proxy.bin").read_bytes() == b"new"
        assert not (tmp_path / "proxy.bin.partial").exists()
