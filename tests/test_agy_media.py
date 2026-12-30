"""Offline tests for the guarded agy image collector, on a fake brain folder."""
import hashlib
import os
from pathlib import Path
import struct
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
import zlib

ROOT = Path(__file__).resolve().parents[1]
SCRATCH = ROOT / ".test-homes"
SCRATCH.mkdir(exist_ok=True)
sys.path.insert(0, str(ROOT / "src"))
from claude_squared import agy_media as M

SID = "0f8e2c4a-1b3d-4e5f-8a9b-0c1d2e3f4a5b"
OTHER = "11111111-2222-4333-8444-555555555555"


def chunk(t, d):
    return struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d) & 0xFFFFFFFF)


def png(w=1, h=1, seed=0, iend=True):
    raw = b"".join(b"\x00" + bytes((seed + x + y) % 256 for x in range(w)) for y in range(h))
    out = (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 0, 0, 0, 0))
           + chunk(b"IDAT", zlib.compress(raw)))
    return out + chunk(b"IEND", b"") if iend else out


def jpeg(w=3, h=2, eoi=True, scan=b"\x12\x34\x56"):
    sof = b"\xff\xc0" + struct.pack(">HBHHB", 11, 8, h, w, 1) + b"\x01\x11\x00"
    sos = b"" if scan is None else b"\xff\xda" + struct.pack(">HB", 8, 1) + b"\x01\x00\x00\x3f\x00" + scan
    return b"\xff\xd8" + b"\xff\xe0\x00\x04ab" + sof + sos + (b"\xff\xd9" if eoi else b"")


GIF = (b"GIF89a\x01\x00\x01\x00\x80\x00\x00\xff\xff\xff\x00\x00\x00!\xf9\x04\x01\x00\x00\x00\x00"
       b",\x00\x00\x00\x00\x01\x00\x01\x00\x00\x02\x02D\x01\x00;")


def webp(riff_delta=0, tail=b"\x00\x00\x00"):
    data = b"\x2f" + struct.pack("<I", 0) + tail
    chunk = b"VP8L" + struct.pack("<I", len(data)) + data + (b"\x00" if len(data) & 1 else b"")
    return b"RIFF" + struct.pack("<I", 4 + len(chunk) + riff_delta) + b"WEBP" + chunk


class CollectorTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(dir=SCRATCH, prefix="agy-media-", ignore_cleanup_errors=True)
        self.addCleanup(self.tmp.cleanup)
        base = Path(self.tmp.name)
        self.brain = base / "gemini" / "antigravity-cli" / "brain"
        self.sess = self.brain / SID
        self.sess.mkdir(parents=True)
        self.pairs = base / "claude" / "pairs"
        self.dest = self.pairs / "logs" / "fixture" / "images"
        self.pairs.mkdir(parents=True)
        p = patch.object(M, "STABLE_WAIT", 0.01)
        p.start()
        self.addCleanup(p.stop)

    def coll(self, sid=SID):
        return M.Collector(self.brain, sid, self.dest, self.pairs)

    def write(self, name, data, folder=None):
        path = (folder or self.sess) / name
        path.write_bytes(data)
        return path

    def run_once(self, *files, before=None, task="task-1", **kw):
        c = self.coll()
        b = c.snapshot() if before is None else before
        for name, data in files:
            self.write(name, data)
        return c.collect(b, task, **kw)

    # -- basics ----------------------------------------------------------
    def test_new_png_collected_with_kind_dims_and_sha(self):
        data = png(4, 3)
        r = self.run_once(("apple_1.png", data))
        self.assertEqual(len(r.artifacts), 1, r.notes)
        a = r.artifacts[0]
        self.assertEqual((a["kind"], a["width"], a["height"], a["bytes"]), ("image/png", 4, 3, len(data)))
        self.assertEqual(a["sha256"], hashlib.sha256(data).hexdigest())
        self.assertEqual(a["source_task"], "task-1")
        self.assertEqual(Path(a["path"]).read_bytes(), data)
        self.assertEqual(r.unattributed, [])

    def test_each_format_kind_and_extension_from_magic(self):
        r = self.run_once(("photo.jpg", png(2, 2)), ("b.png", jpeg(3, 2)), ("c.dat", GIF), ("d", webp()))
        self.assertEqual(r.notes, [])
        got = sorted((Path(a["path"]).suffix, a["kind"], a["width"], a["height"]) for a in r.artifacts)
        self.assertEqual(got, [(".gif", "image/gif", 1, 1), (".jpg", "image/jpeg", 3, 2),
                               (".png", "image/png", 2, 2), (".webp", "image/webp", 1, 1)])
        for a in r.artifacts:
            self.assertRegex(Path(a["path"]).name, r"^task-1-[1-4]\.(png|jpg|gif|webp)$")
            self.assertEqual(Path(a["path"]).parent, self.dest / "task-1")
            self.assertNotIn("photo", repr(a))
        self.assertEqual(sorted(p.name for p in (self.dest / "task-1").iterdir()),
                         sorted(Path(a["path"]).name for a in r.artifacts))
        self.assertEqual(sorted(int(Path(a["path"]).stem.rsplit("-", 1)[1]) for a in r.artifacts), [1, 2, 3, 4])

    def test_unchanged_ignored_changed_collected(self):
        self.write("old.png", png(1, 1, seed=1))
        self.write("edit.png", png(1, 1, seed=2))
        c = self.coll()
        before = c.snapshot()
        self.assertEqual(set(before), {"old.png", "edit.png"})
        self.assertIsInstance(before["old.png"], M.Entry)
        self.assertEqual(c.collect(before, "t").artifacts, [])
        self.write("edit.png", png(2, 2, seed=3))
        r = c.collect(before, "t")
        self.assertEqual([(a["width"], a["height"]) for a in r.artifacts], [(2, 2)])

    def test_non_image_ignored_silently(self):
        r = self.run_once(("implementation_plan.md", b"# plan\n"), ("notes.txt", b"x" * 100))
        self.assertEqual((r.artifacts, r.unattributed, r.notes), ([], [], []))
        self.assertFalse((self.dest / "task-1").exists())

    def test_subfolders_not_recursed(self):
        (self.sess / "sub").mkdir()
        r = self.run_once(("sub/x.png", png()))
        self.assertEqual((r.artifacts, r.notes), ([], []))

    def test_missing_folder_is_empty(self):
        c = M.Collector(self.brain, OTHER, self.dest, self.pairs)
        self.assertEqual(c.snapshot(), {})
        r = c.collect({}, "t")
        self.assertEqual((r.artifacts, r.notes), ([], []))

    def test_other_session_folder_never_read(self):
        other = self.brain / OTHER
        other.mkdir()
        self.write("theirs.png", png(), folder=other)
        r = self.run_once()
        self.assertEqual((r.artifacts, r.unattributed), ([], []))

    def test_unattributed_routing(self):
        r = self.run_once(("late.png", png()), attributed=False)
        self.assertEqual(r.artifacts, [])
        self.assertEqual(len(r.unattributed), 1)
        self.assertIsNone(r.unattributed[0]["source_task"])
        self.assertTrue(Path(r.unattributed[0]["path"]).is_file())

    # -- arguments -------------------------------------------------------
    def test_bad_session_id_raises(self):
        for sid in ("../" + SID, SID + "x", "not-a-uuid", "", SID.replace("-", "")):
            with self.assertRaises(ValueError):
                self.coll(sid)

    def test_bad_task_id_raises(self):
        c = self.coll()
        for task in ("", "a/b", "..", "x" * 81, "a b", "t\\u"):
            with self.assertRaises(ValueError):
                c.collect({}, task)
        c.collect({}, "x" * 80)

    def test_dest_outside_pairs_root_raises(self):
        with self.assertRaises(ValueError):
            M.Collector(self.brain, SID, Path(self.tmp.name) / "elsewhere", self.pairs)

    # -- entry safety ----------------------------------------------------
    def test_symlink_entry_skipped(self):
        target = Path(self.tmp.name) / "outside.png"
        target.write_bytes(png())
        c = self.coll()
        before = c.snapshot()
        try:
            os.symlink(target, self.sess / "link.png")
        except (OSError, NotImplementedError):
            self.skipTest("symlinks not permitted")
        r = c.collect(before, "t")
        self.assertEqual(r.artifacts, [])
        self.assertTrue(any("not a regular file" in n for n in r.notes), r.notes)

    def test_hard_link_skipped(self):
        target = Path(self.tmp.name) / "outside.png"
        target.write_bytes(png())
        c = self.coll()
        before = c.snapshot()
        os.link(target, self.sess / "hard.png")
        r = c.collect(before, "t")
        self.assertEqual(r.artifacts, [])
        self.assertTrue(any("hard links" in n for n in r.notes), r.notes)

    def _link_dir(self, target, link):
        try:
            if os.name == "nt":
                import _winapi
                _winapi.CreateJunction(str(target), str(link))
            else:
                os.symlink(target, link, target_is_directory=True)
        except (OSError, NotImplementedError, AttributeError):
            self.skipTest("directory links not permitted")

    def test_session_folder_junction_collects_nothing(self):
        real = Path(self.tmp.name) / "real-session"
        real.mkdir()
        (real / "x.png").write_bytes(png())
        self.sess.rmdir()
        self._link_dir(real, self.sess)
        c = self.coll()
        self.assertEqual(c.snapshot(), {})
        r = c.collect({}, "t")
        self.assertEqual(r.artifacts, [])
        self.assertTrue(any("reparse point" in n for n in r.notes), r.notes)
        self.assertFalse(self.dest.exists())

    def test_brain_root_junction_collects_nothing(self):
        real = Path(self.tmp.name) / "real-brain"
        (real / SID).mkdir(parents=True)
        (real / SID / "x.png").write_bytes(png())
        self.sess.rmdir()
        self.brain.rmdir()
        self._link_dir(real, self.brain)
        r = self.coll().collect({}, "t")
        self.assertEqual(r.artifacts, [])
        self.assertTrue(any("brain folder" in n for n in r.notes), r.notes)

    def test_destination_ancestor_junction_collects_nothing(self):
        real = Path(self.tmp.name) / "real-logs"
        real.mkdir()
        self._link_dir(real, self.pairs / "logs")
        r = self.run_once(("x.png", png()))
        self.assertEqual(r.artifacts, [])
        self.assertTrue(any("destination" in n for n in r.notes), r.notes)
        self.assertEqual(list(real.iterdir()), [])  # nothing created through the link

    # -- validation ------------------------------------------------------
    def assertRejected(self, data, fragment, name="x.png"):
        r = self.run_once((name, data))
        self.assertEqual(r.artifacts, [], r.notes)
        self.assertTrue(any(fragment in n for n in r.notes), r.notes)

    def test_truncated_png_rejected(self):
        self.assertRejected(png(iend=False), "IEND")
        self.assertRejected(png()[:-20], "past the end")

    def test_jpeg_without_eoi_rejected(self):
        self.assertRejected(jpeg(eoi=False), "EOI", name="x.jpg")

    def test_jpeg_without_sof_rejected(self):
        self.assertRejected(b"\xff\xd8\xff\xe0\x00\x04ab\xff\xd9", "SOF", name="x.jpg")

    def test_malformed_magic_rejected(self):
        self.assertRejected(b"\x89PNX\r\n\x1a\n" + png()[8:], "not a recognised image")

    def test_webp_riff_length_mismatch_rejected(self):
        self.assertRejected(webp(riff_delta=2), "RIFF length", name="x.webp")

    def test_gif_without_trailer_rejected(self):
        self.assertRejected(GIF[:-1], "trailer", name="x.gif")

    def test_frameless_gif_rejected(self):
        self.assertRejected(b"GIF89a\x01\x00\x01\x00\x00\x00\x00;", "image data", name="x.gif")
        no_lzw = GIF.replace(b"\x02\x02D\x01\x00;", b"\x02\x00;")
        self.assertRejected(no_lzw, "image data", name="x.gif")

    def test_png_without_idat_or_with_bad_crc_rejected(self):
        ihdr = chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 0, 0, 0, 0))
        self.assertRejected(b"\x89PNG\r\n\x1a\n" + ihdr + chunk(b"IEND", b""), "image data")
        bad = bytearray(png())
        bad[bad.index(b"IDAT") + 5] ^= 0xFF
        self.assertRejected(bytes(bad), "checksum")

    def test_jpeg_without_scan_data_rejected(self):
        self.assertRejected(jpeg(scan=None), "image data", name="x.jpg")
        self.assertRejected(jpeg(scan=b""), "image data", name="x.jpg")

    def test_webp_without_bitstream_rejected(self):
        self.assertRejected(webp(tail=b""), "image data", name="x.webp")

    def test_validate_image_direct(self):
        self.assertEqual(M.validate_image(png(5, 7)), ("png", 5, 7))
        self.assertEqual(M.validate_image(jpeg(9, 4)), ("jpg", 9, 4))
        self.assertEqual(M.validate_image(GIF), ("gif", 1, 1))
        self.assertEqual(M.validate_image(webp()), ("webp", 1, 1))
        with self.assertRaises(ValueError):
            M.validate_image(png() + b"junk")

    # -- bounds ----------------------------------------------------------
    def test_oversized_file_skipped(self):
        with patch.object(M, "MAX_FILE_BYTES", 10):
            self.assertRejected(png(), "larger than")

    def test_total_byte_cap(self):
        a, b = png(1, 1, seed=1), png(1, 1, seed=2)
        with patch.object(M, "MAX_TOTAL_BYTES", len(a) + 1):
            r = self.run_once(("a.png", a), ("b.png", b))
        self.assertEqual(len(r.artifacts), 1)
        self.assertTrue(any("limit per collection" in n for n in r.notes), r.notes)

    def test_megapixel_cap(self):
        with patch.object(M, "MAX_PIXELS", 3):
            self.assertRejected(png(2, 2), "pixels")

    def test_twenty_file_cap(self):
        files = [(f"img{i:02d}.png", png(1, 1, seed=i)) for i in range(25)]
        r = self.run_once(*files)
        self.assertEqual(len(r.artifacts), 20)
        self.assertTrue(any("file limit" in n and "5 more" in n for n in r.notes), r.notes)

    def test_listing_cap(self):
        with patch.object(M, "MAX_ENTRIES", 3):
            c = self.coll()
            for i in range(6):
                self.write(f"n{i}.txt", b"x")
            self.assertEqual(len(c.snapshot()), 3)
            r = c.collect({}, "t")
        self.assertTrue(any("listing limit" in n for n in r.notes), r.notes)

    def test_deadline_stops_collection(self):
        with patch.object(M, "STABLE_WAIT", 0.2):
            r = self.run_once(("x.png", png()), deadline_s=0.05)
        self.assertEqual(r.artifacts, [])
        self.assertTrue(any("time limit" in n for n in r.notes), r.notes)

    # -- races -----------------------------------------------------------
    def test_growing_file_skipped(self):
        c = self.coll()
        before = c.snapshot()
        path = self.write("grow.png", png())
        stop = threading.Event()

        def grow():
            while not stop.is_set():
                with open(path, "ab") as f:
                    f.write(b"\x00" * 64)
                time.sleep(0.01)

        t = threading.Thread(target=grow, daemon=True)
        t.start()
        try:
            time.sleep(0.03)
            with patch.object(M, "STABLE_WAIT", 0.2):
                r = c.collect(before, "t")
        finally:
            stop.set()
            t.join()
        self.assertEqual(r.artifacts, [])
        self.assertTrue(any("still being written" in n or "changed" in n for n in r.notes), r.notes)

    def test_file_changed_during_copy_discarded(self):
        c = self.coll()
        before = c.snapshot()
        path = self.write("x.png", png())
        real = M._read_capped

        def read_then_append(*a, **kw):
            data = real(*a, **kw)
            with open(path, "ab") as f:
                f.write(b"more")
            return data

        with patch.object(M, "_read_capped", read_then_append):
            r = c.collect(before, "t")
        self.assertEqual(r.artifacts, [])
        self.assertTrue(any("copy discarded" in n for n in r.notes), r.notes)
        self.assertEqual(list((self.dest / "t").glob("*")) if (self.dest / "t").exists() else [], [])

    def test_identity_changed_during_copy_discarded(self):
        c = self.coll()
        before = c.snapshot()
        self.write("x.png", png())
        real_lstat = M.os.lstat
        armed = []

        def read(*a, **kw):
            armed.append(True)
            return b_read(*a, **kw)

        def lstat(p, *a, **kw):
            st = real_lstat(p, *a, **kw)
            if armed and Path(p).name == "x.png":
                return os.stat_result((st.st_mode, st.st_ino + 1, *tuple(st)[2:]))
            return st

        b_read = M._read_capped
        with patch.object(M, "_read_capped", read), patch.object(M.os, "lstat", lstat):
            r = c.collect(before, "t")
        self.assertEqual(r.artifacts, [])
        self.assertTrue(any("copy discarded" in n for n in r.notes), r.notes)

    def test_same_size_rewrite_during_copy_discarded(self):
        c = self.coll()
        before = c.snapshot()
        path = self.write("x.png", png(2, 2, seed=1))
        real = M._read_capped

        def read_then_rewrite(*a, **kw):
            data = real(*a, **kw)
            st = os.stat(path)
            with open(path, "r+b") as f:
                f.write(b"\x00" * len(data))
            os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + 10**9))
            return data

        with patch.object(M, "_read_capped", read_then_rewrite):
            r = c.collect(before, "t")
        self.assertEqual(r.artifacts, [])
        self.assertTrue(any("copy discarded" in n for n in r.notes), r.notes)

    # -- destination -------------------------------------------------------
    def test_destination_swapped_before_publish_not_written(self):
        outside = Path(self.tmp.name) / "outside"
        outside.mkdir()
        real = M.validate_image
        calls = []

        def swap_after_first(data):
            calls.append(1)
            if len(calls) == 2:  # the folder is verified by now; redirect it
                (self.dest / "t").rename(Path(self.tmp.name) / "moved")
                self._link_dir(outside, self.dest / "t")
            return real(data)

        with patch.object(M, "validate_image", swap_after_first):
            r = self.run_once(("a.png", png(1, 1, seed=1)), ("b.png", png(2, 2, seed=2)), task="t")
        self.assertEqual(len(r.artifacts), 1, r.notes)
        self.assertEqual(list(outside.iterdir()), [])

    def test_destination_swapped_during_publish_not_touched(self):
        # Round-2 finding E: when the check after writing failed, cleanup
        # unlinked the temp file through the rejected pathname. (A real swap
        # can't happen on Windows while the file is open: the check reports it.)
        real_chain, real_unlink, unlinked, calls = M._Run._dest_chain, M.os.unlink, [], []

        def chain(run, create):
            ids = real_chain(run, create)
            calls.append(1)
            return ids if len(calls) < 3 else ids + [("changed",)]  # prepare, before write, after write
        with patch.object(M._Run, "_dest_chain", chain),                 patch.object(M.os, "unlink", lambda p, *a, **kw: unlinked.append(str(p)) or real_unlink(p, *a, **kw)):
            r = self.run_once(("a.png", png(1, 1, seed=1)), task="t")
        self.assertEqual(r.artifacts, [])
        self.assertEqual([p for p in unlinked if ".incoming-" in p], [])
        self.assertTrue(any("temporary file" in n for n in r.notes), r.notes)
        self.assertEqual(len(list((self.dest / "t").glob(".incoming-*"))), 1)  # left where it was written

    def test_one_budget_across_passes(self):
        # Round-2 finding G: each pass got a fresh file budget.
        budget = {}
        with patch.object(M, "MAX_FILES", 1):
            first = self.run_once(("a.png", png(1, 1, seed=1)), task="t", budget=budget)
            second = self.run_once(("b.png", png(2, 2, seed=2)), task="t", budget=budget, attributed=False)
        self.assertEqual(len(first.artifacts) + len(second.unattributed), 1)

    def _fill_dest(self, n, task="t"):
        folder = self.dest / task
        folder.mkdir(parents=True)
        for i in range(1, n + 1):
            (folder / f"{task}-{i}.png").write_bytes(png(1, 1, seed=100 + i))
        return folder

    def test_destination_dedup_entry_cap(self):
        self._fill_dest(5)
        with patch.object(M, "MAX_ENTRIES", 3):
            r = self.run_once(("x.png", png(2, 2)), task="t")
        self.assertEqual(r.artifacts, [])
        self.assertTrue(any("more than 3 entries" in n for n in r.notes), r.notes)

    def test_destination_dedup_byte_budget(self):
        folder = self._fill_dest(5)
        size = max(p.stat().st_size for p in folder.iterdir())
        new = png(2, 2)
        hashed = []
        real = hashlib.sha256

        def sha(data=b""):
            hashed.append(len(data))
            return real(data)

        with patch.object(M, "MAX_TOTAL_BYTES", 2 * size), patch.object(M.hashlib, "sha256", sha):
            r = self.run_once(("x.png", new), task="t")
        self.assertEqual(len(r.artifacts), 1, r.notes)
        self.assertLessEqual(sum(hashed), 2 * size + len(new))

    def test_destination_dedup_deadline(self):
        folder = self._fill_dest(5)
        real_lstat = M.os.lstat

        def slow_lstat(p, *a, **kw):
            if Path(p).parent == folder and Path(p).name.startswith("t-"):
                time.sleep(0.25)
            return real_lstat(p, *a, **kw)

        start = time.monotonic()
        with patch.object(M.os, "lstat", slow_lstat):
            r = self.run_once(("x.png", png(2, 2)), task="t", deadline_s=0.6)
        self.assertEqual(r.artifacts, [])
        self.assertTrue(any("time limit" in n for n in r.notes), r.notes)
        self.assertLess(time.monotonic() - start, 1.2)

    # -- duplicates and naming ---------------------------------------------
    def test_duplicates_dropped_within_and_across_calls(self):
        data = png(2, 2, seed=9)
        c = self.coll()
        before = c.snapshot()
        self.write("a.png", data)
        self.write("b.png", data)
        r = c.collect(before, "t")
        self.assertEqual(len(r.artifacts), 1)
        self.assertEqual(r.notes, [])
        before = c.snapshot()
        self.write("c.png", data)
        self.write("d.png", png(3, 3))
        r2 = c.collect(before, "t")
        self.assertEqual([(a["width"], Path(a["path"]).name) for a in r2.artifacts], [(3, "t-2.png")])

    def test_numbering_continues_and_no_temp_left(self):
        c = self.coll()
        before = c.snapshot()
        self.write("a.png", png(1, 1, seed=1))
        c.collect(before, "t")
        before = c.snapshot()
        self.write("b.gif", GIF)
        r = c.collect(before, "t")
        self.assertEqual(Path(r.artifacts[0]["path"]).name, "t-2.gif")
        self.assertEqual(sorted(p.name for p in (self.dest / "t").iterdir()), ["t-1.png", "t-2.gif"])


if __name__ == "__main__":
    unittest.main()
