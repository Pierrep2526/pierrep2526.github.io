from __future__ import annotations

import os
import sys
import unittest
from typing import Any, Dict, List, Optional, Tuple

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import stash_qbt as sq  # noqa: E402


class PathMapTests(unittest.TestCase):
    def test_parse_sorted_longest_first(self) -> None:
        pairs = sq.parse_path_map(" /downloads=>/data ; /downloads/tv=>/tv/ ;")
        self.assertEqual(pairs, [("/downloads/tv", "/tv"), ("/downloads", "/data")])

    def test_parse_friendly_forms(self) -> None:
        expected = [("/downloads", "/data/torrents"), ("/mnt/seed", "/media/seed")]
        for spec in (
            "/downloads -> /data/torrents, /mnt/seed -> /media/seed",
            "/downloads/ => /data/torrents/\n/mnt/seed => /media/seed\n",
            "/downloads = /data/torrents; /mnt/seed → /media/seed",
            "'/downloads' -> \"/data/torrents\" ,, /mnt/seed->/media/seed",
        ):
            with self.subTest(spec=spec):
                self.assertEqual(sorted(sq.parse_path_map(spec)), expected)

    def test_parse_empty(self) -> None:
        self.assertEqual(sq.parse_path_map(None), [])
        self.assertEqual(sq.parse_path_map("  , ;\n"), [])

    def test_parse_duplicate_same_target_ok(self) -> None:
        self.assertEqual(sq.parse_path_map("/a -> /b, /a/ -> /b/"), [("/a", "/b")])

    def test_parse_invalid_shows_example(self) -> None:
        for spec in ("/downloads:/data", "/downloads ->", "-> /data"):
            with self.subTest(spec=spec), self.assertRaises(ValueError) as cm:
                sq.parse_path_map(spec)
            self.assertIn(sq.PATH_MAP_EXAMPLE, str(cm.exception))

    def test_parse_conflicting_duplicate(self) -> None:
        with self.assertRaisesRegex(ValueError, "twice"):
            sq.parse_path_map("/a -> /b, /a -> /c")

    def test_remap(self) -> None:
        pairs = sq.parse_path_map("/downloads=>/data;/downloads/tv=>/tv")
        self.assertEqual(sq.remap_path("/downloads/a/b.mp4", pairs), "/data/a/b.mp4")
        self.assertEqual(sq.remap_path("/downloads/tv/x.mkv", pairs), "/tv/x.mkv")
        self.assertEqual(sq.remap_path("/downloadsX/x.mkv", pairs), "/downloadsX/x.mkv")
        self.assertEqual(sq.remap_path("/other//y.mp4", pairs), "/other/y.mp4")

    def test_remap_root(self) -> None:
        self.assertEqual(sq.remap_path("/a/b", [("/", "/mnt")]), "/mnt/a/b")


class TrackerTests(unittest.TestCase):
    def test_domain_strips_passkey_and_prefix(self) -> None:
        self.assertEqual(
            sq.tracker_domain("https://tracker.example.org:443/abcdef0123/announce?passkey=x"),
            "example.org",
        )
        self.assertEqual(sq.tracker_domain("udp://open.demo.net:1337/announce"), "open.demo.net")
        self.assertEqual(sq.tracker_domain("http://tracker.lan/announce"), "tracker.lan")

    def test_pseudo_trackers_ignored(self) -> None:
        self.assertIsNone(sq.tracker_domain("** [DHT] **"))
        self.assertIsNone(sq.pick_tracker([{"url": "** [PeX] **", "status": 2}]))

    def test_pick_prefers_working(self) -> None:
        trackers: List[sq.Tracker] = [
            {"url": "** [DHT] **", "status": 2, "tier": -1},
            {"url": "http://dead.example.com/a", "status": 4, "tier": 0},
            {"url": "http://alive.example.com/a", "status": 2, "tier": 1},
        ]
        self.assertEqual(sq.pick_tracker(trackers), "alive.example.com")


class MetadataTests(unittest.TestCase):
    def test_split_tags(self) -> None:
        self.assertEqual(sq.split_qbt_tags(" a, b,,A ,c"), ["a", "b", "c"])
        self.assertEqual(sq.split_qbt_tags(""), [])

    def test_comment_url(self) -> None:
        self.assertEqual(sq.comment_url(" https://x.org/t/1 "), "https://x.org/t/1")
        self.assertIsNone(sq.comment_url("great release"))
        self.assertIsNone(sq.comment_url("see https://x.org"))

    def test_derive(self) -> None:
        torrent: sq.Torrent = {"category": "Movies", "tags": "hd, keep"}
        cached: sq.CacheEntry = {"files": [], "tracker": "example.org", "comment": "https://example.org/details/5"}
        tags, urls = sq.derive_metadata(torrent, cached, {"tagPrefix": "qbt:"})
        self.assertEqual(
            tags,
            [("tracker", "qbt:example.org"), ("category", "qbt:Movies"), ("tag", "qbt:hd"), ("tag", "qbt:keep")],
        )
        self.assertEqual(urls, ["https://example.org/details/5"])

    def test_derive_disabled(self) -> None:
        torrent: sq.Torrent = {"category": "Movies", "tags": "hd"}
        cached: sq.CacheEntry = {"files": [], "tracker": "example.org", "comment": "https://example.org/d"}
        settings = {k: True for k in ("disableTrackerTags", "disableCategoryTags", "disableQbtTags", "disableUrls")}
        self.assertEqual(sq.derive_metadata(torrent, cached, settings), ([], []))


class IndexTests(unittest.TestCase):
    def setUp(self) -> None:
        torrents: List[sq.Torrent] = [
            {"hash": "h1", "save_path": "/downloads/"},
            {"hash": "h2", "save_path": "/downloads/other"},
            {"hash": "h3", "save_path": "/downloads/other"},
            {"hash": "h4", "save_path": "/downloads"},  # not cached -> ignored
        ]
        cache: sq.Cache = {
            "h1": {"files": [("Pack/scene1.mp4", 100), ("Pack/scene2.mp4", 200)], "tracker": None, "comment": ""},
            "h2": {"files": [("dup.mp4", 50)], "tracker": None, "comment": ""},
            "h3": {"files": [("sub/dup.mp4", 50)], "tracker": None, "comment": ""},
        }
        self.index = sq.TorrentIndex(torrents, cache, sq.parse_path_map("/downloads=>/data"))

    def test_path_match(self) -> None:
        self.assertEqual(self.index.match("/data/Pack/scene2.mp4", 200), ("h1", "path"))

    def test_fallback_unique(self) -> None:
        self.assertEqual(self.index.match("/moved/elsewhere/scene1.mp4", 100), ("h1", "fallback"))
        self.assertEqual(self.index.match("/moved/scene1.mp4", 100, allow_fallback=False), (None, None))

    def test_fallback_wrong_size(self) -> None:
        self.assertEqual(self.index.match("/moved/scene1.mp4", 101), (None, None))

    def test_fallback_ambiguous(self) -> None:
        self.assertEqual(self.index.match("/moved/dup.mp4", 50), (None, None))

    def test_locate_gives_file_index_and_never_falls_back(self) -> None:
        self.assertEqual(self.index.locate("/data/Pack/scene2.mp4"), ("h1", 1))
        self.assertEqual(self.index.locate("/data/other/sub/dup.mp4"), ("h3", 0))
        self.assertIsNone(self.index.locate("/moved/elsewhere/scene1.mp4"))


class LogHelperTests(unittest.TestCase):
    def test_fmt_bytes(self) -> None:
        self.assertEqual(sq.fmt_bytes(512), "512 B")
        self.assertEqual(sq.fmt_bytes(1536), "1.5 KB")
        self.assertEqual(sq.fmt_bytes(3 * 1024**3), "3.0 GB")
        self.assertEqual(sq.fmt_bytes(5 * 1024**5), "5120.0 TB")

    def test_fmt_duration(self) -> None:
        self.assertEqual(sq.fmt_duration(9.6), "10s")
        self.assertEqual(sq.fmt_duration(125), "2m 05s")
        self.assertEqual(sq.fmt_duration(3 * 3600 + 7 * 60), "3h 07m")

    def test_short_path(self) -> None:
        self.assertEqual(sq.short_path("/data/torrents/Pack/a.mp4"), "Pack/a.mp4")
        self.assertEqual(sq.short_path("/data/torrents/Pack/a.mp4", 3), "torrents/Pack/a.mp4")
        self.assertEqual(sq.short_path("a.mp4"), "a.mp4")

    def test_progress_is_throttled(self) -> None:
        import io
        from unittest import mock

        sq._last_progress[:] = [-1.0, 0.0]
        buf = io.StringIO()
        with mock.patch.object(sys, "stderr", buf):
            for i in range(1001):
                sq.log_progress(i / 1000)
        lines = [ln for ln in buf.getvalue().splitlines() if ln.startswith("\x01p\x02")]
        self.assertLessEqual(len(lines), 102)
        self.assertEqual(lines[-1], "\x01p\x021.000")
        self.assertNotIn("", buf.getvalue().split("\n")[:-1])  # no blank lines


class SuggestPathMapTests(unittest.TestCase):
    def test_suggests_prefix_pair(self) -> None:
        pairs = [
            ("/downloads/Pack/a.mp4", "/data/torrents/Pack/a.mp4"),
            ("/downloads/b.mkv", "/data/torrents/b.mkv"),
            ("/mnt/seed/x/c.mp4", "/media/seed/x/c.mp4"),
        ]
        self.assertEqual(
            sq.suggest_path_map(pairs),
            [("/downloads", "/data/torrents", 2), ("/mnt", "/media", 1)],
        )

    def test_ignores_identical_and_unrelated(self) -> None:
        self.assertEqual(sq.suggest_path_map([("/a/x.mp4", "/a/x.mp4"), ("/a/x.mp4", "/b/y.mp4")]), [])

    def test_index_qbt_path(self) -> None:
        torrents: List[sq.Torrent] = [{"hash": "h1", "save_path": "/downloads"}]
        cache: sq.Cache = {"h1": {"files": [("Pack/a.mp4", 10)], "tracker": None, "comment": ""}}
        index = sq.TorrentIndex(torrents, cache, sq.parse_path_map("/downloads -> /data"))
        self.assertEqual(index.qbt_path("/elsewhere/a.mp4", 10), "/downloads/Pack/a.mp4")
        self.assertIsNone(index.qbt_path("/elsewhere/a.mp4", 11))
        self.assertEqual(index.example_path(), "/data/Pack/a.mp4")


class FakeStash(sq.StashClient):
    """In-memory StashClient: records writes instead of calling GraphQL."""

    def __init__(self, existing_tags: Optional[Dict[str, str]] = None) -> None:
        super().__init__({})
        self.tags: Dict[str, str] = dict(existing_tags or {})  # lower name -> id
        self.updates: List[Tuple[str, List[str], List[str]]] = []
        self.next_id = 100

    def gql(self, query: str, variables: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        raise AssertionError("FakeStash should not issue raw GraphQL")

    def find_tag_id(self, name: str) -> Optional[str]:
        return self.tags.get(name.lower())

    def create_tag(self, name: str, parent_id: Optional[str] = None) -> str:
        self.next_id += 1
        self.tags[name.lower()] = str(self.next_id)
        return str(self.next_id)

    def update_scene(self, scene_id: str, tag_ids: List[str], urls: List[str]) -> None:
        self.updates.append((scene_id, tag_ids, urls))


class SyncerTests(unittest.TestCase):
    def make(self, stash: FakeStash, dry_run: bool = False) -> sq.Syncer:
        s = sq.Syncer(stash, {"pathMap": "/downloads=>/data"}, "/nonexistent", dry_run)
        torrents: List[sq.Torrent] = [
            {"hash": "h1", "name": "Pack", "save_path": "/downloads", "category": "Movies", "tags": "hd"}
        ]
        s.torrents = {t["hash"]: t for t in torrents}
        s.cache = {"h1": {"files": [("Pack/a.mp4", 10)], "tracker": "example.org", "comment": "https://e.org/1"}}
        s.index = sq.TorrentIndex(torrents, s.cache, s.pairs)
        return s

    def scene(
        self,
        tags: Optional[List[sq.SceneTag]] = None,
        urls: Optional[List[str]] = None,
        files: Optional[List[sq.SceneFile]] = None,
    ) -> sq.Scene:
        return {
            "id": "7",
            "urls": urls or [],
            "tags": tags or [],
            "files": files if files is not None else [{"path": "/data/Pack/a.mp4", "size": 10}],
        }

    def test_adds_tags_and_url(self) -> None:
        stash = FakeStash({"movies": "5"})
        s = self.make(stash)
        s.process_scene(self.scene(tags=[{"id": "1", "name": "Existing"}], urls=["https://keep.me"]))
        self.assertEqual(len(stash.updates), 1)
        _, tag_ids, urls = stash.updates[0]
        self.assertIn("1", tag_ids)
        self.assertIn("5", tag_ids)
        self.assertEqual(len(tag_ids), 4)  # existing + tracker + category + hd
        self.assertEqual(urls, ["https://keep.me", "https://e.org/1"])

    def test_idempotent(self) -> None:
        stash = FakeStash({"example.org": "1", "movies": "2", "hd": "3"})
        s = self.make(stash)
        tags: List[sq.SceneTag] = [
            {"id": "1", "name": "example.org"},
            {"id": "2", "name": "Movies"},
            {"id": "3", "name": "hd"},
        ]
        s.process_scene(self.scene(tags=tags, urls=["https://e.org/1"]))
        self.assertEqual(stash.updates, [])
        self.assertEqual(s.stats["updated"], 0)

    def test_dry_run_writes_nothing(self) -> None:
        stash = FakeStash()
        s = self.make(stash, dry_run=True)
        s.process_scene(self.scene())
        self.assertEqual(stash.updates, [])
        self.assertEqual(stash.tags, {})
        self.assertEqual(s.stats["updated"], 1)

    def test_unmatched(self) -> None:
        stash = FakeStash()
        s = self.make(stash)
        s.process_scene(self.scene(files=[{"path": "/data/nope.mp4", "size": 1}]))
        self.assertEqual(s.stats["unmatched"], 1)
        self.assertEqual(stash.updates, [])


if __name__ == "__main__":
    unittest.main()
