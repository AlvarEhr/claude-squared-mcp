"""A fake `agy acp` agent for offline tests, modelled on the probe logs
(agy 1.6.6). Behaviour is driven by directives in the prompt text:

  REPLY:<text>        stream <text> as agent chunks (default "ok")
  SLOW:<seconds>      wait before replying; a steer mid-wait ends this prompt
                      with end_turn ~50 ms later (as probed) and continues
  PERM:<json toolCall> ask session/request_permission first; a deny ends the
                      turn at once, an allow completes the tool call
  HANG                never answer until session/cancel
  NOSETTLE            ignore session/cancel for this prompt
  IMAGE               write a PNG into $FAKE_BRAIN/<sessionId>/
  USAGE:<n>           send usage_update used=<n>
  CRASH               exit at once
  DRIFT               send a current_mode_update with another mode
Prompts that start with "/compact" report usage 100. Env: FAKE_AGY_VERSION,
FAKE_AGY_LOG (a JSONL file of every frame received), FAKE_AGY_CLOSE (error:
session/close fails; hang: it is never answered).
"""
import json
import os
import struct
import sys
import threading
import time
import uuid
import zlib

LOCK = threading.Lock()
VERSION = os.environ.get("FAKE_AGY_VERSION", "0.0.0-fake")
SANDBOX = "--sandbox" in sys.argv
state = {"perm_open": None, "outstanding": {}, "next_req": 0, "steer_event": threading.Event(),
         "config": {}}


def send(frame):
    frame["jsonrpc"] = "2.0"
    with LOCK:
        sys.stdout.write(json.dumps(frame) + "\n")
        sys.stdout.flush()


def update(sid, body):
    send({"method": "session/update", "params": {"sessionId": sid, "update": body}})


def log(frame):
    path = os.environ.get("FAKE_AGY_LOG")
    if path:
        with LOCK, open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps(frame) + "\n")


def png():
    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xffffffff)
    raw = zlib.compress(b"\x00\xff\x00\x00")
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", raw) + chunk(b"IEND", b""))


def config_options():
    c = state["config"]
    return [{"id": k, "currentValue": c.get(k, d)} for k, d in
            (("model", "gemini-4-neon"), ("thought_level", "high"), ("mode", "default"))]


def finish(rid, reason):
    entry = state["outstanding"].pop(rid, None)
    if entry is None or entry["done"]:
        return
    entry["done"] = True
    send({"id": rid, "result": {"stopReason": reason, "usage": {"inputTokens": 10, "outputTokens": 2,
                                                                 "totalTokens": 12}}})


def run_prompt(rid, sid, text):
    entry = state["outstanding"][rid]
    if "CRASH" in text:
        os._exit(3)
    if "DRIFT" in text:
        update(sid, {"sessionUpdate": "current_mode_update", "currentModeId": "auto"})
    # agy repeats matching config notifications after a prompt.
    update(sid, {"sessionUpdate": "config_option_update", "configOptions": config_options()})
    if text.startswith("/compact"):
        update(sid, {"sessionUpdate": "usage_update", "used": 100, "size": 1048576})
        update(sid, {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "compacted"}})
        finish(rid, "end_turn")
        return
    for token in text.split():
        if token.startswith("USAGE:"):
            update(sid, {"sessionUpdate": "usage_update", "used": int(token[6:]), "size": 1048576})
    if "PERM:" in text:
        call = json.loads(text.split("PERM:", 1)[1].split("\n")[0])
        call.setdefault("toolCallId", "call_" + uuid.uuid4().hex[:8])
        update(sid, {"sessionUpdate": "tool_call", **call, "status": "pending"})
        state["next_req"] += 1
        req = str(state["next_req"])
        answered = threading.Event()
        state["perm_open"] = {"id": req, "event": answered, "answer": None, "prompt": rid}
        send({"id": req, "method": "session/request_permission", "params": {
            "sessionId": sid, "toolCall": call,
            "options": [{"optionId": "allow", "kind": "allow_once"}, {"optionId": "deny", "kind": "reject_once"}]}})
        while not answered.wait(.01):
            if entry["done"]:
                return
        answer = state["perm_open"]["answer"]
        state["perm_open"] = None
        if answer != "allow":
            update(sid, {"sessionUpdate": "tool_call_update", "toolCallId": call["toolCallId"], "status": "failed"})
            finish(rid, "end_turn")
            return
        update(sid, {"sessionUpdate": "tool_call_update", "toolCallId": call["toolCallId"], "status": "completed",
                     "rawOutput": {"output": "done", "exit_code": 0}})
    if "HANG" in text:
        while not entry["done"]:
            time.sleep(.01)
        return
    for token in text.split():
        if token.startswith("SLOW:"):
            end = time.monotonic() + float(token[5:])
            while time.monotonic() < end and not entry["done"]:
                if entry.get("steered"):
                    time.sleep(.05)
                    finish(rid, "end_turn")
                    return
                time.sleep(.01)
    if entry["done"]:
        return
    if "IMAGE" in text:
        folder = os.path.join(os.environ["FAKE_BRAIN"], sid)
        os.makedirs(folder, exist_ok=True)
        with open(os.path.join(folder, f"pic_{int(time.time() * 1000)}.png"), "wb") as f:
            f.write(png())
    reply = "ok"
    if "REPLY:" in text:
        reply = text.split("REPLY:", 1)[1].split("\n")[0].strip()
    if "[claude-squared]" in text:
        reply = "PREAMBLE " + reply
    for piece in (reply[: len(reply) // 2], reply[len(reply) // 2:]):
        update(sid, {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": piece}})
    finish(rid, "end_turn")


def main():
    for raw in sys.stdin:
        try:
            frame = json.loads(raw)
        except ValueError:
            continue
        log(frame)
        method, params, rid = frame.get("method"), frame.get("params") or {}, frame.get("id")
        if method is None:
            pending = state["perm_open"]
            if pending and rid == pending["id"]:
                pending["answer"] = ((frame.get("result") or {}).get("outcome") or {}).get("optionId")
                pending["event"].set()
            continue
        if method == "initialize":
            send({"id": rid, "result": {"protocolVersion": 1, "agentInfo": {"name": "fake", "version": VERSION}}})
        elif method == "session/new":
            send({"id": rid, "result": {"sessionId": str(uuid.uuid4()), "configOptions": config_options()}})
        elif method == "session/close" and os.environ.get("FAKE_AGY_CLOSE") == "error":
            send({"id": rid, "error": {"code": -32603, "message": "close failed"}})
        elif method == "session/close" and os.environ.get("FAKE_AGY_CLOSE") == "hang":
            pass
        elif method in ("session/resume", "session/close"):
            send({"id": rid, "result": {}})
        elif method == "session/fork":
            send({"id": rid, "result": {"sessionId": str(uuid.uuid4())}})
        elif method == "session/set_config_option":
            state["config"][params["configId"]] = params["value"]
            send({"id": rid, "result": {"configOptions": config_options()}})
        elif method == "session/cancel":
            for key, entry in list(state["outstanding"].items()):
                if not entry.get("nosettle"):
                    finish(key, "cancelled")
        elif method == "session/prompt":
            text = "".join(b.get("text", "") for b in params.get("prompt") or [])
            if state["perm_open"] is not None:
                send({"id": rid, "error": {"code": -32603, "message": "Can't add this prompt to session x: the "
                      "running prompt is waiting for a permission or question answer; answer it or send "
                      "session/cancel, then send this prompt again"}})
                continue
            for entry in state["outstanding"].values():
                entry["steered"] = True
            state["outstanding"][rid] = {"done": False, "nosettle": "NOSETTLE" in text}
            threading.Thread(target=run_prompt, args=(rid, params["sessionId"], text), daemon=True).start()
        else:
            send({"id": rid, "error": {"code": -32601, "message": "Method not found"}})


if __name__ == "__main__":
    main()
