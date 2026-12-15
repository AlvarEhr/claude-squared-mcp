"""Real stdio MCP server with test-only Codex processes."""
import os
from pathlib import Path
import subprocess
import sys

FAKE = Path(__file__).with_name("fake_codex_appserver.py")


class FakeProcess:
    def __init__(self, config, **kwargs):
        self.proc = subprocess.Popen([sys.executable, "-u", str(FAKE)], cwd=config.cwd,
                                     env=dict(os.environ, FAKE_MODE=config.options["permissions"],
                                              FAKE_BASE=":" + config.plan.kind),
                                     stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)

    def close(self):
        if self.proc.poll() is None:
            self.proc.kill()
        self.proc.wait(5)
        for pipe in (self.proc.stdout, self.proc.stdin, self.proc.stderr):
            pipe.close()


if __name__ == "__main__":
    if not os.environ.get("CLAUDE_HOME") or not os.environ.get("CODEX_HOME"):
        raise SystemExit("Private test homes required")
    from filelock import FileLock
    from claude_squared import codex_appserver, server
    from claude_squared.adapters import codex
    from claude_squared.models import SendResult

    def exec_send(self, spec, message, **kwargs):
        # The exec side must acquire the very same exclusive writer.
        with FileLock(str(codex.rollout_path_for(spec.session_id)) + ".writer", timeout=0):
            return SendResult(name=spec.name, session_id=spec.session_id, model_used=spec.model,
                              response="exec " + message, duration_ms=1, backend="codex")

    codex_appserver.AppServerProcess = FakeProcess
    codex.CodexAdapter.send = exec_send
    codex.profile_support = lambda *a, **kw: True
    codex.codex_executable = lambda: sys.executable  # never discover a live CLI
    server.mcp.run(show_banner=False)
