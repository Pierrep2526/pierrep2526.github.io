import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import stash_qbt as sq  # noqa: E402


class PathMapTests(unittest.TestCase):
    def test_parse_sorted_longest_first(self):
        pairs = sq.parse_path_map(" /downloads=>/data ; /downloads/tv=>/tv/ ;")
        self.assertEqual(pairs, [("/downloads/tv", "/tv"), ("/downloads", "/data")])

    def test_parse_invalid(self):
        with self.assertRaises(ValueError):
            sq.parse_path_map("/downloads:/data")

    def test_remap(self):
        pairs = sq.parse_path_map("/downloads=>/data;/downloads/tv=>/tv")
        self.assertEqual(sq.remap_path("/downloads/a/b.mp4", pairs), "/data/a/b.mp4")
        self.assertEqual(sq.remap_path("/downloads/tv/x.mkv", pairs), "/tv/x.mkv")
        self.assertEqual(sq.remap_path("/downloadsX/x.mkv", pairs), "/downloadsX/x.mkv")
        self.assertEqual(sq.remap_path("/other//y.mp4", pairs), "/other/y.mp4")

    def test_remap_root(self):
        self.assertEqual(sq.remap_path("/a/b", [("/", "/mnt")]), "/mnt/a/b")


class TrackerTests(unittest.TestCase):
    def test_domain_strips_passkey_and_prefix(self):
        self.assertEqual(
            sq.tracker_domain("https://tracker.example.org:443/abcdef0123/announce?passkey=x"),
            "example.org",
        )
        self.assertEqual(sq.tracker_domain("udp://open.demo.net:1337/announce"), "open.demo.net")
        self.assertEqual(sq.tracker_domain("http://tracker.lan/announce"), "tracker.lan")

    def test_pseudo_trackers_ignored(self):
        self.assertIsNone(sq.tracker_domain("** [DHT] **"))
        self.assertIsNone(sq.pick_tracker([{"url": "** [PeX] **", "status": 2}]))

    def test_pick_prefers_working(self):
        trackers = [
            {"url": "** [DHT] **", "status": 2, "tier": -1},
            {"url": "http://dead.example.com/a", "status": 4, "tier": 0},
            {"url": "http://alive.example.com/a", "status": 2, "tier": 1},
        ]
        self.assertEqual(sq.pick_tracker(trackers), "alive.example.com")


class MetadataTests(unittest.TestCase):
    def test_split_tags(self):
        self.assertEqual(sq.split_qbt_tags(" a, b,,A ,c"), ["a", "b", "c"])
        self.assertEqual(sq.split_qbt_tags(""), [])

    def test_comment_url(self):
        self.assertEqual(sq.comment_url(" https://x.org/t/1 "), "https://x.org/t/1")
        self.assertIsNone(sq.comment_url("great release"))
        self.assertIsNone(sq.comment_url("see https://x.org"))

    def test_derive(self):
        torrent = {"category": "Movies", "tags": "hd, keep"}
        cached = {"tracker": "example.org", "comment": "https://example.org/details/5"}
        tags, urls = sq.derive_metadata(torrent, cached, {"tagPrefix": "qbt:"})
        self.assertEqual(
            tags,
            [("tracker", "qbt:example.org"), ("category", "qbt:Movies"), ("tag", "qbt:hd"), ("tag", "qbt:keep")],
        )
        self.assertEqual(urls, ["https://example.org/details/5"])

    def test_derive_disabled(self):
        torrent = {"category": "Movies", "tags": "hd"}
        cached = {"tracker": "example.org", "comment": "https://example.org/d"}
        settings = {k: True for k in ("disableTrackerTags", "disableCategoryTags", "disableQbtTags", "disableUrls")}
        self.assertEqual(sq.derive_metadata(torrent, cached, settings), ([], []))


class IndexTests(unittest.TestCase):
    def setUp(self):
        torrents = [
            {"hash": "h1", "save_path": "/downloads/"},
            {"hash": "h2", "save_path": "/downloads/other"},
            {"hash": "h3", "save_path": "/downloads/other"},
            {"hash": "h4", "save_path": "/downloads"},  # not cached -> ignored
        ]
        cache = {
            "h1": {"files": [["Pack/scene1.mp4", 100], ["Pack/scene2.mp4", 200]]},
            "h2": {"files": [["dup.mp4", 50]]},
            "h3": {"files": [["sub/dup.mp4", 50]]},
        }
        self.index = sq.TorrentIndex(torrents, cache, sq.parse_path_map("/downloads=>/data"))

    def test_path_match(self):
        self.assertEqual(self.index.match("/data/Pack/scene2.mp4", 200), ("h1", "path"))

    def test_fallback_unique(self):
        self.assertEqual(self.index.match("/moved/elsewhere/scene1.mp4", 100), ("h1", "fallback"))
        self.assertEqual(self.index.match("/moved/scene1.mp4", 100, allow_fallback=False), (None, None))

    def test_fallback_wrong_size(self):
        self.assertEqual(self.index.match("/moved/scene1.mp4", 101), (None, None))

    def test_fallback_ambiguous(self):
        self.assertEqual(self.index.match("/moved/dup.mp4", 50), (None, None))


class FakeStash:
    def __init__(self, existing_tags=None):
        self.tags = dict(existing_tags or {})  # lower name -> id
        self.updates = []
        self.next_id = 100

    def find_tag_id(self, name):
        return self.tags.get(name.lower())

    def create_tag(self, name, parent_id=None):
        self.next_id += 1
        self.tags[name.lower()] = str(self.next_id)
        return str(self.next_id)

    def update_scene(self, scene_id, tag_ids, urls):
        self.updates.append((scene_id, tag_ids, urls))


class SyncerTests(unittest.TestCase):
    def make(self, stash, dry_run=False):
        s = sq.Syncer(stash, {"pathMap": "/downloads=>/data"}, "/nonexistent", dry_run)
        torrents = [{"hash": "h1", "name": "Pack", "save_path": "/downloads", "category": "Movies", "tags": "hd"}]
        s.torrents = {t["hash"]: t for t in torrents}
        s.cache = {"h1": {"files": [["Pack/a.mp4", 10]], "tracker": "example.org", "comment": "https://e.org/1"}}
        s.index = sq.TorrentIndex(torrents, s.cache, s.pairs)
        return s

    def scene(self, **kw):
        base = {"id": "7", "urls": [], "tags": [], "files": [{"path": "/data/Pack/a.mp4", "size": 10}]}
        base.update(kw)
        return base

    def test_adds_tags_and_url(self):
        stash = FakeStash({"movies": "5"})
        s = self.make(stash)
        s.process_scene(self.scene(tags=[{"id": "1", "name": "Existing"}], urls=["https://keep.me"]))
        self.assertEqual(len(stash.updates), 1)
        sid, tag_ids, urls = stash.updates[0]
        self.assertIn("1", tag_ids)
        self.assertIn("5", tag_ids)
        self.assertEqual(len(tag_ids), 4)  # existing + tracker + category + hd
        self.assertEqual(urls, ["https://keep.me", "https://e.org/1"])

    def test_idempotent(self):
        stash = FakeStash({"example.org": "1", "movies": "2", "hd": "3"})
        s = self.make(stash)
        tags = [{"id": "1", "name": "example.org"}, {"id": "2", "name": "Movies"}, {"id": "3", "name": "hd"}]
        s.process_scene(self.scene(tags=tags, urls=["https://e.org/1"]))
        self.assertEqual(stash.updates, [])
        self.assertEqual(s.stats["updated"], 0)

    def test_dry_run_writes_nothing(self):
        stash = FakeStash()
        s = self.make(stash, dry_run=True)
        s.process_scene(self.scene())
        self.assertEqual(stash.updates, [])
        self.assertEqual(stash.tags, {})
        self.assertEqual(s.stats["updated"], 1)

    def test_unmatched(self):
        stash = FakeStash()
        s = self.make(stash)
        s.process_scene(self.scene(files=[{"path": "/data/nope.mp4", "size": 1}]))
        self.assertEqual(s.stats["unmatched"], 1)
        self.assertEqual(stash.updates, [])


if __name__ == "__main__":
    unittest.main()
