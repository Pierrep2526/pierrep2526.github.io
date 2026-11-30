# stash-qbt

A Stash plugin that matches your scenes to the torrents in qBittorrent and adds the following to each scene:

- **Tags**: the tracker domain (e.g. `example.org`), the qBittorrent category, and each qBittorrent tag
- **URLs**: the torrent's comment, when it is an http(s) URL (usually the tracker's details page)

It only ever *adds* tags and URLs. Existing data is never removed, and running it again changes nothing.

## Install

1. In Stash, go to **Settings → Plugins → Available Plugins → Add Source** and add
   `https://doneisenhower.github.io/stash-plugins/index.yml` (see the [repo README](../../README.md)).
2. Install **stash-qbt** from that source.
3. Configure it under **Settings → Plugins → stash-qbt**:

| Setting | Example | Notes |
|---|---|---|
| qBittorrent Web UI URL | `http://qbittorrent:8080` | Must be reachable *from Stash* (container name in Docker) |
| Username / password | | Leave empty if qBittorrent whitelists Stash's IP |
| Path map | `/downloads -> /data/torrents` | See [Path map](#path-map) |
| Tag prefix | `qbt:` | Optional |
| Group under parent tags | on | New tags go under `Tracker` / `qBittorrent Category` / `qBittorrent Tag` |
| Disable … | | Turn off individual tag kinds, URLs, or filename+size fallback matching |

Requirements: `python3` must be on the PATH (the official Stash image includes it). No pip packages are needed.

## Path map

If qBittorrent and Stash run in different containers, the same file has a different path in each. The path map tells the plugin how to translate qBittorrent's paths into Stash's:

```
/downloads -> /data/torrents
```

Put qBittorrent's folder on the left and the same folder as Stash sees it on the right. Look at a torrent's *Save path* in qBittorrent and the same file's path in Stash's file info to find the two.

- Several folders: separate them with commas, semicolons or new lines, e.g. `/downloads -> /data/torrents, /mnt/seed -> /media/seed`.
- `->`, `=>`, `→` and `=` all work as the arrow. Spaces, quotes and trailing slashes are ignored.
- When folders are nested, the longest match wins, so `/downloads/tv -> /tv` takes priority over `/downloads -> /data`.
- Leave it empty if both programs see the same paths.

Each sync logs the map it is using. If scenes only match by file name and size, the sync works out which path map would match them by path, and logs it as a warning. If nothing matches at all, it logs an example path from each side so you can compare them.

## Usage

- **Settings → Tasks → Plugin Tasks → Sync all scenes (dry run)**: logs what would change, without writing anything. Check **Settings → Logs** (set the level to Debug to see unmatched files).
- **Sync all scenes**: applies the changes to the whole library.
- **Clear torrent cache**: makes the plugin forget the cached file lists, trackers and comments.
- **Hook**: newly scanned scenes are tagged automatically (`Scene.Create.Post`).

## How matching works

1. Each torrent's files are listed as `save_path/<file>`, then the path map is applied. Any scene file whose path matches exactly is linked to that torrent.
2. **Fallback**: if no path matches, a scene file with the same file name *and* byte size as a file in exactly one torrent is linked to that torrent. This handles files you have moved since downloading. You can disable it if you prefer.

Torrents must still be loaded in qBittorrent. Torrents you have removed from the client cannot be matched.

## Cache

`torrent_cache.json`, in the plugin folder, stores each torrent's file list, tracker *domain* and comment, keyed by infohash. Tracker URLs with passkeys are never stored. With the cache, only new torrents cost extra API calls, so later runs and the scan hook stay fast. The category and tags are always read live.

## Tests

From this folder:

```
python3 -m unittest discover tests
mypy --strict stash_qbt.py tests/
```

The plugin needs Python 3.8 or newer at runtime.
