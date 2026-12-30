"""Guarded collection of images agy writes into its own conversation folder.

agy's image generator saves files straight into
``~/.gemini/antigravity-cli/brain/<sessionId>/``; nothing image-shaped crosses
ACP. The runtime takes a bounded inventory of that folder at turn start and,
at turn end, copies the new or changed images into the pair's log folder
(``logs/<pair>/images/<task_id>/``), with the safeguards of DESIGN_agy.md §6b.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import os
from pathlib import Path
import re
import stat
import struct
import tempfile
import time

UUID_RE = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")
TASK_RE = re.compile(r"[A-Za-z0-9_-]{1,80}")

MAX_ENTRIES = 500
MAX_FILES = 20
MAX_TOTAL_BYTES = 100 * 1024 * 1024
MAX_FILE_BYTES = 25 * 1024 * 1024
MAX_PIXELS = 50_000_000
STABLE_WAIT = 0.5
DEADLINE_S = 10.0
READ_CHUNK = 1024 * 1024

_REPARSE = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
_OPEN_FLAGS = (os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
               | getattr(os, "O_NOINHERIT", 0) | getattr(os, "O_NONBLOCK", 0))
_IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".gif"}
_KINDS = {"png": "image/png", "jpg": "image/jpeg", "webp": "image/webp", "gif": "image/gif"}
_JPEG_SOF = {0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF}


@dataclass(frozen=True)
class Entry:
    name: str
    size: int
    mtime_ns: int
    file_id: tuple


@dataclass
class CollectResult:
    artifacts: list[dict] = field(default_factory=list)
    unattributed: list[dict] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


def _is_link(st: os.stat_result) -> bool:
    return stat.S_ISLNK(st.st_mode) or bool((getattr(st, "st_file_attributes", 0) or 0) & _REPARSE)


def _plain_file(st: os.stat_result) -> bool:
    return stat.S_ISREG(st.st_mode) and not _is_link(st) and st.st_nlink == 1


def _file_id(st: os.stat_result) -> tuple:
    return (st.st_dev, st.st_ino)


def _label(name: str) -> str:
    # Agent-chosen names never reach notes (they can surface in notices).
    return "a file"


def _sniff(head: bytes) -> str | None:
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if head.startswith(b"\xff\xd8\xff"):
        return "jpg"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "webp"
    if head[:6] in (b"GIF87a", b"GIF89a"):
        return "gif"
    return None


def _png(d: bytes) -> tuple[int, int]:
    if len(d) < 8 + 25 + 12 or d[12:16] != b"IHDR" or struct.unpack_from(">I", d, 8)[0] != 13:
        raise ValueError("PNG without a valid IHDR")
    w, h = struct.unpack_from(">II", d, 16)
    pos = 8
    while pos + 12 <= len(d):
        length = struct.unpack_from(">I", d, pos)[0]
        end = pos + 12 + length
        if length > 0x7FFFFFFF or end > len(d):
            raise ValueError("PNG chunk runs past the end of the file")
        if d[pos + 4:pos + 8] == b"IEND":
            if end != len(d):
                raise ValueError("PNG has data after IEND")
            return w, h
        pos = end
    raise ValueError("PNG without IEND")


def _jpeg(d: bytes) -> tuple[int, int]:
    if len(d) < 4 or d[-2:] != b"\xff\xd9":
        raise ValueError("JPEG without EOI")
    pos = 2
    while pos < len(d) - 1:
        if d[pos] != 0xFF:
            raise ValueError("JPEG marker expected")
        while pos < len(d) - 1 and d[pos + 1] == 0xFF:  # fill bytes
            pos += 1
        marker = d[pos + 1]
        if marker == 0x01 or 0xD0 <= marker <= 0xD8:
            pos += 2
            continue
        if marker in (0xD9, 0xDA):
            break
        if pos + 4 > len(d):
            break
        length = struct.unpack_from(">H", d, pos + 2)[0]
        if length < 2 or pos + 2 + length > len(d):
            raise ValueError("JPEG segment runs past the end of the file")
        if marker in _JPEG_SOF:
            if length < 7:
                raise ValueError("JPEG SOF too short")
            h, w = struct.unpack_from(">HH", d, pos + 5)
            return w, h
        pos += 2 + length
    raise ValueError("JPEG without a SOF marker")


def _webp(d: bytes) -> tuple[int, int]:
    if len(d) < 20 or struct.unpack_from("<I", d, 4)[0] + 8 != len(d):
        raise ValueError("WebP RIFF length doesn't match the file size")
    pos = 12
    while pos < len(d):
        if pos + 8 > len(d):
            raise ValueError("WebP chunk header truncated")
        size = struct.unpack_from("<I", d, pos + 4)[0]
        nxt = pos + 8 + size + (size & 1)
        if nxt > len(d):
            raise ValueError("WebP chunk runs past the end of the file")
        pos = nxt
    tag, size = d[12:16], struct.unpack_from("<I", d, 16)[0]
    if tag == b"VP8 " and size >= 10 and d[23:26] == b"\x9d\x01\x2a":
        w, h = struct.unpack_from("<HH", d, 26)
        return w & 0x3FFF, h & 0x3FFF
    if tag == b"VP8L" and size >= 5 and d[20] == 0x2F:
        b = struct.unpack_from("<I", d, 21)[0]
        return (b & 0x3FFF) + 1, ((b >> 14) & 0x3FFF) + 1
    if tag == b"VP8X" and size >= 10:
        return (int.from_bytes(d[24:27], "little") + 1, int.from_bytes(d[27:30], "little") + 1)
    raise ValueError("WebP without VP8/VP8L/VP8X dimensions")


def _gif(d: bytes) -> tuple[int, int]:
    if len(d) < 14 or d[-1] != 0x3B:
        raise ValueError("GIF without its trailer")
    return struct.unpack_from("<HH", d, 6)


_VALIDATORS = {"png": _png, "jpg": _jpeg, "webp": _webp, "gif": _gif}


def validate_image(data: bytes) -> tuple[str, int, int]:
    """(ext, width, height) for a complete PNG/JPEG/WebP/GIF; ValueError otherwise."""
    ext = _sniff(data[:16])
    if ext is None:
        raise ValueError("not a recognised image")
    w, h = _VALIDATORS[ext](data)
    if w <= 0 or h <= 0:
        raise ValueError("image has no dimensions")
    return ext, w, h


def _read_capped(fd: int, expected: int, cap: int, deadline: float) -> bytes | None:
    """The whole file from fd, or None if more than min(expected, cap) bytes
    arrive, fewer than expected arrive, or the deadline passes."""
    limit = min(expected, cap)
    buf = bytearray()
    while True:
        if time.monotonic() > deadline:
            return None
        chunk = os.read(fd, min(READ_CHUNK, limit + 1 - len(buf)))
        if not chunk:
            break
        buf += chunk
        if len(buf) > limit:
            return None
    return bytes(buf) if len(buf) == expected else None


class Collector:
    def __init__(self, brain_root: Path, session_id: str, dest_root: Path, pairs_root: Path):
        if not isinstance(session_id, str) or not UUID_RE.fullmatch(session_id):
            raise ValueError("session id is not a UUID")
        self.brain_root = Path(os.path.abspath(brain_root))
        self.session_dir = self.brain_root / session_id
        self.dest_root = Path(os.path.abspath(dest_root))
        self.pairs_root = Path(os.path.abspath(pairs_root))
        if not self.dest_root.is_relative_to(self.pairs_root):
            raise ValueError("dest_root must be inside pairs_root")

    # -- listing ---------------------------------------------------------
    def _folder_state(self) -> tuple[os.stat_result | None, str | None]:
        """(session folder lstat, problem). (None, None) if it doesn't exist."""
        for path, what in ((self.brain_root, "brain folder"), (self.session_dir, "conversation folder")):
            try:
                st = os.lstat(path)
            except FileNotFoundError:
                return None, None
            if _is_link(st):
                return None, f"{what} is a symlink or reparse point; nothing collected"
            if not stat.S_ISDIR(st.st_mode):
                return None, f"{what} is not a directory; nothing collected"
        return st, None

    def _list(self) -> tuple[dict[str, os.stat_result], bool]:
        """Top-level non-directory entries (lstat), and whether the cap was hit."""
        out: dict[str, os.stat_result] = {}
        read = 0
        with os.scandir(self.session_dir) as it:
            for de in it:
                read += 1
                if read > MAX_ENTRIES:
                    return out, True
                try:
                    st = os.lstat(de.path)
                except OSError:
                    continue
                if not stat.S_ISDIR(st.st_mode) or _is_link(st):
                    out[de.name] = st
        return out, False

    def snapshot(self) -> dict[str, Entry]:
        try:
            if self._folder_state()[0] is None:
                return {}
            listing, _ = self._list()
        except OSError:
            return {}
        return {n: Entry(n, s.st_size, s.st_mtime_ns, _file_id(s)) for n, s in listing.items()}

    # -- collection ------------------------------------------------------
    def collect(self, before: dict[str, Entry], task_id: str, *, attributed: bool = True,
                deadline_s: float = DEADLINE_S) -> CollectResult:
        if not isinstance(task_id, str) or not TASK_RE.fullmatch(task_id):
            raise ValueError("task id must match [A-Za-z0-9_-]{1,80}")
        res = CollectResult()
        run = _Run(self, res, task_id, attributed, time.monotonic() + deadline_s)
        try:
            run.go(before or {})
        except Exception as e:  # a bad file must never fail the turn
            res.notes.append(f"collection stopped: {type(e).__name__}: {e}")
        finally:
            run.close()
        return res


class _Run:
    """One collect call: its open handles, budget and destination state."""

    def __init__(self, c: Collector, res: CollectResult, task_id: str, attributed: bool, deadline: float):
        self.c, self.res, self.task_id, self.attributed, self.deadline = c, res, task_id, attributed, deadline
        self.opened: list[tuple[str, int, os.stat_result]] = []
        self.dest: Path | None = None
        self.shas: set[str] = set()
        self.next_n = 1
        self.total = 0

    def note(self, text: str) -> None:
        self.res.notes.append(text)

    def close(self) -> None:
        for _, fd, _ in self.opened:
            try:
                os.close(fd)
            except OSError:
                pass
        self.opened.clear()

    def out_of_time(self) -> bool:
        return time.monotonic() > self.deadline

    def go(self, before: dict[str, Entry]) -> None:
        c = self.c
        folder, problem = c._folder_state()
        if problem:
            self.note(problem)
        if folder is None:
            return
        listing, capped = c._list()
        if capped:
            self.note(f"listing limit reached: only the first {MAX_ENTRIES} entries were read")
        after, problem = c._folder_state()
        if problem or after is None or _file_id(after) != _file_id(folder):
            self.note(problem or "conversation folder changed during listing; nothing collected")
            return

        def changed(name: str, st: os.stat_result) -> bool:
            old = before.get(name)
            return old is None or (old.size, old.mtime_ns, old.file_id) != (st.st_size, st.st_mtime_ns, _file_id(st))

        candidates = sorted(((n, s) for n, s in listing.items() if changed(n, s)),
                            key=lambda ns: (ns[1].st_mtime_ns, ns[0]))
        for i, (name, st) in enumerate(candidates):
            if self.out_of_time():
                self.note("time limit reached; remaining files skipped")
                return
            if len(self.opened) >= MAX_FILES:
                self.note(f"file limit reached (at most {MAX_FILES}): "
                          f"{len(candidates) - i} more changed file(s) not examined")
                break
            self._open(name, st)
        if not self.opened:
            return
        if time.monotonic() + STABLE_WAIT > self.deadline:
            self.note("time limit reached before the stability check; nothing collected")
            return
        time.sleep(STABLE_WAIT)
        for i, (name, fd, st1) in enumerate(self.opened):
            if self.out_of_time():
                self.note(f"time limit reached; {len(self.opened) - i} file(s) skipped")
                return
            if not self._take(name, fd, st1):
                return

    def _open(self, name: str, st: os.stat_result) -> None:
        """Open one candidate if it's a plain, image-shaped file; non-images
        are dropped silently, anything suspicious with a note."""
        label = _label(name)
        if not _plain_file(st):
            why = "has other hard links" if stat.S_ISREG(st.st_mode) and not _is_link(st) else "not a regular file"
            self.note(f"skipped {label}: {why}")
            return
        try:
            fd = os.open(self.c.session_dir / name, _OPEN_FLAGS)
        except OSError as e:
            self.note(f"skipped {label}: could not open ({type(e).__name__})")
            return
        keep = False
        try:
            fs = os.fstat(fd)
            if not _plain_file(fs) or _file_id(fs) != _file_id(st):
                self.note(f"skipped {label}: changed while being opened")
                return
            head = os.read(fd, 16)
            os.lseek(fd, 0, os.SEEK_SET)
            if _sniff(head) is None:
                if os.path.splitext(name)[1].lower() in _IMAGE_EXTS:
                    self.note(f"skipped {label}: not a recognised image")
                return
            if fs.st_size > MAX_FILE_BYTES:
                self.note(f"skipped {label}: larger than {MAX_FILE_BYTES} bytes")
                return
            self.opened.append((name, fd, fs))
            keep = True
        finally:
            if not keep:
                os.close(fd)

    def _take(self, name: str, fd: int, st1: os.stat_result) -> bool:
        """Validate, copy and publish one opened file. False stops the run."""
        label = _label(name)
        path = self.c.session_dir / name
        st2 = os.fstat(fd)
        if (st2.st_size, st2.st_mtime_ns) != (st1.st_size, st1.st_mtime_ns):
            self.note(f"skipped {label}: still being written")
            return True
        if self.total + st1.st_size > MAX_TOTAL_BYTES:
            self.note(f"skipped {label}: the {MAX_TOTAL_BYTES}-byte limit per collection was reached")
            return True
        data = _read_capped(fd, st1.st_size, MAX_FILE_BYTES, self.deadline)
        if data is None:
            self.note(f"skipped {label}: size changed during the copy, or time ran out")
            return True
        try:
            st3, sp = os.fstat(fd), os.lstat(path)
        except OSError:
            st3 = sp = None
        if (st3 is None or not _plain_file(sp) or _file_id(st3) != _file_id(st1) or _file_id(sp) != _file_id(st1)
                or st3.st_size != st1.st_size or sp.st_size != st1.st_size):
            self.note(f"skipped {label}: changed during the copy; copy discarded")
            return True
        try:
            ext, w, h = validate_image(data)
        except (ValueError, struct.error, IndexError) as e:
            self.note(f"skipped {label}: {e}")
            return True
        if w * h > MAX_PIXELS:
            self.note(f"skipped {label}: {w}x{h} is over {MAX_PIXELS} pixels")
            return True
        sha = hashlib.sha256(data).hexdigest()
        if self.dest is None and not self._prepare_dest():
            return False
        if sha in self.shas:
            return True
        final = self._publish(data, ext)
        if final is None:
            self.note(f"skipped {label}: could not write the copy")
            return True
        self.shas.add(sha)
        self.total += len(data)
        item = dict(path=str(final), kind=_KINDS[ext], bytes=len(data), sha256=sha,
                    source_task=self.task_id if self.attributed else None, width=w, height=h)
        (self.res.artifacts if self.attributed else self.res.unattributed).append(item)
        return True

    def _prepare_dest(self) -> bool:
        c = self.c
        dest = c.dest_root / self.task_id
        try:
            dest.mkdir(parents=True, exist_ok=True)
            p = dest
            while True:
                st = os.lstat(p)
                if _is_link(st) or not stat.S_ISDIR(st.st_mode):
                    self.note("destination folder or one of its parents is a symlink or reparse point; "
                              "nothing collected")
                    return False
                if p == c.pairs_root:
                    break
                p = p.parent
        except OSError as e:
            self.note(f"destination folder unusable ({type(e).__name__}); nothing collected")
            return False
        pat = re.compile(re.escape(self.task_id) + r"-(\d+)\.[a-z]+")
        with os.scandir(dest) as it:
            for de in it:
                m = pat.fullmatch(de.name)
                if not m:
                    continue
                self.next_n = max(self.next_n, int(m.group(1)) + 1)
                try:
                    st = os.lstat(de.path)
                    if _plain_file(st) and st.st_size <= MAX_FILE_BYTES:
                        with open(de.path, "rb") as f:
                            self.shas.add(hashlib.sha256(f.read(MAX_FILE_BYTES + 1)).hexdigest())
                except OSError:
                    pass
        self.dest = dest
        return True

    def _publish(self, data: bytes, ext: str) -> Path | None:
        assert self.dest is not None
        final = self.dest / f"{self.task_id}-{self.next_n}.{ext}"
        tmp = None
        try:
            fd, tmp = tempfile.mkstemp(dir=self.dest, prefix=".incoming-", suffix=".part")
            with os.fdopen(fd, "wb") as f:
                f.write(data)
            os.replace(tmp, final)
        except OSError:
            if tmp:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
            return None
        self.next_n += 1
        return final
