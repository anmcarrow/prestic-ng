import bz2
import hashlib
import io
import json
import os
import tempfile
import unittest
import urllib.request
import zipfile
from pathlib import Path
from unittest.mock import Mock, patch

from prestic.prestic import Profile, main
from prestic.restic_install import (
    ResticInstallError,
    _platform_asset,
    _latest_tag,
    _ReleaseRedirect,
    _unpack,
    install_restic,
    managed_restic,
)


class ResticInstallTests(unittest.TestCase):
    def release_downloads(self, archive, asset="restic_1.2.3_linux_amd64.bz2", checksum=None):
        checksum = checksum or hashlib.sha256(archive).hexdigest()
        sums = f"{checksum}  {asset}\n".encode()
        return [sums, archive]

    def test_installs_verified_release_and_uses_it_when_path_is_missing(self):
        archive = bz2.compress(b"test executable")
        with tempfile.TemporaryDirectory() as temporary, patch(
            "prestic.restic_install._platform_asset", return_value=("linux", "amd64")
        ), patch("prestic.restic_install._latest_tag", return_value="v1.2.3"
        ), patch("prestic.restic_install._download", side_effect=self.release_downloads(archive)), patch(
            "prestic.prestic.PROG_HOME", Path(temporary)
        ), patch("prestic.prestic.shutil.which", return_value=None):
            path, version = install_restic(temporary)
            self.assertEqual(version, "v1.2.3")
            self.assertEqual(path.read_bytes(), b"test executable")
            self.assertTrue(os.access(path, os.X_OK))
            self.assertEqual(Profile("default").get_command()[1][0], str(path))
            self.assertEqual(
                Profile("custom", {"executable": "/custom/restic"}).get_command()[1][0],
                "/custom/restic",
            )
            with patch("prestic.prestic.shutil.which", return_value="/system/restic"):
                self.assertEqual(Profile("default").get_command()[1][0], "restic")

    def test_bad_checksum_does_not_replace_existing_binary(self):
        archive = bz2.compress(b"replacement")
        with tempfile.TemporaryDirectory() as temporary, patch(
            "prestic.restic_install._platform_asset", return_value=("linux", "amd64")
        ), patch("prestic.restic_install._latest_tag", return_value="v1.2.3"
        ), patch("prestic.restic_install._download", side_effect=self.release_downloads(
            archive, checksum="0" * 64
        )):
            destination = managed_restic(temporary)
            destination.parent.mkdir()
            destination.write_bytes(b"existing")
            with self.assertRaisesRegex(ResticInstallError, "checksum"):
                install_restic(temporary)
            self.assertEqual(destination.read_bytes(), b"existing")

    @unittest.skipUnless(os.name == "posix", "POSIX permissions required")
    def test_insecure_install_directory_is_rejected(self):
        archive = bz2.compress(b"test executable")
        with tempfile.TemporaryDirectory() as temporary, patch(
            "prestic.restic_install._platform_asset", return_value=("linux", "amd64")
        ), patch("prestic.restic_install._latest_tag", return_value="v1.2.3"
        ), patch("prestic.restic_install._download", side_effect=self.release_downloads(archive)):
            directory = Path(temporary, "bin")
            directory.mkdir()
            directory.chmod(0o777)
            with self.assertRaisesRegex(ResticInstallError, "writable by other users"):
                install_restic(temporary)
            self.assertFalse(managed_restic(temporary).exists())

    def test_untrusted_download_redirect_is_rejected(self):
        request = urllib.request.Request("https://github.com/restic/restic/releases/latest")
        with self.assertRaisesRegex(ResticInstallError, "Untrusted"):
            _ReleaseRedirect().redirect_request(request, None, 302, "", {}, "https://example.com/file")

    def test_latest_release_redirect_requires_official_stable_tag(self):
        response = Mock()
        opener = Mock()
        opener.open.return_value.__enter__ = Mock(return_value=response)
        opener.open.return_value.__exit__ = Mock(return_value=False)
        with patch("prestic.restic_install.urllib.request.build_opener", return_value=opener):
            response.geturl.return_value = "https://github.com/restic/restic/releases/tag/v1.2.3"
            self.assertEqual(_latest_tag(), "v1.2.3")
            for url in (
                "https://github.com/other/repo/releases/tag/v1.2.3",
                "https://github.com/restic/restic/releases/tag/v1.2.3-rc1",
                "https://example.com/restic/restic/releases/tag/v1.2.3",
            ):
                response.geturl.return_value = url
                with self.assertRaises(ResticInstallError):
                    _latest_tag()

    def test_unavailable_platform_release_fails_before_download(self):
        with tempfile.TemporaryDirectory() as temporary, patch(
            "prestic.restic_install._platform_asset", return_value=("freebsd", "arm64")
        ), patch("prestic.restic_install._latest_tag", return_value="v1.2.3"), patch(
            "prestic.restic_install._download", return_value=b""
        ) as download:
            with self.assertRaisesRegex(ResticInstallError, "No official Restic release"):
                install_restic(temporary)
            self.assertEqual(download.call_count, 1)
            self.assertFalse(Path(temporary, "bin").exists())

    def test_windows_archive_requires_exact_binary_name(self):
        stream = io.BytesIO()
        asset = "restic_1.2.3_windows_amd64.zip"
        with zipfile.ZipFile(stream, "w") as archive:
            archive.writestr(asset[:-4] + ".exe", b"exe")
        self.assertEqual(_unpack(stream.getvalue(), asset, "windows"), b"exe")
        stream = io.BytesIO()
        with zipfile.ZipFile(stream, "w") as archive:
            archive.writestr("../other.exe", b"exe")
        with self.assertRaises(ResticInstallError):
            _unpack(stream.getvalue(), asset, "windows")

    def test_platform_mapping_and_unknown_architecture(self):
        self.assertEqual(_platform_asset("darwin", "arm64"), ("darwin", "arm64"))
        self.assertEqual(_platform_asset("freebsd14", "amd64"), ("freebsd", "amd64"))
        self.assertEqual(_platform_asset("win32", "AMD64"), ("windows", "amd64"))
        with self.assertRaises(ResticInstallError):
            _platform_asset("linux", "unknown")

    def test_cli_install_does_not_require_configuration(self):
        with tempfile.TemporaryDirectory() as temporary, patch(
            "prestic.prestic.install_restic", return_value=(Path(temporary, "bin", "restic"), "v1.2.3")
        ) as install, patch("prestic.prestic.restic_on_path", return_value=False), patch(
            "sys.stdout", new_callable=io.StringIO
        ) as output:
            self.assertEqual(main(["--data-dir", temporary, "--install-restic"]), 0)
            install.assert_called_once_with(Path(temporary))
            self.assertIn("v1.2.3", output.getvalue())

    def test_missing_path_warning_preserves_json_stdout(self):
        with tempfile.TemporaryDirectory() as temporary, patch(
            "prestic.prestic.restic_on_path", return_value=False
        ), patch("sys.stdout", new_callable=io.StringIO) as output, self.assertLogs(
            level="WARNING"
        ) as logs:
            self.assertEqual(main(["--data-dir", temporary, "--status-json"]), 0)
            self.assertIn("Restic is not in PATH", "\n".join(logs.output))
            self.assertIn("tasks", json.loads(output.getvalue()))


if __name__ == "__main__":
    unittest.main()
