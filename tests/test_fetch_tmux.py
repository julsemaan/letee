import hashlib
import io
import json
import os
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tools import fetch_tmux


class FetchTmuxArchiveTest(unittest.TestCase):
    def _write_archive(self, content):
        fd, name = tempfile.mkstemp(suffix=".tar.gz")
        os.close(fd)
        path = Path(name)
        self.addCleanup(path.unlink, missing_ok=True)
        path.write_bytes(content)
        return path

    def _archive(self, members):
        output = io.BytesIO()
        with tarfile.open(fileobj=output, mode="w:gz") as archive:
            for name, kind, data in members:
                info = tarfile.TarInfo(name)
                if kind == "file":
                    info.size = len(data)
                    archive.addfile(info, io.BytesIO(data))
                elif kind == "symlink":
                    info.type = tarfile.SYMTYPE
                    info.linkname = data.decode()
                    archive.addfile(info)
                elif kind == "directory":
                    info.type = tarfile.DIRTYPE
                    archive.addfile(info)
                else:
                    raise AssertionError(kind)
        return output.getvalue()

    def test_extract_archive_rejects_symlinks(self):
        path = self._write_archive(self._archive((("tmux", "symlink", b"/etc/passwd"),)))

        with self.assertRaisesRegex(ValueError, "non-regular"):
            fetch_tmux.extract_archive(path, {"tmux"})

    def test_extract_archive_rejects_traversal_and_extra_members(self):
        for member in ("../tmux", "/tmux", "extra"):
            with self.subTest(member=member):
                path = self._write_archive(self._archive(((member, "file", b"tmux"),)))

                with self.assertRaises(ValueError):
                    fetch_tmux.extract_archive(path, {"tmux"})

    def test_extract_archive_allows_license_root_directory_only(self):
        path = self._write_archive(
            self._archive(
                (
                    (".", "directory", b""),
                    ("./COPYING.tmux", "file", b"license"),
                )
            )
        )

        self.assertEqual(
            fetch_tmux.extract_archive(path, {"COPYING.tmux"}, allow_root=True),
            {"COPYING.tmux": b"license"},
        )


class FetchTmuxStagingTest(unittest.TestCase):
    def _tar(self, files, *, root=False):
        output = io.BytesIO()
        with tarfile.open(fileobj=output, mode="w:gz") as archive:
            if root:
                info = tarfile.TarInfo(".")
                info.type = tarfile.DIRTYPE
                archive.addfile(info)
            for name, content in files.items():
                info = tarfile.TarInfo(name)
                info.size = len(content)
                archive.addfile(info, io.BytesIO(content))
        return output.getvalue()

    def test_checksum_is_verified_before_existing_archive_is_read(self):
        with tempfile.TemporaryDirectory() as tempdir:
            path = Path(tempdir) / "archive.tar.gz"
            path.write_bytes(b"not the pinned archive")

            with self.assertRaisesRegex(ValueError, "SHA-256 mismatch"):
                fetch_tmux.verify_sha256(path, "0" * 64)

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.release_dir = self.root / "release-assets"
        self.release_dir.mkdir()
        self.vendor = self.root / "letee" / "_vendor" / "tmux"
        binaries = {
            "linux-x86_64": b"linux-x86_64 tmux",
            "linux-arm64": b"linux-arm64 tmux",
            "macos-x86_64": b"macos-x86_64 tmux",
            "macos-arm64": b"macos-arm64 tmux",
        }
        artifacts = []
        payloads = {}
        for platform_name, binary in binaries.items():
            filename = f"{platform_name}.tar.gz"
            payload = self._tar({"tmux": binary})
            artifact = fetch_tmux.Artifact(
                filename,
                f"https://example.invalid/{filename}",
                hashlib.sha256(payload).hexdigest(),
                f"{platform_name}/tmux",
            )
            artifacts.append(artifact)
            payloads[artifact.filename] = payload
        license_payload = self._tar(
            {name: name.encode() for name in fetch_tmux.EXPECTED_LICENSES}, root=True
        )
        license_artifact = fetch_tmux.Artifact(
            "licenses.tar.gz",
            "https://example.invalid/licenses.tar.gz",
            hashlib.sha256(license_payload).hexdigest(),
        )
        artifacts.append(license_artifact)
        payloads[license_artifact.filename] = license_payload
        for filename, payload in payloads.items():
            (self.release_dir / filename).write_bytes(payload)
        self.binaries = binaries
        self.artifacts = tuple(artifacts)
        self.enterContext(patch.object(fetch_tmux, "ARTIFACTS", self.artifacts))
        self.enterContext(patch("urllib.request.urlopen", side_effect=AssertionError("network forbidden")))
        self.enterContext(patch("socket.socket", side_effect=AssertionError("network forbidden")))

    def _snapshot(self, directory):
        return {
            path.relative_to(directory): (
                path.readlink() if path.is_symlink() else path.read_bytes() if path.is_file() else None,
                path.lstat().st_mode,
                path.lstat().st_mtime_ns,
            )
            for path in directory.rglob("*")
        }

    def test_fetch_stages_vendor_and_rebuilds_damaged_outputs(self):
        sources = self._snapshot(self.release_dir)
        fetch_tmux.fetch(self.root)
        for platform_name, content in self.binaries.items():
            binary = self.vendor / platform_name / "tmux"
            self.assertEqual(binary.read_bytes(), content)
            self.assertEqual(binary.stat().st_mode & 0o777, 0o755)
        for name in fetch_tmux.EXPECTED_LICENSES:
            notice = self.vendor / "licenses" / name
            self.assertEqual(notice.read_bytes(), name.encode())
            self.assertEqual(notice.stat().st_mode & 0o777, 0o644)

        metadata = json.loads((self.vendor / fetch_tmux.PROVENANCE_FILENAME).read_text())
        self.assertEqual(metadata["tmux_version"], fetch_tmux.TMUX_VERSION)
        self.assertEqual(metadata["artifacts"], {
            artifact.filename: {"url": artifact.url, "sha256": artifact.sha256}
            for artifact in self.artifacts
        })
        staged = self._snapshot(self.vendor)
        fetch_tmux.fetch(self.root)
        self.assertEqual(self._snapshot(self.vendor), staged)

        binary = self.vendor / "linux-x86_64/tmux"
        binary.unlink()
        fetch_tmux.fetch(self.root)
        self.assertEqual(binary.read_bytes(), self.binaries["linux-x86_64"])

        license_notice = self.vendor / "licenses/COPYING.tmux"
        license_notice.unlink()
        license_notice.mkdir()
        fetch_tmux.fetch(self.root)
        self.assertEqual(license_notice.read_bytes(), b"COPYING.tmux")

        binary.write_bytes(b"damaged")
        with patch.object(Path, "read_bytes", side_effect=OSError("unreadable")):
            fetch_tmux.fetch(self.root)
        self.assertEqual(binary.read_bytes(), self.binaries["linux-x86_64"])
        self.assertEqual(self._snapshot(self.release_dir), sources)

    def test_failed_bundle_replacement_rolls_back(self):
        fetch_tmux.fetch(self.root)
        (self.vendor / "linux-x86_64/tmux").write_bytes(b"damaged")
        bundle = self._snapshot(self.vendor)
        sources = self._snapshot(self.release_dir)
        replace = os.replace

        def fail_stage(source, destination):
            if Path(source).name == "tmux" and Path(destination) == self.vendor:
                raise OSError("replacement failed")
            return replace(source, destination)

        with patch.object(fetch_tmux.os, "replace", side_effect=fail_stage):
            with self.assertRaisesRegex(OSError, "replacement failed"):
                fetch_tmux.fetch(self.root)
        self.assertEqual(self._snapshot(self.vendor), bundle)
        self.assertEqual(self._snapshot(self.release_dir), sources)
        self.assertEqual(list(self.vendor.parent.iterdir()), [self.vendor])

    def test_invalid_sources_fail_without_changing_sources_or_staged_bundle(self):
        for staged in (False, True):
            if staged:
                fetch_tmux.fetch(self.root)
            for artifact in self.artifacts:
                path = self.release_dir / artifact.filename
                original = path.read_bytes()
                for kind, message in (
                    ("missing", "Missing archive"),
                    ("corrupt", "SHA-256 mismatch"),
                    ("directory", "must be a regular file"),
                    ("symlink", "must not be a symlink"),
                ):
                    with self.subTest(staged=staged, archive=path.name, kind=kind):
                        path.unlink()
                        if kind == "corrupt":
                            path.write_bytes(b"corrupt archive")
                        elif kind == "directory":
                            path.mkdir()
                        elif kind == "symlink":
                            path.symlink_to(self.release_dir / self.artifacts[0].filename)
                        sources = self._snapshot(self.release_dir)
                        bundle = self._snapshot(self.vendor)
                        with (
                            patch.object(fetch_tmux, "extract_archive") as extract,
                            self.assertRaisesRegex(ValueError, message),
                        ):
                            fetch_tmux.fetch(self.root)
                        extract.assert_not_called()
                        self.assertEqual(self._snapshot(self.release_dir), sources)
                        self.assertEqual(self._snapshot(self.vendor), bundle)
                        self.assertEqual(self.vendor.exists(), staged)
                        if kind == "directory":
                            path.rmdir()
                        elif kind != "missing":
                            path.unlink()
                        path.write_bytes(original)


if __name__ == "__main__":
    unittest.main()
