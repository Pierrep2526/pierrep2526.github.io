# media-health

Finds corrupt video files in your Stash library and tags them for you to review. From there you can try a repair with a qBittorrent recheck, or delete the files you confirm. Both go through [stash-qbt](../stash_qbt/) to reach qBittorrent.

## How it works

1. **Check:** every video file is inspected with the ffprobe and ffmpeg that Stash already uses:
   - ffprobe reads the file's structure. That finds files that can't be opened, files without a video stream, and files with zero length.
   - ffmpeg then decodes 2 seconds at 2%, 25%, 50%, 75% and 95% of the file. That finds broken data in the middle and files that end early. Incomplete downloads are the common case: qBittorrent creates files at full size, so the missing part is just zeros.

   Scenes with a bad file get the **Corrupt** tag, plus a tag for the reason, such as **Corrupt: truncated**, **Corrupt: decode errors** or **Corrupt: unreadable**.
2. **Review:** in Stash, filter scenes by the **Corrupt** tag. To keep a scene, remove its tag.
3. **Repair (optional):** run **Recheck corrupt torrents in qBittorrent**. See [Repairing with a recheck](#repairing-with-a-recheck).
4. **Delete:** run **Delete corrupt scenes (dry run)**, read the log, then run **Delete corrupt scenes**.

## Repairing with a recheck

When qBittorrent rechecks a torrent, it verifies every piece against the torrent's hashes and downloads the bad or missing ones again. That repairs files that are truncated or damaged on your disk, which is how most incomplete downloads end up, as long as the torrent still has peers.

**Recheck corrupt torrents in qBittorrent** asks qBittorrent to recheck the torrents behind the tagged scenes:
- A stopped torrent is also started, so it can download what's missing.
- Files you've set to *do not download*, and torrents already being checked, are left alone.
- The task changes no files itself.

Then:
1. Wait for the downloads to finish in qBittorrent.
2. Scan your library in Stash.
3. Run **Check new and changed files**. Repaired scenes lose their `Corrupt` tags automatically. A file that still fails was already broken in the original release, so delete it.

If you turn on **Recheck in qBittorrent automatically**, every check sends newly found corrupt files straight to a recheck.

While a torrent is being rechecked or is downloading, the delete task skips its scenes and says so in the log. That way a repair in progress is never deleted.

## What deleting does

| The corrupt file is… | In qBittorrent | In Stash |
|---|---|---|
| the only media file in its torrent | the torrent is removed **with its data** | the scene is deleted |
| one of several media files in a torrent (a pack) | that file is set to *do not download*, and the rest keep seeding | the scene and its file are deleted |
| not part of any torrent | nothing changes | the scene and its file are deleted |

Some details:
- Packs are removed entirely when every media file still downloading in them is being deleted.
- Torrents are only touched when the file's path matches exactly. A file that only matches a torrent by name and size, because it was moved, is deleted in Stash only, and the torrent is left alone.
- A scene with several files where only some are corrupt is skipped, and the log says so.
- **Safety limit:** the delete task refuses to run when more scenes are tagged than **Max deletes per run** allows (default 100). Raise the limit, or delete in batches.
- **Deletes are permanent.** Always run the dry run first.

## Install

Install **media-health** from the plugin source (see the [repo README](../../README.md)). Stash also installs **stash-qbt**, which this plugin relies on. Configure stash-qbt's qBittorrent URL, login and path map to get qBittorrent cleanup. Without them, media-health only deletes in Stash.

Stash needs **write access to your media** to delete files itself (packs and files without a torrent). If Stash's media mount is read-only, those deletes fail and the error is logged. Whole-torrent removals still work, because qBittorrent deletes that data.

## Settings

| Setting | Default | |
|---|---|---|
| Corrupt tag | `Corrupt` | The review tag; the delete tasks act on it |
| Disable reason tags | off | Don't add the `Corrupt: <reason>` tags |
| Parallel checks | 2 | Files checked at once. Raise it on fast disks and CPUs |
| Max deletes per run | 100 | Safety limit for the delete task |
| Recheck in qBittorrent automatically | off | Recheck new corrupt finds as soon as a check finds them |
| Disable qBittorrent cleanup | off | Delete in Stash only |

## Tasks

- **Check new and changed files:** only checks files it hasn't seen, or that changed since (different size or modified time). Results are saved in `health_cache.json` in the plugin folder, so later runs are quick. A scene whose tag you removed stays untagged unless its file changes.
- **Check all files again:** ignores the saved results and checks everything again. This tags scenes again even if you removed their tag.
- **Recheck corrupt torrents in qBittorrent:** see [Repairing with a recheck](#repairing-with-a-recheck).
- **Delete corrupt scenes (dry run)** and **Delete corrupt scenes**: see above.

If a replaced or repaired file passes the check later, the scene's `Corrupt` tags are removed automatically.

## Logs

The log lists each corrupt file with its reason and the decoder's error. Each run ends with a summary of counts by reason and a suggested next step. Long tasks log their progress, rate and estimated time left every 30 seconds. The delete task logs the size of each scene and the total space freed.

Set Stash's log level to **Debug** to also see every healthy file and full paths.

## Speed and limits

Each file takes roughly 0.3 to 3 seconds, depending on its codec, resolution and disk speed. A first check of a large library can therefore take hours. Progress is saved as it goes, so you can stop the task and continue later.

The check samples 10 seconds per file and doesn't decode the whole thing. A short glitch between the sample points can be missed, but files that don't open, broken headers and truncated downloads are reliably found. A damage threshold also keeps the brief errors that can appear right after a seek from flagging healthy files.

## Tests

From this folder: `python3 -m unittest discover tests`. The tests that need ffmpeg and ffprobe are skipped if they aren't installed. With them, the tests build small videos, damage them the way failed downloads do, and check that each one is classified correctly.
