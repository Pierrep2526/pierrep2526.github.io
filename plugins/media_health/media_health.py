#!/usr/bin/env python3
"""media_health: find corrupt video files in Stash, tag them, and delete them on request.

Corrupt files that belong to a torrent can be rechecked in qBittorrent, which
re-downloads bad pieces. Deleting also cleans up qBittorrent. Both go through the
stash_qbt plugin, which must be installed next to this one (the plugin source
installs it as a dependency):
- a torrent whose only media files are being deleted is removed along with its data;
- in a multi-file torrent (a pack), only the corrupt files are set to
  "do not download", and the rest keep seeding.

Standard library only. Invoked by Stash with the plugin input JSON on stdin.
"""

from __future__ import annotations

import concurrent.futures
import json
import os
import posixpath
import re
import shutil
import subprocess
import sys
import time
from typing import Any, Callable, Dict, Iterator, List, NamedTuple, Optional, Set, Tuple, TypedDict

HERE = os.path.dirname(os.path.abspath(__file__))
# stash_qbt is installed as a sibling folder, both from the plugin source and in this repo.
sys.path.insert(0, os.path.join(HERE, "..", "stash_qbt"))

import stash_qbt as sq  # noqa: E402
from stash_qbt import log_debug, log_error, log_info, log_progress, log_warn  # noqa: E402

PLUGIN_IDS: Tuple[str, ...] = ("media_health",)
CACHE_NAME = "health_cache.json"
CACHE_VERSION = 1
DEFAULT_CORRUPT_TAG = "Corrupt"
DEFAULT_WORKERS = 2
DEFAULT_MAX_DELETES = 100

# Where to decode samples, as fractions of the duration, and for how long.
SAMPLE_POINTS: Tuple[float, ...] = (0.02, 0.25, 0.5, 0.75, 0.95)
SAMPLE_SECONDS = 2
# Seeking into open-GOP video can log one or two harmless errors; real damage logs many.
DECODE_ERROR_THRESHOLD = 5
MIN_DURATION = 0.1
PROBE_TIMEOUT = 60
DECODE_TIMEOUT = 120

REASON_UNREADABLE = "unreadable"
REASON_NO_VIDEO = "no video stream"
REASON_ZERO_DURATION = "zero duration"
REASON_DECODE = "decode errors"
REASON_TRUNCATED = "truncated"

MEDIA_EXTENSIONS = {
    ".mp4", ".m4v", ".mkv", ".avi", ".wmv", ".mov", ".mpg", ".mpeg", ".ts", ".m2ts",
    ".flv", ".webm", ".vob", ".3gp", ".ogv", ".divx", ".xvid", ".asf", ".rm", ".rmvb",
}


class FileHealth(TypedDict):
    size: int
    mod_time: str
    ok: bool
    reasons: List[str]
    detail: str


HealthCache = Dict[str, FileHealth]


class CheckResult(NamedTuple):
    ok: bool
    reasons: List[str]
    detail: str
    # False when the check itself could not finish (timeout, file missing): not cached.
    definitive: bool


class StashFile(TypedDict, total=False):
    id: str
    path: str
    size: int
    mod_time: str


class StashScene(TypedDict, total=False):
    id: str
    title: str
    tags: List[sq.SceneTag]
    files: List[StashFile]


# --------------------------------------------------------------------------- pure helpers

def probe_findings(returncode: int, stdout: str, stderr: str) -> Tuple[List[str], str, Optional[float]]:
    """Interpret `ffprobe -of json` output: (reasons, detail, duration)."""
    first_err = next((ln.strip() for ln in stderr.splitlines() if ln.strip()), "")
    if returncode != 0:
        return [REASON_UNREADABLE], first_err or f"ffprobe exited with {returncode}", None
    try:
        data: Dict[str, Any] = json.loads(stdout or "{}")
    except json.JSONDecodeError:
        return [REASON_UNREADABLE], "ffprobe returned invalid JSON", None
    streams = data.get("streams") or []
    if not any(s.get("codec_type") == "video" for s in streams):
        return [REASON_NO_VIDEO], "no video stream", None
    raw = (data.get("format") or {}).get("duration")
    try:
        duration: Optional[float] = float(raw) if raw not in (None, "N/A") else None
    except (TypeError, ValueError):
        duration = None
    if duration is not None and duration < MIN_DURATION:
        return [REASON_ZERO_DURATION], f"duration {duration:.3f}s", duration
    return [], "", duration


def count_error_lines(stderr: str) -> int:
    """Count ffmpeg error lines, expanding 'Last message repeated N times'."""
    n = 0
    for line in stderr.splitlines():
        line = line.strip()
        if not line:
            continue
        if line.startswith("Last message repeated"):
            parts = line.split()
            try:
                n += int(parts[3])
            except (IndexError, ValueError):
                n += 1
        else:
            n += 1
    return n


def progress_frames(stdout: str) -> int:
    """Final frame count from `ffmpeg -progress pipe:1` output."""
    frames = 0
    for line in stdout.splitlines():
        if line.startswith("frame="):
            try:
                frames = int(line.split("=", 1)[1].strip())
            except ValueError:
                pass
    return frames


def sample_times(duration: Optional[float]) -> List[float]:
    if not duration:
        return [0.0]
    latest = max(0.0, duration - SAMPLE_SECONDS)
    return sorted({round(min(duration * p, latest), 3) for p in SAMPLE_POINTS})


class Sample(NamedTuple):
    """Outcome of decoding SAMPLE_SECONDS of video starting at `at` seconds."""

    at: float
    returncode: int
    error_lines: int
    frames: int
    first_error: str

    @property
    def bad(self) -> bool:
        return self.returncode != 0 or self.error_lines >= DECODE_ERROR_THRESHOLD or self.frames == 0


def classify_samples(samples: List[Sample]) -> CheckResult:
    """Healthy if every sample decodes. If something fails, the file is truncated when
    nothing after the first failure decodes (the failing sample itself may straddle the
    cut and decode partly); otherwise it has decode errors."""
    first_bad = next((i for i, s in enumerate(samples) if s.bad), None)
    if first_bad is None:
        return CheckResult(True, [], "", True)
    s = samples[first_bad]
    why = s.first_error or ("no frames decoded" if s.frames == 0 else f"ffmpeg exited with {s.returncode}")

    def dead(x: Sample) -> bool:
        return x.frames == 0 or "ended prematurely" in x.first_error

    after = samples[first_bad + 1:]
    truncated = all(dead(x) for x in after) if after else dead(s)
    reason = REASON_TRUNCATED if truncated else REASON_DECODE
    return CheckResult(False, [reason], f"at {s.at:.0f}s: {why}", True)


def clean_ffmpeg(msg: str) -> str:
    """Drop ffmpeg's memory addresses: '[h264 @ 0x55d0c0]' -> '[h264]'."""
    return re.sub(r" @ 0x[0-9a-fA-F]+\]", "]", msg)


def is_media(name: str) -> bool:
    return posixpath.splitext(name.lower())[1] in MEDIA_EXTENSIONS


def cached_result(cache: HealthCache, f: StashFile) -> Optional[FileHealth]:
    entry = cache.get(str(f.get("id")))
    if entry and entry["size"] == f.get("size") and entry["mod_time"] == f.get("mod_time"):
        return entry
    return None


class Target(NamedTuple):
    scene_id: str
    label: str
    file_ids: List[str]


class TorrentAction(NamedTuple):
    hash: str
    name: str
    remove: bool  # True: remove torrent with data. False: skip file_indexes.
    file_indexes: List[int]
    file_names: List[str]


class SceneAction(NamedTuple):
    scene_id: str
    label: str
    delete_file: bool  # False when qBittorrent removes the data instead
    hashes: List[str]


class DeletionPlan(NamedTuple):
    torrents: List[TorrentAction]
    scenes: List[SceneAction]


def plan_deletion(
    targets: List[Target],
    locations: Dict[str, Optional[Tuple[str, int]]],
    live_files: Dict[str, List[Dict[str, Any]]],
    torrent_names: Dict[str, str],
) -> DeletionPlan:
    """Decide what to do in qBittorrent and Stash for the scenes being deleted.

    locations maps Stash file id -> (torrent hash, file index), or None when the
    file is not part of a torrent. live_files holds each affected torrent's
    current file list from qBittorrent (name, priority, index).
    """
    by_torrent: Dict[str, Set[int]] = {}
    for t in targets:
        for fid in t.file_ids:
            loc = locations.get(fid)
            if loc:
                by_torrent.setdefault(loc[0], set()).add(loc[1])

    torrent_actions: List[TorrentAction] = []
    removed: Set[str] = set()
    for h in sorted(by_torrent):
        files = live_files.get(h)
        if files is None:  # torrent vanished meanwhile
            continue
        doomed = by_torrent[h]
        indexed = [(int(f.get("index", pos)), f) for pos, f in enumerate(files)]
        names = [str(f.get("name", "")) for i, f in indexed if i in doomed]
        keep_media = [
            i for i, f in indexed
            if i not in doomed and int(f.get("priority", 1)) > 0 and is_media(str(f.get("name", "")))
        ]
        name = torrent_names.get(h, h)
        if keep_media:
            torrent_actions.append(TorrentAction(h, name, False, sorted(doomed), names))
        else:
            torrent_actions.append(TorrentAction(h, name, True, sorted(doomed), names))
            removed.add(h)

    scene_actions: List[SceneAction] = []
    for t in targets:
        locs = [locations.get(fid) for fid in t.file_ids]
        hashes = sorted({loc[0] for loc in locs if loc and loc[0] in live_files})
        all_removed = bool(locs) and all(loc is not None and loc[0] in removed for loc in locs)
        scene_actions.append(SceneAction(t.scene_id, t.label, not all_removed, hashes))
    return DeletionPlan(torrent_actions, scene_actions)


# --------------------------------------------------------------------------- media checks

def find_tool(name: str, configured: Optional[str], stash_dir: Optional[str]) -> Optional[str]:
    """Locate ffmpeg/ffprobe: Stash's configured path, then PATH, then Stash's config dir."""
    candidates = [configured] if configured else []
    on_path = shutil.which(name)
    if on_path:
        candidates.append(on_path)
    if stash_dir:
        candidates.append(os.path.join(stash_dir, name))
    for c in candidates:
        if c and os.path.isfile(c) and os.access(c, os.X_OK):
            return c
    return None


class Checker:
    def __init__(self, ffprobe: str, ffmpeg: str) -> None:
        self.ffprobe = ffprobe
        self.ffmpeg = ffmpeg

    def check(self, path: str) -> CheckResult:
        if not os.path.isfile(path):
            return CheckResult(False, [], f"file not found: {path}", definitive=False)
        try:
            probe = subprocess.run(
                [self.ffprobe, "-v", "error", "-show_entries", "format=duration:stream=codec_type",
                 "-of", "json", path],
                capture_output=True, text=True, errors="replace", timeout=PROBE_TIMEOUT,
            )
        except subprocess.TimeoutExpired:
            return CheckResult(False, [], "ffprobe timed out", definitive=False)
        reasons, detail, duration = probe_findings(probe.returncode, probe.stdout, probe.stderr)
        if reasons:
            return CheckResult(False, reasons, detail, definitive=True)

        samples: List[Sample] = []
        for t in sample_times(duration):
            s = self._decode(path, t)
            if s is None:
                return CheckResult(False, [], f"decode at {t:.0f}s timed out", definitive=False)
            samples.append(s)
        return classify_samples(samples)

    def _decode(self, path: str, t: float) -> Optional[Sample]:
        try:
            run = subprocess.run(
                [self.ffmpeg, "-nostdin", "-hide_banner", "-v", "error", "-ss", f"{t:.3f}", "-i", path,
                 "-map", "0:v:0", "-t", str(SAMPLE_SECONDS), "-progress", "pipe:1", "-nostats",
                 "-f", "null", "-"],
                capture_output=True, text=True, errors="replace", timeout=DECODE_TIMEOUT,
            )
        except subprocess.TimeoutExpired:
            return None
        first_err = next((ln.strip() for ln in run.stderr.splitlines() if ln.strip()), "")
        return Sample(t, run.returncode, count_error_lines(run.stderr), progress_frames(run.stdout), first_err)


# --------------------------------------------------------------------------- cache

def load_cache(path: str) -> HealthCache:
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        if data.get("version") == CACHE_VERSION:
            files: HealthCache = data.get("files", {})
            return files
    except FileNotFoundError:
        pass
    except (OSError, ValueError) as e:
        log_warn(f"ignoring unreadable cache {path}: {e}")
    return {}


def save_cache(path: str, files: HealthCache) -> None:
    tmp = f"{path}.{os.getpid()}.tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"version": CACHE_VERSION, "files": files}, f)
        os.replace(tmp, path)
    except OSError as e:
        log_warn(f"could not write cache {path}: {e}")


# --------------------------------------------------------------------------- Stash

SCENE_FIELDS = "id title tags { id name } files { id path size mod_time }"


def iter_scenes(stash: sq.StashClient, tag_id: Optional[str] = None, per_page: int = 500) -> Iterator[Tuple[StashScene, int]]:
    """Yield (scene, total) for all scenes, or only those with tag_id."""
    q = (
        "query($f: FindFilterType, $sf: SceneFilterType) { findScenes(filter: $f, scene_filter: $sf) "
        "{ count scenes { " + SCENE_FIELDS + " } } }"
    )
    scene_filter = {"tags": {"value": [tag_id], "modifier": "INCLUDES"}} if tag_id else {}
    page = 1
    while True:
        res = stash.gql(q, {"f": {"page": page, "per_page": per_page, "sort": "id", "direction": "ASC"},
                            "sf": scene_filter})["findScenes"]
        scenes: List[StashScene] = res["scenes"]
        for s in scenes:
            yield s, int(res["count"])
        if not scenes or page * per_page >= res["count"]:
            return
        page += 1


def bulk_tags(stash: sq.StashClient, scene_ids: List[str], tag_ids: List[str], mode: str) -> None:
    q = "mutation($i: BulkSceneUpdateInput!) { bulkSceneUpdate(input: $i) { id } }"
    for i in range(0, len(scene_ids), 500):
        stash.gql(q, {"i": {"ids": scene_ids[i:i + 500], "tag_ids": {"ids": tag_ids, "mode": mode}}})


def destroy_scene(stash: sq.StashClient, scene_id: str, delete_file: bool) -> None:
    q = "mutation($i: SceneDestroyInput!) { sceneDestroy(input: $i) }"
    stash.gql(q, {"i": {"id": scene_id, "delete_file": delete_file, "delete_generated": True}})


def scene_label(s: StashScene) -> str:
    files = s.get("files") or []
    return s.get("title") or (posixpath.basename(files[0].get("path", "")) if files else "") or f"scene {s.get('id')}"


class Tags:
    def __init__(self, stash: sq.StashClient, corrupt_tag: str, dry_run: bool) -> None:
        self.stash = stash
        self.corrupt_tag = corrupt_tag
        self.dry_run = dry_run
        self.ids: Dict[str, Optional[str]] = {}

    def get(self, name: str, create: bool = True) -> Optional[str]:
        if name not in self.ids:
            tid = self.stash.find_tag_id(name)
            if tid is None and create and not self.dry_run:
                parent = None if name == self.corrupt_tag else self.get(self.corrupt_tag)
                tid = self.stash.create_tag(name, parent)
                log_info(f"created tag '{name}'")
            self.ids[name] = tid
        return self.ids[name]

    def reason_tag(self, reason: str) -> str:
        return f"{self.corrupt_tag}: {reason}"


# --------------------------------------------------------------------------- tasks

STASH_QBT_DIR = os.path.join(HERE, "..", "stash_qbt")
# qBittorrent states in which a torrent's data is about to change; don't delete those yet.
BUSY_STATES = {"checkingUP", "checkingDL", "checkingResumeData", "downloading", "forcedDL",
               "metaDL", "queuedDL", "allocating", "moving"}
CHECKING_STATES = {"checkingUP", "checkingDL", "checkingResumeData"}
STOPPED_STATES = {"pausedDL", "pausedUP", "stoppedDL", "stoppedUP"}
ALL_REASONS = (REASON_UNREADABLE, REASON_NO_VIDEO, REASON_ZERO_DURATION, REASON_DECODE, REASON_TRUNCATED)


def setting_int(settings: sq.Settings, key: str, default: int) -> int:
    try:
        v = int(settings.get(key) or 0)
    except (TypeError, ValueError):
        v = 0
    return v if v > 0 else default


def reason_summary(counts: Dict[str, int]) -> str:
    return ", ".join(f"{n:,} {r}" for r, n in sorted(counts.items(), key=lambda x: (-x[1], x[0])))


class TorrentLookup(NamedTuple):
    lib: Optional[sq.TorrentLibrary]
    locations: Dict[str, Optional[Tuple[str, int]]]  # Stash file id -> (hash, file index)


def lookup_torrents(stash: sq.StashClient, files: Dict[str, StashFile], without: str) -> TorrentLookup:
    """Find the torrent file behind each Stash file (exact path matches only), via stash_qbt.

    `without` completes the warning logged when stash-qbt isn't configured.
    """
    locations: Dict[str, Optional[Tuple[str, int]]] = {fid: None for fid in files}
    qbt_settings = stash.plugin_settings(sq.PLUGIN_IDS)
    if not qbt_settings.get("qbtUrl"):
        log_warn(f"stash-qbt has no qBittorrent URL configured, so {without}")
        return TorrentLookup(None, locations)
    lib = sq.TorrentLibrary.load(qbt_settings, STASH_QBT_DIR)
    by_name_only = 0
    for fid, f in files.items():
        path = str(f.get("path"))
        loc = lib.index.locate(path)
        locations[fid] = loc
        if loc is None and lib.index.match(path, f.get("size"))[0]:
            by_name_only += 1
            log_debug(f"only a name+size match, torrent left alone: {path}")
    if by_name_only:
        log_warn(f"{by_name_only:,} file(s) match a torrent only by name and size, not by path; "
                 "their torrents are left alone (stash-qbt's sync log suggests a path map)")
    return TorrentLookup(lib, locations)


def run_check(stash: sq.StashClient, conn: Dict[str, Any], settings: sq.Settings, plugin_dir: str,
              recheck_all: bool) -> None:
    general: Dict[str, Any] = {}
    try:
        general = stash.gql("query { configuration { general { ffmpegPath ffprobePath } } }")["configuration"]["general"]
    except Exception as e:  # older Stash without these fields
        log_debug(f"could not read ffmpeg paths from Stash: {e}")
    ffprobe = find_tool("ffprobe", general.get("ffprobePath"), conn.get("Dir"))
    ffmpeg = find_tool("ffmpeg", general.get("ffmpegPath"), conn.get("Dir"))
    if not ffprobe or not ffmpeg:
        raise RuntimeError("ffmpeg/ffprobe not found (set their paths in Stash's System settings)")
    log_debug(f"using ffprobe {ffprobe} and ffmpeg {ffmpeg}")
    checker = Checker(ffprobe, ffmpeg)

    cache_path = os.path.join(plugin_dir, CACHE_NAME)
    cache: HealthCache = {} if recheck_all else load_cache(cache_path)
    scenes = [s for s, _ in iter_scenes(stash)]
    todo: List[StashFile] = []
    changed: Set[str] = set()  # file ids that were checked before but changed since
    n_files = 0
    for s in scenes:
        for f in s.get("files") or []:
            n_files += 1
            fid = str(f.get("id"))
            if cached_result(cache, f) is None:
                todo.append(f)
                if fid in cache:
                    changed.add(fid)
    workers = setting_int(settings, "workers", DEFAULT_WORKERS)
    which = "all of them" if recheck_all else f"new or changed ({len(changed):,} changed)"
    log_info(f"{len(scenes):,} scenes, {n_files:,} files; checking {len(todo):,} file(s), {which}, "
             f"{workers} at a time")

    progress = sq.ProgressLog("checking files", len(todo), span=(0.0, 0.95))
    bad, unfinished = 0, 0
    reasons_found: Dict[str, int] = {}
    newly_bad: Dict[str, StashFile] = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {pool.submit(checker.check, str(f.get("path"))): f for f in todo}
        for fut in concurrent.futures.as_completed(futures):
            f = futures[fut]
            path = str(f.get("path"))
            res = fut.result()
            if not res.definitive:
                unfinished += 1
                log_warn(f"could not check {sq.short_path(path, 3)}: {clean_ffmpeg(res.detail)} (retried next run)")
            else:
                cache[str(f.get("id"))] = {
                    "size": int(f.get("size") or 0), "mod_time": str(f.get("mod_time") or ""),
                    "ok": res.ok, "reasons": res.reasons, "detail": res.detail,
                }
                if res.ok:
                    log_debug(f"ok: {path}")
                else:
                    bad += 1
                    newly_bad[str(f.get("id"))] = f
                    for r in res.reasons:
                        reasons_found[r] = reasons_found.get(r, 0) + 1
                    log_info(f"corrupt ({', '.join(res.reasons)}): {sq.short_path(path, 3)}: {clean_ffmpeg(res.detail)}")
                    log_debug(f"full path: {path}")
            progress.step(extra=f", {bad:,} corrupt")
            if progress.done % 50 == 0:
                save_cache(cache_path, cache)
    save_cache(cache_path, cache)

    tags = Tags(stash, settings.get("corruptTag") or DEFAULT_CORRUPT_TAG, dry_run=False)
    use_reasons = not settings.get("disableReasonTags")
    add: Dict[str, List[str]] = {}  # tag name -> scene ids
    clear: List[str] = []
    corrupt_scenes = 0
    for s in scenes:
        have = {t["name"] for t in s.get("tags") or []}
        results = [cached_result(cache, f) for f in s.get("files") or []]
        reasons = sorted({r for res in results if res and not res["ok"] for r in res["reasons"]})
        if reasons:
            corrupt_scenes += 1
            wanted = [tags.corrupt_tag] + ([tags.reason_tag(r) for r in reasons] if use_reasons else [])
            for name in wanted:
                if name not in have:
                    add.setdefault(name, []).append(s["id"])
        elif (results and all(r and r["ok"] for r in results) and tags.corrupt_tag in have
              and any(str(f.get("id")) in changed for f in s.get("files") or [])):
            clear.append(s["id"])  # file was replaced or repaired and is healthy now
            log_info(f"scene {s['id']} '{scene_label(s)}' is healthy now; removing its '{tags.corrupt_tag}' tags")

    for name, ids in sorted(add.items()):
        tid = tags.get(name)
        if tid:
            bulk_tags(stash, ids, [tid], "ADD")
    if clear:
        names = [tags.corrupt_tag] + [tags.reason_tag(r) for r in ALL_REASONS]
        ids_to_clear = [tid for tid in (tags.get(n, create=False) for n in names) if tid]
        bulk_tags(stash, clear, ids_to_clear, "REMOVE")
    sq.log_progress(1.0)

    found = f"{bad:,} corrupt" + (f" ({reason_summary(reasons_found)})" if bad else "")
    log_info(f"done in {sq.fmt_duration(progress.elapsed)}: checked {progress.done:,} file(s): "
             f"{progress.done - bad - unfinished:,} ok, {found}"
             + (f", {unfinished:,} could not be checked" if unfinished else ""))
    newly_tagged = len(add.get(tags.corrupt_tag, []))
    log_info(f"{corrupt_scenes:,} scene(s) have a corrupt file ({newly_tagged:,} newly tagged '{tags.corrupt_tag}')"
             + (f"; {len(clear):,} repaired scene(s) untagged" if clear else ""))

    if newly_bad and settings.get("recheckCorrupt"):
        log_info("'Recheck in qBittorrent automatically' is on; asking qBittorrent to recheck the new finds")
        recheck_files(stash, settings, newly_bad)
    elif corrupt_scenes:
        log_info(f"next: review them in Stash (filter scenes by the '{tags.corrupt_tag}' tag). To try a repair, run "
                 "'Recheck corrupt torrents in qBittorrent'; to remove them, run 'Delete corrupt scenes (dry run)'")


def corrupt_files_of_tagged_scenes(stash: sq.StashClient, corrupt_tag: str, cache: HealthCache
                                   ) -> Tuple[List[StashScene], Dict[str, StashFile]]:
    """Scenes with the corrupt tag, and their files that are corrupt (all files when unknown)."""
    tag_id = stash.find_tag_id(corrupt_tag)
    scenes = [s for s, _ in iter_scenes(stash, tag_id)] if tag_id else []
    files: Dict[str, StashFile] = {}
    for s in scenes:
        fs = s.get("files") or []
        results = [cached_result(cache, f) for f in fs]
        bad = [f for f, r in zip(fs, results) if r and not r["ok"]]
        for f in bad or fs:
            files[str(f.get("id"))] = f
    return scenes, files


def run_recheck(stash: sq.StashClient, settings: sq.Settings, plugin_dir: str) -> None:
    corrupt_tag = settings.get("corruptTag") or DEFAULT_CORRUPT_TAG
    scenes, files = corrupt_files_of_tagged_scenes(stash, corrupt_tag, load_cache(os.path.join(plugin_dir, CACHE_NAME)))
    if not scenes:
        log_info(f"no scenes are tagged '{corrupt_tag}'; nothing to recheck")
        return
    log_info(f"{len(scenes):,} scene(s) tagged '{corrupt_tag}' with {len(files):,} corrupt file(s)")
    recheck_files(stash, settings, files)


def recheck_files(stash: sq.StashClient, settings: sq.Settings, files: Dict[str, StashFile]) -> None:
    """Ask qBittorrent to recheck the torrents behind these files, starting stopped ones."""
    lookup = lookup_torrents(stash, files, without="nothing can be rechecked")
    lib = lookup.lib
    if lib is None:
        return
    corrupt_tag = settings.get("corruptTag") or DEFAULT_CORRUPT_TAG
    by_hash: Dict[str, List[Tuple[int, str]]] = {}
    no_torrent = 0
    for fid, f in files.items():
        loc = lookup.locations.get(fid)
        if loc is None:
            no_torrent += 1
            log_debug(f"not in a torrent: {f.get('path')}")
            continue
        by_hash.setdefault(loc[0], []).append((loc[1], str(f.get("path"))))

    to_check: List[str] = []
    to_start: List[str] = []
    for h, entries in sorted(by_hash.items(), key=lambda x: str(lib.torrents.get(x[0], {}).get("name", x[0]))):
        t = lib.torrents.get(h, {})
        name, state = str(t.get("name", h)), str(t.get("state", ""))
        if state in CHECKING_STATES:
            log_info(f"'{name}' is already being checked; leaving it")
            continue
        try:
            prio = {int(f.get("index", i)): int(f.get("priority", 1)) for i, f in enumerate(lib.qbt.files(h))}
        except sq.QbtError as e:
            log_warn(f"could not read files of '{name}': {e}")
            continue
        wanted = [(i, p) for i, p in entries if prio.get(i, 1) > 0]
        for i, p in entries:
            if prio.get(i, 1) <= 0:
                log_info(f"{sq.short_path(p, 3)} is set to 'do not download' in '{name}'; a recheck won't restore it")
        if not wanted:
            continue
        to_check.append(h)
        starting = state in STOPPED_STATES
        if starting:
            to_start.append(h)
        names = ", ".join(sq.short_path(p) for _, p in wanted)
        log_info(f"rechecking '{name}' ({len(wanted)} corrupt file(s): {names})"
                 + ("; it was stopped, so it will be started to download what's missing" if starting else ""))

    if to_check:
        lib.qbt.recheck(to_check)
    if to_start:
        lib.qbt.start(to_start)
    log_info(f"asked qBittorrent to recheck {len(to_check):,} torrent(s)"
             + (f" and start {len(to_start):,}" if to_start else "")
             + (f"; {no_torrent:,} corrupt file(s) are not in a torrent" if no_torrent else ""))
    if to_check:
        log_info("qBittorrent re-downloads any piece that fails the check, as long as the torrent still has peers. "
                 "When the downloads finish, scan the library in Stash and run 'Check new and changed files': "
                 f"repaired scenes lose the '{corrupt_tag}' tag. A file that still fails was broken in the "
                 "release itself; delete it")


def run_delete(stash: sq.StashClient, settings: sq.Settings, plugin_dir: str, dry_run: bool) -> None:
    started = time.time()
    corrupt_tag = settings.get("corruptTag") or DEFAULT_CORRUPT_TAG
    tag_id = stash.find_tag_id(corrupt_tag)
    if not tag_id:
        log_info(f"no '{corrupt_tag}' tag exists; nothing to delete")
        return
    cache = load_cache(os.path.join(plugin_dir, CACHE_NAME))

    targets: List[Target] = []
    files_by_id: Dict[str, StashFile] = {}
    for s, _ in iter_scenes(stash, tag_id):
        files = s.get("files") or []
        results = [cached_result(cache, f) for f in files]
        known = [r for r in results if r]
        if known and any(r["ok"] for r in known) and any(not r["ok"] for r in known):
            log_warn(f"skipping scene {s['id']} '{scene_label(s)}': it has both healthy and corrupt files; "
                     "delete the corrupt file by hand")
            continue
        for f in files:
            files_by_id[str(f.get("id"))] = f
        targets.append(Target(s["id"], scene_label(s), [str(f.get("id")) for f in files]))

    if not targets:
        log_info(f"no scenes tagged '{corrupt_tag}'")
        return
    max_deletes = setting_int(settings, "maxDeletes", DEFAULT_MAX_DELETES)
    log_info(f"{len(targets):,} scene(s) tagged '{corrupt_tag}'")
    if len(targets) > max_deletes:
        msg = (f"that is more than the limit of {max_deletes:,} per run (setting 'Max deletes per run'); "
               "raise the limit or remove the tag from some scenes")
        if not dry_run:
            log_error(msg + ". Nothing was deleted")
            return
        log_warn(msg + ". A real run would refuse")

    live_files: Dict[str, List[Dict[str, Any]]] = {}
    names: Dict[str, str] = {}
    lookup = TorrentLookup(None, {fid: None for fid in files_by_id})
    if settings.get("disableTorrentCleanup"):
        log_info("qBittorrent cleanup is disabled; only deleting in Stash")
    else:
        lookup = lookup_torrents(stash, files_by_id, without="only deleting in Stash")
    lib = lookup.lib
    if lib is not None:
        busy: Dict[str, str] = {}
        for h in sorted({loc[0] for loc in lookup.locations.values() if loc}):
            info = lib.torrents.get(h, {})
            names[h] = str(info.get("name", h))
            if str(info.get("state", "")) in BUSY_STATES:
                busy[h] = str(info.get("state"))
                continue
            try:
                live_files[h] = lib.qbt.files(h)
            except sq.QbtError as e:
                log_warn(f"could not read files of torrent '{names[h]}': {e}")
        if busy:
            kept: List[Target] = []
            for tg in targets:
                hs = {loc[0] for fid in tg.file_ids for loc in [lookup.locations.get(fid)] if loc}
                if hs & busy.keys():
                    h = sorted(hs & busy.keys())[0]
                    log_info(f"skipping scene {tg.scene_id} '{tg.label}': its torrent '{names[h]}' is {busy[h]} "
                             "(being rechecked or downloading); run the delete again when it's done")
                else:
                    kept.append(tg)
            targets = kept

    plan = plan_deletion(targets, lookup.locations, live_files, names)
    size_of = {fid: int(f.get("size") or 0) for fid, f in files_by_id.items()}
    target_files = {t.scene_id: t.file_ids for t in targets}
    freed = sum(size_of[fid] for t in targets for fid in t.file_ids)
    prefix = "DRY RUN: would " if dry_run else ""
    for ta in plan.torrents:
        tfiles = live_files.get(ta.hash, [])
        if ta.remove:
            extra = [f for i, f in enumerate(tfiles) if int(f.get("index", i)) not in ta.file_indexes]
            freed += sum(int(f.get("size") or 0) for f in extra)
            total = sum(int(f.get("size") or 0) for f in tfiles)
            log_info(f"{prefix}remove torrent '{ta.name}' and its data ({len(tfiles)} file(s), {sq.fmt_bytes(total)})")
        else:
            log_info(f"{prefix}skip {len(ta.file_indexes)} file(s) in torrent '{ta.name}' (set 'do not download'): "
                     + ", ".join(sq.short_path(n) for n in ta.file_names))
    for sa in plan.scenes:
        size = sq.fmt_bytes(sum(size_of[fid] for fid in target_files[sa.scene_id]))
        how = "and its file" if sa.delete_file else "(qBittorrent deletes the file)"
        log_info(f"{prefix}delete scene {sa.scene_id} '{sa.label}' {how}, {size}")
    n_remove = sum(t.remove for t in plan.torrents)
    n_skip = len(plan.torrents) - n_remove
    totals = (f"{len(plan.scenes):,} scene(s), {n_remove:,} torrent(s) removed, files skipped in {n_skip:,} "
              f"torrent(s), about {sq.fmt_bytes(freed)} freed")
    if dry_run:
        log_info(f"DRY RUN summary: {totals}. Nothing was changed")
        return

    assert lib is not None or not plan.torrents
    # 1. Skip pack files first, so qBittorrent never re-downloads what Stash deletes.
    for ta in plan.torrents:
        if not ta.remove and lib:
            lib.qbt.set_file_priority(ta.hash, ta.file_indexes, 0)
            log_debug(f"skipped file(s) {ta.file_indexes} in '{ta.name}'")
    # 2. Delete scenes in Stash.
    failed_hashes: Set[str] = set()
    deleted = 0
    for i, sa in enumerate(plan.scenes, 1):
        try:
            destroy_scene(stash, sa.scene_id, sa.delete_file)
            deleted += 1
            log_debug(f"deleted scene {sa.scene_id}")
        except Exception as e:
            log_error(f"could not delete scene {sa.scene_id} '{sa.label}': {e}")
            failed_hashes.update(sa.hashes)
        sq.log_progress(0.9 * i / len(plan.scenes))
    # 3. Remove whole torrents with their data.
    removed = [ta.hash for ta in plan.torrents if ta.remove and ta.hash not in failed_hashes]
    for ta in plan.torrents:
        if ta.remove and ta.hash in failed_hashes:
            log_warn(f"kept torrent '{ta.name}' because deleting its scene failed")
    if removed and lib:
        lib.qbt.delete_torrents(removed, delete_files=True)
    sq.log_progress(1.0)
    failed = len(plan.scenes) - deleted
    log_info(f"done in {sq.fmt_duration(time.time() - started)}: deleted {deleted:,} scene(s), removed "
             f"{len(removed):,} torrent(s), skipped files in {n_skip:,} torrent(s), about {sq.fmt_bytes(freed)} freed"
             + (f"; {failed:,} scene(s) failed, see the errors above" if failed else ""))


def main() -> int:
    raw = sys.stdin.read()
    plugin_input: Dict[str, Any] = json.loads(raw) if raw.strip() else {}
    conn: Dict[str, Any] = plugin_input.get("server_connection") or {}
    args: Dict[str, Any] = plugin_input.get("args") or {}
    plugin_dir: str = conn.get("PluginDir") or HERE
    mode: str = args.get("mode") or "check"

    stash = sq.StashClient(conn)
    settings = stash.plugin_settings(PLUGIN_IDS)
    modes: Dict[str, Callable[[], None]] = {
        "check": lambda: run_check(stash, conn, settings, plugin_dir, recheck_all=False),
        "recheck": lambda: run_check(stash, conn, settings, plugin_dir, recheck_all=True),
        "recheckqbt": lambda: run_recheck(stash, settings, plugin_dir),
        "deletedry": lambda: run_delete(stash, settings, plugin_dir, dry_run=True),
        "delete": lambda: run_delete(stash, settings, plugin_dir, dry_run=False),
    }
    if mode not in modes:
        log_error(f"unknown mode {mode!r}")
        return 1
    try:
        modes[mode]()
    except (sq.QbtError, ValueError, RuntimeError) as e:
        log_error(str(e))
        return 1
    print(json.dumps({"output": "ok"}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
