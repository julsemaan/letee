"""Private-server mouse regression, optionally using TMUX_TEST_BIN."""
import os
from pathlib import Path
import re
import select
import shlex
import subprocess
import tempfile
import time
import unittest

from letee import tmux as tmux_module
from letee.sessions import OVERLAY_FILE


TMUX_TEST_BIN = os.environ.get("TMUX_TEST_BIN") or tmux_module.bundled_tmux_path()


class ControlClient:
    def __init__(self, argv, env):
        self.process = subprocess.Popen(
            [*argv, "-C", "attach-session", "-t", "scratch"], env=env,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        self.buffer = b""
        self.sequence = 0
        self.response()

    def response(self):
        lines = []
        started = False
        deadline = time.monotonic() + 5
        while True:
            if b"\n" not in self.buffer:
                remaining = deadline - time.monotonic()
                if remaining <= 0 or not select.select([self.process.stdout], [], [], remaining)[0]:
                    raise AssertionError("scratch control client timed out")
                data = os.read(self.process.stdout.fileno(), 65536)
                if not data:
                    raise AssertionError("scratch control client exited")
                self.buffer += data
                continue
            raw, self.buffer = self.buffer.split(b"\n", 1)
            line = raw.decode()
            if line.startswith("%begin "):
                started = True
            elif started and line.startswith("%error "):
                raise AssertionError("\n".join(lines))
            elif started and line.startswith("%end "):
                return "\n".join(lines)
            elif started:
                lines.append(line)

    def command(self, command):
        # if-shell branches produce extra control responses. A queued marker
        # waits for those branches instead of mistaking one for our next query.
        self.sequence += 1
        marker = f"__letee_done_{self.sequence}__"
        command = command.replace("\n", " ") + f" ; display-message -p -t scratch {marker}\n"
        self.process.stdin.write(command.encode())
        self.process.stdin.flush()
        output = []
        while True:
            lines = self.response().splitlines()
            if marker in lines:
                return "\n".join(output + lines[:lines.index(marker)])
            output.extend(lines)

    def close(self):
        self.process.terminate()
        self.process.wait(timeout=5)
        for stream in (self.process.stdin, self.process.stdout, self.process.stderr):
            stream.close()


@unittest.skipUnless(TMUX_TEST_BIN, "bundled tmux not available")
class OverlayGestureTest(unittest.TestCase):
    def test_cross_pane_releases_are_consumed_once_and_isolated_per_client(self):
        live = Path(os.environ.get("TMUX_TMPDIR", "/tmp")) / f"tmux-{os.getuid()}"
        before = set(live.iterdir()) if live.exists() else set()
        overlay = OVERLAY_FILE.read_text()
        press = re.search(r"^\s*(set .+@letee_open_file_click[^\n]*)$", overlay, re.M).group(1)

        region_keys = [prefix + "MouseUp1" + region
                       for region in ("Status", "StatusLeft", "StatusRight", "Border")
                       for prefix in ("", "C-")]

        def release(key, pane):
            if key in region_keys:
                return re.search(rf"^bind -n {key} (set -su .+)$", overlay, re.M).group(1)
            # Exercise the shipped condition and clear command. Instrument only
            # forwarding, since control clients have no physical mouse event.
            binding = re.search(
                rf"bind -n {key} (if-shell [^\n]+ \{{\n[^\n]+\n\}}) \{{ send-keys -M \}}", overlay,
            ).group(1)
            return binding.replace("-t =", f"-t {pane}") + " { set -s '@letee_test_forwarded_#{client_pid}' 1 }"

        with tempfile.TemporaryDirectory() as directory:
            argv = [str(TMUX_TEST_BIN), "-S", str(Path(directory) / "letee.inner")]
            env = {**os.environ, "TMUX_TMPDIR": directory}
            env.pop("TMUX", None)

            def tmux(*args):
                return subprocess.run([*argv, *args], env=env, check=True,
                                      capture_output=True, text=True, timeout=5).stdout.strip()

            clients = []
            tmux("-f", "/dev/null", "new-session", "-d", "-s", "scratch")
            try:
                pane_a = tmux("display-message", "-p", "-t", "scratch", "#{pane_id}")
                pane_b = tmux("split-window", "-h", "-t", pane_a, "-P", "-F", "#{pane_id}")
                defaults = tmux("list-keys", "-T", "root")
                for key in region_keys:
                    self.assertNotRegex(defaults, rf"\s{key}\s")
                tmux("source-file", str(OVERLAY_FILE))
                for key in region_keys:
                    # Missing list-keys output alone does not establish key
                    # validity. Sourcing must bind every supported region key.
                    self.assertIn("set-option -su", tmux("list-keys", "-T", "root", key))
                for _ in range(2):
                    clients.append(ControlClient(argv, env))
                first, second = clients
                ids = [c.command(shlex.join(["display-message", "-p", "-t", pane_a, "#{client_pid}"])) for c in clients]
                self.assertNotEqual(*ids)

                def option(client, key):
                    return client.command(shlex.join(["display-message", "-p", "-t", pane_b, "#{" + key + "}"]))

                first.command(press.replace("-t =", f"-t {pane_a}"))
                self.assertEqual(option(first, "@letee_open_file_click_" + ids[0]), "1")
                # Another client's ordinary release must still reach its app.
                second.command(release("MouseUp1Pane", pane_b))
                self.assertEqual(option(second, "@letee_test_forwarded_" + ids[1]), "1")
                self.assertEqual(option(first, "@letee_open_file_click_" + ids[0]), "1")
                second.command(press.replace("-t =", f"-t {pane_b}"))
                # Release over B clears A's client's gesture, not B's client's.
                first.command(release("C-MouseUp1Pane", pane_b))
                self.assertEqual(option(first, "@letee_open_file_click_" + ids[0]), "")
                self.assertEqual(option(first, "@letee_test_forwarded_" + ids[0]), "")
                self.assertEqual(option(second, "@letee_open_file_click_" + ids[1]), "1")
                # No stale flag may eat the original pane's next ordinary release.
                first.command(release("MouseUp1Pane", pane_a))
                self.assertEqual(option(first, "@letee_test_forwarded_" + ids[0]), "1")
                second.command("set -su '@letee_test_forwarded_#{client_pid}'")
                second.command(release("MouseUp1Pane", pane_a))
                self.assertEqual(option(second, "@letee_open_file_click_" + ids[1]), "")
                self.assertEqual(option(second, "@letee_test_forwarded_" + ids[1]), "")
                second.command(press.replace("-t =", f"-t {pane_b}"))
                for key in region_keys:
                    with self.subTest(release=key):
                        # No pending gesture remains a no-op, matching the
                        # default unbound release in each non-pane region.
                        first.command("set -su '@letee_test_forwarded_#{client_pid}'")
                        first.command(release(key, pane_b))
                        self.assertEqual(option(first, "@letee_test_forwarded_" + ids[0]), "")
                        first.command(press.replace("-t =", f"-t {pane_a}"))
                        first.command(release(key, pane_b))
                        self.assertEqual(option(first, "@letee_open_file_click_" + ids[0]), "")
                        self.assertEqual(option(second, "@letee_open_file_click_" + ids[1]), "1")
                        # A later ordinary pane release must not be swallowed.
                        first.command(release("MouseUp1Pane", pane_a))
                        self.assertEqual(option(first, "@letee_test_forwarded_" + ids[0]), "1")
                second.command(release("MouseUp1Pane", pane_a))
            finally:
                for client in clients:
                    client.close()
                tmux("kill-server")
        self.assertEqual(set(live.iterdir()) if live.exists() else set(), before)

    def test_right_click_menus_stay_open(self):
        live = Path(os.environ.get("TMUX_TMPDIR", "/tmp")) / f"tmux-{os.getuid()}"
        before = set(live.iterdir()) if live.exists() else set()
        with tempfile.TemporaryDirectory() as directory:
            argv = [str(TMUX_TEST_BIN), "-S", str(Path(directory) / "letee.inner")]
            # run-shell must call the same tmux binary as the server under test.
            path = os.pathsep.join([os.path.dirname(TMUX_TEST_BIN), os.environ.get("PATH", "")])
            env = {**os.environ, "TMUX_TMPDIR": directory, "PATH": path}
            env.pop("TMUX", None)

            def tmux(*args):
                return subprocess.run([*argv, *args], env=env, check=True,
                                      capture_output=True, text=True, timeout=5).stdout

            def menu_keys():
                return "\n".join(line for line in tmux("list-keys", "-T", "root").splitlines()
                                 if "MouseDown3" in line)

            def all_open(keys):
                return keys.count("display-menu ") == keys.count("display-menu -O ")

            tmux("-f", "/dev/null", "new-session", "-d", "-s", "scratch")
            try:
                defaults = menu_keys()
                self.assertIn("display-menu ", defaults)
                tmux("source-file", str(OVERLAY_FILE))
                tmux("source-file", str(OVERLAY_FILE))
                # The rewrite runs as a background job; wait until it settles.
                keys, deadline = menu_keys(), time.monotonic() + 5
                while time.monotonic() < deadline:
                    time.sleep(0.1)
                    previous, keys = keys, menu_keys()
                    if keys == previous and all_open(keys):
                        break
                self.assertTrue(all_open(keys), keys)
                self.assertNotIn("-O -O", keys)
                self.assertEqual(keys.replace("display-menu -O ", "display-menu "), defaults)
            finally:
                tmux("kill-server")
        self.assertEqual(set(live.iterdir()) if live.exists() else set(), before)
