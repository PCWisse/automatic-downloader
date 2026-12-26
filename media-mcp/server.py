"""
media-mcp: the media stack as a set of tools an AI assistant can call.

An MCP (Model Context Protocol) server. Any MCP client -- Claude Code, the
Claude apps, or your own app built on the Claude Agent SDK -- connects to
http://<host>:8765/mcp and gets the tools below: search and request films and
series through Jellyseerr, and see / fix why something is not downloading
through Sonarr, Radarr and qBittorrent.

Every request must carry `Authorization: Bearer <MEDIA_MCP_TOKEN>`. The tools
can remove downloads and blocklist releases, so never expose this port to the
internet -- LAN or tailnet only.

Tools are thin wrappers around the apps' own REST APIs. They return compact
JSON so the assistant spends its context on the answer, not on API noise.
"""

import hmac
import json
import os
import time

import requests
import uvicorn
from mcp.server.mcpserver import MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations

SONARR_URL = os.environ.get("SONARR_URL", "http://sonarr:8989")
SONARR_API_KEY = os.environ["SONARR_API_KEY"]
RADARR_URL = os.environ.get("RADARR_URL", "http://radarr:7878")
RADARR_API_KEY = os.environ["RADARR_API_KEY"]
SEERR_URL = os.environ.get("SEERR_URL", "http://seerr:5055")
# Jellyseerr's key lives in its own settings file; the volume is mounted
# read-only so no extra secret has to be copied into .env.
SEERR_SETTINGS = os.environ.get("SEERR_SETTINGS", "/seerr/settings.json")
QBIT_URL = os.environ.get("QBIT_URL", "http://gluetun:8090")
QBIT_USER = os.environ.get("QBIT_USER", "admin")
QBIT_PASSWORD = os.environ.get("QBIT_PASSWORD", "")
TOKEN = os.environ.get("MEDIA_MCP_TOKEN", "")
PORT = int(os.environ.get("PORT", 8765))

# Jellyseerr mediaInfo.status
MEDIA_STATUS = {1: "unknown", 2: "pending", 3: "processing", 4: "partially available", 5: "available", 6: "deleted"}
# Jellyseerr request.status
REQUEST_STATUS = {1: "pending approval", 2: "approved", 3: "declined", 4: "failed", 5: "completed"}

APPS = {
    "sonarr": (SONARR_URL, SONARR_API_KEY),
    "radarr": (RADARR_URL, RADARR_API_KEY),
}

READ = ToolAnnotations(read_only_hint=True, open_world_hint=False)
WRITE = ToolAnnotations(read_only_hint=False, destructive_hint=False, open_world_hint=False)
DESTRUCTIVE = ToolAnnotations(read_only_hint=False, destructive_hint=True, open_world_hint=False)

mcp = MCPServer(
    name="media",
    instructions=(
        "Tools for a home media server (Jellyfin + Jellyseerr + Sonarr + Radarr + qBittorrent). "
        "To add a film or series: search_media, then request_media with the tmdb_id. "
        "When something is missing or stuck: media_status, then find_releases for the reasons it is "
        "not grabbed, then grab_release / remove_from_queue / resume_download. "
        "Typical causes: a stopped or dead torrent still in the queue blocks every other release "
        "('Release in queue ...'); a fake .exe/archive release; the quality profile accepts only 2160p. "
        "Confirm with the user before removing or blocklisting anything."
    ),
)


# ---------------------------------------------------------------- helpers

def arr(app: str, method: str, path: str, **kw):
    if app not in APPS:
        raise ValueError("app must be 'sonarr' or 'radarr'")
    base, key = APPS[app]
    r = requests.request(method, f"{base}/api/v3{path}", headers={"X-Api-Key": key}, timeout=kw.pop("timeout", 60), **kw)
    r.raise_for_status()
    return r.json() if r.content else None


_seerr_key: str | None = None


def seerr(method: str, path: str, **kw):
    global _seerr_key
    if _seerr_key is None:
        with open(SEERR_SETTINGS, encoding="utf-8") as f:
            _seerr_key = json.load(f)["main"]["apiKey"]
    r = requests.request(method, f"{SEERR_URL}/api/v1{path}", headers={"X-Api-Key": _seerr_key}, timeout=60, **kw)
    if not r.ok:
        raise RuntimeError(f"Jellyseerr {r.status_code}: {r.text[:300]}")
    return r.json() if r.content else None


_qbit = requests.Session()


def qbit(method: str, path: str, **kw):
    for attempt in (1, 2):
        r = _qbit.request(method, f"{QBIT_URL}/api/v2{path}", timeout=30, **kw)
        if r.status_code != 403 or attempt == 2:
            break
        _qbit.post(f"{QBIT_URL}/api/v2/auth/login", data={"username": QBIT_USER, "password": QBIT_PASSWORD}, timeout=15)
    r.raise_for_status()
    try:
        return r.json()
    except ValueError:
        return r.text


def torrents_by_hash() -> dict[str, dict]:
    try:
        return {t["hash"].lower(): t for t in qbit("GET", "/torrents/info")}
    except Exception:
        return {}


def torrent_view(t: dict | None) -> dict | None:
    if not t:
        return None
    return {
        "state": t["state"],
        "progress": f"{t['progress'] * 100:.0f}%",
        "speed_mib_s": round(t["dlspeed"] / 1048576, 2),
        "seeds_connected": t["num_seeds"],
        "seeds_in_swarm": t["num_complete"],
        "size_mib": t["size"] >> 20,
        "stopped": t["state"].startswith("stopped") and t["progress"] < 1,
    }


def queue(app: str) -> list[dict]:
    return arr(app, "GET", "/queue", params={"pageSize": 500, "includeUnknownItems": "true"})["records"]


def queue_view(app: str, rec: dict, torrents: dict) -> dict:
    return {
        "app": app,
        "queue_id": rec["id"],
        "title": rec.get("title"),
        "episode_id": rec.get("episodeId"),
        "movie_id": rec.get("movieId"),
        "status": rec.get("status"),
        "tracked_state": rec.get("trackedDownloadState"),
        "warnings": [m for sm in rec.get("statusMessages", []) for m in sm.get("messages", [])][:5],
        "error": rec.get("errorMessage"),
        "torrent": torrent_view(torrents.get((rec.get("downloadId") or "").lower())),
    }


def find_series(title: str) -> list[dict]:
    t = title.lower()
    return [s for s in arr("sonarr", "GET", "/series") if t in s["title"].lower()]


def find_movies(title: str) -> list[dict]:
    t = title.lower()
    return [m for m in arr("radarr", "GET", "/movie") if t in m["title"].lower()]


# ---------------------------------------------------------------- request films / series

@mcp.tool(annotations=READ)
def search_media(query: str) -> list[dict]:
    """Search films and series by name (via Jellyseerr / TMDB). Returns tmdb_id, type,
    year and whether it is already available or requested. Use before request_media."""
    out = []
    for r in seerr("GET", "/search", params={"query": query, "page": 1})["results"]:
        if r.get("mediaType") not in ("movie", "tv"):
            continue
        date = r.get("releaseDate") or r.get("firstAirDate") or ""
        out.append({
            "type": r["mediaType"],
            "tmdb_id": r["id"],
            "title": r.get("title") or r.get("name"),
            "year": date[:4],
            "status": MEDIA_STATUS.get((r.get("mediaInfo") or {}).get("status"), "not requested"),
            "overview": (r.get("overview") or "")[:160],
        })
    return out[:10]


@mcp.tool(annotations=WRITE)
def request_media(media_type: str, tmdb_id: int, seasons: list[int] | None = None) -> dict:
    """Request a film or series through Jellyseerr; Sonarr/Radarr then search and download it.
    media_type: 'movie' or 'tv'. For tv, seasons = list of season numbers, or omit for all seasons."""
    if media_type not in ("movie", "tv"):
        raise ValueError("media_type must be 'movie' or 'tv'")
    body: dict = {"mediaType": media_type, "mediaId": tmdb_id}
    if media_type == "tv":
        body["seasons"] = seasons or "all"
    r = seerr("POST", "/request", json=body)
    return {"request_id": r["id"], "status": REQUEST_STATUS.get(r["status"], r["status"])}


@mcp.tool(annotations=READ)
def list_requests(limit: int = 15) -> list[dict]:
    """Most recent Jellyseerr requests with title, who asked, and download status."""
    out = []
    for r in seerr("GET", "/request", params={"take": min(limit, 50), "sort": "added"})["results"]:
        m = r["media"]
        try:
            info = seerr("GET", f"/{r['type']}/{m['tmdbId']}")
            title = info.get("title") or info.get("name")
        except Exception:
            title = f"tmdb {m['tmdbId']}"
        out.append({
            "title": title,
            "type": r["type"],
            "requested_by": (r.get("requestedBy") or {}).get("displayName"),
            "added": r.get("createdAt", "")[:10],
            "request": REQUEST_STATUS.get(r["status"], r["status"]),
            "media": MEDIA_STATUS.get(m.get("status"), m.get("status")),
        })
    return out


# ---------------------------------------------------------------- diagnose

@mcp.tool(annotations=READ)
def media_status(title: str) -> dict:
    """Where is it? For a series: per season how many episodes are on disk, plus every missing
    aired episode with its episode_id and its download (if any). For a film: on disk or not,
    plus its download. Start here when the user says something is missing."""
    torrents = torrents_by_hash()
    now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    out: dict = {"series": [], "movies": []}

    sq = queue("sonarr")
    for s in find_series(title)[:3]:
        missing = []
        for e in arr("sonarr", "GET", "/episode", params={"seriesId": s["id"]}):
            if e["hasFile"] or not e.get("airDateUtc") or e["airDateUtc"] > now or e["seasonNumber"] == 0:
                continue
            missing.append({
                "episode": f"S{e['seasonNumber']:02d}E{e['episodeNumber']:02d}",
                "episode_id": e["id"],
                "monitored": e["monitored"],
                "downloads": [queue_view("sonarr", q, torrents) for q in sq if q.get("episodeId") == e["id"]],
            })
        out["series"].append({
            "title": s["title"],
            "series_id": s["id"],
            "monitored": s["monitored"],
            "seasons": {
                x["seasonNumber"]: f"{x['statistics']['episodeFileCount']}/{x['statistics']['totalEpisodeCount']}"
                + ("" if x["monitored"] else " (not monitored)")
                for x in s["seasons"] if x["seasonNumber"] > 0
            },
            "missing_aired": missing[:40],
        })

    rq = queue("radarr")
    for m in find_movies(title)[:3]:
        out["movies"].append({
            "title": f"{m['title']} ({m.get('year')})",
            "movie_id": m["id"],
            "on_disk": m["hasFile"],
            "monitored": m["monitored"],
            "release_status": m.get("status"),
            "downloads": [queue_view("radarr", q, torrents) for q in rq if q.get("movieId") == m["id"]],
        })
    if not out["series"] and not out["movies"]:
        out["note"] = "Not in Sonarr or Radarr. Use search_media + request_media to add it."
    return out


@mcp.tool(annotations=READ)
def download_queue() -> list[dict]:
    """Everything Sonarr and Radarr are downloading, joined with the live torrent state
    (speed, progress, seeds). Stopped torrents are flagged: they block other releases."""
    torrents = torrents_by_hash()
    return [queue_view(app, r, torrents) for app in APPS for r in queue(app)]


@mcp.tool(annotations=READ)
def find_releases(app: str, item_id: int, limit: int = 15) -> list[dict]:
    """Search the indexers now for one episode (app='sonarr', item_id=episode_id) or film
    (app='radarr', item_id=movie_id). Lists releases best-seeded first with quality, size and
    Sonarr/Radarr's rejection reasons. Needed before grab_release. Takes up to a minute."""
    field = "episodeId" if app == "sonarr" else "movieId"
    rel = arr(app, "GET", "/release", params={field: item_id}, timeout=180)
    rel.sort(key=lambda r: r.get("seeders") or 0, reverse=True)
    return [{
        "title": r["title"],
        "quality": r["quality"]["quality"]["name"],
        "size_mib": r["size"] >> 20,
        "seeders": r.get("seeders"),
        "indexer": r.get("indexer"),
        "full_season": r.get("fullSeason"),
        "rejections": [x if isinstance(x, str) else x.get("reason") for x in r.get("rejections") or []],
        "guid": r["guid"],
        "indexer_id": r["indexerId"],
    } for r in rel[:limit]]


@mcp.tool(annotations=READ)
def stack_health() -> dict:
    """Health warnings from Sonarr/Radarr, free disk space, and qBittorrent / VPN status."""
    out: dict = {}
    for app in APPS:
        out[app] = [h["message"] for h in arr(app, "GET", "/health")]
    out["disk_free_gib"] = {d["path"]: d["freeSpace"] >> 30 for d in arr("sonarr", "GET", "/diskspace")}
    try:
        t = qbit("GET", "/transfer/info")
        out["qbittorrent"] = {
            "connection": t["connection_status"],
            "download_mib_s": round(t["dl_info_speed"] / 1048576, 2),
            "public_ip": t.get("last_external_address_v4"),
        }
    except Exception as e:
        out["qbittorrent"] = f"unreachable: {e}"
    return out


# ---------------------------------------------------------------- fix

@mcp.tool(annotations=WRITE)
def grab_release(app: str, guid: str, indexer_id: int) -> str:
    """Download one release from find_releases, even if Sonarr/Radarr rejected it (e.g. a
    1080p release when the profile only allows 2160p). Run find_releases first: the guid
    is only valid for ~30 minutes after a search."""
    arr(app, "POST", "/release", json={"guid": guid, "indexerId": indexer_id})
    return "grabbed"


@mcp.tool(annotations=DESTRUCTIVE)
def remove_from_queue(app: str, queue_id: int, blocklist: bool = False) -> str:
    """Remove a download from the queue and delete it from qBittorrent (partial data too).
    blocklist=True also bans that release so it is never grabbed again -- use for fakes
    and dead torrents. Ask the user first."""
    arr(app, "DELETE", f"/queue/{queue_id}", params={"removeFromClient": "true", "blocklist": str(blocklist).lower(), "skipRedownload": "true"})
    return "removed" + (" and blocklisted" if blocklist else "")


@mcp.tool(annotations=WRITE)
def search_again(app: str, item_ids: list[int]) -> str:
    """Let Sonarr/Radarr search automatically again for episodes (episode_ids) or films
    (movie_ids) and grab the best release its profile accepts."""
    if app == "sonarr":
        body = {"name": "EpisodeSearch", "episodeIds": item_ids}
    else:
        body = {"name": "MoviesSearch", "movieIds": item_ids}
    arr(app, "POST", "/command", json=body)
    return "search started"


@mcp.tool(annotations=WRITE)
def resume_download(app: str, queue_id: int) -> str:
    """Start a stopped torrent again (speed-monitor stops slow ones; they stay stopped)."""
    rec = next((r for r in queue(app) if r["id"] == queue_id), None)
    if not rec or not rec.get("downloadId"):
        raise ValueError("queue item not found or has no torrent")
    qbit("POST", "/torrents/start", data={"hashes": rec["downloadId"].lower()})
    return "resumed"


# ---------------------------------------------------------------- serve

class BearerAuth:
    """Plain ASGI middleware: every HTTP request needs the shared token.
    Lifespan events pass straight through, so the MCP session manager starts."""

    def __init__(self, app):
        self.app = app
        self.expected = f"Bearer {TOKEN}".encode()

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            got = dict(scope["headers"]).get(b"authorization", b"")
            if not hmac.compare_digest(got, self.expected):
                await send({"type": "http.response.start", "status": 401, "headers": [(b"content-type", b"text/plain")]})
                await send({"type": "http.response.body", "body": b"unauthorized"})
                return
        await self.app(scope, receive, send)


if __name__ == "__main__":
    if len(TOKEN) < 16:
        raise SystemExit("MEDIA_MCP_TOKEN missing or shorter than 16 characters -- set it in .env")
    app = mcp.streamable_http_app(
        host="0.0.0.0",
        stateless_http=True,
        # Reached as localhost, by LAN IP and later by tailnet name; the bearer
        # token is the guard, not the Host header.
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    )
    uvicorn.run(BearerAuth(app), host="0.0.0.0", port=PORT, log_level="warning")
