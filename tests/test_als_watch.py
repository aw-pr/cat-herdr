import shlex
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

if __package__:
    from . import _isolated_environment
else:
    import _isolated_environment


ALS = Path(__file__).resolve().parents[1] / "als"


class WatchTests(unittest.TestCase):
    def test_watch_refreshes_changed_cells_and_quits_on_q(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            tmux = ["tmux", "-S", str(directory / "socket"), "-f", "/dev/null"]

            def run(*args):
                subprocess.run(tmux + list(args), check=True, capture_output=True)

            def wait_for_file(name, predicate, timeout=6):
                path = directory / name
                deadline = time.monotonic() + timeout
                while time.monotonic() < deadline:
                    data = path.read_bytes() if path.exists() else b""
                    if predicate(data):
                        return data
                    time.sleep(0.02)
                self.fail(f"Timed out waiting for {name}")

            # tmux supplies the same controlling terminal as a real watch popup.
            command = (f"stty -g > before && tmux wait-for start-watch && "
                       f"{shlex.quote(str(ALS))} --watch --all && stty -g > after")
            run("new-session", "-ds", "stable-row", "-x", "140", "-y", "20", "-c", tmp, command)
            try:
                run("new-session", "-ds", "row-one", "sleep", "60")
                run("pipe-pane", "-t", "=stable-row:", "cat > " + shlex.quote(str(directory / "output")))
                run("wait-for", "-S", "start-watch")
                first = wait_for_file("output", lambda data: b"stable-row" in data and b"q quit" in data)
                run("rename-session", "-t", "=row-one", "row-TWO")
                second = wait_for_file("output", lambda data: b"TWO" in data[len(first):])
                update = second[len(first):]
                self.assertNotIn(b"\x1b[2J", update)
                self.assertNotIn(b"stable-row", update)
                run("send-keys", "-t", "=stable-row:", "q")
                restored = wait_for_file("after", bool, timeout=1.5)
                self.assertEqual(restored, (directory / "before").read_bytes())
            finally:
                subprocess.run(tmux + ["kill-server"], capture_output=True)
