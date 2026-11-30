from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from typing import Any, Dict, List, Optional, Tuple

HERE = os.path.dirname(__file__)
sys.path.insert(0, os.path.join(HERE, ".."))

import media_health as mh  # noqa: E402


class ProbeTests(unittest.TestCase):
    def test_unreadable(self) -> None:
        reasons, detail, _ = mh.probe_findings(1, "", "[mov @ 0x1] moov atom not found\n")
        self.assertEqual(reasons, [mh.REASON_UNREADABLE])
        self.assertIn("moov atom", detail)

    def test_bad_json(self) -> None:
        self.assertEqual(mh.probe_findings(0, "{nope", "")[0], [mh.REASON_UNREADABLE])

    def test_no_video(self) -> None:
        out = '{"streams": [{"codec_type": "audio"}], "format": {"duration": "30.0"}}'
        self.assertEqual(mh.probe_findings(0, out, "")[0], [mh.REASON_NO_VIDEO])

    def test_zero_duration(self) -> None:
        out = '{"streams": [{"codec_type": "video"}], "format": {"duration": "0.000000"}}'
        self.assertEqual(mh.probe_findings(0, out, "")[0], [mh.REASON_ZERO_DURATION])

    def test_healthy_and_unknown_duration(self) -> None:
        ok = '{"streams": [{"codec_type": "video"}], "format": {"duration": "12.5"}}'
        self.assertEqual(mh.probe_findings(0, ok, ""), ([], "", 12.5))
        unknown = '{"streams": [{"codec_type": "video"}], "format": {}}'
        self.assertEqual(mh.probe_findings(0, unknown, ""), ([], "", None))


class OutputParsingTests(unittest.TestCase):
    def test_count_error_lines(self) -> None:
        err = "[h264] error A\n\n[h264] error B\n    Last message repeated 7 times\n"
        self.assertEqual(mh.count_error_lines(err), 9)
        self.assertEqual(mh.count_error_lines(""), 0)

    def test_progress_frames(self) -> None:
        out = "frame=10\nfps=0.0\nprogress=continue\nframe=60\nprogress=end\n"
        self.assertEqual(mh.progress_frames(out), 60)
        self.assertEqual(mh.progress_frames(""), 0)

    def test_sample_times(self) -> None:
        self.assertEqual(mh.sample_times(None), [0.0])
        times = mh.sample_times(100.0)
        self.assertEqual(times, [2.0, 25.0, 50.0, 75.0, 95.0])
        # Short files: never start a sample past duration - SAMPLE_SECONDS, no duplicates.
        self.assertEqual(mh.sample_times(1.0), [0.0])
        self.assertTrue(all(t <= 10.0 - mh.SAMPLE_SECONDS for t in mh.sample_times(10.0)))


def sample(at: float, frames: int = 60, errors: int = 0, rc: int = 0, msg: str = "") -> mh.Sample:
    return mh.Sample(at, rc, errors, frames, msg)


class ClassifyTests(unittest.TestCase):
    def test_all_good(self) -> None:
        self.assertTrue(mh.classify_samples([sample(0), sample(50), sample(95)]).ok)

    def test_few_errors_tolerated(self) -> None:
        r = mh.classify_samples([sample(0, errors=mh.DECODE_ERROR_THRESHOLD - 1)])
        self.assertTrue(r.ok)

    def test_mid_file_damage(self) -> None:
        r = mh.classify_samples([sample(0), sample(50, errors=40, msg="Invalid NAL unit"), sample(95)])
        self.assertEqual((r.ok, r.reasons), (False, [mh.REASON_DECODE]))
        self.assertIn("at 50s", r.detail)

    def test_truncated(self) -> None:
        r = mh.classify_samples([sample(0), sample(50), sample(75, frames=0), sample(95, frames=0)])
        self.assertEqual(r.reasons, [mh.REASON_TRUNCATED])
        r = mh.classify_samples([sample(0), sample(75, rc=0, frames=3, errors=9, msg="File ended prematurely"),
                                 sample(95, frames=0)])
        self.assertEqual(r.reasons, [mh.REASON_TRUNCATED])

    def test_truncated_inside_a_sample(self) -> None:
        # The cut falls inside the 50% sample: it decodes partly with errors, nothing after it decodes.
        r = mh.classify_samples([sample(0), sample(50, frames=20, errors=12, msg="Invalid NAL unit"),
                                 sample(75, frames=0), sample(95, frames=0)])
        self.assertEqual(r.reasons, [mh.REASON_TRUNCATED])

    def test_damage_in_last_sample_only(self) -> None:
        r = mh.classify_samples([sample(0), sample(95, frames=20, errors=12, msg="Invalid NAL unit")])
        self.assertEqual(r.reasons, [mh.REASON_DECODE])
        r = mh.classify_samples([sample(0), sample(95, frames=0)])
        self.assertEqual(r.reasons, [mh.REASON_TRUNCATED])

    def test_nonzero_exit(self) -> None:
        self.assertFalse(mh.classify_samples([sample(0, rc=1, msg="boom")]).ok)


class LogTextTests(unittest.TestCase):
    def test_clean_ffmpeg(self) -> None:
        self.assertEqual(mh.clean_ffmpeg("[h264 @ 0x55fb282a6c00] Invalid NAL unit size"), "[h264] Invalid NAL unit size")
        self.assertEqual(mh.clean_ffmpeg("[in#0/matroska,webm @ 0x5641] File ended prematurely"),
                         "[in#0/matroska,webm] File ended prematurely")
        self.assertEqual(mh.clean_ffmpeg("no frames decoded"), "no frames decoded")

    def test_reason_summary(self) -> None:
        self.assertEqual(mh.reason_summary({"truncated": 2, "unreadable": 5, "decode errors": 2}),
                         "5 unreadable, 2 decode errors, 2 truncated")


class CacheResultTests(unittest.TestCase):
    def test_cached_result_invalidated_on_change(self) -> None:
        cache: mh.HealthCache = {"7": {"size": 10, "mod_time": "t1", "ok": False, "reasons": ["x"], "detail": ""}}
        self.assertIsNotNone(mh.cached_result(cache, {"id": "7", "size": 10, "mod_time": "t1"}))
        self.assertIsNone(mh.cached_result(cache, {"id": "7", "size": 11, "mod_time": "t1"}))
        self.assertIsNone(mh.cached_result(cache, {"id": "7", "size": 10, "mod_time": "t2"}))
        self.assertIsNone(mh.cached_result(cache, {"id": "8", "size": 10, "mod_time": "t1"}))


def qfile(name: str, priority: int = 1, index: Optional[int] = None) -> Dict[str, Any]:
    f: Dict[str, Any] = {"name": name, "priority": priority}
    if index is not None:
        f["index"] = index
    return f


class PlanTests(unittest.TestCase):
    def plan(
        self,
        targets: List[mh.Target],
        locations: Dict[str, Optional[Tuple[str, int]]],
        live: Dict[str, List[Dict[str, Any]]],
    ) -> mh.DeletionPlan:
        return mh.plan_deletion(targets, locations, live, {h: f"T-{h}" for h in live})

    def test_single_file_torrent_removed_and_qbt_deletes_data(self) -> None:
        p = self.plan(
            [mh.Target("1", "a", ["f1"])],
            {"f1": ("h1", 0)},
            {"h1": [qfile("a.mp4"), qfile("a.nfo"), qfile("cover.jpg")]},
        )
        self.assertEqual(p.torrents, [mh.TorrentAction("h1", "T-h1", True, [0], ["a.mp4"])])
        self.assertEqual(p.scenes, [mh.SceneAction("1", "a", False, ["h1"])])

    def test_pack_only_skips_corrupt_file(self) -> None:
        p = self.plan(
            [mh.Target("1", "b", ["f2"])],
            {"f2": ("h2", 1)},
            {"h2": [qfile("Pack/a.mp4"), qfile("Pack/b.mp4"), qfile("Pack/c.mkv")]},
        )
        self.assertEqual(p.torrents, [mh.TorrentAction("h2", "T-h2", False, [1], ["Pack/b.mp4"])])
        self.assertEqual(p.scenes, [mh.SceneAction("1", "b", True, ["h2"])])

    def test_pack_where_every_wanted_media_file_goes_is_removed(self) -> None:
        # c.mkv is already skipped (priority 0), so deleting a and b empties the pack.
        p = self.plan(
            [mh.Target("1", "a", ["fa"]), mh.Target("2", "b", ["fb"])],
            {"fa": ("h3", 0), "fb": ("h3", 1)},
            {"h3": [qfile("P/a.mp4"), qfile("P/b.mp4"), qfile("P/c.mkv", priority=0), qfile("P/info.nfo")]},
        )
        self.assertEqual(len(p.torrents), 1)
        self.assertTrue(p.torrents[0].remove)
        self.assertEqual(p.torrents[0].file_indexes, [0, 1])
        self.assertTrue(all(not s.delete_file for s in p.scenes))

    def test_uses_explicit_file_index(self) -> None:
        p = self.plan(
            [mh.Target("1", "x", ["f"])],
            {"f": ("h", 7)},
            {"h": [qfile("x.mp4", index=7), qfile("y.mp4", index=3)]},
        )
        self.assertEqual(p.torrents[0].file_names, ["x.mp4"])
        self.assertFalse(p.torrents[0].remove)

    def test_no_torrent_means_stash_deletes_the_file(self) -> None:
        p = self.plan([mh.Target("1", "z", ["f"])], {"f": None}, {})
        self.assertEqual(p.torrents, [])
        self.assertEqual(p.scenes, [mh.SceneAction("1", "z", True, [])])

    def test_vanished_torrent_is_ignored(self) -> None:
        p = self.plan([mh.Target("1", "z", ["f"])], {"f": ("gone", 0)}, {})
        self.assertEqual(p.torrents, [])
        self.assertEqual(p.scenes, [mh.SceneAction("1", "z", True, [])])

    def test_scene_with_files_in_removed_and_unmatched(self) -> None:
        p = self.plan(
            [mh.Target("1", "m", ["f1", "f2"])],
            {"f1": ("h1", 0), "f2": None},
            {"h1": [qfile("m.mp4")]},
        )
        self.assertTrue(p.torrents[0].remove)
        self.assertTrue(p.scenes[0].delete_file)  # f2 has no torrent, so Stash must delete it


FFMPEG = shutil.which("ffmpeg")
FFPROBE = shutil.which("ffprobe")


@unittest.skipUnless(FFMPEG and FFPROBE, "ffmpeg/ffprobe not installed")
class RealMediaTests(unittest.TestCase):
    """Generate small real videos, damage them the way failed downloads do, and check them."""

    tmp: str
    checker: mh.Checker

    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp = tempfile.mkdtemp(prefix="media_health_test_")
        assert FFMPEG and FFPROBE
        cls.checker = mh.Checker(FFPROBE, FFMPEG)

        def ff(*args: str) -> None:
            subprocess.run([FFMPEG, "-nostdin", "-hide_banner", "-v", "error", "-y", *args], check=True)

        src = ["-f", "lavfi", "-i", "testsrc2=size=320x180:rate=25", "-t", "20"]
        ff(*src, "-c:v", "libx264", "-g", "50", "-movflags", "+faststart", cls.path("ok.mp4"))
        ff(*src, "-c:v", "mpeg4", "-q:v", "5", cls.path("ok.mkv"))
        ff("-f", "lavfi", "-i", "sine", "-t", "5", "-c:a", "aac", cls.path("audio.m4a"))
        data = open(cls.path("ok.mp4"), "rb").read()
        with open(cls.path("truncated.mp4"), "wb") as f:
            f.write(data[: len(data) * 6 // 10])
        with open(cls.path("zero_tail.mp4"), "wb") as f:  # preallocated, never finished
            cut = len(data) * 7 // 10
            f.write(data[:cut] + b"\0" * (len(data) - cut))
        with open(cls.path("garbage_middle.mp4"), "wb") as f:
            a, b = len(data) * 45 // 100, len(data) * 55 // 100
            f.write(data[:a] + os.urandom(b - a) + data[b:])
        with open(cls.path("random.mp4"), "wb") as f:
            f.write(os.urandom(200_000))

    @classmethod
    def tearDownClass(cls) -> None:
        shutil.rmtree(cls.tmp, ignore_errors=True)

    @classmethod
    def path(cls, name: str) -> str:
        return os.path.join(cls.tmp, name)

    def check(self, name: str) -> mh.CheckResult:
        return self.checker.check(self.path(name))

    def test_healthy(self) -> None:
        for name in ("ok.mp4", "ok.mkv"):
            with self.subTest(name=name):
                r = self.check(name)
                self.assertTrue(r.ok, r.detail)

    def test_damaged(self) -> None:
        expected = {
            "audio.m4a": mh.REASON_NO_VIDEO,
            "truncated.mp4": mh.REASON_TRUNCATED,
            "zero_tail.mp4": mh.REASON_TRUNCATED,
            "garbage_middle.mp4": mh.REASON_DECODE,
            "random.mp4": mh.REASON_UNREADABLE,
        }
        for name, reason in expected.items():
            with self.subTest(name=name):
                r = self.check(name)
                self.assertFalse(r.ok)
                self.assertTrue(r.definitive)
                self.assertEqual(r.reasons, [reason], r.detail)

    def test_missing_file_is_not_definitive(self) -> None:
        r = self.check("does-not-exist.mp4")
        self.assertFalse(r.definitive)


if __name__ == "__main__":
    unittest.main()
