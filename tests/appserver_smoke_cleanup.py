"""Best-effort cleanup for the Windows app-server live checks."""
from contextlib import contextmanager
from pathlib import Path
import shutil
import tempfile
import time


@contextmanager
def probe_directory(base, prefix):
    root = Path(tempfile.mkdtemp(dir=base, prefix=prefix))
    try:
        yield root
    finally:
        # Windows can hold the working directory briefly after process exit.
        for delay in (0, .1, .2, .4, .8, 1):
            time.sleep(delay)
            try:
                shutil.rmtree(root)
                break
            except OSError as exc:
                if isinstance(exc, FileNotFoundError) and not root.exists():
                    break
                reason = str(exc)
        else:
            print(f"WARN leftover probe directory {root} ({reason})", flush=True)


def remove_probe_threads(probes):
    # Codex refuses permanent deletion of a parent with a surviving fork.
    # The harness remembers each source before creating its children.
    for spec in reversed(probes.values()):
        remove_probe_thread(spec)


def remove_probe_thread(spec):
    # Import only after the harness has selected its private CLAUDE_HOME.
    from claude_squared import codex_appserver_writer, registry, server
    from claude_squared.adapters import codex

    sid = spec.session_id
    try:
        with server._with_pair_lock(spec.name, timeout_s=6):
            if any(p.session_id == sid for p in registry.load().pairs.values()):
                print(f"WARN retained registered probe thread {sid}", flush=True)
                return
            # Also check old thread IDs from before pair_clear. Forget only
            # retires the writer for the pair's current ID.
            codex_appserver_writer.handover(spec)
            codex.delete_thread(sid)
    except Exception as exc:
        print(f"WARN retained probe thread {sid} ({type(exc).__name__}: {exc})", flush=True)
