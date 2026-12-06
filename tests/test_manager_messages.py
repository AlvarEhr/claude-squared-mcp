"""v0.25 manager messages: offline, no model calls, all package state in a
fresh home. The claude ancestor walk is mocked; the sessions files are
planted under the test CLAUDE_HOME (never the real ~/.claude/sessions)."""
import asyncio
from contextlib import ExitStack
from datetime import datetime
import io
import json
import os
from pathlib import Path
import queue
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
import uuid

ROOT = Path(__file__).resolve().parents[1]
SCRATCH = ROOT / ".test-homes"
SCRATCH.mkdir(exist_ok=True)
HOME = tempfile.TemporaryDirectory(dir=SCRATCH, prefix="mgrmsg-", ignore_cleanup_errors=True)
# Isolation BEFORE importing the package: the import runs an orphan sweep.
os.environ["CLAUDE_HOME"] = str(Path(HOME.name) / "claude")
os.environ["CODEX_HOME"] = str(Path(HOME.name) / "codex")
sys.path.insert(0, str(ROOT / "src"))
from claude_squared import _auto_watch as H  # noqa: E402
from claude_squared import async_tasks as AT  # noqa: E402
from claude_squared import manager_messages as MM  # noqa: E402
from claude_squared import process_identity as PI  # noqa: E402
from claude_squared import registry as R  # noqa: E402
from claude_squared import runtime as RT  # noqa: E402
from claude_squared import server as S  # noqa: E402
from claude_squared import settings as ST  # noqa: E402
from claude_squared import transcript as T  # noqa: E402
from claude_squared.adapters import claude as CL  # noqa: E402
from claude_squared.errors import CLIError  # noqa: E402
from claude_squared.models import CompactResult, PairSpec, SendResult  # noqa: E402

FILETIME_EPOCH = 116444736000000000
SOCKET = r"\\.\pipe\LOCAL\cc-msg-0123abcd"
ME_STARTED = PI.started_at(os.getpid())


def tool(value):
    return getattr(value, "fn", value)


def filetime(epoch_seconds):
    return str(int(round(epoch_seconds * 1e7)) + FILETIME_EPOCH)


def sessions_dir():
    path = R.claude_home() / "sessions"
    path.mkdir(parents=True, exist_ok=True)
    return path


def plant(pid, **fields):
    entry = {"pid": pid, "sessionId": "mgr-sid", "name": "repo-04", "messagingSocketPath": SOCKET,
             "status": "busy", "kind": "interactive"}
    if pid == os.getpid() and ME_STARTED is not None:
        entry["procStart"] = filetime(ME_STARTED)
    entry.update(fields)
    entry = {k: v for k, v in entry.items() if v is not None}
    (sessions_dir() / f"{pid}.json").write_text(json.dumps(entry), encoding="utf-8")
    return entry


def dead_pid():
    proc = subprocess.Popen([sys.executable, "-c", "pass"])  # our own child; it exits by itself
    proc.wait()
    return proc.pid


def peer(name="repo-04", address=None, session_id="mgr-sid"):
    return MM.ManagerPeer(name=name, address=address or name, uds="uds:" + SOCKET, session_id=session_id)


class Base(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        for path in sessions_dir().glob("*.json"):
            path.unlink()
        ST.reset_defaults()


@unittest.skipIf(ME_STARTED is None, "no process creation time on this platform")
class ResolutionTests(Base):
    def setUp(self):
        super().setUp()
        # procStart is checked here on every platform: the conversion is the
        # Windows one, and these entries are planted from started_at itself.
        self.stack.enter_context(patch.object(MM, "_PROCSTART_IS_FILETIME", True))
        self.ancestor = self.stack.enter_context(patch.object(MM, "claude_ancestor", return_value=os.getpid()))

    def test_unique_name_is_the_address(self):
        plant(os.getpid())
        got = MM.manager_peer()
        self.assertEqual(got, MM.ManagerPeer(name="repo-04", address="repo-04", uds="uds:" + SOCKET,
                                             session_id="mgr-sid"))

    def test_no_claude_ancestor(self):
        plant(os.getpid())
        self.ancestor.return_value = None
        self.assertIsNone(MM.manager_peer())

    def test_missing_or_corrupt_or_foreign_file(self):
        self.assertIsNone(MM.manager_peer())
        path = sessions_dir() / f"{os.getpid()}.json"
        for text in ("{not json", "[1, 2]", "", json.dumps({**plant(os.getpid()), "pid": os.getpid() + 1})):
            with self.subTest(text=text[:20]):
                path.write_text(text, encoding="utf-8")
                self.assertIsNone(MM.manager_peer())

    def test_proc_start_mismatch_is_a_stale_file(self):
        plant(os.getpid(), procStart=filetime(ME_STARTED - 10))
        self.assertIsNone(MM.manager_peer())
        plant(os.getpid(), procStart=filetime(ME_STARTED + 0.0004))  # inside the 1 ms tolerance
        self.assertIsNotNone(MM.manager_peer())

    def test_unknown_proc_start_falls_back_to_liveness(self):
        plant(os.getpid(), procStart="not-a-number")
        self.assertIsNotNone(MM.manager_peer())
        with patch.object(MM, "_PROCSTART_IS_FILETIME", False):  # non-Windows: never read
            plant(os.getpid(), procStart=filetime(ME_STARTED - 10))
            self.assertIsNotNone(MM.manager_peer())

    def test_no_socket_or_no_name(self):
        for missing in ("messagingSocketPath", "name"):
            with self.subTest(missing=missing):
                plant(os.getpid(), **{missing: None})
                self.assertIsNone(MM.manager_peer())
                plant(os.getpid(), **{missing: "  "})
                self.assertIsNone(MM.manager_peer())

    def test_a_live_namesake_makes_the_address_the_socket(self):
        plant(os.getpid())
        other = os.getppid()
        other_started = PI.started_at(other)
        if other_started is None:
            self.skipTest("parent's creation time unavailable")
        plant(other, name="REPO-04", procStart=filetime(other_started), messagingSocketPath="x")
        got = MM.manager_peer()
        self.assertEqual((got.name, got.address), ("repo-04", "uds:" + SOCKET))

    def test_dead_or_reused_namesakes_do_not_count(self):
        plant(os.getpid())
        plant(dead_pid(), messagingSocketPath="dead")
        other = os.getppid()
        if PI.started_at(other) is not None:
            # a live PID whose file is from an earlier process (PID reuse)
            plant(other, procStart=filetime(PI.started_at(other) - 60))
        (sessions_dir() / "junk.json").write_text("{", encoding="utf-8")
        self.assertEqual(MM.manager_peer().address, "repo-04")

    def test_never_raises(self):
        self.ancestor.side_effect = RuntimeError("boom")
        self.assertIsNone(MM.manager_peer())


class AncestorWalkTests(unittest.TestCase):
    def test_one_walk_shared_with_the_hook(self):
        self.assertIs(PI.claude_ancestor, H.claude_ancestor)
        self.assertIs(MM.claude_ancestor, H.claude_ancestor)
        parent = os.getppid()
        with patch.object(H, "_process_parent", side_effect=[(parent + 1, "uv.exe"), (5, "Claude.EXE")]):
            self.assertEqual(H.claude_ancestor(), parent + 1)
        with patch.object(H, "_process_parent", side_effect=[(parent + 1, "uv.exe"), None]):
            self.assertIsNone(H.claude_ancestor())
        # The hook keeps its behaviour: a claude ancestor that isn't alive is no host.
        with patch.object(H, "claude_ancestor", return_value=parent):
            self.assertEqual(H._host_identity({"_av_proc": lambda pid: (True, 12.0)}),
                             {"host_pid": parent, "host_started_at": 12.0})
            self.assertEqual(H._host_identity({"_av_proc": lambda pid: (False, 12.0)}), {})


class NoteTextTests(unittest.TestCase):
    def test_shape_and_strip(self):
        note = MM.note_text("forge", peer(name='Fix "the" bug\nnow', address="uds:" + SOCKET))
        self.assertTrue(note.startswith("<claude-squared-note>You are pair \"forge\"; your manager is "
                                        "session \"Fix 'the' bug now\"."), note)
        self.assertIn(f'SendMessage(to="uds:{SOCKET}")', note)
        self.assertIn('"[pair forge]"', note)
        for element in ("At most one message per turn", "changes the plan", "fire-and-forget",
                        "still ends your turn", "final reply still returns"):
            self.assertIn(element, note)
        self.assertTrue(note.endswith("</claude-squared-note>"))
        sent = MM.with_note("do X\n", note)
        self.assertEqual(sent, "do X\n\n\n" + note)
        self.assertEqual(T.strip_manager_note(sent), "do X")
        self.assertEqual(MM.with_note("do X", None), "do X")
        # Only a trailing block is the server's; the caller's own mention stays.
        quoted = "see <claude-squared-note>x</claude-squared-note> above, then go"
        self.assertEqual(T.strip_manager_note(quoted), quoted)
        self.assertEqual(T.strip_manager_note(quoted + "\n\n" + note), quoted)


class NoteDecisionTests(Base):
    def setUp(self):
        super().setUp()
        self.name = "mm-" + uuid.uuid4().hex[:8]
        self.cwd = Path(HOME.name) / "work"
        self.cwd.mkdir(exist_ok=True)
        R.add_pair(PairSpec(name=self.name, session_id=str(uuid.uuid4()), model="haiku", cwd=str(self.cwd)))
        self.peer = peer()
        self.stack.enter_context(patch.object(MM, "manager_peer", side_effect=lambda: self.peer))
        self.adapter = CL.ClaudeAdapter()
        self.stack.enter_context(patch.object(S, "_adapter_for", return_value=self.adapter))

    def key(self):
        return R.get_pair(self.name).manager_note_key

    def send(self, manager_note=True, compacted=False, fail=None, **overrides):
        spec = R.get_pair(self.name)
        result = SendResult(name=spec.name, response="ok", session_id=spec.session_id,
                            model_used="claude-haiku-4-5", cost_usd=0.0, duration_ms=1, compacted=compacted)
        send = Mock(return_value=result, side_effect=fail)
        kwargs = dict(override_model=None, override_effort=None, override_permission_mode=None)
        kwargs.update(overrides)
        runner = S._build_send_runner(self.name, "do X", hard_timeout_seconds=5,
                                      manager_note=manager_note, **kwargs)
        with patch.object(self.adapter, "send", send):
            if fail is None:
                runner(None)
            else:
                with self.assertRaises(type(fail)):
                    runner(None)
        return send.call_args.kwargs.get("note")

    def test_first_send_then_only_on_change(self):
        note = self.send()
        self.assertEqual(note, MM.note_text(self.name, self.peer))
        sid = R.get_pair(self.name).session_id
        self.assertEqual(self.key(), [sid, "mgr-sid", "repo-04"])
        self.assertIsNone(self.send())  # same manager, same session
        self.peer = peer(address="uds:" + SOCKET)  # a namesake appeared
        self.assertIsNotNone(self.send())
        self.peer = peer(address="uds:" + SOCKET, session_id="mgr-sid-2")  # manager ran /clear
        self.assertIsNotNone(self.send())
        self.assertIsNone(self.send())
        R.update_pair(self.name, session_id=str(uuid.uuid4()))  # fork/handoff/new session
        self.assertIsNotNone(self.send())
        self.assertIsNone(self.send())

    def test_key_survives_a_registry_round_trip_and_none_is_not_written(self):
        raw = json.loads(R.registry_path().read_text(encoding="utf-8"))
        self.assertNotIn("manager_note_key", raw["pairs"][self.name])
        self.send()
        raw = json.loads(R.registry_path().read_text(encoding="utf-8"))
        self.assertEqual(raw["pairs"][self.name]["manager_note_key"][1:], ["mgr-sid", "repo-04"])

    def test_one_shot_override_sends_carry_it(self):
        self.assertIsNotNone(self.send(override_effort="low"))
        self.assertIsNone(self.send(override_effort="low"))

    def test_unresolved_manager_failed_send_and_compacted_turn_store_nothing(self):
        self.peer = None
        self.assertIsNone(self.send())
        self.assertIsNone(self.key())
        self.peer = peer()
        self.assertIsNotNone(self.send(fail=CLIError("spawn failed")))
        self.assertIsNone(self.key())
        self.assertIsNotNone(self.send(compacted=True))  # auto-compacted in the same turn
        self.assertIsNone(self.key())
        self.assertIsNotNone(self.send())
        self.assertIsNotNone(self.key())
        self.assertIsNone(self.send(compacted=True))  # no note, but the history was compacted
        self.assertIsNone(self.key())
        self.assertIsNotNone(self.send())

    def test_never_without_the_flag_on_codex_or_when_off(self):
        self.assertIsNone(self.send(manager_note=False))  # blocking pair_send / steer fallback
        self.assertIsNone(self.key())
        codex = R.get_pair(self.name).model_copy(update={"backend": "codex", "model": "gpt-5.5"})
        self.assertEqual(MM.pending_note(codex), (None, None))
        with patch.object(S, "_adapter_for", return_value=Mock()):  # not a ClaudeAdapter
            with patch.object(MM, "pending_note", side_effect=AssertionError("not consulted")):
                runner = S._build_send_runner(self.name, "do X", hard_timeout_seconds=5, override_model=None,
                                              override_effort=None, override_permission_mode=None,
                                              manager_note=True)
                S._adapter_for.return_value.send.return_value = SendResult(
                    name=self.name, response="ok", session_id="s", model_used="m", duration_ms=1)
                runner(None)
        tool(S.pair_settings_set)(manager_messages=False)
        self.assertIs(ST.load_defaults().manager_messages, False)
        self.assertIsNone(self.send())
        self.assertIn("manager_messages = False", tool(S.pair_settings_get)())
        tool(S.pair_settings_set)(manager_messages=True)
        self.assertIsNotNone(self.send())

    def test_pair_clear_rewind_and_compact_reset_it(self):
        def told():
            self.send()
            self.assertIsNotNone(self.key())
        told()
        fake = Mock()
        fake.create.return_value = SimpleNamespace(session_id=str(uuid.uuid4()), instructions=None, notes=[])
        with patch.object(S, "_adapter_for", return_value=fake):
            tool(S.pair_clear)(self.name, archive_old=False)
        self.assertIsNone(self.key())

        told()
        jsonl = self.cwd / "rewind.jsonl"
        jsonl.write_text("".join(json.dumps(r) + "\n" for r in (
            {"type": "user", "message": {"role": "user", "content": "one"}},
            {"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": "a"}]}},
            {"type": "user", "message": {"role": "user", "content": "two"}})), encoding="utf-8")
        fake = Mock(transcript_path=Mock(return_value=jsonl))
        with patch.object(S, "_adapter_for", return_value=fake):
            tool(S.pair_rewind)(self.name, to_point=2, archive=False)
        self.assertIsNone(self.key())

        told()
        fake = Mock()
        fake.compact.return_value = CompactResult(name=self.name, session_id="s", pre_tokens=10,
                                                  post_tokens=5, duration_ms=1, trigger="manual")
        with patch.object(S, "_adapter_for", return_value=fake):
            S._build_compact_runner(self.name, None, compact_timeout_seconds=5)(None)
        self.assertIsNone(self.key())
        self.assertIsNotNone(self.send())

    def test_auto_compaction_seen_by_the_reader_resets_it(self):
        self.send()
        rt = RT.PairRuntime(R.get_pair(self.name), self.adapter)
        rt._on_event_for_log(json.dumps({"type": "system", "subtype": "compact_boundary",
                                         "compact_metadata": {"trigger": "auto", "pre_tokens": 9,
                                                              "post_tokens": 1}}))
        self.assertIsNone(self.key())
        self.assertIsNotNone(self.send())


class ToolWiringTests(Base):
    """Which tool calls ask the runner for the note at all."""

    def setUp(self):
        super().setUp()
        self.name = "mmw-" + uuid.uuid4().hex[:8]
        R.add_pair(PairSpec(name=self.name, session_id=str(uuid.uuid4()), model="haiku"))
        self.build = self.stack.enter_context(patch.object(S, "_build_send_runner", return_value=Mock()))
        self.stack.enter_context(patch.object(AT, "start_task", return_value=SimpleNamespace(task_id="t-1")))

    def flag(self):
        return self.build.call_args.kwargs.get("manager_note", False)

    def test_async_send_asks_steer_and_blocking_send_do_not(self):
        tool(S.pair_send_async)(self.name, "do X")
        self.assertTrue(self.flag())
        with patch.object(S.runtime_mod, "registry", return_value=SimpleNamespace(get_or_none=lambda n: None)):
            reply = tool(S.pair_send_async)(self.name, "follow-up", steer=True)
        self.assertIn("Not steered", reply)  # queued as a normal send ...
        self.assertFalse(self.flag())  # ... still no note
        with patch.object(AT, "wait_for_task", return_value=SimpleNamespace(status="stopped")):
            asyncio.run(tool(S.pair_send)(self.name, "do X"))
        self.assertFalse(self.flag())


class PreviewTests(Base):
    """The caller's text, never the note, wherever a send is previewed."""

    NOTE = MM.note_text("p", peer())

    def setUp(self):
        super().setUp()
        self.spec = PairSpec(name="mmp-" + uuid.uuid4().hex[:8], session_id=str(uuid.uuid4()), model="haiku")
        R.add_pair(self.spec)

    def test_warm_send_payload_has_it_log_line_does_not(self):
        rt = RT.PairRuntime(self.spec, CL.ClaudeAdapter())
        rt.proc = SimpleNamespace(stdin=io.BytesIO(), poll=lambda: None)
        finished = queue.Queue()

        def run():
            try:
                finished.put(rt.send("do X", timeout_seconds=5, task_id="send-1", note=self.NOTE))
            except Exception as exc:
                finished.put(exc)
        with patch.object(RT._async_tasks, "mark_task_executing"):
            thread = threading.Thread(target=run)
            thread.start()
            deadline = time.monotonic() + 3
            while not (rt._current_scope and rt._current_scope.input_sent) and time.monotonic() < deadline:
                time.sleep(.01)
            self.assertIsNotNone(rt._current_scope)
            for ev in ({"type": "system", "subtype": "compact_boundary", "compact_metadata": {"trigger": "auto"}},
                       {"type": "result", "subtype": "success", "result": "ok", "duration_ms": 1,
                        "total_cost_usd": 0.0}):
                raw = json.dumps(ev)
                if rt._on_event_for_log(raw) is not False:
                    rt._stdout_q.put(raw)
            thread.join(3)
        self.assertFalse(thread.is_alive())
        out = finished.get_nowait()
        self.assertIsInstance(out, dict)
        self.assertTrue(out["_compacted"])
        frame = json.loads(rt.proc.stdin.getvalue().splitlines()[-1])
        self.assertEqual(frame["message"]["content"], "do X\n\n" + self.NOTE)
        sends = [l for l in rt.main_log_path.read_text(encoding="utf-8").splitlines() if "[send " in l]
        self.assertEqual(len(sends), 1)
        self.assertTrue(sends[0].endswith("[send send-1] do X"), sends)

    def test_one_shot_prompt_has_it_log_line_does_not(self):
        adapter = CL.ClaudeAdapter()
        seen = {}

        def run_print(args, **kwargs):
            seen["prompt"] = args[args.index("-p") + 1]
            kwargs["on_started"](datetime.now())
            return {"type": "result", "result": "ok"}
        result = SendResult(name=self.spec.name, response="ok", session_id="s", model_used="m", duration_ms=1)
        with patch.object(adapter, "session_exists", return_value=True), \
                patch.object(adapter, "_spawn_env", return_value={}), \
                patch.object(adapter, "_run_print", side_effect=run_print), \
                patch.object(adapter, "_build_send_result", return_value=result), \
                patch.object(RT, "_REGISTRY", None), \
                patch.object(AT, "mark_task_executing"), \
                patch.object(CL, "session_cost_baseline", return_value=None):
            adapter.send(self.spec, "do X", effort="low", task_id="send-2", note=self.NOTE)
        self.assertEqual(seen["prompt"], "do X\n\n" + self.NOTE)
        log = (R.logs_dir() / self.spec.name / "main.log").read_text(encoding="utf-8")
        self.assertIn("[send send-2] do X", log)
        self.assertNotIn("claude-squared-note", log)

    def test_rewind_points_and_transcript_strip_it(self):
        path = Path(HOME.name) / "preview.jsonl"
        rows = [
            {"type": "user", "message": {"role": "user", "content": "do X\n\n" + self.NOTE}},
            {"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": "ok"}]}},
            {"type": "user", "message": {"role": "user", "content": [{"type": "text", "text": "do Y\n\n" + self.NOTE}]}},
        ]
        path.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
        self.assertEqual([p["preview"] for p in T.list_user_turn_points(path)], ["do X", "do Y"])
        self.assertEqual([t["content"] for t in T.tail_turns(path) if t["role"] == "user"], ["do X", "do Y"])
        fake = Mock(transcript_path=Mock(return_value=path))
        with patch.object(S, "_adapter_for", return_value=fake):
            listing = tool(S.pair_rewind_points)(self.spec.name)
        self.assertIn('"do X"', listing)
        self.assertNotIn("claude-squared-note", listing)


class PeerWakeStalenessTests(Base):
    """Regression: an idle pair woken by a peer message (its own CLI starts a
    turn) must not read as a foreign write at the next send — a respawn would
    tree-kill the pair's background work."""

    def test_peer_message_wake_keeps_the_runtime(self):
        spec = PairSpec(name="mmw-" + uuid.uuid4().hex[:8], session_id=str(uuid.uuid4()), model="haiku",
                        cwd=str(Path(HOME.name) / "work"))
        R.add_pair(spec)
        rt = RT.PairRuntime(spec, CL.ClaudeAdapter())
        path = rt._jsonl_path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"type": "user", "uuid": "u1", "message": {"content": "hi"}}) + "\n",
                        encoding="utf-8")
        rt._mark_jsonl_seen()  # the previous send's result
        time.sleep(0.05)  # past the mtime epsilon
        peer_text = ('Another Claude session sent a message:\n<cross-session-message from="uds:' + SOCKET
                     + '" from-name="x">hi</cross-session-message>')
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps({"type": "user", "uuid": "u2", "parentUuid": "u1", "origin": {"kind": "peer"},
                                "message": {"role": "user", "content": peer_text}}) + "\n")
        # Before the reader sees the turn on stdout, the CLI's peer row alone
        # reads as a foreign write, as a task-notification wake's row does:
        # the send path waits out a wake the reader knows of, not this window.
        self.assertTrue(rt.is_stale())
        # The self-woken turn as the reader sees it on stdout.
        rt._on_event_for_log(json.dumps({"type": "user", "message": {"role": "user", "content": peer_text}}))
        self.assertIsNotNone(rt._implicit_scope)
        self.assertFalse(rt.is_stale())  # guarded while the turn runs
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps({"type": "assistant", "uuid": "a2", "parentUuid": "u2",
                                "message": {"role": "assistant", "content": [{"type": "text", "text": "noted"}]}})
                    + "\n")
        rt._on_event_for_log(json.dumps({"type": "assistant", "message": {
            "role": "assistant", "content": [{"type": "text", "text": "noted"}]}}))
        rt._on_event_for_log(json.dumps({"type": "result", "subtype": "success", "result": "noted",
                                         "duration_ms": 5, "total_cost_usd": 0.0}))
        self.assertIsNone(rt._implicit_scope)
        self.assertFalse(rt.is_stale())  # the turn's close took the rows as our own


if __name__ == "__main__":
    unittest.main()
