#!/usr/bin/env python3
"""stash-qbt: tag Stash scenes with metadata from qBittorrent.

Standard library only, so it runs inside the stock Stash container.
Invoked by Stash with the plugin input JSON on stdin (interface: raw).
"""

from __future__ import annotations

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
# typing generics (Dict, List, ...) keep module-level aliases valid on Python 3.8,
# which older Stash images still ship.
from typing import Any, Dict, List, Literal, Optional, Set, Tuple, TypedDict

PLUGIN_IDS: Tuple[str, ...] = ("stash_qbt", "stash-qbt")
CACHE_VERSION = 1
CACHE_NAME = "torrent_cache.json"
TagKind = Literal["tracker", "category", "tag"]
MatchKind = Literal["path", "fallback"]
PARENT_TAGS: Dict[TagKind, str] = {
    "tracker": "Tracker",
    "category": "qBittorrent Category",
    "tag": "qBittorrent Tag",
}
TRACKER_HOST_PREFIXES: Tuple[str, ...] = ("tracker.", "announce.", "www.")

Settings = Dict[str, Any]
PathPairs = List[Tuple[str, str]]


class Torrent(TypedDict, total=False):
    """Subset of a /api/v2/torrents/info entry."""

    hash: str
    name: str
    save_path: str
    category: str
    tags: str
    state: str


class Tracker(TypedDict, total=False):
    """Subset of a /api/v2/torrents/trackers entry."""

    url: str
    status: int
    tier: int


class CacheEntry(TypedDict):
    files: List[Tuple[str, int]]
    tracker: Optional[str]
    comment: str


Cache = Dict[str, CacheEntry]


class SceneFile(TypedDict, total=False):
    path: str
    size: int


class SceneTag(TypedDict):
    id: str
    name: str


class Scene(TypedDict, total=False):
    id: str
    urls: List[str]
    tags: List[SceneTag]
    files: List[SceneFile]


class Stats(TypedDict):
    scenes: int
    matched_path: int
    matched_fallback: int
    updated: int
    unmatched: int


# --------------------------------------------------------------------------- logging

def _log(level: str, msg: str) -> None:
    sys.stderr.write(f"\x01{level}\x02{msg}\n")
    sys.stderr.flush()


def log_debug(msg: str) -> None:
    _log("d", msg)


def log_info(msg: str) -> None:
    _log("i", msg)


def log_warn(msg: str) -> None:
    _log("w", msg)


def log_error(msg: str) -> None:
    _log("e", msg)


_last_progress: List[float] = [-1.0, 0.0]  # last value sent, when


def log_progress(fraction: float) -> None:
    """Update Stash's progress bar. Throttled to ~1% steps (or one update per 2s) so
    tasks over thousands of items don't flood Stash with progress lines."""
    f = max(0.0, min(1.0, fraction))
    last, when = _last_progress
    now = time.time()
    if f == last or (f < 1.0 and abs(f - last) < 0.01 and now - when < 2.0):
        return
    _last_progress[0], _last_progress[1] = f, now
    _log("p", f"{f:.3f}")


def fmt_bytes(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(n) < 1024 or unit == "TB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} TB"  # unreachable; keeps mypy happy


def fmt_duration(seconds: float) -> str:
    s = int(round(seconds))
    if s < 60:
        return f"{s}s"
    m, s = divmod(s, 60)
    if m < 60:
        return f"{m}m {s:02d}s"
    h, m = divmod(m, 60)
    return f"{h}h {m:02d}m"


def short_path(path: str, parts: int = 2) -> str:
    """Last `parts` components of a path, for readable log lines."""
    p = path.replace("\\", "/").rstrip("/").split("/")
    return "/".join(p[-parts:]) if len(p) > parts else path


class ProgressLog:
    """Drives Stash's progress bar on every step and logs a status line every `interval` seconds."""

    def __init__(self, label: str, total: int, interval: float = 30.0,
                 span: Tuple[float, float] = (0.0, 1.0)) -> None:
        self.label = label
        self.total = max(total, 0)
        self.interval = interval
        self.span = span
        self.done = 0
        self.started = time.time()
        self.last_log = self.started

    @property
    def elapsed(self) -> float:
        return time.time() - self.started

    def status(self) -> str:
        pct = 100.0 * self.done / self.total if self.total else 100.0
        rate = self.done / max(self.elapsed, 1e-6)
        line = f"{self.label}: {self.done:,}/{self.total:,} ({pct:.0f}%), {rate:.1f}/s"
        if 0 < self.done < self.total:
            line += f", ~{fmt_duration((self.total - self.done) / rate)} left"
        return line

    def step(self, n: int = 1, extra: str = "") -> None:
        self.done += n
        lo, hi = self.span
        log_progress(lo + (hi - lo) * (self.done / self.total if self.total else 1.0))
        now = time.time()
        if now - self.last_log >= self.interval and self.done < self.total:
            self.last_log = now
            log_info(self.status() + extra)


# --------------------------------------------------------------------------- pure helpers

def norm_path(path: Optional[str]) -> str:
    """Normalise a path for comparison: forward slashes, no trailing slash, no '..'."""
    if not path:
        return ""
    return posixpath.normpath(path.replace("\\", "/"))


PATH_MAP_EXAMPLE = "/downloads -> /data/torrents, /mnt/seed -> /media/seed"
# Checked in order, so '=>' wins over the bare '=' it contains.
PATH_MAP_ARROWS: Tuple[str, ...] = ("->", "=>", "→", "=")


def _strip_quotes(s: str) -> str:
    s = s.strip()
    if len(s) >= 2 and s[0] == s[-1] and s[0] in "\"'":
        s = s[1:-1].strip()
    return s


def parse_path_map(spec: Optional[str]) -> PathPairs:
    """Parse 'qbt -> stash' pairs, longest qBittorrent prefix first.

    Pairs are separated by commas, semicolons or new lines; each pair uses
    '->', '=>', '→' or '='. Whitespace and quotes around paths are ignored:
    '/downloads -> /data, /mnt/seed => /media/seed'
    """
    pairs: PathPairs = []
    seen: Dict[str, str] = {}
    for chunk in re.split(r"[,;\n]", spec or ""):
        chunk = chunk.strip()
        if not chunk:
            continue
        arrow = next((a for a in PATH_MAP_ARROWS if a in chunk), None)
        if arrow is None:
            raise ValueError(
                f"path map entry {chunk!r} needs an arrow between the qBittorrent path "
                f"and the Stash path, e.g. {PATH_MAP_EXAMPLE!r}"
            )
        src_raw, dst_raw = chunk.split(arrow, 1)
        src, dst = norm_path(_strip_quotes(src_raw)), norm_path(_strip_quotes(dst_raw))
        if not src or not dst:
            raise ValueError(
                f"path map entry {chunk!r} is missing a path on one side, e.g. {PATH_MAP_EXAMPLE!r}"
            )
        if src in seen and seen[src] != dst:
            raise ValueError(f"path map maps {src!r} twice ({seen[src]!r} and {dst!r})")
        if src not in seen:
            seen[src] = dst
            pairs.append((src, dst))
    pairs.sort(key=lambda p: len(p[0]), reverse=True)
    return pairs


def remap_path(path: str, pairs: PathPairs) -> str:
    """Replace the longest matching qBittorrent prefix with its Stash prefix."""
    p = norm_path(path)
    for src, dst in pairs:
        if src == "/":
            return norm_path(dst + p)
        if p == src or p.startswith(src + "/"):
            return norm_path(dst + p[len(src):])
    return p


def tracker_domain(url: Optional[str]) -> Optional[str]:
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


def pick_tracker(trackers: Optional[List[Tracker]]) -> Optional[str]:
    """Choose a tracker domain from /torrents/trackers output, preferring working ones."""
    real = [t for t in trackers or [] if tracker_domain(t.get("url", ""))]
    if not real:
        return None
    # status: 0 disabled, 1 not contacted, 2 working, 3 updating, 4 not working
    real.sort(key=lambda t: (0 if t.get("status") == 2 else 1, t.get("tier", 0)))
    return tracker_domain(real[0].get("url"))


def split_qbt_tags(tags: Optional[str]) -> List[str]:
    if not tags:
        return []
    seen: Set[str] = set()
    out: List[str] = []
    for t in tags.split(","):
        t = t.strip()
        if t and t.lower() not in seen:
            seen.add(t.lower())
            out.append(t)
    return out


def comment_url(comment: Optional[str]) -> Optional[str]:
    if not comment:
        return None
    c = comment.strip()
    if re.match(r"^https?://\S+$", c, re.IGNORECASE):
        return c
    return None


def derive_metadata(
    torrent: Torrent, cached: CacheEntry, settings: Settings
) -> Tuple[List[Tuple[TagKind, str]], List[str]]:
    """Return (list of (kind, tag_name), list of urls) for one torrent."""
    prefix: str = settings.get("tagPrefix") or ""
    tags: List[Tuple[TagKind, str]] = []
    tracker = cached.get("tracker")
    if not settings.get("disableTrackerTags") and tracker:
        tags.append(("tracker", prefix + tracker))
    category = (torrent.get("category") or "").strip()
    if not settings.get("disableCategoryTags") and category:
        tags.append(("category", prefix + category))
    if not settings.get("disableQbtTags"):
        for t in split_qbt_tags(torrent.get("tags")):
            tags.append(("tag", prefix + t))
    urls: List[str] = []
    if not settings.get("disableUrls"):
        u = comment_url(cached.get("comment"))
        if u:
            urls.append(u)
    return tags, urls


def suggest_path_map(pairs: List[Tuple[str, str]]) -> List[Tuple[str, str, int]]:
    """From (qBittorrent path, Stash path) pairs of the same files, infer prefix mappings.

    Strips the longest common trailing path components of each pair and counts the
    remaining prefixes: ('/downloads/P/a.mp4', '/data/t/P/a.mp4') -> ('/downloads', '/data/t').
    Returns (qbt prefix, stash prefix, file count), most common first.
    """
    counts: Dict[Tuple[str, str], int] = {}
    for qp, sp in pairs:
        q, st = norm_path(qp).split("/"), norm_path(sp).split("/")
        n = 0
        while n < min(len(q), len(st)) - 1 and q[-1 - n] == st[-1 - n]:
            n += 1
        if n == 0:
            continue
        key = ("/".join(q[:-n]) or "/", "/".join(st[:-n]) or "/")
        if key[0] != key[1]:
            counts[key] = counts.get(key, 0) + 1
    return sorted(((a, b, c) for (a, b), c in counts.items()), key=lambda x: (-x[2], x[0]))


class TorrentIndex:
    """Maps Stash-side file paths (and basename+size) to torrent hashes."""

    def __init__(self, torrents: List[Torrent], cache: Cache, pairs: PathPairs) -> None:
        self.by_path: Dict[str, str] = {}
        # Stash-side path -> (torrent hash, file index within the torrent)
        self.locations: Dict[str, Tuple[str, int]] = {}
        self.by_name_size: Dict[Tuple[str, int], Set[str]] = {}
        # (basename, size) -> qBittorrent's own path (before the path map), for diagnostics
        self.qbt_paths: Dict[Tuple[str, int], str] = {}
        for t in torrents:
            h = t["hash"]
            entry = cache.get(h)
            if not entry:
                continue
            save = norm_path(t.get("save_path") or "")
            for file_index, (name, size) in enumerate(entry.get("files", [])):
                full = remap_path(save + "/" + name, pairs)
                self.by_path[full] = h
                self.locations[full] = (h, file_index)
                key = (posixpath.basename(full), int(size))
                self.by_name_size.setdefault(key, set()).add(h)
                self.qbt_paths[key] = norm_path(save + "/" + name)

    def qbt_path(self, path: str, size: Optional[int]) -> Optional[str]:
        """qBittorrent's path for the file a filename+size fallback would match, if unique."""
        if size is None:
            return None
        key = (posixpath.basename(norm_path(path)), int(size))
        hs = self.by_name_size.get(key)
        return self.qbt_paths.get(key) if hs and len(hs) == 1 else None

    def example_path(self) -> Optional[str]:
        return next(iter(self.by_path), None)

    def locate(self, path: str) -> Optional[Tuple[str, int]]:
        """Exact-path lookup returning (torrent hash, file index); no filename+size fallback."""
        return self.locations.get(norm_path(path))

    def match(
        self, path: str, size: Optional[int], allow_fallback: bool = True
    ) -> Tuple[Optional[str], Optional[MatchKind]]:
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
    def __init__(
        self,
        base_url: Optional[str],
        username: Optional[str],
        password: Optional[str],
        timeout: float = 60,
    ) -> None:
        if not base_url:
            raise QbtError("qBittorrent URL (qbtUrl) is not configured")
        self.base: str = base_url.rstrip("/")
        self.timeout = timeout
        self.opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar())
        )
        if username or password:
            self._login(username or "", password or "")

    def _request(
        self,
        path: str,
        params: Optional[Dict[str, str]] = None,
        data: Optional[Dict[str, str]] = None,
    ) -> str:
        url = self.base + path
        if params:
            url += "?" + urllib.parse.urlencode(params)
        body = urllib.parse.urlencode(data).encode() if data is not None else None
        req = urllib.request.Request(url, data=body, headers={"Referer": self.base})
        try:
            with self.opener.open(req, timeout=self.timeout) as resp:
                raw: bytes = resp.read()
                return raw.decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            raise QbtError(f"qBittorrent {path} -> HTTP {e.code}") from e
        except urllib.error.URLError as e:
            raise QbtError(f"cannot reach qBittorrent at {self.base}: {e.reason}") from e

    def _login(self, username: str, password: str) -> None:
        text = self._request("/api/v2/auth/login", data={"username": username, "password": password})
        if text.strip().lower().startswith("fails"):
            raise QbtError("qBittorrent login failed (check username/password)")

    def _json(self, path: str, params: Optional[Dict[str, str]] = None) -> Any:
        text = self._request(path, params)
        try:
            return json.loads(text)
        except json.JSONDecodeError as e:
            raise QbtError(f"unexpected response from {path}: {text[:200]!r}") from e

    def torrents(self) -> List[Torrent]:
        result: List[Torrent] = self._json("/api/v2/torrents/info")
        return result

    def files(self, h: str) -> List[Dict[str, Any]]:
        result: List[Dict[str, Any]] = self._json("/api/v2/torrents/files", {"hash": h})
        return result

    def trackers(self, h: str) -> List[Tracker]:
        result: List[Tracker] = self._json("/api/v2/torrents/trackers", {"hash": h})
        return result

    def properties(self, h: str) -> Dict[str, Any]:
        result: Dict[str, Any] = self._json("/api/v2/torrents/properties", {"hash": h})
        return result

    def delete_torrents(self, hashes: List[str], delete_files: bool) -> None:
        """Remove torrents from qBittorrent, optionally deleting their data."""
        self._request(
            "/api/v2/torrents/delete",
            data={"hashes": "|".join(hashes), "deleteFiles": "true" if delete_files else "false"},
        )

    def recheck(self, hashes: List[str]) -> None:
        """Verify the torrents' data; qBittorrent re-downloads pieces that fail."""
        self._request("/api/v2/torrents/recheck", data={"hashes": "|".join(hashes)})

    def start(self, hashes: List[str]) -> None:
        """Start (resume) torrents. qBittorrent 5 calls this 'start', 4.x 'resume'."""
        try:
            self._request("/api/v2/torrents/start", data={"hashes": "|".join(hashes)})
        except QbtError as e:
            if "HTTP 404" not in str(e):
                raise
            self._request("/api/v2/torrents/resume", data={"hashes": "|".join(hashes)})

    def set_file_priority(self, h: str, file_ids: List[int], priority: int) -> None:
        """Set file priority by index; 0 means 'do not download'."""
        self._request(
            "/api/v2/torrents/filePrio",
            data={"hash": h, "id": "|".join(str(i) for i in file_ids), "priority": str(priority)},
        )


# --------------------------------------------------------------------------- cache

def load_cache(path: str) -> Cache:
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        if data.get("version") == CACHE_VERSION:
            torrents: Cache = data.get("torrents", {})
            return torrents
    except FileNotFoundError:
        pass
    except (OSError, ValueError) as e:
        log_warn(f"ignoring unreadable cache {path}: {e}")
    return {}


def save_cache(path: str, torrents: Cache) -> None:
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


def refresh_cache(
    qbt: QbtClient, torrents: List[Torrent], cache: Cache, cache_path: str, show_progress: bool
) -> None:
    """Fetch per-torrent details for hashes not yet cached; drop vanished hashes."""
    live = {t["hash"] for t in torrents}
    for h in list(cache):
        if h not in live:
            del cache[h]
    missing = [t for t in torrents if t["hash"] not in cache]
    if missing:
        log_info(f"fetching details for {len(missing):,} new torrent(s); later runs reuse them")
    progress = ProgressLog("fetching torrent details", len(missing), span=(0.0, 0.5 if show_progress else 0.0))
    skipped = 0
    for i, t in enumerate(missing, 1):
        h = t["hash"]
        try:
            files = qbt.files(h)
            if not files:  # metadata not downloaded yet (magnet); retry next run
                skipped += 1
                progress.step()
                continue
            props = qbt.properties(h)
            trackers = qbt.trackers(h)
        except QbtError as e:
            log_warn(f"skipping torrent '{t.get('name', h)}': {e}")
            skipped += 1
            progress.step()
            continue
        cache[h] = {
            "files": [(str(f["name"]), int(f["size"])) for f in files],
            "tracker": pick_tracker(trackers),
            "comment": props.get("comment") or "",
        }
        progress.step()
        if i % 200 == 0:
            save_cache(cache_path, cache)
    save_cache(cache_path, cache)
    if missing:
        log_info(f"fetched {len(missing) - skipped:,} torrent(s) in {fmt_duration(progress.elapsed)}"
                 + (f"; {skipped} without metadata yet, retried next run" if skipped else ""))


# --------------------------------------------------------------------------- Stash

class StashClient:
    SCENE_FIELDS = "id urls tags { id name } files { path size }"

    def __init__(self, conn: Dict[str, Any]) -> None:
        scheme: str = conn.get("Scheme") or "http"
        host: str = conn.get("Host") or "localhost"
        if host in ("0.0.0.0", "::", ""):
            host = "localhost"
        if ":" in host and not host.startswith("["):
            host = f"[{host}]"
        self.url = f"{scheme}://{host}:{conn.get('Port') or 9999}/graphql"
        self.headers: Dict[str, str] = {"Content-Type": "application/json", "Accept": "application/json"}
        cookie: Dict[str, str] = conn.get("SessionCookie") or {}
        if cookie.get("Name") and cookie.get("Value"):
            self.headers["Cookie"] = f"{cookie['Name']}={cookie['Value']}"
        if conn.get("ApiKey"):
            self.headers["ApiKey"] = str(conn["ApiKey"])

    def gql(self, query: str, variables: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        body = json.dumps({"query": query, "variables": variables or {}}).encode()
        req = urllib.request.Request(self.url, data=body, headers=self.headers)
        with urllib.request.urlopen(req, timeout=120) as resp:
            out: Dict[str, Any] = json.loads(resp.read())
        if out.get("errors"):
            raise RuntimeError(f"GraphQL error: {out['errors']}")
        data: Dict[str, Any] = out["data"]
        return data

    def plugin_settings(self, plugin_ids: Tuple[str, ...] = PLUGIN_IDS) -> Settings:
        data = self.gql("query { configuration { plugins } }")
        plugins: Dict[str, Settings] = data["configuration"].get("plugins") or {}
        for pid in plugin_ids:
            if pid in plugins:
                return plugins[pid] or {}
        return {}

    def find_scenes_page(self, page: int, per_page: int) -> Dict[str, Any]:
        q = (
            "query($f: FindFilterType) { findScenes(filter: $f) { count scenes { "
            + self.SCENE_FIELDS
            + " } } }"
        )
        data = self.gql(q, {"f": {"page": page, "per_page": per_page, "sort": "id", "direction": "ASC"}})
        result: Dict[str, Any] = data["findScenes"]
        return result

    def find_scene(self, scene_id: str) -> Optional[Scene]:
        q = "query($id: ID!) { findScene(id: $id) { " + self.SCENE_FIELDS + " } }"
        scene: Optional[Scene] = self.gql(q, {"id": str(scene_id)})["findScene"]
        return scene

    def find_tag_id(self, name: str) -> Optional[str]:
        q = (
            "query($tf: TagFilterType) { findTags(tag_filter: $tf, filter: {per_page: 1}) "
            "{ tags { id } } }"
        )
        for field in ("name", "aliases"):
            tags = self.gql(q, {"tf": {field: {"value": name, "modifier": "EQUALS"}}})["findTags"]["tags"]
            if tags:
                return str(tags[0]["id"])
        return None

    def create_tag(self, name: str, parent_id: Optional[str] = None) -> str:
        inp: Dict[str, Any] = {"name": name}
        if parent_id:
            inp["parent_ids"] = [parent_id]
        q = "mutation($i: TagCreateInput!) { tagCreate(input: $i) { id } }"
        return str(self.gql(q, {"i": inp})["tagCreate"]["id"])

    def update_scene(self, scene_id: str, tag_ids: List[str], urls: List[str]) -> None:
        q = "mutation($i: SceneUpdateInput!) { sceneUpdate(input: $i) { id } }"
        self.gql(q, {"i": {"id": scene_id, "tag_ids": tag_ids, "urls": urls}})


class TagResolver:
    def __init__(self, stash: StashClient, use_parents: bool, dry_run: bool) -> None:
        self.stash = stash
        self.use_parents = use_parents
        self.dry_run = dry_run
        self.cache: Dict[str, Optional[str]] = {}
        self.parent_ids: Dict[TagKind, Optional[str]] = {}

    def _get_or_create(self, name: str, parent_id: Optional[str] = None) -> Optional[str]:
        key = name.lower()
        if key in self.cache:
            return self.cache[key]
        tid = self.stash.find_tag_id(name)
        if tid is None and not self.dry_run:
            tid = self.stash.create_tag(name, parent_id)
            log_info(f"created tag '{name}'")
        self.cache[key] = tid
        return tid

    def resolve(self, kind: TagKind, name: str) -> Optional[str]:
        """Return tag id, or None in dry-run mode when the tag doesn't exist yet."""
        parent_id: Optional[str] = None
        if self.use_parents:
            if kind not in self.parent_ids:
                self.parent_ids[kind] = self._get_or_create(PARENT_TAGS[kind])
            parent_id = self.parent_ids[kind]
        return self._get_or_create(name, parent_id)


# --------------------------------------------------------------------------- core

class TorrentLibrary:
    """qBittorrent's torrents, their cached details, and the path index built from them.

    Also used by other plugins in this repo (e.g. media_health) to find the torrent
    behind a Stash file.
    """

    def __init__(self, qbt: QbtClient, torrents: List[Torrent], cache: Cache, index: TorrentIndex) -> None:
        self.qbt = qbt
        self.torrents: Dict[str, Torrent] = {t["hash"]: t for t in torrents}
        self.cache = cache
        self.index = index

    @classmethod
    def load(cls, settings: Settings, plugin_dir: str, show_progress: bool = False) -> "TorrentLibrary":
        """Connect to qBittorrent and refresh the torrent cache in plugin_dir."""
        qbt = QbtClient(settings.get("qbtUrl"), settings.get("qbtUsername"), settings.get("qbtPassword"))
        pairs = parse_path_map(settings.get("pathMap"))
        if pairs:
            log_info("path map: " + ", ".join(f"{s} -> {d}" for s, d in pairs))
        torrents = qbt.torrents()
        cache_path = os.path.join(plugin_dir, CACHE_NAME)
        cache = load_cache(cache_path)
        refresh_cache(qbt, torrents, cache, cache_path, show_progress)
        index = TorrentIndex(torrents, cache, pairs)
        log_info(f"indexed {len(index.by_path)} files from {len(torrents)} torrents")
        return cls(qbt, torrents, cache, index)


class Syncer:
    torrents: Dict[str, Torrent]
    cache: Cache
    index: TorrentIndex

    def __init__(self, stash: StashClient, settings: Settings, plugin_dir: str, dry_run: bool) -> None:
        self.stash = stash
        self.settings = settings
        self.dry_run = dry_run
        self.pairs = parse_path_map(settings.get("pathMap"))
        self.allow_fallback = not settings.get("disableFallbackMatch")
        self.tags = TagResolver(stash, bool(settings.get("createParentTags")), dry_run)
        self.plugin_dir = plugin_dir
        self.stats: Stats = {"scenes": 0, "matched_path": 0, "matched_fallback": 0, "updated": 0, "unmatched": 0}
        self.single = False  # the scan hook handles one scene: log its outcome at info level
        self.tags_added = 0
        self.urls_added = 0
        self.unmatched_examples: List[str] = []
        self.fallback_pairs: List[Tuple[str, str]] = []  # (qBittorrent path, Stash path)
        self.started = time.time()

    def load_torrents(self, show_progress: bool) -> None:
        lib = TorrentLibrary.load(self.settings, self.plugin_dir, show_progress)
        self.torrents, self.cache, self.index = lib.torrents, lib.cache, lib.index

    def process_scene(self, scene: Scene) -> None:
        self.stats["scenes"] += 1
        scene_id = scene["id"]
        files = scene.get("files") or []
        hashes: List[str] = []
        how: Optional[MatchKind] = None
        for f in files:
            h, m = self.index.match(f.get("path", ""), f.get("size"), self.allow_fallback)
            if h and h not in hashes:
                hashes.append(h)
                how = how or m
            if m == "fallback" and len(self.fallback_pairs) < 5000:
                qp = self.index.qbt_path(f.get("path", ""), f.get("size"))
                if qp:
                    self.fallback_pairs.append((qp, f.get("path", "")))
        if not hashes:
            self.stats["unmatched"] += 1
            if files:
                path = files[0].get("path", "")
                if len(self.unmatched_examples) < 5:
                    self.unmatched_examples.append(path)
                (log_info if self.single else log_debug)(f"scene {scene_id}: no torrent found for {path}")
            return
        self.stats["matched_path" if how == "path" else "matched_fallback"] += 1

        scene_tags = scene.get("tags") or []
        existing_names = {t["name"].lower() for t in scene_tags}
        existing_urls = list(scene.get("urls") or [])

        new_ids = [t["id"] for t in scene_tags]
        new_tag_names: List[str] = []
        new_urls = list(existing_urls)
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
        names = ", ".join(f"'{self.torrents[h].get('name', h)}'" for h in hashes)
        if not new_tag_names and not added_urls:
            (log_info if self.single else log_debug)(f"scene {scene_id}: already up to date ({names})")
            return
        self.stats["updated"] += 1
        self.tags_added += len(new_tag_names)
        self.urls_added += len(added_urls)
        via = "" if how == "path" else ", matched by name+size"
        changes = ", ".join(filter(None, [
            f"tags {', '.join(new_tag_names)}" if new_tag_names else "",
            f"URL {', '.join(added_urls)}" if added_urls else "",
        ]))
        msg = f"scene {scene_id} from {names}{via}: + {changes}"
        if self.dry_run:
            log_info("DRY RUN: " + msg)
            return
        (log_info if self.single else log_debug)(msg)
        self.stash.update_scene(scene_id, new_ids, new_urls)

    def sync_all(self) -> None:
        self.load_torrents(show_progress=True)
        per_page, page = 200, 1
        progress: Optional[ProgressLog] = None
        while True:
            res = self.stash.find_scenes_page(page, per_page)
            total: int = res["count"]
            scenes: List[Scene] = res["scenes"]
            if progress is None:
                log_info(f"matching {total:,} scenes")
                progress = ProgressLog("matching scenes", total, span=(0.5, 1.0))
            for s in scenes:
                self.process_scene(s)
                progress.step(extra=f", {self.stats['updated']:,} to update")
            if page * per_page >= total or not scenes:
                break
            page += 1
        self.report()

    def sync_one(self, scene_id: str) -> None:
        scene = self.stash.find_scene(scene_id)
        if not scene:
            log_warn(f"scene {scene_id} not found")
            return
        self.load_torrents(show_progress=False)
        self.single = True
        self.process_scene(scene)

    def report(self) -> None:
        s = self.stats
        verb = "would update" if self.dry_run else "updated"
        log_info(
            f"done in {fmt_duration(time.time() - self.started)}: {s['scenes']:,} scenes, "
            f"{s['matched_path']:,} matched by path, {s['matched_fallback']:,} by name+size, "
            f"{s['unmatched']:,} without a torrent"
        )
        log_info(f"{verb} {s['updated']:,} scene(s): +{self.tags_added:,} tag(s), +{self.urls_added:,} URL(s)")
        if self.unmatched_examples:
            examples = "; ".join(short_path(p, 3) for p in self.unmatched_examples)
            log_info(f"scenes without a torrent, e.g.: {examples} (set the log level to Debug to list all)")
        self.report_path_map()

    def report_path_map(self) -> None:
        """Help fix the path map: suggest one from name+size matches, or show what didn't line up."""
        s = self.stats
        current = ", ".join(f"{a} -> {b}" for a, b in self.pairs) or "(empty)"
        suggestions = suggest_path_map(self.fallback_pairs)
        if suggestions:
            top = ", ".join(f"{a} -> {b}" for a, b, _ in suggestions[:3])
            covered = sum(c for _, _, c in suggestions[:3])
            log_warn(
                f"{s['matched_fallback']:,} scene(s) only matched by file name and size. "
                f"This path map would match {covered:,} of them by path: {top} (current: {current})"
            )
        elif s["matched_path"] == 0 and s["unmatched"] and self.unmatched_examples:
            example = self.index.example_path()
            log_warn(
                "no scene matched a torrent by path; check the path map (current: " + current + "). "
                + (f"A torrent file maps to {example}, " if example else "qBittorrent reported no files, ")
                + f"while Stash has e.g. {self.unmatched_examples[0]}"
            )


def main() -> int:
    raw = sys.stdin.read()
    plugin_input: Dict[str, Any] = json.loads(raw) if raw.strip() else {}
    conn: Dict[str, Any] = plugin_input.get("server_connection") or {}
    args: Dict[str, Any] = plugin_input.get("args") or {}
    plugin_dir: str = conn.get("PluginDir") or os.path.dirname(os.path.abspath(__file__))
    hook: Optional[Dict[str, Any]] = args.get("hookContext")
    mode: str = args.get("mode") or ("hook" if hook else "sync")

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
            syncer.sync_one(str(hook["id"]))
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
