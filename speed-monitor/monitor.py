"""
Watches active qBittorrent downloads. If one sustains below SPEED_THRESHOLD_BPS
for SUSTAINED_SECONDS, it is STOPPED (not deleted -- progress is preserved) and
a different release of the same quality for the same episode/movie is grabbed
to try instead. After MAX_RETRIES same-quality attempts it falls back once to a
FALLBACK_RESOLUTION (default 1080p) release, even though the quality profile
does not allow that resolution. If that is slow too, or nothing is left to try,
whichever stopped candidate made the most progress is resumed as the final
answer; the rest are left stopped, untouched, for you to clean up manually if
you want the disk space back.

This is deliberately conservative compared to an earlier version of this
script, which deleted the slow download outright on every retry. That version
thrashed for hours without ever finishing anything, because it had no memory
of prior attempts and threw away real progress every time it acted. Nothing
here is ever deleted automatically anymore.

Usenet (SABnzbd) is deliberately not covered: there is no "seeders" concept
and no alternate release to fall back to the way there is with torrents.

Also watches for indexers stuck in Sonarr/Radarr's failure backoff. Those keep
their own backoff, separate from Prowlarr's, and it does not always clear once
a tracker recovers -- leaving searches to report "0 active indexers" and return
nothing, which is indistinguishable from "no releases exist" unless you go
looking in the logs. Re-testing a parked indexer clears it, so that runs here
on a slow timer.
"""

import json
import os
import time
import requests

QBIT_URL = os.environ["QBIT_URL"]
QBIT_USER = os.environ["QBIT_USER"]
QBIT_PASSWORD = os.environ["QBIT_PASSWORD"]

SONARR_URL = os.environ["SONARR_URL"]
SONARR_API_KEY = os.environ["SONARR_API_KEY"]
RADARR_URL = os.environ["RADARR_URL"]
RADARR_API_KEY = os.environ["RADARR_API_KEY"]

SPEED_THRESHOLD_BPS = int(os.environ.get("SPEED_THRESHOLD_BPS", 104858))  # 0.1 MiB/s
SUSTAINED_SECONDS = int(os.environ.get("SUSTAINED_SECONDS", 15 * 60))
GRACE_PERIOD_SECONDS = int(os.environ.get("GRACE_PERIOD_SECONDS", 10 * 60))
POLL_INTERVAL_SECONDS = int(os.environ.get("POLL_INTERVAL_SECONDS", 60))
MAX_RETRIES = int(os.environ.get("MAX_RETRIES", 2))
# Resolution (e.g. 1080) to fall back to once MAX_RETRIES same-quality attempts
# were all slow. Old 4K releases often have a handful of unreachable seeders
# while the 1080p release of the same episode is well seeded. Grabbed by hand,
# so the quality profile need not allow it; Sonarr/Radarr still upgrades it
# later if a better release turns up. 0 disables the fallback.
FALLBACK_RESOLUTION = int(os.environ.get("FALLBACK_RESOLUTION", 1080))
# A torrent whose swarm has seeders gets this long before it can be stopped for
# being slow. Small swarms and VPN setups connect to peers gradually, so 15
# minutes at ~0 KiB/s is normal for a torrent that would have worked fine --
# stopping it there meant it never started again. 0 disables the extra patience.
SWARM_PATIENCE_SECONDS = int(os.environ.get("SWARM_PATIENCE_SECONDS", 3 * 3600))
PROGRESS_GUARD = float(os.environ.get("PROGRESS_GUARD", 0.20))  # 20%
STATE_FILE = os.environ.get("RETRY_STATE_FILE", "/state/retry_state.json")

ACTIVE_STATES = {"downloading", "stalledDL", "metaDL", "forcedDL"}

# How often to look for indexers stuck in Sonarr/Radarr's failure backoff.
# Deliberately far slower than POLL_INTERVAL_SECONDS: each retest is a real
# request to a real tracker, so this must not run on the 60s download loop.
INDEXER_CHECK_INTERVAL_SECONDS = int(os.environ.get("INDEXER_CHECK_INTERVAL_SECONDS", 15 * 60))

# How often to ask Sonarr/Radarr to search for everything monitored, already
# released and still missing. 0 disables it. RSS sync only sees each tracker's
# newest uploads, so an episode whose good release lands during a busy hour
# (e.g. a Friday with several new episodes) can scroll past it and is never
# searched again -- *arr does not retry back-catalogue searches on its own.
MISSING_SEARCH_INTERVAL_SECONDS = int(os.environ.get("MISSING_SEARCH_INTERVAL_SECONDS", 24 * 3600))


# How often to sweep the Sonarr/Radarr queues for fake releases (see
# purge_fake_grabs). 0 disables it. Cheap: one queue request per app.
FAKE_CHECK_INTERVAL_SECONDS = int(os.environ.get("FAKE_CHECK_INTERVAL_SECONDS", 5 * 60))

# A real video release never ships these. Malware uploaded under a new
# episode's name does (e.g. "Show S29E04 1080p WEB H264-EZTV.exe").
FAKE_EXTENSIONS = (".exe", ".scr", ".bat", ".cmd", ".com", ".lnk", ".msi", ".7z", ".rar", ".zip", ".iso")
FAKE_MARKERS = ("selfextract", "self-extract", "self extract", "executable file")

# Sonarr/Radarr health-check identifiers for "indexers are in backoff". Matched
# on `source` rather than the message text, which is prose and changes.
INDEXER_HEALTH_SOURCES = {"IndexerStatusCheck", "IndexerLongTermStatusCheck"}

# Unix timestamp of the last indexer sweep. 0 = never, so the first cycle runs.
last_indexer_check: float = 0.0

# Same, for the missing-item search. Starts at "now" rather than 0 so a
# restart doesn't fire a full search against every tracker each time.
last_missing_search: float = time.time()

# Unix timestamp of the last fake-release sweep. 0 = never.
last_fake_check: float = 0.0

# hash -> unix timestamp when it first dropped below the threshold.
# In-memory only -- resetting this on restart just gives a slow torrent a
# fresh grace window, which is harmless.
low_since: dict[str, float] = {}

# media_key -> {"attempts": [{hash, title, progress}], "decided": bool}
# Persisted to disk: this is what remembers prior attempts across restarts
# and prevents re-litigating an episode after a winner's been picked.
state: dict[str, dict] = {}

qbit_session = requests.Session()


def log(msg: str) -> None:
    print(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {msg}", flush=True)


def load_state() -> None:
    global state
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            state = json.load(f)
        log(f"loaded state: {len(state)} tracked episode/movie item(s)")
    except FileNotFoundError:
        state = {}
        log("no prior state file -- starting fresh")
    except Exception as e:
        log(f"WARN: could not load state ({e}), starting fresh")
        state = {}


def save_state() -> None:
    try:
        os.makedirs(os.path.dirname(STATE_FILE), exist_ok=True)
        with open(STATE_FILE, "w", encoding="utf-8") as f:
            json.dump(state, f)
    except Exception as e:
        log(f"WARN: could not save state: {e}")


def media_key(app_name: str, rec: dict) -> str | None:
    if app_name == "sonarr" and rec.get("episodeId"):
        return f"sonarr:episode:{rec['episodeId']}"
    if app_name == "radarr" and rec.get("movieId"):
        return f"radarr:movie:{rec['movieId']}"
    return None


def qbit_login() -> None:
    r = qbit_session.post(
        f"{QBIT_URL}/api/v2/auth/login",
        data={"username": QBIT_USER, "password": QBIT_PASSWORD},
        timeout=15,
    )
    r.raise_for_status()
    # qBittorrent 5.x returns an empty 204 on success, not the old "Ok." body.
    # The session cookie is the real proof of success -- checked directly.
    if not any(c.startswith("QBT_SID") for c in qbit_session.cookies.keys()):
        raise RuntimeError(f"qBittorrent login rejected: HTTP {r.status_code}, no session cookie set")


def qbit_get(path: str, **params) -> requests.Response:
    r = qbit_session.get(f"{QBIT_URL}{path}", params=params, timeout=15)
    if r.status_code == 403:
        qbit_login()
        r = qbit_session.get(f"{QBIT_URL}{path}", params=params, timeout=15)
    r.raise_for_status()
    return r


def qbit_post(path: str, **data) -> requests.Response:
    r = qbit_session.post(f"{QBIT_URL}{path}", data=data, timeout=15)
    if r.status_code == 403:
        qbit_login()
        r = qbit_session.post(f"{QBIT_URL}{path}", data=data, timeout=15)
    r.raise_for_status()
    return r


def qbit_torrents() -> list[dict]:
    return qbit_get("/api/v2/torrents/info").json()


def qbit_stop(torrent_hash: str) -> None:
    # qBittorrent 5.x renamed "pause" -> "stop" at the API level, not just in
    # the UI. Verified directly: /api/v2/torrents/pause is a 404 on this
    # version; /api/v2/torrents/stop is the real endpoint.
    qbit_post("/api/v2/torrents/stop", hashes=torrent_hash)


def qbit_start(torrent_hash: str) -> None:
    qbit_post("/api/v2/torrents/start", hashes=torrent_hash)


def find_owning_app(torrent_hash: str) -> tuple[str, str, str, dict] | None:
    """Returns (app_name, base_url, api_key, queue_record) or None."""
    for app_name, base_url, api_key in (
        ("sonarr", SONARR_URL, SONARR_API_KEY),
        ("radarr", RADARR_URL, RADARR_API_KEY),
    ):
        try:
            r = requests.get(
                f"{base_url}/api/v3/queue",
                headers={"X-Api-Key": api_key},
                params={"pageSize": 200, "includeUnknownItems": "true"},
                timeout=15,
            )
            r.raise_for_status()
            for rec in r.json().get("records", []):
                if (rec.get("downloadId") or "").lower() == torrent_hash.lower():
                    return app_name, base_url, api_key, rec
        except requests.RequestException as e:
            log(f"WARN: could not query {app_name} queue: {e}")
    return None


def rejection_texts(release: dict) -> list[str]:
    # Plain strings in Sonarr v4 / Radarr v5; tolerate the object form too.
    return [r if isinstance(r, str) else (r.get("reason") or r.get("message") or "") for r in release.get("rejections") or []]


def is_acceptable(release: dict, fallback: bool) -> bool:
    """Whether a release may be grabbed despite Sonarr/Radarr's rejections.

    The slow download we just stopped is still in the queue, so EVERY other
    release comes back rejected with "Release in queue ..." -- honouring that
    meant the alternative search could never find anything. Those rejections
    are ignored. In fallback mode "<quality> is not wanted in profile" is
    ignored too, but only for FALLBACK_RESOLUTION. Every other rejection (size
    limits, language/x265 custom formats, unknown series, ...) still counts.
    """
    resolution = release.get("quality", {}).get("quality", {}).get("resolution")
    if fallback and resolution != FALLBACK_RESOLUTION:
        return False
    for text in rejection_texts(release):
        if "in queue" in text.lower():
            continue
        if fallback and "not wanted in profile" in text.lower():
            continue
        return False
    return True


def grab_alternative_release(app_name: str, base_url: str, api_key: str, rec: dict, tried: set[str], fallback: bool = False) -> bool:
    """Search fresh candidates and grab the best-seeded one not already tried.

    fallback=False: releases the quality profile accepts. fallback=True: a
    FALLBACK_RESOLUTION release, grabbed past the profile. Returns True if a
    grab was made. `tried` holds release titles, torrent names and hashes."""
    id_field = "episodeId" if app_name == "sonarr" else "movieId"
    media_id = rec.get(id_field)
    if not media_id:
        return False
    kind = f"{FALLBACK_RESOLUTION}p fallback" if fallback else "alternative"

    try:
        r = requests.get(
            f"{base_url}/api/v3/release",
            headers={"X-Api-Key": api_key},
            params={id_field: media_id},
            timeout=60,
        )
        r.raise_for_status()
        candidates = r.json()
    except requests.RequestException as e:
        log(f"WARN: release search failed for {app_name} {id_field}={media_id}: {e}")
        return False

    tried_lower = {t.lower() for t in tried if t}
    viable = [
        c for c in candidates
        if is_acceptable(c, fallback)
        and not c.get("fullSeason")  # a whole season to replace one slow episode: no
        and (c.get("title") or "").lower() not in tried_lower
        and (c.get("infoHash") or "").lower() not in tried_lower
        and (c.get("protocol") != "torrent" or (c.get("seeders") or 0) > 0)
    ]
    if not viable:
        log(f"no untried {kind} release available for {app_name} {id_field}={media_id}")
        return False

    # Slowness is the problem being solved, so the best-seeded one wins.
    # Python's sort is stable: ties keep Sonarr/Radarr's own score order.
    pick = sorted(viable, key=lambda c: c.get("seeders") or 0, reverse=True)[0]
    try:
        r = requests.post(
            f"{base_url}/api/v3/release",
            headers={"X-Api-Key": api_key},
            json={"guid": pick["guid"], "indexerId": pick["indexerId"]},
            timeout=30,
        )
        r.raise_for_status()
        log(f"grabbed {kind} release via {app_name} ({pick.get('seeders')} seeders): {pick['title'][:70]}")
        return True
    except requests.RequestException as e:
        log(f"ERROR: failed to grab {kind} release: {e}")
        return False


def stuck_indexer_names(base_url: str, api_key: str) -> set[str]:
    """Names of indexers Sonarr/Radarr has parked in its failure backoff.

    Sonarr/Radarr keep their OWN backoff, separate from Prowlarr's. An indexer
    that recovered on Prowlarr's side can stay parked here, and while it is,
    searches log "0 active indexers" and silently return nothing -- which looks
    exactly like "no releases exist" from the outside.
    """
    r = requests.get(f"{base_url}/api/v3/health", headers={"X-Api-Key": api_key}, timeout=15)
    r.raise_for_status()
    names: set[str] = set()
    for item in r.json():
        if item.get("source") not in INDEXER_HEALTH_SOURCES:
            continue
        # "Indexers unavailable due to failures: 1337x (Prowlarr), YTS (Prowlarr)"
        _, _, listed = item.get("message", "").partition(":")
        names.update(n.strip() for n in listed.split(",") if n.strip())
    return names


def retest_stuck_indexers(app_name: str, base_url: str, api_key: str) -> None:
    """Re-test parked indexers. A passing test clears the backoff, which is all
    the UI's Test button does -- this is that, on a timer."""
    try:
        stuck = stuck_indexer_names(base_url, api_key)
    except requests.RequestException as e:
        log(f"WARN: could not read {app_name} health: {e}")
        return
    if not stuck:
        return

    try:
        indexers = requests.get(f"{base_url}/api/v3/indexer", headers={"X-Api-Key": api_key}, timeout=15).json()
    except requests.RequestException as e:
        log(f"WARN: could not list {app_name} indexers: {e}")
        return

    # Names come out of prose, so a parse miss is possible. Falling back to all
    # indexers is safe here: we only reach this branch when the health check
    # already told us something IS parked.
    targets = [i for i in indexers if i.get("name") in stuck] or indexers
    log(f"{app_name}: {len(targets)} indexer(s) in failure backoff, re-testing")

    for idx in targets:
        name = idx.get("name", "?")
        try:
            r = requests.post(
                f"{base_url}/api/v3/indexer/test",
                headers={"X-Api-Key": api_key},
                json=idx,
                timeout=90,
            )
        except requests.RequestException as e:
            log(f"  {app_name}: {name} still unreachable ({e})")
            continue
        if r.ok:
            log(f"  {app_name}: {name} RECOVERED -- backoff cleared")
        else:
            log(f"  {app_name}: {name} still failing (HTTP {r.status_code}) -- leaving it parked")


def check_indexers() -> None:
    for app_name, base_url, api_key in (
        ("sonarr", SONARR_URL, SONARR_API_KEY),
        ("radarr", RADARR_URL, RADARR_API_KEY),
    ):
        retest_stuck_indexers(app_name, base_url, api_key)


def search_missing() -> None:
    for app_name, base_url, api_key, command in (
        ("sonarr", SONARR_URL, SONARR_API_KEY, "MissingEpisodeSearch"),
        ("radarr", RADARR_URL, RADARR_API_KEY, "MissingMoviesSearch"),
    ):
        try:
            r = requests.post(
                f"{base_url}/api/v3/command",
                headers={"X-Api-Key": api_key},
                json={"name": command},
                timeout=30,
            )
            r.raise_for_status()
            log(f"missing-search: started {command} on {app_name}")
        except Exception as e:
            log(f"ERROR starting {command} on {app_name}: {e}")


def purge_fake_grabs() -> None:
    """Remove + blocklist queue items that are obviously not video (executables,
    archives), then search again.

    Fake uploads appear on public trackers before an episode airs. Sonarr grabs
    one, refuses to import it, and leaves it in the queue -- where it then
    blocks every real release with "Release in queue already meets cutoff", so
    the episode just never arrives."""
    for app_name, base_url, api_key, id_field, command, ids_field in (
        ("sonarr", SONARR_URL, SONARR_API_KEY, "episodeId", "EpisodeSearch", "episodeIds"),
        ("radarr", RADARR_URL, RADARR_API_KEY, "movieId", "MoviesSearch", "movieIds"),
    ):
        headers = {"X-Api-Key": api_key}
        try:
            r = requests.get(f"{base_url}/api/v3/queue", headers=headers, params={"pageSize": 500}, timeout=30)
            r.raise_for_status()
            for rec in r.json().get("records", []):
                names = [rec.get("title", ""), rec.get("outputPath") or ""]
                names += [m for sm in rec.get("statusMessages", []) for m in [sm.get("title", "")] + sm.get("messages", [])]
                if not any(n.lower().rstrip("'\" ").endswith(FAKE_EXTENSIONS) or any(m in n.lower() for m in FAKE_MARKERS) for n in names):
                    continue
                log(f"FAKE RELEASE ({app_name}): removing + blocklisting '{rec['title'][:70]}'")
                d = requests.delete(
                    f"{base_url}/api/v3/queue/{rec['id']}",
                    headers=headers,
                    params={"removeFromClient": "true", "blocklist": "true"},
                    timeout=30,
                )
                d.raise_for_status()
                if rec.get(id_field):
                    requests.post(
                        f"{base_url}/api/v3/command",
                        headers=headers,
                        json={"name": command, ids_field: [rec[id_field]]},
                        timeout=30,
                    ).raise_for_status()
        except Exception as e:
            log(f"ERROR in fake-release sweep on {app_name}: {e}")


def resolve_episode(key: str) -> None:
    """Out of options: pick the best-progressed stopped candidate, resume
    it, leave the rest stopped (never deleted), and stop managing this item."""
    attempts = state[key]["attempts"]
    best = max(attempts, key=lambda a: a["progress"])
    log(
        f"DECIDED ({key}): resuming best candidate '{best['title'][:60]}' "
        f"({best['progress']*100:.0f}% progress) out of {len(attempts)} tried; "
        f"the rest stay stopped, untouched, for manual cleanup if you want them gone"
    )
    qbit_start(best["hash"])
    state[key]["decided"] = True
    save_state()


def check_once() -> None:
    now = time.time()
    torrents = qbit_torrents()
    seen_hashes = set()

    for t in torrents:
        if t["state"] not in ACTIVE_STATES:
            continue
        h = t["hash"]
        seen_hashes.add(h)
        age = now - t["added_on"]
        if age < GRACE_PERIOD_SECONDS:
            continue

        if t["dlspeed"] >= SPEED_THRESHOLD_BPS:
            low_since.pop(h, None)
            continue

        if t.get("num_complete", 0) > 0 and age < SWARM_PATIENCE_SECONDS:
            low_since.pop(h, None)
            continue

        since = low_since.setdefault(h, now)
        slow_for = now - since
        if slow_for < SUSTAINED_SECONDS:
            log(
                f"watching: {t['name'][:60]} | {t['dlspeed']/1024/1024:.2f} MiB/s | "
                f"progress={t['progress']*100:.0f}% | slow for {slow_for/60:.1f}/{SUSTAINED_SECONDS/60:.0f} min"
            )
            continue

        if t["progress"] >= PROGRESS_GUARD:
            log(
                f"PROTECTED (progress {t['progress']*100:.0f}% >= {PROGRESS_GUARD*100:.0f}%): "
                f"not touching '{t['name'][:60]}' despite sustained-slow -- letting it finish"
            )
            low_since.pop(h, None)
            continue

        owner = find_owning_app(h)
        if owner is None:
            log(f"WARN: '{t['name'][:60]}' is sustained-slow but not found in Sonarr or Radarr's queue -- skipping")
            low_since.pop(h, None)
            continue
        app_name, base_url, api_key, rec = owner

        key = media_key(app_name, rec)
        if key is None:
            log(f"WARN: could not determine episode/movie identity for '{t['name'][:60]}' -- skipping")
            low_since.pop(h, None)
            continue

        entry = state.setdefault(key, {"attempts": [], "decided": False})
        if entry["decided"]:
            # Already resolved this one previously; do not re-litigate it.
            low_since.pop(h, None)
            continue

        log(f"STOPPING (sustained slow, {t['progress']*100:.0f}% progress -- kept, not deleted): {t['name'][:60]}")
        qbit_stop(h)
        entry["attempts"].append({
            "hash": h,
            "title": t["name"],
            "release": rec.get("title"),  # indexer title; often differs from the torrent name
            "progress": t["progress"],
            "fallback": entry.get("fallback", False),
        })
        save_state()
        low_since.pop(h, None)

        tried = {v for a in entry["attempts"] for v in (a["hash"], a["title"], a.get("release"))}
        same_quality = sum(1 for a in entry["attempts"] if not a.get("fallback"))

        if entry.get("fallback"):
            # The fallback was slow as well -- nothing left to try.
            resolve_episode(key)
            continue

        if same_quality < MAX_RETRIES:
            log(f"trying alternative release ({same_quality}/{MAX_RETRIES} attempts so far) for {key}")
            if grab_alternative_release(app_name, base_url, api_key, rec, tried):
                continue

        if FALLBACK_RESOLUTION > 0:
            log(f"same quality exhausted for {key} -- falling back to {FALLBACK_RESOLUTION}p")
            if grab_alternative_release(app_name, base_url, api_key, rec, tried, fallback=True):
                entry["fallback"] = True
                save_state()
                continue

        resolve_episode(key)

    for h in list(low_since.keys()):
        if h not in seen_hashes:
            low_since.pop(h, None)


def main() -> None:
    log("speed-monitor starting")
    log(
        f"config: threshold={SPEED_THRESHOLD_BPS/1024/1024:.2f} MiB/s, "
        f"sustained={SUSTAINED_SECONDS/60:.0f} min, grace={GRACE_PERIOD_SECONDS/60:.0f} min, "
        f"poll={POLL_INTERVAL_SECONDS}s, swarm_patience={SWARM_PATIENCE_SECONDS/3600:.0f} h, max_retries={MAX_RETRIES}, fallback={str(FALLBACK_RESOLUTION) + 'p' if FALLBACK_RESOLUTION else 'off'}, progress_guard={PROGRESS_GUARD*100:.0f}%, "
        f"indexer_check={INDEXER_CHECK_INTERVAL_SECONDS/60:.0f} min, "
        f"missing_search={MISSING_SEARCH_INTERVAL_SECONDS/3600:.0f} h (0 = off), "
        f"fake_check={FAKE_CHECK_INTERVAL_SECONDS/60:.0f} min (0 = off)"
    )
    load_state()
    qbit_login()
    log("qBittorrent login OK")

    global last_indexer_check, last_missing_search, last_fake_check
    while True:
        try:
            check_once()
        except Exception as e:
            log(f"ERROR in check cycle: {e}")

        # Separate, much slower cadence -- see INDEXER_CHECK_INTERVAL_SECONDS.
        if time.time() - last_indexer_check >= INDEXER_CHECK_INTERVAL_SECONDS:
            last_indexer_check = time.time()
            try:
                check_indexers()
            except Exception as e:
                log(f"ERROR in indexer check: {e}")

        if FAKE_CHECK_INTERVAL_SECONDS > 0 and time.time() - last_fake_check >= FAKE_CHECK_INTERVAL_SECONDS:
            last_fake_check = time.time()
            purge_fake_grabs()

        if MISSING_SEARCH_INTERVAL_SECONDS > 0 and time.time() - last_missing_search >= MISSING_SEARCH_INTERVAL_SECONDS:
            last_missing_search = time.time()
            search_missing()

        time.sleep(POLL_INTERVAL_SECONDS)


if __name__ == "__main__":
    main()
