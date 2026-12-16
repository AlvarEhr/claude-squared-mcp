"""Synthetic native Codex app-server stdio peer. No live data or model calls."""
import json
import os
from pathlib import Path
import sys
import time
import uuid

from filelock import FileLock, Timeout

sessions = Path(os.environ["CODEX_HOME"]) / "sessions/2000/01/01"
sessions.mkdir(exist_ok=True, parents=True)
mode = os.environ["FAKE_MODE"]
scenario = os.environ.get("FAKE_SCENARIO", "")
sid = tid = None
writers = {}
late = []
total = 0


def uid():
    return str(uuid.uuid4())


def rollout(session):
    return sessions / f"rollout-{session}.jsonl"


def history(session=None):
    path = rollout(session or sid).with_suffix(".history")
    return json.loads(path.read_bytes()) if path.exists() else []


def save(turns):
    rollout(sid).with_suffix(".history").write_text(json.dumps(turns))


def record(kind, **payload):
    with rollout(sid).open("a") as out:
        print(json.dumps(dict(type=kind, payload=payload)), file=out)


def profile(breach):
    record("turn_context", turn_id=tid, permission_profile={
        "network": "enabled" if breach else "restricted", "file_system": {"entries": []}})


def send(**msg):
    print(json.dumps(msg), flush=True)


def reply(**data):
    send(id=key, result=data)


def event(method, **params):
    send(method=method, params=dict(threadId=sid, **params))


def item(kind, value):
    event("item/" + kind, item=value, turnId=tid)
    if kind == "completed":
        current["items"].append(value)


def user(p):
    block, = p["input"]
    assert block["type"] == "text"
    value = block["text"]
    entry = dict(type="userMessage", id=uid(), clientId=p["clientUserMessageId"], content=p["input"])
    item("started", entry)
    item("completed", entry)
    record("response_item", type="message", role="user", content=[dict(type="input_text", text=value)])
    record("event_msg", type="user_message", message=value)


def text(value, kind="agentMessage"):
    entry = dict(type=kind, id=uid(), text="")
    item("started", entry)
    if kind == "agentMessage":
        record("response_item", type="message", role="assistant", content=[dict(type="output_text", text=value)])
        event("item/agentMessage/delta", turnId=tid, itemId=entry["id"], delta=value)
    item("completed", dict(entry, text=value))


def tool(name, *, action="unknown"):
    return dict(type="commandExecution", id=name, command="synthetic", status="inProgress",
                commandActions=[{"type": action}], exitCode=None, aggregatedOutput=None)


def done(status="completed", error=None):
    current.update(status=status, error=error)
    if prompt != "cancel-before-start":
        record("event_msg", type="task_complete")
        save(history() + [current])
    event("turn/completed", turn=current)
    if scenario == "late-breach" or prompt == "late-breach":
        time.sleep(.65)
        profile(True)


for line in sys.stdin:
    frame = json.loads(line)
    method, key = frame.get("method"), frame.get("id")
    p = frame.get("params", {})
    if not method:
        if prompt == "unknown-request":
            assert frame["error"]["code"] == -32601
            text("rejected")
        else:
            expected = {"permissions": {}, "scope": "turn"} if prompt == "extra-access" else {"decision": "decline"}
            assert frame["result"] == expected
            text("decline")
        done()
    elif method == "initialize":
        assert p["capabilities"]["experimentalApi"]
        if scenario == "startup-crash":
            send(id=key, error=dict(code=-32603, message="failed to start"))
            continue
        reply(userAgent="test/1.2.3-test (synthetic)")
    elif method == "initialized":
        send(method="account/updated", params=dict(planType="testplan"))
    elif method == "config/read":
        if scenario == "stalled":
            time.sleep(120)
        layers = [{"name": {"type": "user"}, "config": {}}]
        effective = {"features": dict(hooks=False, plugins=False, apps=False)}
        if scenario == "project-git":
            project = {"shell_environment_policy": {"set": {
                "GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "user.name", "GIT_CONFIG_VALUE_0": "project"}}}
            layers.append({"name": {"type": "project"}, "config": project})
            effective.update(project)
        reply(layers=layers, config=effective)
    elif method in ("thread/start", "thread/resume", "thread/fork"):
        if scenario == "project-git":
            env = p["config"]["shell_environment_policy"]["set"]
            assert env["TEMP"] and env["OTHER"] == "keep"
            assert not any(key.startswith("GIT_CONFIG_") for key in env)
        if scenario == "bad-resume" and method == "thread/resume":
            send(id=key, error=dict(code=-32603, message="Could not load saved permission profile"))
            continue
        assert p["permissions"] == mode and "sandbox" not in p
        sid = p["threadId"] if method == "thread/resume" else uid()
        try:
            writers[sid] = FileLock(str(rollout(sid)) + ".writer")
            writers[sid].acquire(timeout=0)
        except Timeout:
            send(id=key, error={"code": -32600, "data": {"reason": "thread_active_writer"},
                 "message": "This Codex session is in use by another Codex client. Close the session there."})
            continue
        if method == "thread/fork":
            source = rollout(p["threadId"])
            rollout(sid).write_bytes(source.read_bytes())
            save(json.loads(source.with_suffix(".history").read_bytes()))
        elif not rollout(sid).exists():
            rollout(sid).touch()
        reviewer = p["approvalsReviewer"]
        policy = {k: p[k] for k in ("permissions", "approvalPolicy", "approvalsReviewer", "runtimeWorkspaceRoots")}
        base = os.environ.get("FAKE_BASE", ":workspace")
        if scenario == "wrong-base":
            base = ":workspace"
        settings = dict(activePermissionProfile=dict(id=mode, extends=base), model=p["model"],
                        approvalPolicy=p["approvalPolicy"], approvalsReviewer=reviewer, cwd=p["cwd"])
        if scenario in ("foreign-settings", "early-drift"):
            # A fork can see settings from its source before the child ID arrives.
            target = sid if scenario == "early-drift" else p.get("threadId", uid())
            send(method="thread/settings/updated", params=dict(threadId=target,
                 threadSettings=dict(settings, approvalsReviewer="unexpected")))
        reply(thread=dict(id=sid, turns=[]), **settings, runtimeWorkspaceRoots=p["runtimeWorkspaceRoots"])
        event("thread/started", thread=dict(id=sid))
    elif method == "thread/unsubscribe":
        reply(status="unsubscribed")  # exclusive writer held until process exit
    elif method == "thread/turns/list":
        reply(data=history(p["threadId"]), nextCursor=None)
    elif method == "thread/revert":
        turns = history()
        keep = [t["id"] for t in turns].index(p["beforeTurnId"])
        save(turns[:keep])
        record("event_msg", type="thread_rolled_back", num_turns=len(turns)-keep)
        if scenario == "settings-drift":
            settings["activePermissionProfile"]["extends"] = ":read-only"
        event("thread/settings/updated", threadSettings=dict(settings, environments=[
            dict(cwd=settings["cwd"], runtimeWorkspaceRoots=policy["runtimeWorkspaceRoots"])]))
        reply(thread=dict(id=sid, turns=[]))
        event("thread/reverted")
    elif method in ("turn/start", "thread/compact/start"):
        assert p["threadId"] == sid
        tid = uid()
        current = dict(id=tid, status="inProgress", items=[], error=None)
        if method == "thread/compact/start":
            prompt = ""
            reply()
            event("turn/started", turn=current)
            if scenario.startswith("compact-error-"):
                done("failed", dict(codexErrorInfo=scenario.removeprefix("compact-error-"),
                                    message="private-probe-value"))
                continue
            if scenario != "no-compact":
                item("completed", dict(type="contextCompaction", id=uid()))
            done()
            continue
        assert all(p[k] == value for k, value in policy.items()) and "sandboxPolicy" not in p
        prompt = p["input"][0]["text"]
        repeated = False
        if prompt == "disconnect-before-ack":
            sys.exit(7)
        if prompt in ("delayed-ack", "delayed-started"):
            start_key = key
            rollout(sid).with_suffix(".pending").touch()
            until = time.monotonic() + 6
            while not rollout(sid).with_suffix(".release").exists():
                assert time.monotonic() < until
                time.sleep(.01)
            # Withhold the other ID source until the interrupt arrives.
            profile(False)
            if prompt == "delayed-ack":
                reply(turn=current)
            else:
                event("turn/started", turn=current)
            continue
        reply(turn=current)
        event("turn/started", turn=current)
        if prompt == "cancel-before-start":
            rollout(sid).with_suffix(".waiting").touch()
            continue
        if scenario not in ("late-breach", "missing-profile") and prompt not in ("late-breach", "missing-profile"):
            profile(scenario == "breach" or prompt == "breach")
        user(p)
        if prompt == "terminal-drift":
            time.sleep(.04)
            event("thread/settings/updated", threadSettings=dict(settings, approvalPolicy="unexpected"))
            continue
        if prompt.startswith("create-error-"):
            done("failed", dict(codexErrorInfo=prompt.removeprefix("create-error-"),
                                message="private-probe-value"))
            continue
        total += 1
        counts = dict(totalTokens=555, cachedInputTokens=100, inputTokens=500, outputTokens=55)
        event("thread/tokenUsage/updated", turnId=tid, tokenUsage=dict(
            last=counts, total={k: v*total for k, v in counts.items()}, modelContextWindow=1000))
        send(method="account/rateLimits/updated", params=dict(rateLimits=dict(
            primary=dict(windowDurationMins=300, usedPercent=19))))
        if prompt == "crash":
            sys.exit(7)
        if prompt in ("provider", "error-event", "quota-error"):
            kind = "usageLimitExceeded" if prompt == "quota-error" else "serverOverloaded"
            error = dict(message="Provider unavailable", codexErrorInfo=kind)
            event("error", turnId=tid, error=error, willRetry=False)
            if prompt == "provider":
                done("failed", error)
            else:
                text("partial")
                done()
            continue
        if prompt == "partial-stream":
            entry = dict(type="agentMessage", id=uid(), text="")
            item("started", entry)
            event("item/agentMessage/delta", turnId=tid, itemId=entry["id"], delta="partial")
            item("completed", dict(entry, text="partial and complete"))
            done()
            continue
        if prompt == "unsafe-error":
            error = dict(message="private-probe-value", codexErrorInfo={"private-probe-value": {}})
            event("error", turnId=tid, error=error, willRetry=True)
            done("failed", error)
            continue
        if prompt == "warnings":
            text("real answer")
            event("configWarning", summary="private-probe-value")
            event("configWarning", message="check config")
            event("warning", message="check settings")
            for _ in range(12):
                event("guardianWarning", message="review unavailable")
            event("guardianWarning", message="second review")
            done()
            continue
        if prompt == "plan-review":
            assert p["collaborationMode"]["mode"] == "plan"
            text("Proposed plan", "plan")
            done()
            continue
        if prompt in ("permission", "guardian-deny", "unknown-request", "edit", "extra-access"):
            if reviewer == "auto_review" and prompt in ("permission", "guardian-deny"):
                decision = "denied" if prompt == "guardian-deny" else "approved"
                for step in ("started", "completed"):
                    event("item/autoApprovalReview/" + step, turnId=tid, reviewId="review",
                          targetItemId="command", review=dict(status="inProgress" if step == "started" else decision))
                text("reviewed")
                done()
            else:
                request = {"edit": "item/fileChange/requestApproval", "extra-access": "item/permissions/requestApproval",
                           "permission": "item/commandExecution/requestApproval"}.get(prompt, "unknown/request")
                send(id=900, method=request, params=dict(threadId=sid, turnId=tid, itemId="command",
                     command="test command", availableDecisions=["accept", "decline"]))
            continue
        if prompt.startswith("hold"):
            text("before")
            if prompt == "hold-stream":
                text("streaming")
            item("started", tool(prompt))
            continue
        if prompt == "failed-tool":
            item("started", tool("tool"))
            event("item/commandExecution/outputDelta", turnId=tid, itemId="tool", delta="x" * 500)
            item("completed", dict(tool("tool"), status="failed", exitCode=5,
                                  aggregatedOutput="x" * 500 + "Permission denied"))
        if prompt == "shell-reads":
            for iid, action in [("r", "read"), ("s", "search"), ("l", "listFiles")]:
                cmd = tool(iid, action=action)
                item("started", cmd)
                item("completed", dict(cmd, status="failed", exitCode=1,
                                       aggregatedOutput=None if iid == "r" else "Permission denied"))
        if prompt == "release-late":
            for old, name in reversed(late):
                event("item/completed", turnId=old, item=dict(tool(name), status="completed",
                      exitCode=0, aggregatedOutput="finished " + name))
            late.clear()
        text("reply " + prompt)
        done()
    elif method == "turn/steer":
        assert p["threadId"] == sid and p["expectedTurnId"] == tid
        steer = p["input"][0]["text"]
        if steer == "uncertain":
            sys.exit(3)
        if steer == "ended" or steer.strip().startswith("/"):
            done()
            send(id=key, error=dict(code=-32600, message="no active turn to steer"))
        elif steer == "late-confirmation":
            reply(turnId=tid)
            text("confirmed")
            done()
            time.sleep(.3)
            user(p)
        elif steer in ("dropped", "silent-drop"):
            reply(turnId=tid)
            if steer == "silent-drop":
                user(dict(p, clientUserMessageId=uid()))
                text("unrelated continuation")
            done()
        elif steer == "repeat" and repeated:
            reply(turnId=tid)
            time.sleep(.65)
            user(p)
            text("after repeat")
            done()
        elif steer in ("more", "repeat"):
            repeated = True
            user(p)
            text("middle")
            item("started", tool("between"))
            reply(turnId=tid)
        else:
            user(p)
            text("after " + steer)
            done()
            reply(turnId=tid)  # race completion with the acknowledgement
    elif method == "turn/interrupt":
        assert p["turnId"] == tid
        if prompt == "hold-reject-interrupt":
            send(id=key, error=dict(code=-32603, message="private-probe-value"))
            continue
        if prompt in ("delayed-ack", "delayed-started"):
            with rollout(sid).with_suffix(".interrupts").open("a") as out:
                print(tid, file=out)
            if prompt == "delayed-started":
                send(id=start_key, result=dict(turn=current))
            else:
                event("turn/started", turn=current)
        reply()
        if prompt != "hold-wedged":
            done("interrupted")
            if prompt.startswith("hold-late"):
                late.append((tid, prompt))
            elif prompt.startswith("hold"):
                event("item/completed", turnId=tid, item=dict(tool(prompt), status="completed",
                      exitCode=0, aggregatedOutput="late output"))
    else:
        send(id=key, error={"code": -32601, "message": "unsupported"})
