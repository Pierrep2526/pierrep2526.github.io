#!/usr/bin/env python3
"""stash-qbt: tag Stash scenes with metadata from qBittorrent.

Standard library only, so it runs inside the stock Stash container.
Invoked by Stash with the plugin input JSON on stdin (interface: raw).
"""

import http.cookiejar
import json
import os
import posixpath
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

PLUGIN_IDS = ("stash_qbt", "stash-qbt")
CACHE_VERSION = 1
CACHE_NAME = "torrent_cache.json"
PARENT_TAGS = {
    "tracker": "Tracker",
    "category": "qBittorrent Category",
    "tag": "qBittorrent Tag",
}
TRACKER_HOST_PREFIXES = ("tracker.", "announce.", "www.")


# --------------------------------------------------------------------------- logging

def _log(level, msg):
    sys.stderr.write(f"\x01{level}\x02{msg}\n")
    sys.stderr.flush()


def log_debug(msg):
    _log("d", msg)


def log_info(msg):
    _log("i", msg)


def log_warn(msg):
    _log("w", msg)


def log_error(msg):
    _log("e", msg)


def log_progress(fraction):
    _log("p", f"{max(0.0, min(1.0, fraction)):.4f}")


# --------------------------------------------------------------------------- pure helpers

def norm_path(path):
    """Normalise a path for comparison: forward slashes, no trailing slash, no '..'."""
    if not path:
        return ""
    p = path.replace("\\", "/")
    p = posixpath.normpath(p)
    return p


def parse_path_map(spec):
    """'/a=>/b;/c=>/d' -> [('/a', '/b'), ('/c', '/d')], longest source prefix first."""
    pairs = []
    for chunk in (spec or "").split(";"):
        chunk = chunk.strip()
        if not chunk:
            continue
        if "=>" not in chunk:
            raise ValueError(f"invalid pathMap entry (missing '=>'): {chunk!r}")
        src, dst = chunk.split("=>", 1)
        src, dst = norm_path(src.strip()), norm_path(dst.strip())
        if not src or not dst:
            raise ValueError(f"invalid pathMap entry: {chunk!r}")
        pairs.append((src, dst))
    pairs.sort(key=lambda p: len(p[0]), reverse=True)
    return pairs


def remap_path(path, pairs):
    """Replace the longest matching qBittorrent prefix with its Stash prefix."""
    p = norm_path(path)
    for src, dst in pairs:
        if src == "/":
            return norm_path(dst + p)
        if p == src or p.startswith(src + "/"):
            return norm_path(dst + p[len(src):])
    return p


def tracker_domain(url):
    """Return the tracker hostname without passkeys/ports and common prefixes."""
    if not url or url.startswith("** ["):  # DHT / PeX / LSD pseudo-trackers
        return None
    try:
        host = urllib.parse.urlsplit(url.strip()).hostname
    except ValueError:
        return None
    if not host:
        return None
    host = host.lower().rstrip(".")
    for prefix in TRACKER_HOST_PREFIXES:
        if host.startswith(prefix) and host.count(".") >= 2:
            host = host[len(prefix):]
            break
    return host


def pick_tracker(trackers):
    """Choose a tracker domain from /torrents/trackers output, preferring working ones."""
    real = [t for t in trackers or [] if tracker_domain(t.get("url", ""))]
    if not real:
        return None
    # status: 0 disabled, 1 not contacted, 2 working, 3 updating, 4 not working
    real.sort(key=lambda t: (0 if t.get("status") == 2 else 1, t.get("tier", 0)))
    return tracker_domain(real[0]["url"])


def split_qbt_tags(tags):
    if not tags:
        return []
    seen, out = set(), []
    for t in tags.split(","):
        t = t.strip()
        if t and t.lower() not in seen:
            seen.add(t.lower())
            out.append(t)
    return out


def comment_url(comment):
    if not comment:
        return None
    c = comment.strip()
    if re.match(r"^https?://\S+$", c, re.IGNORECASE):
        return c
    return None


def derive_metadata(torrent, cached, settings):
    """Return (list of (kind, tag_name), list of urls) for one torrent."""
    prefix = settings.get("tagPrefix") or ""
    tags = []
    if not settings.get("disableTrackerTags") and cached.get("tracker"):
        tags.append(("tracker", prefix + cached["tracker"]))
    if not settings.get("disableCategoryTags") and (torrent.get("category") or "").strip():
        tags.append(("category", prefix + torrent["category"].strip()))
    if not settings.get("disableQbtTags"):
        for t in split_qbt_tags(torrent.get("tags")):
            tags.append(("tag", prefix + t))
    urls = []
    if not settings.get("disableUrls"):
        u = comment_url(cached.get("comment"))
        if u:
            urls.append(u)
    return tags, urls


class TorrentIndex:
    """Maps Stash-side file paths (and basename+size) to torrent hashes."""

    def __init__(self, torrents, cache, pairs):
        self.by_path = {}
        self.by_name_size = {}
        for t in torrents:
            h = t["hash"]
            entry = cache.get(h)
            if not entry:
                continue
            save = norm_path(t.get("save_path") or "")
            for name, size in entry.get("files", []):
                full = remap_path(save + "/" + name, pairs)
                self.by_path[full] = h
                key = (posixpath.basename(full), int(size))
                self.by_name_size.setdefault(key, set()).add(h)

    def match(self, path, size, allow_fallback=True):
        """Return (hash, how) or (None, None)."""
        p = norm_path(path)
        h = self.by_path.get(p)
        if h:
            return h, "path"
        if allow_fallback and size is not None:
            hs = self.by_name_size.get((posixpath.basename(p), int(size)))
            if hs and len(hs) == 1:
                return next(iter(hs)), "fallback"
        return None, None


# --------------------------------------------------------------------------- qBittorrent

class QbtError(Exception):
    pass


class QbtClient:
    def __init__(self, base_url, username, password, timeout=60):
        if not base_url:
            raise QbtError("qBittorrent URL (qbtUrl) is not configured")
        self.base = base_url.rstrip("/")
        self.timeout = timeout
        self.opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar())
        )
        if username or password:
            self._login(username or "", password or "")

    def _request(self, path, params=None, data=None):
        url = self.base + path
        if params:
            url += "?" + urllib.parse.urlencode(params)
        body = urllib.parse.urlencode(data).encode() if data is not None else None
        req = urllib.request.Request(url, data=body, headers={"Referer": self.base})
        try:
            with self.opener.open(req, timeout=self.timeout) as resp:
                return resp.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            raise QbtError(f"qBittorrent {path} -> HTTP {e.code}") from e
        except urllib.error.URLError as e:
            raise QbtError(f"cannot reach qBittorrent at {self.base}: {e.reason}") from e

    def _login(self, username, password):
        text = self._request("/api/v2/auth/login", data={"username": username, "password": password})
        if text.strip().lower().startswith("fails"):
            raise QbtError("qBittorrent login failed (check username/password)")

    def _json(self, path, params=None):
        text = self._request(path, params)
        try:
            return json.loads(text)
        except json.JSONDecodeError as e:
            raise QbtError(f"unexpected response from {path}: {text[:200]!r}") from e

    def torrents(self):
        return self._json("/api/v2/torrents/info")

    def files(self, h):
        return self._json("/api/v2/torrents/files", {"hash": h})

    def trackers(self, h):
        return self._json("/api/v2/torrents/trackers", {"hash": h})

    def properties(self, h):
        return self._json("/api/v2/torrents/properties", {"hash": h})


# --------------------------------------------------------------------------- cache

def load_cache(path):
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        if data.get("version") == CACHE_VERSION:
            return data.get("torrents", {})
    except FileNotFoundError:
        pass
    except (OSError, ValueError) as e:
        log_warn(f"ignoring unreadable cache {path}: {e}")
    return {}


def save_cache(path, torrents):
    tmp = f"{path}.{os.getpid()}.tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"version": CACHE_VERSION, "torrents": torrents}, f)
        os.replace(tmp, path)
    except OSError as e:
        log_warn(f"could not write cache {path}: {e}")
        try:
            os.remove(tmp)
        except OSError:
            pass


def refresh_cache(qbt, torrents, cache, cache_path, show_progress):
    """Fetch per-torrent details for hashes not yet cached; drop vanished hashes."""
    live = {t["hash"] for t in torrents}
    for h in list(cache):
        if h not in live:
            del cache[h]
    missing = [t for t in torrents if t["hash"] not in cache]
    if missing:
        log_info(f"fetching details for {len(missing)} uncached torrent(s)")
    for i, t in enumerate(missing, 1):
        h = t["hash"]
        try:
            files = qbt.files(h)
            if not files:  # metadata not downloaded yet (magnet); retry next run
                continue
            props = qbt.properties(h)
            trackers = qbt.trackers(h)
        except QbtError as e:
            log_warn(f"skipping torrent {t.get('name', h)}: {e}")
            continue
        cache[h] = {
            "files": [[f["name"], f["size"]] for f in files],
            "tracker": pick_tracker(trackers),
            "comment": props.get("comment") or "",
        }
        if i % 200 == 0:
            save_cache(cache_path, cache)
            if show_progress:
                log_progress(0.5 * i / len(missing))
    save_cache(cache_path, cache)


# --------------------------------------------------------------------------- Stash

class StashClient:
    def __init__(self, conn):
        scheme = conn.get("Scheme") or "http"
        host = conn.get("Host") or "localhost"
        if host in ("0.0.0.0", "::", ""):
            host = "localhost"
        if ":" in host and not host.startswith("["):
            host = f"[{host}]"
        self.url = f"{scheme}://{host}:{conn.get('Port') or 9999}/graphql"
        self.headers = {"Content-Type": "application/json", "Accept": "application/json"}
        cookie = conn.get("SessionCookie") or {}
        if cookie.get("Name") and cookie.get("Value"):
            self.headers["Cookie"] = f"{cookie['Name']}={cookie['Value']}"
        if conn.get("ApiKey"):
            self.headers["ApiKey"] = conn["ApiKey"]

    def gql(self, query, variables=None):
        body = json.dumps({"query": query, "variables": variables or {}}).encode()
        req = urllib.request.Request(self.url, data=body, headers=self.headers)
        with urllib.request.urlopen(req, timeout=120) as resp:
            out = json.loads(resp.read())
        if out.get("errors"):
            raise RuntimeError(f"GraphQL error: {out['errors']}")
        return out["data"]

    def plugin_settings(self):
        data = self.gql("query { configuration { plugins } }")
        plugins = data["configuration"].get("plugins") or {}
        for pid in PLUGIN_IDS:
            if pid in plugins:
                return plugins[pid] or {}
        return {}

    SCENE_FIELDS = "id urls tags { id name } files { path size }"

    def find_scenes_page(self, page, per_page):
        q = (
            "query($f: FindFilterType) { findScenes(filter: $f) { count scenes { "
            + self.SCENE_FIELDS
            + " } } }"
        )
        data = self.gql(q, {"f": {"page": page, "per_page": per_page, "sort": "id", "direction": "ASC"}})
        return data["findScenes"]

    def find_scene(self, scene_id):
        q = "query($id: ID!) { findScene(id: $id) { " + self.SCENE_FIELDS + " } }"
        return self.gql(q, {"id": str(scene_id)})["findScene"]

    def find_tag_id(self, name):
        q = (
            "query($tf: TagFilterType) { findTags(tag_filter: $tf, filter: {per_page: 1}) "
            "{ tags { id } } }"
        )
        for field in ("name", "aliases"):
            tags = self.gql(q, {"tf": {field: {"value": name, "modifier": "EQUALS"}}})["findTags"]["tags"]
            if tags:
                return tags[0]["id"]
        return None

    def create_tag(self, name, parent_id=None):
        inp = {"name": name}
        if parent_id:
            inp["parent_ids"] = [parent_id]
        q = "mutation($i: TagCreateInput!) { tagCreate(input: $i) { id } }"
        return self.gql(q, {"i": inp})["tagCreate"]["id"]

    def update_scene(self, scene_id, tag_ids, urls):
        q = "mutation($i: SceneUpdateInput!) { sceneUpdate(input: $i) { id } }"
        self.gql(q, {"i": {"id": scene_id, "tag_ids": tag_ids, "urls": urls}})


class TagResolver:
    def __init__(self, stash, use_parents, dry_run):
        self.stash = stash
        self.use_parents = use_parents
        self.dry_run = dry_run
        self.cache = {}
        self.parent_ids = {}

    def _get_or_create(self, name, parent_id=None):
        key = name.lower()
        if key in self.cache:
            return self.cache[key]
        tid = self.stash.find_tag_id(name)
        if tid is None and not self.dry_run:
            tid = self.stash.create_tag(name, parent_id)
            log_info(f"created tag '{name}'")
        self.cache[key] = tid
        return tid

    def resolve(self, kind, name):
        """Return tag id, or None in dry-run mode when the tag doesn't exist yet."""
        parent_id = None
        if self.use_parents:
            if kind not in self.parent_ids:
                self.parent_ids[kind] = self._get_or_create(PARENT_TAGS[kind])
            parent_id = self.parent_ids[kind]
        return self._get_or_create(name, parent_id)


# --------------------------------------------------------------------------- core

class Syncer:
    def __init__(self, stash, settings, plugin_dir, dry_run):
        self.stash = stash
        self.settings = settings
        self.dry_run = dry_run
        self.pairs = parse_path_map(settings.get("pathMap"))
        self.allow_fallback = not settings.get("disableFallbackMatch")
        self.tags = TagResolver(stash, bool(settings.get("createParentTags")), dry_run)
        self.cache_path = os.path.join(plugin_dir, CACHE_NAME)
        self.stats = {"scenes": 0, "matched_path": 0, "matched_fallback": 0, "updated": 0, "unmatched": 0}

    def load_torrents(self, show_progress):
        qbt = QbtClient(
            self.settings.get("qbtUrl"),
            self.settings.get("qbtUsername"),
            self.settings.get("qbtPassword"),
        )
        torrents = qbt.torrents()
        self.torrents = {t["hash"]: t for t in torrents}
        cache = load_cache(self.cache_path)
        refresh_cache(qbt, torrents, cache, self.cache_path, show_progress)
        self.cache = cache
        self.index = TorrentIndex(torrents, cache, self.pairs)
        log_info(f"indexed {len(self.index.by_path)} files from {len(torrents)} torrents")

    def process_scene(self, scene):
        self.stats["scenes"] += 1
        hashes, how = [], None
        for f in scene.get("files") or []:
            h, m = self.index.match(f["path"], f.get("size"), self.allow_fallback)
            if h and h not in hashes:
                hashes.append(h)
                how = how or m
        if not hashes:
            self.stats["unmatched"] += 1
            files = scene.get("files") or []
            if files:
                log_debug(f"scene {scene['id']}: no torrent for {files[0]['path']}")
            return
        self.stats["matched_path" if how == "path" else "matched_fallback"] += 1

        existing_ids = [t["id"] for t in scene.get("tags") or []]
        existing_names = {t["name"].lower() for t in scene.get("tags") or []}
        existing_urls = list(scene.get("urls") or [])

        new_ids, new_tag_names, new_urls = list(existing_ids), [], list(existing_urls)
        for h in hashes:
            tags, urls = derive_metadata(self.torrents[h], self.cache[h], self.settings)
            for kind, name in tags:
                if name.lower() in existing_names or name in new_tag_names:
                    continue
                tid = self.tags.resolve(kind, name)
                if tid is not None and tid in new_ids:
                    continue
                if tid is not None:
                    new_ids.append(tid)
                new_tag_names.append(name)
            for u in urls:
                if u not in new_urls:
                    new_urls.append(u)

        added_urls = new_urls[len(existing_urls):]
        if not new_tag_names and not added_urls:
            return
        self.stats["updated"] += 1
        names = ", ".join(self.torrents[h].get("name", h) for h in hashes)
        msg = f"scene {scene['id']} [{names}] ({how}): +tags {new_tag_names} +urls {added_urls}"
        if self.dry_run:
            log_info("DRY RUN " + msg)
            return
        log_debug(msg)
        self.stash.update_scene(scene["id"], new_ids, new_urls)

    def sync_all(self):
        self.load_torrents(show_progress=True)
        per_page, page = 200, 1
        total = None
        while True:
            res = self.stash.find_scenes_page(page, per_page)
            total = res["count"]
            for s in res["scenes"]:
                self.process_scene(s)
            if total:
                log_progress(0.5 + 0.5 * min(1.0, page * per_page / total))
            if page * per_page >= total or not res["scenes"]:
                break
            page += 1
        self.report()

    def sync_one(self, scene_id):
        scene = self.stash.find_scene(scene_id)
        if not scene:
            log_warn(f"scene {scene_id} not found")
            return
        self.load_torrents(show_progress=False)
        self.process_scene(scene)

    def report(self):
        s = self.stats
        verb = "would update" if self.dry_run else "updated"
        log_info(
            f"done: {s['scenes']} scenes, {s['matched_path']} matched by path, "
            f"{s['matched_fallback']} by filename+size, {s['unmatched']} unmatched, {verb} {s['updated']}"
        )


def main():
    raw = sys.stdin.read()
    plugin_input = json.loads(raw) if raw.strip() else {}
    conn = plugin_input.get("server_connection") or {}
    args = plugin_input.get("args") or {}
    plugin_dir = conn.get("PluginDir") or os.path.dirname(os.path.abspath(__file__))
    hook = args.get("hookContext")
    mode = args.get("mode") or ("hook" if hook else "sync")

    if mode == "clearcache":
        try:
            os.remove(os.path.join(plugin_dir, CACHE_NAME))
            log_info("torrent cache cleared")
        except FileNotFoundError:
            log_info("no torrent cache to clear")
        return 0

    stash = StashClient(conn)
    settings = stash.plugin_settings()
    if mode == "hook" and not settings.get("qbtUrl"):
        return 0  # not configured yet; stay quiet during scans
    start = time.time()
    try:
        syncer = Syncer(stash, settings, plugin_dir, dry_run=(mode == "dryrun"))
        if mode == "hook":
            if not hook or not hook.get("id"):
                log_warn("hook invoked without a scene id")
                return 0
            syncer.sync_one(hook["id"])
        elif mode in ("sync", "dryrun"):
            syncer.sync_all()
        else:
            log_error(f"unknown mode {mode!r}")
            return 1
    except (QbtError, ValueError) as e:
        log_error(str(e))
        return 1
    log_debug(f"finished in {time.time() - start:.1f}s")
    print(json.dumps({"output": "ok"}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
