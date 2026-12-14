"""Exercise the shell installer without downloading or installing anything."""

import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tarfile
import tempfile
import unittest


INSTALLER = Path(__file__).resolve().parents[1] / "install.sh"

FAKE_CURL = r'''
import json
import os
from pathlib import Path
import shlex
import sys

args = sys.argv[1:]
url = next(arg for arg in args if arg.startswith("https://"))
with open(os.environ["TEST_LOG"], "a") as log:
    log.write(json.dumps({"kind": "curl", "args": args, "url": url}) + "\n")
is_uv = url.startswith("https://astral.sh/uv/")
if os.environ.get("TEST_FAIL") == ("uv-download" if is_uv else "archive-download"):
    sys.exit(22)
if is_uv:
    payload = ("#!/bin/sh\nset -eu\nmkdir -p \"$UV_UNMANAGED_INSTALL\"\n"
               "cp " + shlex.quote(os.environ["TEST_UV"]) +
               " \"$UV_UNMANAGED_INSTALL/uv\"\n").encode()
else:
    payload = (b"not a tar archive" if os.environ.get("TEST_FAIL") == "extraction"
               else Path(os.environ["TEST_ARCHIVE"]).read_bytes())
output = None
for index, arg in enumerate(args):
    if arg in ("-o", "--output"):
        output = args[index + 1]
    elif arg.startswith("--output="):
        output = arg.split("=", 1)[1]
if output:
    Path(output).write_bytes(payload)
else:
    sys.stdout.buffer.write(payload)
'''

FAKE_UV = r'''
import json
import os
from pathlib import Path
import subprocess
import sys

args = sys.argv[1:]
event = {"kind": "uv", "args": args, "locked": os.environ.get("UV_LOCKED")}
if args[:2] == ["tool", "install"]:
    source = Path(args[-1])
    event["source"] = str(source)
    event["prepared"] = (source / "letee" / "_bundled" / "tmux").is_file()
    event["project"] = (source / "pyproject.toml").is_file()
with open(os.environ["TEST_LOG"], "a") as log:
    log.write(json.dumps(event) + "\n")
if args[0] == "run":
    python = args.index("python")
    sys.exit(subprocess.call([sys.executable, *args[python + 1:]]))
if args[:2] not in (["tool", "install"], ["tool", "update-shell"]):
    sys.exit("unexpected fake uv invocation")
'''

FAKE_FETCH = r'''
import json
import os
from pathlib import Path
import sys

with open(os.environ["TEST_LOG"], "a") as log:
    log.write(json.dumps({"kind": "fetch", "cwd": os.getcwd()}) + "\n")
if os.environ.get("TEST_FAIL") in ("fetch", "checksum"):
    sys.exit("checksum mismatch" if os.environ["TEST_FAIL"] == "checksum" else "fetch failed")
target = Path(__file__).resolve().parents[1] / "letee" / "_bundled" / "tmux"
target.parent.mkdir(parents=True, exist_ok=True)
target.write_bytes(b"fake bundled tmux")
'''


class InstallTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="letee-install-test-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.home = self.root / "home"
        self.data = self.root / "data"
        self.bin = self.root / "bin"
        self.scratch = self.root / "tmp"
        self.fake_bin = self.root / "fakes"
        for directory in (self.home, self.scratch, self.fake_bin):
            directory.mkdir()
        self.log = self.root / "events.jsonl"
        self.uv = self.fake_bin / "fake-uv"
        self.write_executable(self.uv, FAKE_UV)
        self.write_executable(self.fake_bin / "curl", FAKE_CURL)
        self.archive = self.root / "source.tar.gz"
        with tarfile.open(self.archive, "w:gz") as archive:
            for name, content in {
                "tools/fetch_tmux.py": FAKE_FETCH,
                "pyproject.toml": '[project]\nname = "letee"\nversion = "1.0.0"\n',
            }.items():
                payload = content.encode()
                info = tarfile.TarInfo("letee-test-source/" + name)
                info.size = len(payload)
                archive.addfile(info, io.BytesIO(payload))
        self.env = {
            "PATH": f"{self.fake_bin}{os.pathsep}{os.defpath}",
            "HOME": str(self.home),
            "XDG_DATA_HOME": str(self.data),
            "LETEE_BIN_DIR": str(self.bin),
            "LETEE_NO_MODIFY_PATH": "1",
            "TMPDIR": str(self.scratch),
            "TEST_LOG": str(self.log),
            "TEST_UV": str(self.uv),
            "TEST_ARCHIVE": str(self.archive),
        }

    @staticmethod
    def write_executable(path, source):
        path.write_text(f"#!{sys.executable}\n" + source)
        path.chmod(0o755)

    def run_installer(self, *args, **env):
        return subprocess.run(
            ["/bin/sh", str(INSTALLER), *args],
            env=self.env | env,
            cwd=self.root,
            capture_output=True,
            text=True,
            timeout=15,
        )

    def events(self, kind=None):
        events = [json.loads(line) for line in self.log.read_text().splitlines()] if self.log.exists() else []
        return [event for event in events if kind is None or event["kind"] == kind]

    def installs(self):
        return [event for event in self.events("uv") if event["args"][:2] == ["tool", "install"]]

    def assert_cleaned(self):
        self.assertEqual(list(self.scratch.iterdir()), [], "installer left temporary files")

    def test_rejects_all_invalid_arguments_before_side_effects(self):
        installed = self.data / "letee"
        installed.mkdir(parents=True)
        marker = installed / "keep"
        marker.write_text("existing install")
        cases = [
            (("--branch",), {}),
            (("--branch", ""), {}),
            (("--branch", "--uninstall"), {}),
            (("--branch", "-topic"), {}),
            (("--branch", "main", "extra"), {}),
            (("--branch", "main", "--branch", "other"), {}),
            (("--branch", "main", "--uninstall"), {}),
            (("--uninstall", "--branch", "main"), {}),
            (("--uninstall", "extra"), {}),
            (("",), {}),
            (("unexpected",), {}),
            (("--branch", "main"), {"LETEE_VERSION": "1.2.3"}),
        ]
        for args, env in cases:
            with self.subTest(args=args, env=env):
                self.log.unlink(missing_ok=True)
                marker.parent.mkdir(parents=True, exist_ok=True)
                marker.write_text("existing install")
                result = self.run_installer(*args, **env)
                self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertTrue(marker.exists(), "invalid arguments removed existing installation")
                self.assertEqual(self.events(), [], "invalid arguments ran curl or uv")
                self.assertFalse(self.bin.exists())
                self.assert_cleaned()

    def test_release_default_and_pinned_use_force(self):
        for version, package in (("", "letee"), ("1.2.3", "letee==1.2.3")):
            with self.subTest(version=version):
                self.log.unlink(missing_ok=True)
                result = self.run_installer(LETEE_VERSION=version)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                installs = self.installs()
                self.assertEqual(len(installs), 1)
                args = installs[0]["args"]
                for flag in ("--upgrade", "--force", "--managed-python"):
                    self.assertIn(flag, args)
                self.assertEqual(args[args.index("--python") + 1], "3.14")
                self.assertEqual(args[args.index("--with-executables-from") + 1], "agent-status")
                self.assertEqual(args[-1], package)
                self.assertEqual(len(self.events("curl")), 1)
                self.assert_cleaned()

    def test_branch_prepares_extracted_source_before_noneditable_install(self):
        result = self.run_installer("--branch", "feature/image paste", LETEE_VERSION="", UV_LOCKED="1")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        downloads = [event for event in self.events("curl") if event["url"].startswith("https://github.com/")]
        self.assertEqual(len(downloads), 1)
        download = downloads[0]
        self.assertEqual(download["url"], "https://github.com/julsemaan/letee/archive/refs/heads/feature%2Fimage%20paste.tar.gz")
        self.assertTrue(any(arg in ("-o", "--output") or arg.startswith("--output=") for arg in download["args"]))
        runs = [event for event in self.events("uv") if event["args"][0] == "run"]
        self.assertEqual(len(runs), 2)
        for run in runs:
            self.assertEqual(run["args"][:6], ["run", "--no-project", "--managed-python", "--python", "3.14", "python"])
        self.assertIn("-c", runs[0]["args"])
        self.assertTrue(any(arg.endswith("tools/fetch_tmux.py") for arg in runs[1]["args"]))
        installs = self.installs()
        self.assertEqual(len(installs), 1)
        install = installs[0]
        self.assertTrue(install["project"], "uv did not receive the extracted source directory")
        self.assertTrue(install["prepared"], "tool install ran before bundled tmux preparation")
        self.assertIn("--upgrade", install["args"])
        self.assertIn("--force", install["args"])
        self.assertNotIn("--editable", install["args"])
        self.assertNotIn("-e", install["args"])
        self.assertTrue(Path(install["source"]).is_absolute())
        self.assertLess(next(i for i, event in enumerate(self.events()) if event["kind"] == "fetch"), self.events().index(install))
        self.assert_cleaned()

    def test_preparation_failures_never_install_and_clean_temp_files(self):
        for failure in ("uv-download", "archive-download", "extraction", "fetch", "checksum"):
            with self.subTest(failure=failure):
                self.log.unlink(missing_ok=True)
                result = self.run_installer("--branch", "main", TEST_FAIL=failure)
                self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual(self.installs(), [])
                self.assertEqual(len(self.events("curl")), 1 if failure == "uv-download" else 2)
                if failure in ("fetch", "checksum"):
                    self.assertEqual(len(self.events("fetch")), 1)
                self.assert_cleaned()

    def test_release_uv_download_failure_never_installs(self):
        result = self.run_installer(TEST_FAIL="uv-download")
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.installs(), [])
        self.assert_cleaned()

    def test_foreign_commands_and_symlinks_are_not_replaced(self):
        self.bin.mkdir()
        foreign = self.root / "foreign"
        foreign.write_text("foreign executable")
        for command in ("letee", "agent-status"):
            for kind in ("file", "symlink", "dangling"):
                with self.subTest(command=command, kind=kind):
                    self.log.unlink(missing_ok=True)
                    target = self.bin / command
                    if kind == "file":
                        target.write_text("foreign executable")
                    else:
                        target.symlink_to(foreign if kind == "symlink" else self.root / "missing")
                    for args in ((), ("--branch", "main")):
                        result = self.run_installer(*args)
                        self.assertNotEqual(result.returncode, 0)
                        self.assertEqual(self.events(), [])
                        self.assertTrue(target.is_symlink() if kind != "file" else target.is_file())
                        self.assertEqual(foreign.read_text(), "foreign executable")
                    target.unlink()
                    self.assert_cleaned()

    def test_uninstall_removes_only_owned_links_without_downloads(self):
        installed = self.data / "letee"
        installed.mkdir(parents=True)
        self.bin.mkdir()
        (self.bin / "letee").symlink_to(installed / "tools" / "letee")
        foreign = self.root / "foreign"
        foreign.write_text("keep")
        (self.bin / "agent-status").symlink_to(foreign)
        result = self.run_installer("--uninstall")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertFalse(installed.exists())
        self.assertFalse((self.bin / "letee").is_symlink())
        self.assertEqual((self.bin / "agent-status").resolve(), foreign)
        self.assertEqual(foreign.read_text(), "keep")
        self.assertEqual(self.events(), [])
        self.assert_cleaned()


if __name__ == "__main__":
    unittest.main()
