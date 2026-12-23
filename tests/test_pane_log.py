import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from letee import pane_log
from letee.config import Timing

R = pane_log._RESET


class FakePane:
    def __init__(self, target="work:1.0", limit=100):
        self.target, self.limit = target, limit
        self.history: list[str] = []
        self.screen = ["$ prompt", "", ""]
        self.added = self.generation = 0
        self.alternate, self.activity = False, 0
        self.counters = True

    def output(self, *lines):
        self.history.extend(lines)
        self.added += len(lines)
        del self.history[:-self.limit or len(self.history)]
        self.activity = 2**31

    def rewrite(self, lines):
        self.history = list(lines)
        self.generation += 1


class FakeServer:
    """tmux as pane_log sees it: list-panes plus capture-pane over in-memory panes."""

    def __init__(self):
        self.key = "100 200"
        self.panes: dict[str, FakePane] = {}
        self.captures: list[tuple[str, ...]] = []
        self.fail_capture = False
        # Run before the next capture, as if the pane printed after list-panes.
        self.before_capture: list = []

    def __call__(self, *args, timeout=None):
        if args[0] == "list-panes":
            rows = []
            for pane_id, p in self.panes.items():
                counters = (str(p.added), str(p.generation)) if p.counters else ("", "")
                rows.append("\t".join((*self.key.split(), pane_id, *counters, str(len(p.history)), str(p.limit),
                                       "1" if p.alternate else "0", str(p.activity), p.target)))
            return subprocess.CompletedProcess(args, 0, "".join(f"{row}\n" for row in rows), "")
        assert timeout == 42
        if self.before_capture:
            self.before_capture.pop(0)()
        counters = ""
        if args[0] == "display-message":
            assert args[:3] == ("display-message", "-p", "-t") and args[5] == ";", args
            assert args[4] == pane_log._COUNTERS
            p = self.panes[args[3]]
            counters = "\t".join((str(p.added), str(p.generation)) if p.counters else ("", ""))
            counters += f"\t{len(p.history)}\n"
            args = args[6:]
        assert args[:2] == ("capture-pane", "-epJ"), args
        self.captures.append(args)
        if self.fail_capture:
            return subprocess.CompletedProcess(args, 1, "", "no pane")
        pane = self.panes[args[3]]
        if len(args) == 4:
            assert not counters
            lines = pane.screen
        else:
            assert counters
            start = -len(pane.history) if args[5] == "-" else int(args[5])
            end = int(args[7])
            assert end == -1
            lines = pane.history[len(pane.history) + start:]
        return subprocess.CompletedProcess(args, 0, counters + "".join(f"{line}\n" for line in lines), "")


class PaneLogTestCase(unittest.TestCase):
    def setUp(self):
        tempdir = tempfile.TemporaryDirectory()
        self.addCleanup(tempdir.cleanup)
        self.dir = Path(tempdir.name)
        timing = patch("letee.pane_log.load_timing", return_value=Timing(session_restore_timeout=42))
        timing.start()
        self.addCleanup(timing.stop)
        self.server = FakeServer()
        self.pane = self.server.panes["%1"] = FakePane()

    def save(self):
        self.server.captures.clear()
        pane_log.save(self.server, self.dir)
        return [args[4:] for args in self.server.captures]

    def log(self, pane_id="%1"):
        return (self.dir / "panes" / f"{pane_id}.log").read_text()

    def state(self):
        return json.loads((self.dir / "panes" / "state.json").read_text())


class SaveTest(PaneLogTestCase):
    def test_first_save_captures_history_and_screen(self):
        self.pane.output("a", "b")
        self.assertEqual(self.save(), [("-S", "-", "-E", "-1"), ()])
        self.assertEqual(self.log(), f"{R}a\nb\n")
        self.assertEqual((self.dir / "panes" / "%1.screen").read_text(), f"{R}$ prompt\n")
        entry = self.state()["panes"]["%1"]
        self.assertEqual((entry["added"], entry["log_lines"], entry["target"]), (2, 2, "work:1.0"))

    def test_appends_only_new_rows(self):
        self.pane.output("a", "b")
        self.save()
        self.pane.output("c", "d", "e")
        self.assertEqual(self.save(), [("-S", "-3", "-E", "-1"), ()])
        self.assertEqual(self.log(), f"{R}a\nb\n{R}c\nd\ne\n")
        self.assertEqual(self.state()["panes"]["%1"]["log_lines"], 5)

    def test_unchanged_pane_captures_nothing(self):
        self.pane.output("a")
        self.save()
        self.pane.activity = 0
        self.assertEqual(self.save(), [])
        self.assertEqual(self.log(), f"{R}a\n")

    def test_full_capture_cases(self):
        def generation(pane):
            pane.rewrite(["x", "y"])

        def overflow(pane):
            pane.output(*map(str, range(150)))

        def no_counters(pane):
            pane.counters = False

        for change in (generation, overflow, no_counters):
            with self.subTest(change.__name__):
                self.setUp()
                self.pane.output("a", "b")
                self.save()
                change(self.pane)
                self.assertEqual(self.save()[0], ("-S", "-", "-E", "-1"))
                self.assertEqual(self.log(), R + "".join(f"{line}\n" for line in self.pane.history))

    def test_empty_history_writes_empty_log(self):
        self.assertEqual(self.save(), [()])
        self.assertEqual(self.log(), "")

    def test_server_restart_drops_state(self):
        self.pane.output("a", "b")
        self.save()
        self.server.key = "300 400"
        self.pane.output("c")
        self.assertEqual(self.save()[0], ("-S", "-", "-E", "-1"))
        self.assertEqual(self.state()["server"], "300 400")

    def test_compaction_keeps_history_limit(self):
        self.pane.limit = 3
        self.pane.output("a", "b", "c")
        self.save()
        for lines in (("d", "e"), ("f", "g")):
            self.pane.output(*lines)
            self.save()
        self.assertEqual(self.log(), f"e\n{R}f\ng\n")
        self.assertEqual(self.state()["panes"]["%1"]["log_lines"], 3)

    def test_removed_pane_files_are_deleted(self):
        other = self.server.panes["%2"] = FakePane("work:1.1")
        other.output("z")
        self.save()
        self.assertTrue((self.dir / "panes" / "%2.screen").exists())
        del self.server.panes["%2"]
        self.save()
        self.assertEqual(sorted(path.name for path in (self.dir / "panes").iterdir()),
                         ["%1.log", "%1.screen", "state.json"])
        self.assertNotIn("%2", self.state()["panes"])

    def test_screen_skipped_when_idle_or_alternate(self):
        self.pane.output("a")
        self.save()
        screen = self.dir / "panes" / "%1.screen"
        self.pane.screen = ["new"]
        self.pane.activity = 0
        self.save()
        self.assertEqual(screen.read_text(), f"{R}$ prompt\n")
        self.pane.alternate = True
        self.pane.output("b")
        self.assertEqual(self.save(), [("-S", "-1", "-E", "-1")])
        self.assertEqual(screen.read_text(), f"{R}$ prompt\n")
        self.pane.alternate = False
        self.save()
        self.assertEqual(screen.read_text(), f"{R}new\n")

    def test_rows_arriving_after_listing_are_saved_once(self):
        self.save()
        self.pane.output("a")
        self.server.before_capture.append(lambda: self.pane.output("b"))
        self.assertEqual(self.save(), [("-S", "-1", "-E", "-1"), ("-S", "-2", "-E", "-1"), ()])
        self.save()
        self.assertEqual(self.log(), f"{R}a\nb\n")
        self.assertEqual(self.state()["panes"]["%1"]["added"], 2)

    def test_rows_arriving_before_full_capture_are_saved(self):
        self.pane.output("a", "b")
        self.server.before_capture.append(lambda: self.pane.output("c"))
        self.save()
        self.assertEqual(self.log(), f"{R}a\nb\nc\n")
        self.assertEqual(self.state()["panes"]["%1"]["added"], 3)

    def test_rows_that_keep_arriving_end_in_full_capture(self):
        self.pane.output("a")
        self.save()
        self.pane.output("b")
        self.server.before_capture.extend(lambda line=line: self.pane.output(line) for line in "cd")
        self.save()
        self.assertEqual(self.log(), f"{R}a\nb\nc\nd\n")
        self.assertEqual(self.state()["panes"]["%1"]["added"], 4)

    def test_failed_capture_drops_pane(self):
        self.pane.output("a")
        self.save()
        self.server.fail_capture = True
        self.pane.output("b")
        self.save()
        self.assertEqual(self.state()["panes"], {})
        self.assertFalse((self.dir / "panes" / "%1.log").exists())

    def test_screen_timeout_after_append_forces_full_capture(self):
        def timeout():
            raise subprocess.TimeoutExpired("tmux", 42)

        self.pane.output("a", "b")
        self.save()
        self.pane.output("c")
        self.server.before_capture.extend([lambda: None, timeout])
        with self.assertRaises(subprocess.TimeoutExpired):
            self.save()
        self.assertNotIn("%1", self.state()["panes"])
        self.save()
        self.assertEqual(self.log(), f"{R}a\nb\nc\n")

    def test_failed_listing_raises(self):
        with self.assertRaises(subprocess.CalledProcessError):
            pane_log.save(lambda *args, **kwargs: subprocess.CompletedProcess(args, 1, "", ""), self.dir)


class RestoreTest(PaneLogTestCase):
    def test_prepare_restore_writes_resurrect_files(self):
        self.pane.limit = 2
        self.pane.output("a", "b")
        self.server.panes["%2"] = FakePane("other:3.1")
        self.save()
        self.pane.output("c")
        self.save()
        archive = self.dir / "pane_contents.tar.gz"
        archive.write_bytes(b"old")
        pane_log.prepare_restore(self.dir)
        self.assertFalse(archive.exists())
        restore = self.dir / "restore" / "pane_contents"
        self.assertEqual((restore / "pane-work:1.0").read_text(), f"b\n{R}c\n{R}$ prompt\n{R}")
        self.assertEqual((restore / "pane-other:3.1").read_text(), f"{R}$ prompt\n{R}")

    def test_prepare_restore_drops_stale_files(self):
        self.save()
        restore = self.dir / "restore" / "pane_contents"
        restore.mkdir(parents=True)
        stale = restore / "pane-gone:9.0"
        stale.write_text("old")
        pane_log.prepare_restore(self.dir)
        self.assertFalse(stale.exists())
        self.assertTrue((restore / "pane-work:1.0").exists())

    def test_prepare_restore_without_state_does_nothing(self):
        archive = self.dir / "pane_contents.tar.gz"
        archive.write_bytes(b"old")
        pane_log.prepare_restore(self.dir)
        self.assertTrue(archive.exists())
        self.assertFalse((self.dir / "restore").exists())

    def test_forget_removes_scrollback(self):
        self.save()
        pane_log.prepare_restore(self.dir)
        (self.dir / "pane_contents.tar.gz").write_bytes(b"old")
        pane_log.forget(self.dir)
        self.assertEqual(list(self.dir.iterdir()), [self.dir / "restore"])
        self.assertEqual(list((self.dir / "restore").iterdir()), [])


if __name__ == "__main__":
    unittest.main()
