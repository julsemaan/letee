"""Real installer smoke test, run only on disposable GitHub Actions runners."""

from __future__ import annotations

import importlib.metadata
import importlib.util
import json
import os
from pathlib import Path
import re
import runpy
import shutil
import subprocess
import sys
import tempfile
from urllib.parse import unquote, urlparse


MARKER = "_installer_ci_marker"
BRANCH = "ci/installer-fixture"
BRANCH_URL = "https://github.com/julsemaan/letee/archive/refs/heads/ci%2Finstaller-fixture.tar.gz"


def verify(checkout: Path, marker: str, version: str) -> None:
    """Called with the installed tool's Python, isolated and outside the checkout."""
    import letee

    package = Path(letee.__file__).resolve().parent
    environment = Path(sys.prefix).resolve()
    assert package.is_relative_to(environment), package
    assert not package.is_relative_to(checkout), package
    distribution = importlib.metadata.distribution("letee")
    assert distribution.version == version, distribution.version
    origin = distribution.read_text("direct_url.json")
    if marker == "published":
        assert origin is None, origin  # An index distribution, not the old local source.
        assert importlib.util.find_spec(f"letee.{MARKER}") is None
    else:
        installed = __import__(f"letee.{MARKER}", fromlist=["VALUE"])
        assert installed.VALUE == marker, installed.VALUE
        direct_url = json.loads(origin)
        assert direct_url.get("dir_info") == {}, direct_url
        source = urlparse(direct_url["url"])
        assert source.scheme == "file", direct_url
        assert not Path(unquote(source.path)).exists(), direct_url
        fetcher = runpy.run_path(str(checkout / "tools/fetch_tmux.py"))
        archives = {
            artifact.filename: checkout / "release-assets" / artifact.filename
            for artifact in fetcher["ARTIFACTS"]
        }
        # Checks all four executable binaries, exact license bytes and provenance,
        # verifying the committed archive hashes before comparing their contents.
        assert fetcher["_vendor_matches"](
            package / "_vendor/tmux", archives, fetcher["ARTIFACTS"]
        ), "installed tmux assets differ from the pinned archives"

    home = Path.home() / ".local/share/letee"
    for path in environment.rglob("*"):
        if path.is_symlink():
            target = path.resolve(strict=True)
            assert target.is_relative_to(home.resolve()), (path, target)
        if path.suffix == ".pth":
            for line in path.read_text().splitlines():
                if line and not line.startswith(("#", "import ", "import\t")):
                    target = (path.parent / line).resolve(strict=True)
                    assert target.is_relative_to(environment), (path, target)
    for entry in importlib.metadata.distributions():
        assert Path(entry.locate_file("")).resolve().is_relative_to(environment)
        origin = entry.read_text("direct_url.json")
        if origin:
            direct_url = json.loads(origin)
            assert not direct_url.get("dir_info", {}).get("editable"), origin
            if entry.metadata["Name"] != "letee":
                assert urlparse(direct_url["url"]).scheme != "file", origin
    print(f"verified {marker}, letee {version}", flush=True)


def main() -> None:
    assert os.environ.get("GITHUB_ACTIONS") == "true", "CI disposable runners only"
    checkout = Path(__file__).resolve().parents[1]
    installer = checkout / "install.sh"
    python = Path.home() / ".local/share/letee/tools/letee/bin/python"
    helper = Path(__file__).resolve()
    real_curl = shutil.which("curl")
    assert real_curl
    with tempfile.TemporaryDirectory(prefix="letee-installer-ci-") as temporary:
        work = Path(temporary)
        version = subprocess.check_output(
            [str(python), "-I", "-c", "import importlib.metadata; print(importlib.metadata.version('letee'))"],
            cwd=work, text=True,
        ).strip()

        def check(marker: str) -> None:
            subprocess.run(
                [str(python), "-I", str(helper), "--verify", str(checkout), marker, version],
                cwd=work, check=True,
            )
            for command in ("letee", "agent-status"):
                subprocess.run(
                    [str(Path.home() / ".local/bin" / command),
                     "version" if command == "letee" else "--help"],
                    cwd=work, check=True,
                )

        check("published")
        shim = work / "bin"
        shim.mkdir()
        wrapper = shim / "curl"
        wrapper.write_text(
            f"#!{sys.executable}\n"
            "import os, pathlib, shutil, sys\n"
            "args = sys.argv[1:]\n"
            "if os.environ['FIXTURE_URL'] in args:\n"
            "    output = args[args.index('-o') + 1]\n"
            "    shutil.copyfile(os.environ['FIXTURE_ARCHIVE'], output)\n"
            "    pathlib.Path(os.environ['FIXTURE_LOG']).write_text(output)\n"
            "else:\n"
            "    os.execv(os.environ['REAL_CURL'], [os.environ['REAL_CURL'], *args])\n"
        )
        wrapper.chmod(0o755)
        archive = work / "fixture.tar.gz"
        log = work / "download-path"
        env = dict(os.environ, PATH=f"{shim}{os.pathsep}{os.environ['PATH']}",
                   REAL_CURL=real_curl, FIXTURE_URL=BRANCH_URL,
                   FIXTURE_ARCHIVE=str(archive), FIXTURE_LOG=str(log))
        # Match the published version deliberately: --force must replace both
        # the release and a changed source tree even when versions are equal.
        for marker in ("first", "changed"):
            source = work / "source"
            source.mkdir()
            snapshot = work / "head.tar"
            subprocess.run(
                ["git", "archive", "HEAD", "-o", str(snapshot)], cwd=checkout, check=True,
            )
            subprocess.run(["tar", "-xf", str(snapshot), "-C", str(source)], check=True)
            snapshot.unlink()
            project = source / "pyproject.toml"
            content, count = re.subn(
                r'^version = "[^"]+"$', f'version = "{version}"',
                project.read_text(), count=1, flags=re.MULTILINE,
            )
            assert count == 1
            project.write_text(content)
            (source / "letee" / f"{MARKER}.py").write_text(f"VALUE = {marker!r}\n")
            subprocess.run(
                ["tar", "-czf", str(archive), "-C", str(work), "source"], check=True,
            )
            shutil.rmtree(source)
            subprocess.run(["sh", str(installer), "--branch", BRANCH], cwd=work, env=env, check=True)
            assert log.exists(), "installer did not fetch the selected encoded branch URL"
            assert not Path(log.read_text()).parent.exists(), "installer temp directory survived"
            log.unlink()
            archive.unlink()
            check(marker)

        subprocess.run(["sh", str(installer)], cwd=work, check=True)
        check("published")


if __name__ == "__main__":
    if sys.argv[1:2] == ["--verify"]:
        verify(Path(sys.argv[2]), sys.argv[3], sys.argv[4])
    else:
        main()
