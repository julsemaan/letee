import json
import os
import subprocess
import tempfile
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from letee import agents
from letee.__main__ import main

CLAUDE_LIST = ("claude", "plugin", "list", "--json")
CLAUDE_INSTALL = [
    ("claude", "plugin", "marketplace", "add", agents.MARKETPLACE),
    ("claude", "plugin", "install", agents.PLUGIN),
]
CODEX_LIST = ("codex", "plugin", "list", "--json")
CODEX_INSTALL = [
    ("codex", "plugin", "marketplace", "add", agents.MARKETPLACE),
    ("codex", "plugin", "add", agents.PLUGIN),
]
PI_LIST = ("pi", "list")
PI_INSTALL = [("pi", "install", agents.PI_PACKAGE)]


class AgentsInstallTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.config_home = Path(directory.name)
        environment = patch.dict(os.environ, XDG_CONFIG_HOME=directory.name)
        environment.start()
        self.addCleanup(environment.stop)
        self.on_path: set[str] = set()
        self.responses: dict[tuple[str, ...], subprocess.CompletedProcess[str]] = {}
        self.calls: list[tuple[str, ...]] = []
        which = patch.object(agents.shutil, "which", side_effect=lambda name: f"/bin/{name}" if name in self.on_path else None)
        run = patch.object(agents.subprocess, "run", side_effect=self.fake_run)
        which.start()
        run.start()
        self.addCleanup(which.stop)
        self.addCleanup(run.stop)

    def fake_run(self, command, **kwargs):
        command = tuple(command)
        self.calls.append(command)
        return self.responses.get(command, subprocess.CompletedProcess(command, 0, "", ""))

    def respond(self, command, stdout="", returncode=0, stderr=""):
        self.responses[command] = subprocess.CompletedProcess(command, returncode, stdout, stderr)

    def install(self):
        output = StringIO()
        with redirect_stdout(output):
            code = agents.install()
        return code, output.getvalue().splitlines()

    @property
    def opencode_config(self):
        return self.config_home / "opencode" / "opencode.json"

    def test_no_agent_on_path(self):
        code, lines = self.install()
        self.assertEqual(code, 0)
        self.assertEqual(lines, ["No supported coding agent found on PATH (claude, codex, pi, opencode)."])
        self.assertEqual(self.calls, [])

    def test_installs_missing_plugins_and_skips_absent_agents(self):
        self.on_path = {"claude", "codex", "pi"}
        self.respond(CLAUDE_LIST, "[]")
        self.respond(CODEX_LIST, json.dumps({"installed": []}))
        self.respond(PI_LIST, "User packages:\n  npm:other\n")
        code, lines = self.install()
        self.assertEqual(code, 0)
        self.assertEqual(lines, [
            "claude: installed",
            "codex: installed; open /hooks in Codex and trust the agent-status hooks",
            "pi: installed",
            "opencode: not found, skipped",
        ])
        self.assertEqual(self.calls, [CLAUDE_LIST, *CLAUDE_INSTALL, CODEX_LIST, *CODEX_INSTALL, PI_LIST, *PI_INSTALL])

    def test_already_installed_plugins_are_not_reinstalled(self):
        self.on_path = {"claude", "codex", "pi"}
        self.respond(CLAUDE_LIST, json.dumps([{"id": agents.PLUGIN, "scope": "user"}]))
        self.respond(CODEX_LIST, json.dumps({"installed": [{"pluginId": agents.PLUGIN}]}))
        self.respond(PI_LIST, f"User packages:\n  {agents.PI_PACKAGE}@0.1.33\n    /path\n")
        code, lines = self.install()
        self.assertEqual(code, 0)
        self.assertEqual(lines[:3], ["claude: already installed", "codex: already installed", "pi: already installed"])
        self.assertEqual(self.calls, [CLAUDE_LIST, CODEX_LIST, PI_LIST])

    def test_claude_project_scope_install_still_installs_for_user(self):
        self.on_path = {"claude"}
        self.respond(CLAUDE_LIST, json.dumps([{"id": agents.PLUGIN, "scope": "project"}]))
        _, lines = self.install()
        self.assertEqual(lines[0], "claude: installed")
        self.assertEqual(self.calls, [CLAUDE_LIST, *CLAUDE_INSTALL])

    def test_pi_filtered_package_is_not_reinstalled(self):
        self.on_path = {"pi"}
        self.respond(PI_LIST, f"User packages:\n  {agents.PI_PACKAGE} (filtered)\n")
        _, lines = self.install()
        self.assertEqual(lines[2], "pi: already installed")
        self.assertEqual(self.calls, [PI_LIST])

    def test_pi_project_package_still_installs_for_user(self):
        self.on_path = {"pi"}
        self.respond(PI_LIST, f"User packages:\n  npm:other\nProject packages:\n  {agents.PI_PACKAGE}@0.1.33\n    /path\n")
        _, lines = self.install()
        self.assertEqual(lines[2], "pi: installed")
        self.assertEqual(self.calls, [PI_LIST, *PI_INSTALL])

    def test_failed_or_unparseable_listing_falls_back_to_install(self):
        self.on_path = {"claude", "codex"}
        self.respond(CLAUDE_LIST, "Usage: unknown option --json", returncode=1)
        self.respond(CODEX_LIST, "not json")
        code, _ = self.install()
        self.assertEqual(code, 0)
        self.assertEqual(self.calls, [CLAUDE_LIST, *CLAUDE_INSTALL, CODEX_LIST, *CODEX_INSTALL])

    def test_failure_reports_stderr_continues_and_exits_nonzero(self):
        self.on_path = {"claude", "pi"}
        self.respond(CLAUDE_LIST, "[]")
        self.respond(CLAUDE_INSTALL[0], returncode=1, stderr="network down\n")
        self.respond(PI_LIST, "")
        code, lines = self.install()
        self.assertEqual(code, 1)
        self.assertEqual(lines[0], f"claude: failed: {' '.join(CLAUDE_INSTALL[0])}: network down")
        self.assertEqual(lines[2], "pi: installed")
        self.assertNotIn(CLAUDE_INSTALL[1], self.calls)

    def test_opencode_creates_missing_config(self):
        self.on_path = {"opencode"}
        code, lines = self.install()
        self.assertEqual(code, 0)
        self.assertEqual(lines[-1], "opencode: installed")
        self.assertEqual(
            json.loads(self.opencode_config.read_text()),
            {"$schema": agents.OPENCODE_SCHEMA, "plugin": [agents.OPENCODE_PLUGIN]},
        )

    def test_opencode_appends_to_existing_config(self):
        self.on_path = {"opencode"}
        self.opencode_config.parent.mkdir(parents=True)
        self.opencode_config.write_text(json.dumps({"model": "x", "plugin": ["other"]}))
        self.install()
        self.assertEqual(
            json.loads(self.opencode_config.read_text()),
            {"model": "x", "plugin": ["other", agents.OPENCODE_PLUGIN]},
        )
        _, lines = self.install()
        self.assertEqual(lines[-1], "opencode: already installed")
        self.assertEqual(json.loads(self.opencode_config.read_text())["plugin"], ["other", agents.OPENCODE_PLUGIN])

    def assert_opencode_entry_recognized(self, entry):
        self.on_path = {"opencode"}
        self.opencode_config.parent.mkdir(parents=True)
        original = json.dumps({"plugin": [entry]})
        self.opencode_config.write_text(original)
        _, lines = self.install()
        self.assertEqual(lines[-1], "opencode: already installed")
        self.assertEqual(self.opencode_config.read_text(), original)

    def test_opencode_recognizes_versioned_entry(self):
        self.assert_opencode_entry_recognized(f"{agents.OPENCODE_PLUGIN}@0.1.35")

    def test_opencode_recognizes_entry_with_options(self):
        self.assert_opencode_entry_recognized([agents.OPENCODE_PLUGIN, {"x": 1}])

    def test_opencode_leaves_invalid_json_alone(self):
        self.on_path = {"opencode"}
        self.opencode_config.parent.mkdir(parents=True)
        self.opencode_config.write_text("{ // comment\n}")
        code, lines = self.install()
        self.assertEqual(code, 1)
        self.assertIn("is not valid JSON", lines[-1])
        self.assertIn(agents.OPENCODE_PLUGIN, lines[-1])
        self.assertEqual(self.opencode_config.read_text(), "{ // comment\n}")

    def test_opencode_unreadable_config_reports_failure_and_continues(self):
        self.on_path = {"pi", "opencode"}
        self.respond(PI_LIST, "")
        self.opencode_config.parent.mkdir(parents=True)
        self.opencode_config.write_text("{}")
        with patch.object(agents.Path, "read_text", side_effect=PermissionError("permission denied")):
            code, lines = self.install()
        self.assertEqual(code, 1)
        self.assertEqual(lines[2], "pi: installed")
        self.assertEqual(lines[3], "opencode: failed: permission denied")

    def test_opencode_leaves_jsonc_config_alone(self):
        self.on_path = {"opencode"}
        jsonc = self.opencode_config.with_suffix(".jsonc")
        jsonc.parent.mkdir(parents=True)
        jsonc.write_text("{}")
        code, lines = self.install()
        self.assertEqual(code, 1)
        self.assertIn(f"{jsonc} is JSONC", lines[-1])
        self.assertFalse(self.opencode_config.exists())

    def test_cli_runs_install_without_touching_tmux(self):
        with patch.object(agents, "install", return_value=0) as install, \
                patch("letee.__main__._configure_server") as configure:
            self.assertEqual(main(["agents", "install"]), 0)
        install.assert_called_once_with()
        configure.assert_not_called()


if __name__ == "__main__":
    unittest.main()
