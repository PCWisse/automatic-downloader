---
name: mist
description: Diagnose and fix a missing or stuck episode or film on the home media server. Use when the user says something is missing ("ik mis ..."), not downloading, stuck, slow, or not showing up in Jellyfin.
---

# Ontbrekende aflevering of film

Use the `media` MCP tools. Answer in Dutch. Keep explanations short and plain.

## 1. Where is it?

`media_status` with the title. Per missing item, look at `downloads`:

| What you see | Meaning | Go to |
|---|---|---|
| no download | never grabbed, or the search found nothing acceptable | 2 |
| torrent `stopped: true` | speed-monitor stopped it for being slow; it stays stopped and blocks other releases | 3 |
| torrent active, `seeds_connected` 0, low progress | dead or unreachable swarm | 3 |
| torrent active and moving | it is coming; give an estimate from size/speed | done |
| warnings mention `.exe`, archive, "executable" | fake release (malware) | 4 |
| `tracked_state` importPending / importBlocked | downloaded, can't import; read `warnings` | explain |
| not in Sonarr/Radarr at all | never requested | `/aanvragen` |
| episode `monitored: false` | deliberately skipped | ask if they want it |

Also run `stack_health` when several things are stuck at once (VPN, disk, indexers).

## 2. Nothing grabbed

`find_releases` (sonarr + episode_id, or radarr + movie_id) and read `rejections`:
- Only 1080p/720p releases, "not wanted in profile" → the profile is 2160p-only and
  no good 4K release exists. Offer a 1080p one (step 5).
- "Release in queue ..." → something is in the queue after all: go to 3.
- Size, language or x265 rejections → those rules are deliberate; say so.
- No results at all → `stack_health` for indexers in backoff.

## 3. Stopped or dead torrent

Progress ≥ 20% and seeds in the swarm: `resume_download` and let it finish.
Otherwise it has to make way: `find_releases` first, so you know there is a
better release (more seeders). Then, **after the user agrees**:
`remove_from_queue` (blocklist=false: the release isn't bad, just slow),
then step 5.

## 4. Fake release

**After the user agrees**: `remove_from_queue` with `blocklist=true`, then `search_again`.

## 5. Grab a replacement

From `find_releases`, pick the best-seeded release that:
- is the same quality, or 1080p WEB-DL/WEBRip if 4K has no healthy swarm;
- is not a full-season pack (unless the whole season is missing);
- has no rejections other than "not wanted in profile" / "Release in queue ...".

Anime: prefer SubsPlease / Erai-raws (Japanese audio, English subs). Then
`grab_release`. A 1080p file is upgraded automatically if a 4K release appears later.

## 6. Report

Per item one line: what was wrong, what you did, and whether it is now downloading
(check `download_queue` after ~1 minute for speed). Mention other missing episodes
of the same series you noticed, and offer to fix those too.
