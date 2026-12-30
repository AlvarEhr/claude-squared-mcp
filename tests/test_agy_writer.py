"""Offline tests for agy_writer: generation-scoped retire requests, child
receipts that are missing versus unreadable, and a real two-process
hand-over (including a requester killed after writing its request). No agy,
no model calls; all package state in a fresh home."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
from unittest.mock import patch
import uuid

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
SCRATCH = ROOT / ".test-homes"
SCRATCH.mkdir(exist_ok=True)
HOME = tempfile.TemporaryDirectory(dir=SCRATCH, prefix="agyw-", ignore_cleanup_errors=True)
os.environ.update(CLAUDE_HOME=str(Path(HOME.name) / "claude"), CODEX_HOME=str(Path(HOME.name) / "codex"))

from claude_squared import agy_writer  # noqa: E402
from claude_squared.errors import CLIError, TaskStopped  # noqa: E402

# argv: src dir, session id, mode (idle | busy | request).
PROCESS = r"""
import sys, threading, types
sys.path.insert(0, sys.argv[1])
from claude_squared import agy_writer
spec = types.SimpleNamespace(name="w", session_id=sys.argv[2])
if sys.argv[3] == "request":
    agy_writer.acquire(spec, timeout=60)
    sys.exit(0)
lock = agy_writer.acquire(spec)
rt = types.SimpleNamespace(spec=spec, busy=sys.argv[3] == "busy", release_writer=lambda: None,
                           rpc=types.SimpleNamespace(_exited=threading.Event()),
                           proc=types.SimpleNamespace(wait=lambda timeout=None: 0, poll=lambda: 0))
def stop(reason=None, word="retired"):
    lock.release(force=True)
    rt.rpc._exited.set()
    print(word, flush=True)
rt.stop = stop
agy_writer.monitor(rt, types.SimpleNamespace(retire_if_current=lambda name, rt, idle_only=False: True))
print("ready", flush=True)
if sys.stdin.readline().strip() == "release":
    stop(word="released")
"""


class Owner:
    """An in-process runtime as monitor() sees it; stop() releases."""

    def __init__(self, spec, lock, busy=False):
        self.spec, self.lock, self.busy = spec, lock, busy
        self.rpc = types.SimpleNamespace(_exited=threading.Event())
        self.proc = types.SimpleNamespace(wait=lambda timeout=None: 0, poll=lambda: 0)
        self.stopped = threading.Event()

    def stop(self, reason=None):
        self.lock.release(force=True)
        self.rpc._exited.set()
        self.stopped.set()

    def release_writer(self):
        pass


class Reg:
    def retire_if_current(self, name, rt, idle_only=False):
        return True


def spec():
    return types.SimpleNamespace(name="w", session_id=str(uuid.uuid4()))


def requests(s):
    base = agy_writer._base(s.session_id)
    return sorted(base.parent.glob(base.name + "*.retire"))


class Generations(unittest.TestCase):
    def test_stale_request_from_earlier_generation_does_not_retire_new_owner(self):
        s = spec()
        first = Owner(s, agy_writer.acquire(s), busy=True)
        agy_writer.monitor(first, Reg())
        # A requester writes its request, then hangs: as good as dead.
        asked, unblock, outcome = threading.Event(), threading.Event(), []

        def hang():
            asked.set()
            unblock.wait(30)
            return True

        def request():
            try:
                agy_writer.acquire(s, should_stop=hang, timeout=30)
            except TaskStopped as exc:
                outcome.append(exc)

        requester = threading.Thread(target=request, daemon=True)
        requester.start()
        self.assertTrue(asked.wait(10))
        left = requests(s)
        self.assertTrue(left)
        first.stop()
        second = Owner(s, agy_writer.acquire(s, timeout=1))
        for path in left:  # even if the dead requester's write lands late
            path.touch()
        agy_writer.monitor(second, Reg())
        time.sleep(1)
        self.assertFalse(second.stopped.is_set())
        unblock.set()
        requester.join(10)
        self.assertTrue(outcome)
        # A request for the current generation still works.
        agy_writer.acquire(s, timeout=3).release(force=True)
        self.assertTrue(second.stopped.is_set())


class Receipts(unittest.TestCase):
    def receipt(self, s):
        return agy_writer._sibling(agy_writer._base(s.session_id), ".child")

    def test_missing_receipt_proceeds(self):
        s = spec()
        self.assertFalse(self.receipt(s).exists())
        agy_writer.acquire(s, timeout=1).release(force=True)

    def test_malformed_receipt_refuses(self):
        for body in (b'{"pid": 12', b"[1, 2]", b'{"pid": "12", "started": null}'):
            with self.subTest(body=body):
                s = spec()
                self.receipt(s).write_bytes(body)
                with patch.object(agy_writer, "CHILD_EXIT_SECONDS", .3), self.assertRaises(CLIError) as cm:
                    agy_writer.acquire(s, timeout=1)
                self.assertIn("unreadable", str(cm.exception))
                self.assertTrue(self.receipt(s).exists())  # kept until resolved
                self.receipt(s).unlink()
                agy_writer.acquire(s, timeout=1).release(force=True)  # refusal released the lock

    def test_unreadable_receipt_refuses(self):
        s = spec()
        self.receipt(s).mkdir()  # exists, but reading it fails
        with patch.object(agy_writer, "CHILD_EXIT_SECONDS", .3), self.assertRaises(CLIError):
            agy_writer.acquire(s, timeout=1)
        self.receipt(s).rmdir()
        agy_writer.acquire(s, timeout=1).release(force=True)


class TwoProcesses(unittest.TestCase):
    def spawn(self, s, mode):
        proc = subprocess.Popen([sys.executable, "-c", PROCESS, str(ROOT / "src"), s.session_id, mode],
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)

        def end():  # only the process this test started, by its handle
            if proc.poll() is None:
                proc.kill()
            proc.communicate()
        self.addCleanup(end)
        return proc

    def ready(self, proc):
        self.assertEqual(proc.stdout.readline().strip(), "ready")

    def test_handover_from_idle_owner_process(self):
        s = spec()
        owner = self.spawn(s, "idle")
        self.ready(owner)
        agy_writer.acquire(s, timeout=5).release(force=True)
        out, _ = owner.communicate("", timeout=20)
        self.assertIn("retired", out)

    def test_killed_requester_does_not_retire_a_fresh_owner(self):
        s = spec()
        owner = self.spawn(s, "busy")
        self.ready(owner)
        requester = self.spawn(s, "request")
        deadline = time.monotonic() + 20
        while not requests(s):
            self.assertLess(time.monotonic(), deadline, "the requester never wrote its request")
            time.sleep(.02)
        requester.kill()
        requester.wait(10)
        self.assertTrue(requests(s))  # the crash left the request behind
        out, _ = owner.communicate("release\n", timeout=20)
        self.assertEqual(out.split(), ["released"])  # busy: not retired by the request
        fresh = Owner(s, agy_writer.acquire(s, timeout=1))
        agy_writer.monitor(fresh, Reg())
        time.sleep(1)
        self.assertFalse(fresh.stopped.is_set())
        fresh.stop()


if __name__ == "__main__":
    unittest.main()
